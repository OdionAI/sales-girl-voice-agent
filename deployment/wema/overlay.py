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


def patch_caller_context(source: str) -> str:
    marker = 'from agent.wema_caller_context import hydrate as hydrate_wema_caller, instructions as wema_profile_instructions, opening as wema_opening\n'
    if marker in source:
        return source
    anchor = 'from agent.dynamic_tools import build_dynamic_http_tools\n'
    defaults = '    _apply_callerd_defaults(userdata)\n'
    opening = '        opening = _spoken_opening(agent_config)\n'
    speech = '                session.say(opening, allow_interruptions=not _speaker_interrupt_active(user_data))\n'
    if any(source.count(value) != 1 for value in (anchor, defaults, opening, speech)):
        raise ValueError('Caller-context entrypoint changed; refusing patch')
    tree = ast.parse(source)
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_with_session_facts')
    lines = source.splitlines(keepends=True)
    lines[node.lineno-1:node.end_lineno] = ['def _with_session_facts(instructions: str, userdata: dict) -> str:\n',
        '    return wema_profile_instructions(instructions, userdata)\n']
    source = ''.join(lines).replace(anchor, anchor+marker+'from agent.wema_greeting import speak as speak_wema_opening\n')
    source = source.replace(defaults, '    hydrate_wema_caller(ctx, userdata)\n')
    source = source.replace(opening, '        opening = _spoken_opening(agent_config) or wema_opening(user_data, agent_config)\n')
    source = source.replace(speech, '                speak_wema_opening(session, opening, user_data, agent_config, allow_interruptions=not _speaker_interrupt_active(user_data))\n')
    ast.parse(source)
    return source
