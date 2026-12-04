#!/usr/bin/env python3
"""UserPromptSubmit: inject recent observations of this project that share a word with the prompt.

Reads the newest spooled (not yet stored) observations in hook-state; no owner call, so a prompt never waits on the
owner. Stored history is recalled by searching, which the edit gate already asks for each prompt.
"""

import json
import os
import sys

try:  # imported as the src.hooks package (tests, tools)
    from . import owner_client as oc
except ImportError:  # run as a script from the flat installed folder (the hook entries)
    import owner_client as oc

SCAN = 50  # newest observation files read at most
SHOW = 8  # of which this many from this project are matched against the prompt (the old get_observations limit)


def _emit(context: str) -> None:
    output = {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": context,
        }
    }
    sys.stdout.buffer.write((json.dumps(output) + "\n").encode("utf-8", "replace"))
    sys.stdout.flush()


def recent(project):
    files = [
        f
        for top in ("spool", "outbox")
        for d in oc.dirs(oc.STATE / top)
        for f in oc.obs_files(d)
    ]
    files.sort(key=lambda p: int(p.name.split("-", 1)[0]), reverse=True)
    out = []
    for f in files[:SCAN]:
        try:
            o = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # moved by the submitter meanwhile, or half-read
        if o.get("project") == project:
            out.append(o)
        if len(out) == SHOW:
            break
    return out


def main() -> None:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except (json.JSONDecodeError, IOError):
        return
    prompt = payload.get("prompt", "")
    if not prompt:
        return
    words = [w.lower() for w in prompt.split() if len(w) > 3]
    project = os.path.basename(payload.get("cwd") or os.getcwd())
    hits = [
        o
        for o in recent(project)
        if any(w in (o.get("input", "") + o.get("tool", "")).lower() for w in words)
    ]
    if hits:
        lines = ["## Possibly relevant prior activity"]
        lines += [
            f"  [{o.get('ts', '')[:16]}] {o.get('tool', '')}: {o.get('input', '')[:120]}"
            for o in hits[:5]
        ]
        _emit("\n".join(lines))


if __name__ == "__main__":
    main()
