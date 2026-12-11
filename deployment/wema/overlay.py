"""Add Wema hooks to an existing voice overlay without replacing its voice stack."""
import ast

IMPORT = 'from agent.wema_passkey_bridge import attach as attach_wema_passkey, before_tool as wema_before_tool, after_tool as wema_after_tool\n'


def patch_main(source: str) -> str:
    if IMPORT in source:
        return source
    anchor = 'from agent.dynamic_tools import build_dynamic_http_tools\n'
    tools = '        dynamic_tools = build_dynamic_http_tools(\n'
    excluded = '            excluded_tool_names=set(BUILTIN_RUNTIME_TOOL_NAMES),\n'
    if source.count(anchor) != 1 or source.count(tools) != 2 or source.count(excluded) != 2:
        raise ValueError('Voice entrypoint changed; refusing an unverified overlay patch')
    source = source.replace(anchor, anchor + IMPORT)
    source = source.replace(tools, '        attach_wema_passkey(ctx, session, userdata, active_agent_config)\n' + tools)
    source = source.replace(excluded, excluded + '            pre_hook=wema_before_tool,\n            result_hook=wema_after_tool,\n')
    ast.parse(source)
    return source


def patch_waiting_main(source: str) -> str:
    marker = 'from agent.wema_passkey_bridge import conversation_instructions as wema_conversation_instructions\n'
    if marker in source:
        return source
    anchor = 'from agent.dynamic_tools import build_dynamic_http_tools\n'
    session = '        session = _build_session_for_language(\n'
    if source.count(anchor) != 1 or source.count(session) != 2:
        raise ValueError('Voice entrypoint changed; refusing waiting-flow patch')
    source = source.replace(anchor, anchor + marker)
    source = source.replace(session, '        instructions = wema_conversation_instructions(instructions, userdata)\n' + session)
    ast.parse(source)
    return source


def patch_inactivity(source: str) -> str:
    marker = 'from agent.wema_passkey_bridge import hold_inactivity, inactivity_timeouts\n'
    if marker in source:
        return source
    imports = 'logger = logging.getLogger(__name__)\n'
    timeouts = '    # The quiet clock must NOT run while the agent holds the floor.'
    guard = '            if state["agent_speaking"] or state["tools_in_flight"] > 0:\n'
    if any(source.count(anchor) != 1 for anchor in (imports, timeouts, guard)):
        raise ValueError('Inactivity implementation changed; refusing waiting-flow patch')
    source = source.replace(imports, marker + '\n' + imports)
    source = source.replace(timeouts, '    idle_seconds, close_seconds = inactivity_timeouts(userdata, idle_seconds, close_seconds)\n' + timeouts)
    source = source.replace(guard, '            if hold_inactivity(userdata, session):\n'
        '                state["last_activity"] = time.monotonic()\n'
        '                state["checked_in"] = False\n'
        '                continue\n' + guard)
    ast.parse(source)
    return source
