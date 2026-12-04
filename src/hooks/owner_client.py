"""What the memory hooks share: calls to the memory owner over MCP HTTP, and the hooks' own small local state.

Stdlib only. After cutover the owner (laneC work/p1e/front/owner.py) is the only process that opens the memory
data dir; no hook imports storage code or opens that dir. What a hook keeps for itself (prompt markers, recall and
save receipts, the observation spool, batches waiting to be stored) lives under STATE, outside the data dir:

  STATE/sessions/<sid>/<name>        one small file per value (marker, recall-<marker>, nudge-<marker>,
                                     last_edit_at, last_save_at, stop_nudge)
  STATE/spool/<sid>/<ns>-<pid>-<hex>.json  one observation per file (written whole, then renamed into place)
  STATE/outbox/<batch>/              observations moved here to form one memory_store; payload.json once frozen
  STATE/held/<batch>/                a batch whose store outcome is unknown: kept, never resent automatically
  STATE/submit.log, STATE/held.log   one line per batch outcome
  STATE/submit.lock                  byte-locked by the running submitter; the file stays, its age means nothing
  STATE/submit.hold                  while it exists the submitter sends nothing (cutover first-write approval)

Environment (defaults are the production values of runbook B6):
  MEMORY_OWNER_URL     http://127.0.0.1:47821/mcp
  MEMORY_OWNER_TOKENS  ~/.memory-owner/tokens.json ({"countersign": t, "keel": t}); never printed
  MEMORY_HOOK_STATE    ~/.memory-owner/hook-state
"""
import http.client
import json
import os
import re
import secrets
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

HOME = Path.home() / ".memory-owner"
OWNER_URL = os.environ.get("MEMORY_OWNER_URL", "http://127.0.0.1:47821/mcp")
TOKENS = Path(os.environ.get("MEMORY_OWNER_TOKENS", HOME / "tokens.json"))
STATE = Path(os.environ.get("MEMORY_HOOK_STATE", HOME / "hook-state"))
READ_TIMEOUT_S = 5.0
KV_NOT_FOUND = "KEY NOT FOUND: no value is stored under this key"  # src/mcp/request_router.py KV_NOT_FOUND
# Owner error replies (laneC work/p1e/front/owner.py). An unknown outcome is checked FIRST: owner.py's unknown_reply
# also says "answers NOT STARTED" about the NEXT call, so a bare "NOT STARTED" substring would read it as a refusal.
UNKNOWN_MARKS = (
    "OUTCOME UNKNOWN",
    "NOT SETTLED",
    "DURABILITY UNVERIFIED",
)  # last one: src/stores/durable_ack.MARK
BUSY_PREFIX = "memory busy, call NOT STARTED:"
DOWN_PREFIXES = ("memory unavailable, call NOT STARTED:", "call NOT STARTED:")


class OwnerError(Exception):
    """kind: notoken (no usable token), down (nothing sent, or the owner said NOT STARTED), busy (owner queue full,
    NOT STARTED), unknown (sent, no readable answer: the call may or may not have run), error (the tool said so).
    """

    def __init__(self, kind, text):
        super().__init__(f"{kind}: {text}")
        self.kind = kind


def is_codex(payload):
    """Codex sends model on every hook event and turn_id on turn events; its SessionStart has no turn_id. Claude sends
    neither (payloads captured from claude 2.1.334 and codex-cli 0.153 on 2026-12-02).
    """
    return "turn_id" in payload or "model" in payload


def agent_for(payload):
    return "keel" if is_codex(payload) else "countersign"


def call(tool, arguments, agent, timeout=READ_TIMEOUT_S):
    """One authenticated tools/call as `agent` (countersign or keel). Returns the reply text; raises OwnerError."""
    try:
        token = json.loads(TOKENS.read_text(encoding="utf-8"))[agent]
        if not (isinstance(token, str) and token):
            raise ValueError("empty or not a string")
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise OwnerError(
            "notoken", f"no {agent} token in {TOKENS} ({type(e).__name__})"
        )
    url = urlsplit(OWNER_URL)
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": secrets.randbelow(10**6),
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
    )
    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=timeout)
    try:
        try:
            conn.connect()
        except OSError as e:
            raise OwnerError(
                "down",
                f"cannot connect to {url.hostname}:{url.port} ({type(e).__name__})",
            )
        try:
            conn.request(
                "POST",
                url.path,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "Authorization": "Bearer " + token,
                },
            )
            resp = conn.getresponse()
            raw = resp.read()
        except (
            OSError,
            http.client.HTTPException,
        ) as e:  # sent, no usable answer: the owner may still run it
            raise OwnerError(
                "unknown", f"no reply within {timeout:g}s ({type(e).__name__})"
            )
    finally:
        conn.close()
    if resp.status == 401:
        raise OwnerError("notoken", "the owner refused the token (401)")
    try:
        res = json.loads(raw)["result"]
        text = "\n".join(b.get("text", "") for b in res["content"])
    except (ValueError, KeyError, TypeError, AttributeError):
        raise OwnerError("unknown", f"unreadable reply (http {resp.status})")
    if res.get("isError"):
        if any(m in text for m in UNKNOWN_MARKS):
            raise OwnerError("unknown", text[:200])
        if text.startswith(BUSY_PREFIX):
            raise OwnerError("busy", text[:200])
        if text.startswith(DOWN_PREFIXES):
            raise OwnerError("down", text[:200])
        raise OwnerError("error", text[:200])
    return text


def note(msg):
    sys.stderr.write(f"memory hooks: {msg}\n")


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def _safe(name):
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)[:100] or "_"


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def get(session_id, name):
    try:
        return (STATE / "sessions" / _safe(session_id) / _safe(name)).read_text(
            encoding="utf-8"
        )
    except OSError:
        return None


def put(session_id, name, value):
    write(STATE / "sessions" / _safe(session_id) / _safe(name), value)


def spool(session_id, observation):
    d = STATE / "spool" / _safe(session_id)
    name = f"{time.time_ns()}-{os.getpid()}-{secrets.token_hex(4)}.json"
    write(d / name, json.dumps(observation, ensure_ascii=True))


def obs_files(folder):
    """Observation files in one spool or outbox folder, oldest first (names start with time_ns; a random suffix keeps
    same-tick names apart)."""
    try:
        return sorted(
            (
                p
                for p in folder.iterdir()
                if p.name[0].isdigit() and p.suffix == ".json"
            ),
            key=lambda p: (int(p.name.split("-", 1)[0]), p.name),
        )
    except OSError:
        return []


def dirs(folder):
    try:
        return sorted(d for d in folder.iterdir() if d.is_dir())
    except OSError:
        return []


def pending():
    """(observations not yet stored, batches held after an unknown outcome)."""
    n = sum(len(obs_files(d)) for top in ("spool", "outbox") for d in dirs(STATE / top))
    return n, len(dirs(STATE / "held"))


def spawn_submitter():
    """Start submit_spool.py detached; the hook does not wait for it. A memory_store takes about 25 s."""
    cmd = [sys.executable, "-s", "-B", str(Path(__file__).with_name("submit_spool.py"))]
    base = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    for flags in (
        base | 0x01000000,
        base,
    ):  # CREATE_BREAKAWAY_FROM_JOB first; refused when the job forbids it
        try:
            subprocess.Popen(
                cmd,
                creationflags=flags,
                close_fds=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except OSError:
            continue
    note("could not start the spool submitter; the spool is kept for the next try")
    return False
