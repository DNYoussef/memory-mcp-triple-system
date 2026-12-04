#!/usr/bin/env python3
"""UserPromptSubmit: give each prompt a fresh marker (hook-state only; no owner call)."""

import json
import secrets
import sys

try:  # imported as the src.hooks package (tests, tools)
    from . import owner_client as oc
except ImportError:  # run as a script from the flat installed folder (the hook entries)
    import owner_client as oc


def main() -> None:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except (json.JSONDecodeError, IOError):
        return
    session_id = payload.get("session_id", "")
    if not session_id:
        return
    try:
        oc.put(session_id, "marker", secrets.token_hex(8))
    except OSError as exc:
        oc.note(
            f"prompt marker not written ({type(exc).__name__}); the edit gate stays open this prompt"
        )


if __name__ == "__main__":
    main()
