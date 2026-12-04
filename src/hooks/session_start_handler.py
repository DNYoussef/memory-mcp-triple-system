#!/usr/bin/env python3
"""SessionStart: inject prior context read through the memory owner, and start the spool submitter.

Owner reads: context_retrieve (TIMEOUT_S = 10 s: warm on the g2 store it takes about 5.8 s), then, only when the
owner answered, beads_ready_tasks (oc.READ_TIMEOUT_S, cut to what is left of BUDGET_S since the process started), so
the hook stays inside its 15 s entry timeout. Any owner failure prints "# Memory Store: DOWN (<kind>)" and the
session goes on. The health verdict is always the LAST line, after any memory text (untrusted). The submitter it
starts flushes spools of sessions that went quiet (submit_spool.py).
"""

import json
import os
import sys
import time

try:  # imported as the src.hooks package (tests, tools)
    from . import owner_client as oc
except ImportError:  # run as a script from the flat installed folder (the hook entries)
    import owner_client as oc

START = (
    time.monotonic()
)  # main() takes it again; this value serves importers that call the helpers directly
TIMEOUT_S = (
    10.0  # context_retrieve only; every other owner read uses oc.READ_TIMEOUT_S (5 s)
)
BUDGET_S = (
    13.0  # all owner reads of this hook, from process start; the entry allows 15 s
)
AGENT = "countersign"  # set once by main() from the payload: keel for Codex


def _get_beads_ready_tasks(limit: int = 3) -> str:
    """Ready Beads tasks through the owner (it reads BEADS_DIR in the data dir). Empty text when none or unreadable."""
    timeout = min(oc.READ_TIMEOUT_S, BUDGET_S - (time.monotonic() - START))
    if timeout < 1:
        return ""
    try:
        text = oc.call(
            "beads_ready_tasks", {"limit": limit, "brief": True}, AGENT, timeout
        )
    except oc.OwnerError as e:
        oc.note(f"session start: beads not read ({str(e)[:120]})")
        return ""
    return "" if text.startswith("No ready tasks") else text.strip()


def _pending_note() -> list:
    waiting, held = oc.pending()
    if not (waiting or held):
        return []
    return [
        f"_Hook spool: {waiting} observations not yet stored; {held} batches held after an unknown outcome "
        f"(see {oc.STATE / 'held.log'})._"
    ]


def build_context_block(prior: str, project: str) -> str:
    """The context for a healthy owner: prior context, ready tasks, then the ARMED verdict, always last."""
    sections = []
    if prior:
        sections.append("## Prior context (through the memory owner)\n" + prior[:2000])
    beads = _get_beads_ready_tasks(limit=3)
    if beads:
        sections.append("## Ready Tasks (Beads)\n" + beads)
    sections += _pending_note()
    body = "\n\n".join([f"# Memory Context [{project}]"] + sections)
    return body + "\n\n## Memory Store: ARMED"


def _emit_context(context: str, payload: dict | None = None) -> None:
    """Write hook output as UTF-8 so non-ASCII memory content cannot crash the
    hook on Windows, where stdout defaults to cp1252 and print() would raise
    UnicodeEncodeError. Writes raw UTF-8 bytes via the binary buffer (bypassing
    the text encoding); never raises.
    """
    if payload is not None and oc.is_codex(payload):
        output = {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": context,
            }
        }
        context = json.dumps(output)
    data = (context + "\n").encode("utf-8", "replace")
    try:
        sys.stdout.buffer.write(data)
        sys.stdout.flush()
    except (AttributeError, ValueError, OSError):
        # stdout has no binary buffer (e.g. redirected to a text stream).
        try:
            sys.stdout.write(context + "\n")
        except Exception:
            pass


def main():
    global AGENT, START
    START = time.monotonic()
    payload = {}
    try:
        raw = sys.stdin.read()
        if raw.strip():
            payload = json.loads(raw)
    except (json.JSONDecodeError, IOError):
        pass
    project = os.path.basename(payload.get("cwd") or os.getcwd())
    AGENT = oc.agent_for(payload)
    try:
        prior = oc.call(
            "context_retrieve",
            {"query": f"session summary {project}", "limit": 3, "mode": "execution"},
            AGENT,
            TIMEOUT_S,
        )
        context = build_context_block(prior, project)
    except (
        oc.OwnerError
    ) as e:  # the owner did not answer: no second read, the session goes on
        oc.note(f"session start: owner not read ({str(e)[:160]})")
        context = "\n\n".join(
            [f"# Memory Context [{project}]"]
            + _pending_note()
            + [f"# Memory Store: DOWN ({e.kind})"]
        )
    _emit_context(context, payload)
    if oc.pending()[0]:
        oc.spawn_submitter()


if __name__ == "__main__":
    main()
