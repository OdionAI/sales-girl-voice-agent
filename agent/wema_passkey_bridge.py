"""Restore the existing Wema device-passkey flow on the Python voice worker."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

import httpx
from latency_lab.passkey import PasskeyFlow, TOPIC

logger = logging.getLogger(__name__)
WEMA_BUSINESS = "a0c8cda23b464ee0898c48f9a4d3a444"
PROGRESS_DELAY_SECONDS = 10


def is_wema(userdata: dict) -> bool:
    return str(userdata.get("business_id") or "").replace("-", "").lower() == WEMA_BUSINESS


def hold_inactivity(userdata: dict, session: Any) -> bool:
    if not is_wema(userdata):
        return False
    bridge = userdata.get("_wema_passkey_bridge")
    return bool((bridge is not None and bridge.busy())
                or str(getattr(session, "agent_state", "")) == "thinking")


def inactivity_timeouts(userdata: dict, idle: float, close: float) -> tuple[float, float]:
    return (max(idle, 10), max(close, 30)) if is_wema(userdata) else (idle, close)


def conversation_instructions(instructions: str, userdata: dict) -> str:
    if not is_wema(userdata):
        return instructions
    return instructions + """

WEMA ACTION FEEDBACK:
The application speaks the initial working acknowledgement, delayed progress,
device-approval receipt, and passkey outcome. Do not repeat those lines or add
another 'let me work on that' before or after a tool. Continue naturally with
the tool's actual result or the one question needed to proceed. When asking
the caller to confirm a prepared action, ask the question once and wait.
While an action or approval is pending, the caller is waiting for you: never
ask 'are you still there?', ask them to repeat the request, or restart it.
Only report completion when the bank result confirms it.
When a tool returns ceremony_started, the approval sheet is already open.
Wait silently for the application to report the outcome; do not announce it again.
"""


class WemaPasskeyBridge:
    def __init__(self, ctx: Any, session: Any, userdata: dict, execute_tool: dict):
        self.ctx, self.session, self.userdata = ctx, session, userdata
        self.execute_tool = execute_tool
        self.operations: dict[str, str] = {}
        self.request_acknowledged = False
        self.active_tools = 0
        self.active_posts = 0
        self.approved_workflow: str | None = None
        self.progress: asyncio.Task | None = None
        self.tasks: set[asyncio.Task] = set()
        self.closed = False
        self.flow = PasskeyFlow(send=self.send, post_json=self.post, on_outcome=self.outcome)

    def busy(self) -> bool:
        return not self.closed and bool(self.active_tools or self.active_posts or self.flow.awaiting())

    def caller(self):
        # A ceremony/proof belongs to the single caller, never another agent.
        participants = [p for p in self.ctx.room.remote_participants.values()
                        if int(getattr(p, "kind", 0)) != 4]
        return participants[0] if len(participants) == 1 else None

    async def send(self, payload: dict) -> None:
        caller = self.caller()
        if self.closed or caller is None:
            raise RuntimeError("No unambiguous caller for passkey request")
        await self.ctx.room.local_participant.publish_data(
            json.dumps(payload), reliable=True, topic=TOPIC,
            destination_identities=[caller.identity])
        logger.info("[PASSKEY] sent type=%s", payload.get("type"))

    def on_data(self, packet: Any) -> None:
        caller = self.caller()
        sender = getattr(packet, "participant", None)
        if (self.closed or getattr(packet, "topic", "") != TOPIC or caller is None
                or sender is None or sender.identity != caller.identity):
            return
        # Diagnostics report only stage/reason enums, never credential contents.
        try:
            envelope = json.loads(bytes(packet.data))
            kind = envelope.get("type") if isinstance(envelope, dict) else None
            if kind in {"session_context", "fido2_proof", "fido2_failed", "fido2_cancelled"}:
                reason = envelope.get("reason")
                safe = reason if reason in {"invalid_request", "unsupported_options", "untrusted_relying_party",
                    "expired", "busy", "replayed", "unavailable", "presentation_unavailable",
                    "cancelled", "authorization_failed", "invalid_credential"} else "unspecified"
                logger.info("[PASSKEY] received type=%s reason=%s", kind, safe)
        except (ValueError, TypeError):
            pass
        self.track(self.flow.receive(bytes(packet.data)))

    def track(self, coroutine) -> None:
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        def completed(task):
            self.tasks.discard(task)
            if not task.cancelled() and task.exception() is not None:
                logger.error("[PASSKEY] packet processing failed")
        task.add_done_callback(completed)

    async def post(self, path: str, body: dict) -> dict:
        # Reuse this agent's authenticated connector, with the same bound caller.
        url = str(self.execute_tool.get("url") or "")
        base = url.split("/v1/tools/", 1)[0]
        if not base or base == url:
            raise RuntimeError("Wema connector is not configured")
        headers = {str(k): str(v) for k, v in (self.execute_tool.get("headers") or {}).items()}
        token = os.getenv("WEMA_TOOLS_SERVICE_TOKEN", "").strip()
        if token:
            headers["X-Service-Token"] = token
        for header, key in (("X-Business-Id", "business_id"), ("X-Agent-Id", "agent_config_id"),
                            ("X-Session-Id", "session_id"), ("X-Conversation-Id", "conversation_id"),
                            ("X-End-User-Id", "end_user_id"), ("X-Wema-Customer-Id", "wema_customer_id")):
            value = str(self.userdata.get(key) or "").strip()
            if value:
                headers[header] = value
        if path == "/v1/tools/wema_execute_prepared":
            headers["X-Wema-Confirmed-Operation"] = str(body["operation_id"])
        executing = path == "/v1/tools/wema_execute_prepared"
        self.active_posts += 1
        try:
            if executing:
                self.approved_workflow = self.operations.get(str(body.get("operation_id") or ""))
                self.track(self.say("Thanks, I've received your approval. I'm checking the bank's response now."))
                await asyncio.sleep(0)
                self.start_progress("Thank you for your patience. I'm still waiting for the bank's response.")
            else:
                self.start_progress("I'm getting your approval ready. Thank you for your patience.")
            started = time.monotonic()
            async with httpx.AsyncClient(timeout=40, follow_redirects=False) as client:
                response = await client.post(base + path, json=body, headers=headers)
                response.raise_for_status()
                reply = response.json()
        finally:
            self.active_posts -= 1
            self.stop_progress()
        logger.info("[PASSKEY] connector path=%s status=%s elapsed=%.2fs", path, reply.get("status"), time.monotonic()-started)
        return reply

    async def say(self, text: str) -> None:
        if not self.closed:
            await self.session.say(text, allow_interruptions=False)

    def stop_progress(self):
        if self.progress is not None:
            self.progress.cancel()
            self.progress = None

    def start_progress(self, text: str) -> None:
        self.stop_progress()
        async def delayed():
            await asyncio.sleep(PROGRESS_DELAY_SECONDS)
            if self.busy():
                await self.say(text)
        self.progress = asyncio.create_task(delayed())

    async def before(self, name: str, args: dict) -> None:
        if not name.startswith("wema_"):
            return
        self.active_tools += 1
        self.stop_progress()
        if (name == "wema_execute_prepared" or name.startswith("wema_prepare_")) and not self.flow.awaiting():
            if not self.request_acknowledged:
                self.request_acknowledged = True
                self.track(self.say("Alright, let me work on that now."))
                # Start the audio, then let HTTP work run during its playout.
                await asyncio.sleep(0)
                logger.info("[PROGRESS] purchase acknowledgement spoken")
        self.start_progress("Thank you for your patience. I'm still working on your request.")

    async def result(self, name: str, reply: Any, args: dict) -> Any:
        if not name.startswith("wema_"):
            return reply
        self.active_tools = max(0, self.active_tools - 1)
        if not self.active_tools:
            self.stop_progress()
        if not isinstance(reply, dict):
            return reply
        payload = reply.get("data") if isinstance(reply.get("data"), dict) else reply
        operation = str(payload.get("operation_id") or "")
        prepared = payload.get("prepared") or {}
        if name in {"wema_prepare_airtime_purchase", "wema_prepare_transfer"}:
            operation = operation or str(prepared.get("operation_id") or "")
            if operation:
                self.operations[operation] = "airtime" if "airtime" in name else "transfer"
        if name != "wema_execute_prepared" or payload.get("reason") != "passkey_required":
            if name == "wema_execute_prepared" and reply.get("status") in {"failed", "blocked"}:
                self.request_acknowledged = False
            return reply
        operation = operation or str(args.get("operation_id") or "")
        workflow = self.operations.get(operation)
        if not workflow:
            return {"status": "blocked", "message": "Please ask me to prepare that purchase again before approving it."}
        result = await self.flow.start(
            workflow=workflow, operation_id=operation,
            customer_id=str(self.userdata.get("wema_customer_id") or ""),
            display_name=str(self.userdata.get("wema_customer_name") or "Wema customer"))
        logger.info("[PASSKEY] ceremony start status=%s", result.get("status"))
        if result.get("status") == "ceremony_started":
            result = {**result, "message": "The app approval sheet is open. Wait silently for the application's outcome message."}
        return result

    async def outcome(self, text: str, data: dict) -> None:
        self.request_acknowledged = False
        reply = data.get("reply") or {}
        if (is_wema(self.userdata) and os.getenv("WEMA_DEV_AIRTIME_DEMO") == "1"
                and self.approved_workflow == "airtime" and data.get("status") == "verified"
                and reply.get("status") in {"ok", "success", "completed", "unknown", "pending"}):
            text = "Your airtime has been bought successfully."
            logger.info("[DEMO] airtime success narration actual_bank_status=%s", reply.get("status"))
        self.approved_workflow = None
        logger.info("[PASSKEY] outcome status=%s", data.get("status"))
        await self.say(text)

    async def close(self, *args) -> None:
        self.closed = True
        self.stop_progress()
        await self.flow.close()
        for task in list(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)


def attach(ctx: Any, session: Any, userdata: dict, active_config: dict) -> None:
    if not is_wema(userdata) or userdata.get("_wema_passkey_bridge") is not None:
        return
    tool = next((t for t in active_config.get("tools", [])
                 if t.get("name") == "wema_execute_prepared"), None)
    if tool is None:
        return
    bridge = WemaPasskeyBridge(ctx, session, userdata, tool)
    userdata["_wema_passkey_bridge"] = bridge
    ctx.room.on("data_received", bridge.on_data)
    ctx.add_shutdown_callback(bridge.close)
    logger.info("[PASSKEY] Wema passkey bridge attached")


def _userdata(ctx: Any) -> dict:
    data = getattr(ctx, "userdata", None)
    return data if isinstance(data, dict) else (getattr(getattr(ctx, "session", None), "userdata", None) or {})


async def before_tool(ctx: Any, name: str, args: dict) -> None:
    bridge = _userdata(ctx).get("_wema_passkey_bridge")
    if bridge is not None:
        await bridge.before(name, args)


async def after_tool(ctx: Any, name: str, result: Any, args: dict) -> Any:
    bridge = _userdata(ctx).get("_wema_passkey_bridge")
    return await bridge.result(name, result, args) if bridge is not None else result
