from __future__ import annotations

import copy
import logging
import os
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from livekit.agents import RunContext, function_tool

from .tool_schema_compat import strictify_schema_for_groq

from .salon_agent import _is_tool_enabled, _tool_metadata

logger = logging.getLogger(__name__)

HTTP_TOOL_TIMEOUT_SECONDS = float(
    os.getenv("AGENT_DYNAMIC_TOOL_TIMEOUT_SECONDS", "12")
)
HTTP_TOOL_ALLOWED_METHODS = {
    "GET",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "HEAD",
}


def _active_tool_records(active_agent_config: dict[str, Any] | None) -> list[dict[str, Any]]:
    cfg = active_agent_config or {}
    tools = cfg.get("tools")
    if not isinstance(tools, list):
        return []
    return [tool for tool in tools if isinstance(tool, dict)]


def _use_strict_tool_schemas() -> bool:
    return str(os.getenv("LLM_PROVIDER") or "google").strip().lower() == "groq"


def _normalize_schema(schema: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(schema, dict):
        default_schema = {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "General lookup text or the specific thing the caller wants checked.",
                },
                "item_name": {
                    "type": "string",
                    "description": "Item name to look up or order.",
                },
                "product_name": {
                    "type": "string",
                    "description": "Product name to look up or order.",
                },
                "service_name": {
                    "type": "string",
                    "description": "Service or offering name when the endpoint is service-based.",
                },
                "quantity": {
                    "type": "integer",
                    "description": "How many units the caller wants.",
                },
                "customer_name": {
                    "type": "string",
                    "description": "Customer or guest name tied to the request.",
                },
                "customer_identifier": {
                    "type": "string",
                    "description": "Customer email, phone, or business-specific identifier if relevant.",
                },
                "check_in_date": {
                    "type": "string",
                    "description": "Check-in or start date when the request is date-based.",
                },
                "check_out_date": {
                    "type": "string",
                    "description": "Check-out or end date when the request is date-based.",
                },
                "guest_count": {
                    "type": "integer",
                    "description": "Guest count when the request is for bookings or reservations.",
                },
                "notes": {
                    "type": "string",
                    "description": "Extra details that should be sent with the request.",
                },
            },
            "additionalProperties": True,
        }
        if _use_strict_tool_schemas():
            return strictify_schema_for_groq(default_schema)
        return default_schema

    normalized = copy.deepcopy(schema)
    if str(normalized.get("type") or "").strip().lower() != "object":
        normalized["type"] = "object"
    if not isinstance(normalized.get("properties"), dict):
        normalized["properties"] = {}
    if "additionalProperties" not in normalized:
        normalized["additionalProperties"] = True
    required = normalized.get("required")
    if not isinstance(required, list):
        normalized["required"] = []
    else:
        normalized["required"] = [
            str(item).strip() for item in required if str(item).strip()
        ]
    if _use_strict_tool_schemas():
        return strictify_schema_for_groq(normalized)
    return normalized


def _value_matches_type(value: Any, expected_type: Any, item_schema: dict[str, Any] | None = None) -> bool:
    expected = expected_type
    if isinstance(expected, list):
        return any(_value_matches_type(value, item, item_schema=item_schema) for item in expected)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return (isinstance(value, int) and not isinstance(value, bool)) or isinstance(
            value, float
        )
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        if not isinstance(value, list):
            return False
        if not isinstance(item_schema, dict):
            return True
        item_type = item_schema.get("type")
        return all(_value_matches_type(item, item_type, item_schema=item_schema.get("items")) for item in value)
    if expected == "null":
        return value is None
    return True


def _validate_arguments(schema: dict[str, Any], raw_arguments: dict[str, Any]) -> str | None:
    if not isinstance(raw_arguments, dict):
        return "Tool arguments must be sent as a JSON object."

    required = schema.get("required") or []
    missing = [
        field
        for field in required
        if field not in raw_arguments or raw_arguments.get(field) in ("", None)
    ]
    if missing:
        return f"Missing required fields: {', '.join(sorted(missing))}."

    properties = schema.get("properties") or {}
    allow_additional = schema.get("additionalProperties", True)

    for key, value in raw_arguments.items():
        prop_schema = properties.get(key)
        if prop_schema is None:
            if allow_additional is False:
                return f"Unexpected field: {key}."
            continue

        if not isinstance(prop_schema, dict):
            continue
        expected_type = prop_schema.get("type")
        if expected_type and not _value_matches_type(
            value, expected_type, item_schema=prop_schema.get("items")
        ):
            return f"Field '{key}' has the wrong type."
        enum_values = prop_schema.get("enum")
        if isinstance(enum_values, list) and enum_values and value not in enum_values:
            return f"Field '{key}' must be one of: {', '.join(map(str, enum_values))}."

    return None


def _metadata_headers(metadata: dict[str, Any], tool_name: str) -> dict[str, str]:
    headers = {
        "X-Tool-Name": tool_name,
        "X-Client-Id": str(metadata.get("client_id") or ""),
        "X-Agent-Id": str(metadata.get("agent_id") or ""),
        "X-Business-Id": str(metadata.get("business_id") or ""),
        "X-Conversation-Id": str(metadata.get("conversation_id") or ""),
        "X-Session-Id": str(metadata.get("session_id") or ""),
        "X-End-User-Id": str(metadata.get("end_user_id") or ""),
        # Wema banking actions are refused without the verified customer id.
        "X-Wema-Customer-Id": str(metadata.get("wema_customer_id") or ""),
    }
    return {key: value for key, value in headers.items() if value}


def _custom_headers(tool: dict[str, Any], method: str) -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "application/json"}
    if method not in {"GET", "DELETE", "HEAD"}:
        headers["Content-Type"] = "application/json"
    raw_headers = tool.get("headers")
    if isinstance(raw_headers, dict):
        for key, value in raw_headers.items():
            header_name = str(key or "").strip()
            if not header_name:
                continue
            headers[header_name] = str(value)
    return headers


def _normalized_origin(raw_url: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(str(raw_url or "").strip())
        scheme = parsed.scheme.lower()
        hostname = (parsed.hostname or "").lower()
        if scheme not in {"http", "https"} or not hostname:
            return None
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    return scheme, hostname, port


def _conversation_service_auth_headers(url: str) -> dict[str, str]:
    """Inject runtime auth only for the configured conversation-service origin."""
    configured_origin = _normalized_origin(
        os.getenv("CONVERSATION_API_BASE_URL", "")
    )
    request_origin = _normalized_origin(url)
    service_token = str(os.getenv("CONVERSATION_SERVICE_TOKEN") or "").strip()
    if not service_token or not configured_origin or request_origin != configured_origin:
        return {}
    return {
        "X-Service-Token": service_token,
        "X-Service-Name": "sales-girl-voice-agent",
    }


def _response_payload(tool_name: str, response: httpx.Response) -> Any:
    content_type = str(response.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        try:
            return response.json()
        except ValueError:
            return response.text
    return response.text


def _success_payload(tool_name: str, response: httpx.Response, payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        enriched = dict(payload)
        enriched.setdefault("status", "success")
        enriched.setdefault("tool_name", tool_name)
        enriched.setdefault("http_status", response.status_code)
        return enriched
    return {
        "status": "success",
        "tool_name": tool_name,
        "http_status": response.status_code,
        "data": payload,
    }


def _failure_payload(tool_name: str, message: str, *, http_status: int | None = None, detail: Any = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "failed",
        "tool_name": tool_name,
        "message": message,
    }
    if http_status is not None:
        payload["http_status"] = http_status
    if detail not in (None, ""):
        payload["detail"] = detail
    return payload


def _declared_types(prop_schema: dict[str, Any]) -> set[str]:
    """Collect the JSON types a property accepts, including anyOf/oneOf branches."""
    types: set[str] = set()
    direct = prop_schema.get("type")
    if isinstance(direct, str):
        types.add(direct)
    elif isinstance(direct, list):
        types.update(t for t in direct if isinstance(t, str))
    for key in ("anyOf", "oneOf"):
        branches = prop_schema.get(key)
        if isinstance(branches, list):
            for branch in branches:
                if isinstance(branch, dict) and isinstance(branch.get("type"), str):
                    types.add(branch["type"])
    return types


def _coerce_arguments(
    schema: dict[str, Any], raw_arguments: dict[str, Any]
) -> dict[str, Any]:
    """Match argument types to the tool's declared schema.

    Models emit natural JSON (amount=100) while several tool services declare
    string fields and reject anything else with "Invalid tool arguments";
    every such mismatch reads to the caller as "that service is unavailable".
    """
    if not isinstance(raw_arguments, dict):
        return raw_arguments
    properties = schema.get("properties") or {}
    coerced = dict(raw_arguments)
    for key, value in raw_arguments.items():
        prop_schema = properties.get(key)
        if not isinstance(prop_schema, dict) or isinstance(value, bool):
            continue
        declared = _declared_types(prop_schema)
        if not declared:
            continue
        if "string" in declared and isinstance(value, (int, float)):
            coerced[key] = str(value)
            continue
        if "string" in declared and isinstance(value, str):
            # "1,000" -> "1000": tool services validate numeric strings strictly.
            compact = value.strip().replace(",", "")
            if compact != value and compact.isdigit():
                coerced[key] = compact
            continue
        if ("integer" in declared or "number" in declared) and isinstance(value, str):
            text = value.strip().replace(",", "")
            if text and re.fullmatch(r"-?\d+", text) and "integer" in declared:
                coerced[key] = int(text)
            elif text and re.fullmatch(r"-?\d+(\.\d+)?", text) and "number" in declared:
                coerced[key] = float(text) if "." in text else int(text)
    return coerced


async def invoke_dynamic_http_tool(
    *,
    tool: dict[str, Any],
    raw_arguments: dict[str, Any],
    metadata: dict[str, Any],
) -> dict[str, Any]:
    tool_name = str(tool.get("name") or "").strip() or "dynamic_tool"
    method = str(tool.get("method") or "POST").strip().upper() or "POST"
    url = str(tool.get("url") or "").strip()
    # Device credentials are supplied only by the trusted passkey bridge.
    if tool_name == "wema_execute_prepared" and isinstance(raw_arguments, dict) and any(
        key in raw_arguments for key in ("authentication_id", "fido2_credential_proof")
    ):
        return _failure_payload(tool_name, "Please approve this action in the app.")
    schema = _normalize_schema(tool.get("request_schema"))
    raw_arguments = _coerce_arguments(schema, raw_arguments)
    validation_error = _validate_arguments(schema, raw_arguments)
    if validation_error:
        return _failure_payload(
            tool_name,
            "I couldn't complete that request with the information provided.",
            detail=validation_error,
        )

    if method not in HTTP_TOOL_ALLOWED_METHODS:
        return _failure_payload(
            tool_name,
            "I couldn't complete that request right now.",
            detail=f"Unsupported HTTP method: {method}",
        )
    if not url.startswith(("http://", "https://")):
        return _failure_payload(
            tool_name,
            "I couldn't complete that request right now.",
            detail="Tool endpoint must use http or https.",
        )

    headers = _custom_headers(tool, method)
    # Internal service credentials stay in the runtime environment. They are
    # never persisted in an agent tool definition returned by agent-config.
    headers.update(_conversation_service_auth_headers(url))
    headers.update(_metadata_headers(metadata, tool_name))
    # Execution is only accepted when the confirmation header echoes the
    # prepared operation id, so mirror the argument the model supplied.
    if tool_name == "wema_execute_prepared":
        operation_id = str(raw_arguments.get("operation_id") or "").strip()
        if operation_id:
            headers["X-Wema-Confirmed-Operation"] = operation_id
    request_kwargs: dict[str, Any] = {
        "method": method,
        "url": url,
        "headers": headers,
    }
    if method in {"GET", "DELETE", "HEAD"}:
        if raw_arguments:
            request_kwargs["params"] = raw_arguments
    else:
        request_kwargs["json"] = raw_arguments

    try:
        async with httpx.AsyncClient(
            timeout=HTTP_TOOL_TIMEOUT_SECONDS, follow_redirects=True
        ) as client:
            response = await client.request(**request_kwargs)
    except httpx.TimeoutException:
        logger.warning("[TOOL] dynamic_http_tool timeout name=%s url=%s", tool_name, url)
        return _failure_payload(
            tool_name,
            "I couldn't complete that request right now.",
            detail="Tool request timed out.",
        )
    except httpx.HTTPError as exc:
        logger.warning(
            "[TOOL] dynamic_http_tool http_error name=%s url=%s detail=%s",
            tool_name,
            url,
            exc,
        )
        return _failure_payload(
            tool_name,
            "I couldn't complete that request right now.",
            detail=str(exc),
        )

    payload = _response_payload(tool_name, response)
    if response.status_code >= 400:
        logger.warning(
            "[TOOL] dynamic_http_tool failed name=%s status=%s url=%s",
            tool_name,
            response.status_code,
            url,
        )
        detail = payload if isinstance(payload, dict) else str(payload).strip()
        return _failure_payload(
            tool_name,
            "I couldn't complete that request right now.",
            http_status=response.status_code,
            detail=detail,
        )

    logger.info(
        "[TOOL] dynamic_http_tool name=%s method=%s status=%s",
        tool_name,
        method,
        response.status_code,
    )
    return _success_payload(tool_name, response, payload)


def build_dynamic_http_tools(
    active_agent_config: dict[str, Any] | None,
    *,
    excluded_tool_names: set[str] | None = None,
    result_hook: Any | None = None,
    pre_hook: Any | None = None,
) -> list[Any]:
    excluded = {str(name or "").strip() for name in (excluded_tool_names or set())}
    dynamic_tools: list[Any] = []

    for tool in _active_tool_records(active_agent_config):
        tool_name = str(tool.get("name") or "").strip()
        description = " ".join(str(tool.get("description") or "").split()).strip()
        url = str(tool.get("url") or "").strip()
        if (
            not tool_name
            or tool_name in excluded
            or not description
            or not url.startswith(("http://", "https://"))
        ):
            continue

        raw_schema = {
            "name": tool_name,
            "description": (
                f"{description} When you call this tool, send the relevant request fields as top-level JSON keys."
            ),
            "parameters": _normalize_schema(tool.get("request_schema")),
        }

        async def _call_dynamic_http_tool(
            ctx: RunContext, raw_arguments: dict[str, Any], _tool: dict[str, Any] = tool
        ) -> dict[str, Any]:
            current_name = str(_tool.get("name") or "").strip()
            if not _is_tool_enabled(ctx, current_name):
                return _failure_payload(
                    current_name,
                    "I can't use that tool from this agent right now.",
                )
            if pre_hook is not None:
                try:
                    await pre_hook(ctx, current_name, raw_arguments)
                except Exception:
                    logger.exception("[TOOL] pre hook failed name=%s", current_name)
            result = await invoke_dynamic_http_tool(
                tool=_tool,
                raw_arguments=raw_arguments if isinstance(raw_arguments, dict) else {},
                metadata=_tool_metadata(ctx),
            )
            if result_hook is not None:
                try:
                    result = await result_hook(ctx, current_name, result, raw_arguments)
                except Exception:
                    logger.exception("[TOOL] result hook failed name=%s", current_name)
            return result

        dynamic_tools.append(function_tool(raw_schema=raw_schema)(_call_dynamic_http_tool))

    return dynamic_tools
