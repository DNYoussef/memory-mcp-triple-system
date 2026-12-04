#!/usr/bin/env python3
"""PreToolUse: deny the first edit of a prompt until a memory search succeeded this prompt; then fail open.

Reads only hook-state (marker, recall receipt, nudge); never calls the owner, so it costs no owner time.
"""

import json
import sys

try:  # imported as the src.hooks package (tests, tools)
    from . import owner_client as oc
except ImportError:  # run as a script from the flat installed folder (the hook entries)
    import owner_client as oc

EDIT_TOOLS = {"Write", "Edit", "NotebookEdit", "apply_patch"}


def _deny(reason: str) -> None:
    output = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    sys.stdout.buffer.write((json.dumps(output) + "\n").encode("utf-8", "replace"))
    sys.stdout.flush()


def _retrieval_remedy(payload: dict) -> str:
    if oc.is_codex(payload):
        return (
            "Call mcp__memory_mcp__unified_search"
            '(query="<this task, in your own words>"), then retry.'
        )
    return (
        'Call ToolSearch("select:mcp__memory-mcp__unified_search") then '
        'unified_search(query="<this task, in your own words>"), then retry.'
    )


def main() -> None:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except (json.JSONDecodeError, IOError):
        return
    session_id = payload.get("session_id", "")
    if not session_id or payload.get("tool_name") not in EDIT_TOOLS:
        return
    marker = oc.get(session_id, "marker")
    if (
        not marker
        or oc.get(session_id, f"recall-{marker}")
        or oc.get(session_id, f"nudge-{marker}")
    ):
        return
    try:
        oc.put(session_id, f"nudge-{marker}", "1")
    except OSError:
        oc.note("gate nudge write failed, allowing to avoid deadlock")
        return
    _deny(
        "Memory gate: no successful retrieval recorded yet this prompt. "
        + _retrieval_remedy(payload)
    )


if __name__ == "__main__":
    main()
