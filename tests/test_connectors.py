"""Only the claude.ai connectors projects.toml gives a folder can be used."""

import asyncio

from cot.jail import make_connector_hook


def decide(tool: str) -> str:
    hook = make_connector_hook(("Google Calendar",))
    out = asyncio.run(hook.hooks[0]({"tool_name": tool, "tool_input": {}}, None, None))
    return out.get("hookSpecificOutput", {}).get("permissionDecision", "allow")


def test_allowed_connector_passes_and_others_are_denied():
    assert decide("mcp__claude_ai_Google_Calendar__create_event") == "allow"
    assert decide("mcp__claude_ai_Gmail__search_threads") == "deny"
    assert decide("mcp__telegram__send_file") == "allow"
