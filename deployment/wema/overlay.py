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
