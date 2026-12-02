#!/usr/bin/env python3
"""SessionStart: inject prior context read through the memory owner, and start the spool submitter.

One owner call (context_retrieve, TIMEOUT_S = 10 s: warm on the g2 store it takes about 5.8 s; the hook entry
allows 15 s), then local counts. Any owner failure prints
"# Memory Store: DOWN (<kind>)" and the session goes on. The submitter it starts flushes spools of sessions that
went quiet (submit_spool.py), so observations of an ended session are stored at the next start at the latest.
"""

import json
import os
import sys

import owner_client as oc

TIMEOUT_S = 10.0  # this hook only; every other owner read uses oc.READ_TIMEOUT_S (5 s)


def _emit_context(context: str, payload: dict) -> None:
    """UTF-8 bytes, so non-ASCII memory text cannot crash the hook on a cp1252 console."""
    if "turn_id" in payload:
        context = json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                     "additionalContext": context}})
    sys.stdout.buffer.write((context + "\n").encode("utf-8", "replace"))
    sys.stdout.flush()


def main():
    payload = {}
    try:
        raw = sys.stdin.read()
        if raw.strip():
            payload = json.loads(raw)
    except (json.JSONDecodeError, IOError):
        pass
    project = os.path.basename(payload.get("cwd") or os.getcwd())
    lines = [f"# Memory Context [{project}]"]
    try:
        found = oc.call("context_retrieve", {"query": f"session summary {project}", "limit": 3,
                                             "mode": "execution"}, oc.agent_for(payload), TIMEOUT_S)
        lines += ["", "## Prior context (through the memory owner)", found[:2000]]
        status = "## Memory Store: ARMED"
    except oc.OwnerError as e:
        oc.note(f"session start: owner not read ({str(e)[:160]})")
        status = f"# Memory Store: DOWN ({e.kind})"
    waiting, held = oc.pending()
    if waiting or held:
        lines += ["", f"_Hook spool: {waiting} observations not yet stored; {held} batches held after an "
                      f"unknown outcome (see {oc.STATE / 'held.log'})._"]
    _emit_context("\n".join(lines + ["", status]), payload)
    if waiting:
        oc.spawn_submitter()


if __name__ == "__main__":
    main()
