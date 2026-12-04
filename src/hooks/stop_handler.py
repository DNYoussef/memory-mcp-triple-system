#!/usr/bin/env python3
"""Stop: block the end of a turn while an edit is newer than the last saved memory, then start the spool submitter.

The edit and save receipts are hook-state (post_tool_handler). The waiver is the store key skip:<session_id> that
the agent sets with kv_set; it is read and consumed through the owner, and only when an edit is unsaved, so a
saved session costs no owner call. If the owner cannot answer (down, busy, no token) the check fails open with a
note: the agent could not save through it either. stop_hook_active never blocks, so a block happens once.
"""

import json
import sys

try:  # imported as the src.hooks package (tests, tools)
    from . import owner_client as oc
except ImportError:  # run as a script from the flat installed folder (the hook entries)
    import owner_client as oc


def _codex_success(payload: dict) -> None:
    if oc.is_codex(payload):
        sys.stdout.write("{}\n")
        sys.stdout.flush()


def _memory_tool(payload: dict, name: str) -> str:
    separator = "_" if oc.is_codex(payload) else "-"
    return f"mcp__memory{separator}mcp__{name}"


def _remedy_lead(payload: dict) -> str:
    if oc.is_codex(payload):
        return "Call "
    return "Load a remedy with ToolSearch, then call "


def waived(session_id: str, agent: str) -> bool:
    """True when skip:<sid> was stored and is now consumed, or when the owner cannot answer (fail open)."""
    key = f"skip:{session_id}"
    try:
        if oc.call("kv_get", {"key": key}, agent) == oc.KV_NOT_FOUND:
            return False
        if oc.call("kv_delete", {"key": key}, agent) != "deleted":
            return False  # someone consumed it first; that Stop credited the save
    except oc.OwnerError as e:
        oc.note(f"save check skipped, owner not reachable ({str(e)[:160]})")
        return True
    try:
        oc.put(session_id, "last_save_at", oc.now_iso())
    except OSError:  # the waiver is consumed either way; this Stop is not blocked
        oc.note("waiver used; save receipt not written")
    return True


def main():
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except (json.JSONDecodeError, IOError):
        payload = {}
    session_id = payload.get("session_id", "")
    if not session_id:
        _codex_success(payload)
        return
    last_edit, last_save = oc.get(session_id, "last_edit_at"), oc.get(
        session_id, "last_save_at"
    )
    unsaved = bool(last_edit) and (not last_save or last_edit > last_save)
    if (
        unsaved
        and not waived(session_id, oc.agent_for(payload))
        and not payload.get("stop_hook_active")
    ):
        try:
            oc.put(session_id, "stop_nudge", "1")  # receipt for the live hook verifier
        except OSError:
            oc.note("stop nudge receipt not written")
        message = (
            "Memory gate: this session has an edit newer than your last saved memory. "
            + _remedy_lead(payload)
            + _memory_tool(payload, "memory_store")
            + '(text="<distilled lesson or decision>") or '
            + _memory_tool(payload, "kv_set")
            + f'(key="skip:{session_id}", value="<reason>", ttl=86400) before stopping.'
        )
        if oc.is_codex(
            payload
        ):  # Codex ends a turn on exit 2 unseen; a JSON block decision continues it
            sys.stdout.write(
                json.dumps({"decision": "block", "reason": message}) + "\n"
            )
            sys.stdout.flush()
            return
        sys.stderr.write(message + "\n")
        sys.exit(2)
    if oc.pending()[0]:
        oc.spawn_submitter()
    _codex_success(payload)


if __name__ == "__main__":
    main()
