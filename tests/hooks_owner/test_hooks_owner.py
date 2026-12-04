"""Memory hooks through the owner (laneC HK). Stdlib unittest; every hook runs as a subprocess against a fake owner.

Run:  C:/Python312/python.exe -s -B -m unittest discover -s tests/hooks_owner -v
Env:  HOOKS_DIR (default src/hooks of this checkout), HOOK_PY (default this interpreter).
Every hook process gets USERPROFILE/HOME pointed at a temp folder, so no default path can reach a real one.
"""
import ast
import hashlib
import json
import msvcrt
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOKS = Path(os.environ.get("HOOKS_DIR", ROOT / "src" / "hooks"))
PY = os.environ.get("HOOK_PY", sys.executable)
LANE = Path(r"D:/Projects/_scratch/memory-mcp-fix-2026-11-15/laneC")
OLD_HOOK = (
    LANE / "wt-int" / "src" / "hooks" / "prompt_marker_handler.py"
)  # red control: a hook that opens the store
OLD_PY = LANE / "work" / "p1a" / "venv-d2c" / "Scripts" / "python.exe"
OWNER_PY = Path(
    os.environ.get("OWNER_PY", LANE / "work" / "p1e" / "front" / "owner.py")
)  # the real owner's replies
NOT_FOUND = "KEY NOT FOUND: no value is stored under this key"
SEARCH = "mcp__memory-mcp__unified_search"
STORE = "mcp__memory-mcp__memory_store"


class FakeOwner:
    """The owner's HTTP face: bearer check (401), tools/call, kv in a dict. mode: ok | busy | hang."""

    def __init__(self, tokens):
        self.tokens, self.kv, self.calls, self.mode, self.hang_s = (
            tokens,
            {},
            [],
            "ok",
            0,
        )
        self.posts = 0  # every request, refused ones included
        self.hang_only = None  # a tool name: only that tool hangs
        self.script = (
            {}
        )  # tool name -> (text, isError): a fixed reply, e.g. one of owner.py's own texts
        owner = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                owner.posts += 1
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                who = [
                    n
                    for n, t in owner.tokens.items()
                    if self.headers.get("Authorization") == "Bearer " + t
                ]
                if not who:
                    self.send_response(401)
                    self.end_headers()
                    return
                p = body["params"]
                owner.calls.append((who[0], p["name"], p["arguments"]))
                text, err = owner.answer(p["name"], p["arguments"])
                out = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "content": [{"type": "text", "text": text}],
                            "isError": err,
                        },
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                try:
                    self.wfile.write(out)
                except (
                    ConnectionError
                ):  # the hook gave up waiting (hang tests): expected
                    pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/mcp"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def answer(self, name, a):
        if (
            name == "probe"
        ):  # echo: lets a test feed any reply text through owner_client.call
            return a["text"], a["err"]
        if name in self.script:
            return self.script[name]
        if self.mode == "busy":
            return "memory busy, call NOT STARTED: too many calls queued", True
        if self.mode == "hang" and self.hang_only in (None, name):
            time.sleep(self.hang_s)
        if name == "kv_get":
            return self.kv.get(a["key"], NOT_FOUND), False
        if name == "kv_set":
            self.kv[a["key"]] = a["value"]
            return "ok", False
        if name == "kv_delete":
            return (
                "deleted" if self.kv.pop(a["key"], None) is not None else "not found"
            ), False
        if name == "memory_store":
            return f"Stored memory: {a['text'][:100]}...\nChunks: c1", False
        if name == "context_retrieve":
            return "Relevant context to inject:\n[0.90] PRIOR-SUMMARY-TEXT", False
        if name == "beads_ready_tasks":
            return "Ready tasks (1):\n[mem-1] P1 BEADS-TASK-TEXT (open)", False
        return f"unknown tool: {name}", True

    def named(self, name):
        return [c for c in self.calls if c[1] == name]

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def dead_url():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}/mcp"


def owner_texts():
    """(unknown, refusals) from the real owner.py itself, so the fake owner cannot drift from it.
    unknown: unknown_reply variants made by owner.py's own function (parsed, not imported: owner.py needs the
    owner's venv). refusals: every literal in owner.py that says "call NOT STARTED:" (queue full, unavailable,
    client left), with any f-string field shown as X."""
    tree = ast.parse(OWNER_PY.read_text(encoding="utf-8"))
    keep = [
        n
        for n in tree.body
        if (isinstance(n, ast.FunctionDef) and n.name == "unknown_reply")
        or (
            isinstance(n, ast.Assign)
            and {getattr(t, "id", "") for t in n.targets}
            & {"LOCAL_TOOLS", "RECORDED_WRITES"}
        )
    ]
    ns = {}
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(OWNER_PY), "exec"), ns)
    unknown = [
        ns["unknown_reply"](tool, "worker exited", gone, avail, rec)
        for tool in ("memory_store", "kv_set", "beads_ready_tasks")
        for gone in (False, True)
        for avail in (True, False)
        for rec in ("", " Outcome record: 1 of 2 chunks read back.")
    ]
    refusals = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.JoinedStr):
            text = "".join(
                v.value if isinstance(v, ast.Constant) else "X" for v in n.values
            )
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            text = n.value
        else:
            continue
        if "call NOT STARTED:" in text:
            refusals.add(text)
    return unknown, sorted(refusals)


def lock_held(state):
    """True while a submitter holds submit.lock (probed with the same byte lock, released at once)."""
    try:
        fd = os.open(state / "submit.lock", os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        return True
    else:
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return False
    finally:
        os.close(fd)


def tree_digest(folder):
    out = []
    for p in sorted(Path(folder).rglob("*")):
        st = p.stat()
        sha = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir"
        out.append(
            (
                str(p.relative_to(folder)),
                st.st_size if p.is_file() else 0,
                st.st_mtime_ns,
                sha,
            )
        )
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hk-"))
        self.home, self.state, self.sentinel = (
            self.tmp / "home",
            self.tmp / "hook-state",
            self.tmp / "sentinel-data",
        )
        self.home.mkdir()
        self.sentinel.mkdir()
        (self.sentinel / "agent_kv.db").write_bytes(
            b""
        )  # an old hook would open (and initialise) this
        (self.sentinel / "SENTINEL.txt").write_text("untouched\n")
        self.tokens = {"countersign": "c" * 43, "keel": "k" * 43}
        self.tokfile = self.tmp / "tokens.json"
        self.tokfile.write_text(json.dumps(self.tokens))
        self.owner = FakeOwner(self.tokens)
        self.url = self.owner.url
        self.extra = {}
        self.before = tree_digest(self.sentinel)

    def tearDown(self):
        self.owner.close()
        # the stop hook's detached submitter may still be running; give it a moment
        for _ in range(50):
            if not lock_held(self.state):
                break
            time.sleep(0.1)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self):
        e = {
            k: v for k, v in os.environ.items() if not k.startswith(("MEMORY_", "HF_"))
        }
        e.update(
            {
                "USERPROFILE": str(self.home),
                "HOME": str(self.home),
                "MEMORY_OWNER_URL": self.url,
                "MEMORY_OWNER_TOKENS": str(self.tokfile),
                "MEMORY_HOOK_STATE": str(self.state),
                "MEMORY_MCP_DATA_DIR": str(self.sentinel),
                "MEMORY_MCP_DB": str(self.sentinel / "agent_kv.db"),
                "MEMORY_HOOK_BATCH_N": "3",
                "MEMORY_HOOK_IDLE_S": "3600",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        e.update(self.extra)
        return e

    def run_hook(self, name, payload, timeout=30):
        return subprocess.run(
            [PY, "-s", "-B", str(HOOKS / name)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=self.env(),
            timeout=timeout,
            cwd=str(self.tmp),
        )

    def submit(self):
        return self.run_hook("submit_spool.py", {}, timeout=60)

    def start_submit(self):
        """A submitter as a child of this test (Popen); the test waits for it or kills it, nothing else."""
        p = subprocess.Popen(
            [PY, "-s", "-B", str(HOOKS / "submit_spool.py")],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=self.env(),
            cwd=str(self.tmp),
        )
        self.addCleanup(lambda: p.poll() is None and (p.kill(), p.wait()))
        return p

    def wait_for(self, cond, timeout=30):
        end = time.monotonic() + timeout
        while not cond():
            self.assertLess(time.monotonic(), end, "condition not reached")
            time.sleep(0.05)

    def post(self, sid, tool, tool_input=None, response="ok", **kw):
        return self.run_hook(
            "post_tool_handler.py",
            dict(
                session_id=sid,
                tool_name=tool,
                cwd=str(self.tmp / "proj"),
                tool_input=tool_input or {},
                tool_response=response,
                **kw,
            ),
        )

    def pending(self):
        return sum(
            len(list(d.glob("[0-9]*.json")))
            for top in ("spool", "outbox")
            for d in (self.state / top).glob("*")
            if d.is_dir()
        )

    def held(self):
        return [d for d in (self.state / "held").glob("*") if d.is_dir()]

    def deny(self, r):
        return (
            r.stdout.strip()
            and json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"]
            == "deny"
        )


class TestGate(Base):
    def test_gate_denies_once_then_allows_after_search(self):
        s = "s-gate"
        self.run_hook("prompt_marker_handler.py", {"session_id": s})
        self.assertTrue(
            self.deny(
                self.run_hook(
                    "pre_tool_memory_gate.py", {"session_id": s, "tool_name": "Edit"}
                )
            )
        )
        self.assertFalse(
            self.deny(
                self.run_hook(
                    "pre_tool_memory_gate.py", {"session_id": s, "tool_name": "Edit"}
                )
            )
        )
        self.run_hook(
            "prompt_marker_handler.py", {"session_id": s}
        )  # prompt 2: search first
        self.post(s, SEARCH, {"query": "x"}, [{"type": "text", "text": "1. hit"}])
        self.assertFalse(
            self.deny(
                self.run_hook(
                    "pre_tool_memory_gate.py", {"session_id": s, "tool_name": "Edit"}
                )
            )
        )
        self.run_hook(
            "prompt_marker_handler.py", {"session_id": s}
        )  # prompt 3: no search, denied again
        r = self.run_hook(
            "pre_tool_memory_gate.py", {"session_id": s, "tool_name": "Write"}
        )
        self.assertTrue(self.deny(r))
        self.assertIn("unified_search", r.stdout)
        self.assertEqual(self.owner.calls, [], "the gate path must not call the owner")

    def test_failed_search_gives_no_receipt(self):
        s = "s-gate2"
        self.run_hook("prompt_marker_handler.py", {"session_id": s})
        self.post(s, SEARCH, {"query": "x"}, {"isError": True, "content": []})
        self.assertTrue(
            self.deny(
                self.run_hook(
                    "pre_tool_memory_gate.py", {"session_id": s, "tool_name": "Edit"}
                )
            )
        )


class TestSpool(Base):
    def test_post_tool_spools_redacted_without_owner_calls(self):
        for i in range(5):
            self.post(
                "s-sp",
                "Bash",
                {"command": f"echo {i} API_KEY=sk-abcdefghijklmnopqrstu"},
            )
        files = list((self.state / "spool").rglob("[0-9]*.json"))
        self.assertEqual(len(files), 5)
        self.assertFalse(
            any("sk-abcdefghij" in f.read_text() for f in files),
            "secret reached the spool",
        )
        self.assertEqual(self.owner.calls, [], "PostToolUse must never call the owner")

    def test_batch_submitted_once(self):
        for i in range(3):
            self.post("s-b", "Bash", {"command": f"step {i}"})
        r = self.submit()
        self.assertEqual(r.returncode, 0, r.stderr)
        stores = self.owner.named("memory_store")
        self.assertEqual(len(stores), 1)
        who, _, args = stores[0]
        self.assertEqual(who, "countersign")
        self.assertIn("Bash", args["text"])
        self.assertEqual(args["metadata"]["project"], "proj")
        self.assertEqual(self.pending(), 0)
        self.submit()
        self.assertEqual(
            len(self.owner.named("memory_store")), 1, "a stored batch was sent again"
        )

    def test_below_batch_size_waits(self):
        self.post("s-w", "Bash", {"command": "one"})
        self.submit()
        self.assertEqual(self.owner.named("memory_store"), [])
        self.assertEqual(self.pending(), 1)

    def test_idle_session_flushed(self):
        self.post("s-i", "Bash", {"command": "one"})
        self.extra["MEMORY_HOOK_IDLE_S"] = "0"
        self.submit()
        self.assertEqual(len(self.owner.named("memory_store")), 1)
        self.assertEqual(self.pending(), 0)

    def test_owner_busy_keeps_spool_and_retries(self):
        for i in range(3):
            self.post("s-busy", "Bash", {"command": f"b {i}"})
        self.owner.mode = "busy"
        self.submit()
        self.assertEqual(self.pending(), 3, "busy refusal lost spooled data")
        self.assertEqual(self.held(), [])
        self.owner.mode = "ok"
        self.submit()
        ok = [c for c in self.owner.named("memory_store")]
        self.assertEqual(len(ok), 2)  # one refused while busy, one stored
        self.assertEqual(
            ok[0][2], ok[1][2], "the retry must send the frozen batch unchanged"
        )
        self.assertEqual(self.pending(), 0)

    def test_owner_down_keeps_spool(self):
        self.url = dead_url()
        for i in range(3):
            self.post("s-down", "Bash", {"command": f"d {i}"})
        r = self.submit()
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.pending(), 3)
        self.assertEqual(self.held(), [])

    def test_unknown_outcome_held_not_resent(self):
        for i in range(3):
            self.post("s-unk", "Bash", {"command": f"u {i}"})
        self.owner.mode, self.owner.hang_s = "hang", 3
        self.extra["MEMORY_HOOK_STORE_TIMEOUT"] = "1"
        self.submit()
        self.assertEqual(len(self.held()), 1)
        self.assertIn("unknown", (self.state / "held.log").read_text())
        self.owner.mode = "ok"
        self.submit()
        time.sleep(3)
        self.assertEqual(
            len(self.owner.named("memory_store")),
            1,
            "an unknown-outcome batch was resent",
        )

    def test_broken_batches_do_not_block_the_queue(self):
        (self.state / "outbox" / "a-empty--1").mkdir(
            parents=True
        )  # crash after mkdir, before the moves
        bad = self.state / "outbox" / "b-corrupt--2"
        bad.mkdir()
        (bad / "1-1.json").write_text("{not json")
        for i in range(3):
            self.post("s-q", "Bash", {"command": f"q {i}"})
        self.submit()
        self.assertFalse((self.state / "outbox" / "a-empty--1").exists())
        self.assertEqual([d.name for d in self.held()], ["b-corrupt--2"])
        self.assertEqual(
            len(self.owner.named("memory_store")),
            1,
            "the good batch behind them was not sent",
        )

    def test_stop_starts_detached_submitter(self):
        for i in range(3):
            self.post("s-det", "Read", {"file_path": f"f{i}"})
        r = self.run_hook("stop_handler.py", {"session_id": "s-det"})
        self.assertEqual(r.returncode, 0, r.stderr)
        for _ in range(200):
            if self.pending() == 0 and not lock_held(self.state):
                break
            time.sleep(0.1)
        self.assertEqual(len(self.owner.named("memory_store")), 1)
        self.assertEqual(self.pending(), 0)


class TestOwnerReplies(Base):
    """The real owner's reply texts (owner.py) through owner_client.call and the submitter (Assayer round 1 #1)."""

    def setUp(self):
        if not OWNER_PY.exists():
            self.skipTest(f"owner.py not found at {OWNER_PY} (set OWNER_PY)")
        super().setUp()
        self.unknown, self.refusals = owner_texts()

    def test_owner_texts_found(
        self,
    ):  # positive control for the generator: the trap and the refusals are there
        self.assertTrue(
            any("NOT STARTED" in t and "OUTCOME UNKNOWN" in t for t in self.unknown)
        )
        self.assertTrue(
            any(t.startswith("memory busy, call NOT STARTED:") for t in self.refusals)
        )
        self.assertTrue(
            any(
                t.startswith("memory unavailable, call NOT STARTED:")
                for t in self.refusals
            )
        )
        self.assertTrue(any(t.startswith("call NOT STARTED:") for t in self.refusals))

    def test_every_owner_reply_is_classified(self):
        code = (
            "import json,sys; sys.path.insert(0, sys.argv[1]); import owner_client as oc\n"
            "out = []\n"
            "for t in json.loads(sys.stdin.read()):\n"
            "    try:\n"
            "        oc.call('probe', {'text': t, 'err': True}, 'countersign'); out.append('ok')\n"
            "    except oc.OwnerError as e:\n"
            "        out.append(e.kind)\n"
            "print(json.dumps(out))"
        )
        texts = self.unknown + self.refusals
        r = subprocess.run(
            [PY, "-s", "-B", "-c", code, str(HOOKS)],
            input=json.dumps(texts),
            text=True,
            capture_output=True,
            env=self.env(),
            timeout=60,
            cwd=str(self.tmp),
        )
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        kinds = json.loads(r.stdout)
        want = ["unknown"] * len(self.unknown) + [
            "busy" if t.startswith("memory busy") else "down" for t in self.refusals
        ]
        self.assertEqual(list(zip(texts, kinds)), list(zip(texts, want)))

    def test_owner_unknown_reply_is_held_never_resent(self):
        # owner.py's reply after a worker fault on memory_store; it also says "answers NOT STARTED" (the next call)
        store_texts = self.unknown[
            :8
        ]  # owner_texts makes the 8 memory_store variants first
        text = [
            t
            for t in store_texts
            if t.startswith("memory worker stopped (") and "answers NOT STARTED" in t
        ][0]
        for i in range(3):
            self.post("s-ou", "Bash", {"command": f"ou {i}"})
        self.owner.script["memory_store"] = (text, True)
        self.submit()
        self.assertEqual(len(self.held()), 1, "an OUTCOME UNKNOWN batch must be held")
        self.assertIn("unknown", (self.state / "held.log").read_text())
        self.owner.script.clear()
        self.submit()
        self.assertEqual(
            len(self.owner.named("memory_store")),
            1,
            "an OUTCOME UNKNOWN batch was resent",
        )
        self.assertEqual(self.pending(), 0)


class TestSubmitterLock(Base):
    """One submitter at a time (Keel round 1 #1): never two runs, never a live run evicted, a dead run's lock freed."""

    def test_concurrent_submitters_store_each_batch_once(self):
        for s in ("s-c1", "s-c2"):
            for i in range(3):
                self.post(s, "Bash", {"command": f"{s} {i}"})
        self.owner.mode, self.owner.hang_s, self.owner.hang_only = (
            "hang",
            1,
            "memory_store",
        )
        procs = [self.start_submit() for _ in range(4)]
        self.assertEqual([p.wait(timeout=60) for p in procs], [0] * 4)
        names = [
            c[2]["metadata"]["hook_batch"] for c in self.owner.named("memory_store")
        ]
        self.assertEqual(len(names), 2, names)
        self.assertEqual(len(set(names)), 2, "a batch was stored twice")
        self.assertEqual((self.pending(), self.held()), (0, []))

    def test_aged_lock_of_live_submitter_is_not_taken(self):
        for i in range(3):
            self.post("s-age", "Bash", {"command": f"a {i}"})
        self.owner.mode, self.owner.hang_s, self.owner.hang_only = (
            "hang",
            4,
            "memory_store",
        )
        a = self.start_submit()
        self.wait_for(lambda: self.owner.named("memory_store"))
        old = (
            time.time() - 10**6
        )  # the lock file looks ancient while its holder is alive
        os.utime(self.state / "submit.lock", (old, old))
        b = self.submit()
        self.assertEqual(b.returncode, 0, b.stderr)
        self.assertEqual(
            a.wait(timeout=60), 0, "the first run failed (its lock was taken)"
        )
        self.assertEqual(len(self.owner.named("memory_store")), 1)
        self.assertEqual(
            (self.pending(), self.held()),
            (0, []),
            "the second run took the live run's batch",
        )
        log = (self.state / "submit.log").read_text()
        self.assertIn("STORED", log)
        self.assertNotIn("ERROR", log)

    def test_killed_submitter_frees_lock_and_its_batch_is_held(self):
        for i in range(3):
            self.post("s-kill", "Bash", {"command": f"k {i}"})
        self.owner.mode, self.owner.hang_s, self.owner.hang_only = (
            "hang",
            8,
            "memory_store",
        )
        a = self.start_submit()
        self.wait_for(lambda: self.owner.named("memory_store"))
        (self.tmp / "submitter-a.pid").write_text(
            str(a.pid)
        )  # our own child, killed by its recorded PID
        a.kill()
        a.wait(timeout=30)
        self.owner.mode = "ok"
        # Started through a venv's python.exe the submitter is two processes: the launcher, whose PID Popen holds,
        # and the interpreter it starts, which holds the lock and dies a moment after the launcher. Give the lock
        # up to 5 s to come free. The planted hang is 8 s, so a submitter that survived still holds it then.
        freed_by = time.monotonic() + 5
        while lock_held(self.state) and time.monotonic() < freed_by:
            time.sleep(0.05)
        self.assertFalse(
            lock_held(self.state), "a killed submitter still holds the lock"
        )
        self.submit()
        self.assertEqual(
            len(self.held()), 1, "the killed run's sent batch must be held"
        )
        self.assertIn("an earlier run sent it", (self.state / "held.log").read_text())
        for i in range(3):
            self.post("s-kill2", "Bash", {"command": f"k2 {i}"})
        self.submit()
        self.assertEqual(
            len(self.owner.named("memory_store")),
            2,
            "held batch resent, or the next run locked out",
        )
        self.assertEqual(self.pending(), 0)


class TestSameTick(Base):
    """Names stay apart when the clock does not move (Assayer round 1 #3): 2 * BATCH_N files in one time_ns."""

    PRELUDE = (
        "import json, sys; from unittest import mock; sys.path.insert(0, sys.argv[1]); "
        "import owner_client as oc, submit_spool as sp; N = sp.BATCH_N; "
        "tick = mock.patch('time.time_ns', return_value=1796000000000000000); "
        "obs = lambda i: dict(ts='2026-12-02T00:00:00+00:00', session='s', tool='Read', input=str(i)); "
    )

    def run_py(self, code):
        r = subprocess.run(
            [PY, "-s", "-B", "-c", code, str(HOOKS)],
            text=True,
            capture_output=True,
            env=self.env(),
            timeout=60,
            cwd=str(self.tmp),
        )
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        return json.loads(r.stdout)

    def test_spool_names_apart_in_one_tick(self):
        out = self.run_py(
            self.PRELUDE
            + "tick.start(); [oc.spool('s-tick', obs(i)) for i in range(2 * N)]; "
            "print(json.dumps([N, len(oc.obs_files(oc.STATE / 'spool' / 's-tick'))]))"
        )
        self.assertEqual(
            out, [3, 6], "observations written in one tick overwrote each other"
        )

    def test_batch_names_apart_in_one_tick(self):
        d = self.state / "spool" / "s-tick"
        d.mkdir(parents=True)
        for i in range(6):  # 2 * BATCH_N distinct files
            (d / f"{1796000000000000000 + i}-1.json").write_text(
                json.dumps(
                    dict(
                        ts="2026-12-02T00:00:00+00:00",
                        session="s",
                        tool="Read",
                        input=str(i),
                    )
                )
            )
        out = self.run_py(
            self.PRELUDE + "tick.start(); sp.form_batches(); "
            "print(json.dumps(sorted(len(oc.obs_files(b)) for b in oc.dirs(oc.STATE / 'outbox'))))"
        )
        self.assertEqual(out, [3, 3])
        self.assertEqual(self.pending(), 6)


class TestSubmitHold(Base):
    """While STATE/submit.hold exists the submitter sends nothing and forms nothing (first-write approval at cutover);
    the hooks keep spooling. Removing the file lets the next run submit each batch once (Keel round 2 #7).
    """

    def tree(self, top):
        return tree_digest(self.state / top) if (self.state / top).exists() else []

    def test_hold_sends_nothing_and_keeps_everything(self):
        for i in range(3):
            self.post("s-h1", "Bash", {"command": f"h1 {i}"})
        self.owner.mode = "busy"
        self.submit()  # one batch formed and frozen in the outbox, refused (kept)
        self.owner.mode = "ok"
        for i in range(3):
            self.post(
                "s-h2", "Bash", {"command": f"h2 {i}"}
            )  # spooling goes on under the hold
        (self.state / "submit.hold").write_text("first-write approval pending\n")
        outbox, spool, calls = (
            self.tree("outbox"),
            self.tree("spool"),
            len(self.owner.calls),
        )
        r = self.submit()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(
            (r.stdout, r.stderr), ("", ""), "a held submitter exits quietly"
        )
        self.assertEqual(
            len(self.owner.calls), calls, "the submitter called the owner while held"
        )
        self.assertEqual(
            self.tree("outbox"), outbox, "an outbox batch changed while held"
        )
        self.assertEqual(
            self.tree("spool"), spool, "a batch was formed from the spool while held"
        )
        self.assertEqual(self.held(), [])

    def test_hold_removed_next_run_submits_each_batch_once(self):
        for i in range(3):
            self.post("s-h3", "Bash", {"command": f"h3 {i}"})
        (self.state / "submit.hold").write_text("x")
        self.submit()
        self.submit()
        self.assertEqual(self.owner.named("memory_store"), [])
        (self.state / "submit.hold").unlink()
        self.submit()
        self.submit()
        self.assertEqual(len(self.owner.named("memory_store")), 1)
        self.assertEqual((self.pending(), self.held()), (0, []))

    def test_stop_under_hold_starts_a_submitter_that_sends_nothing(self):
        for i in range(3):
            self.post("s-h4", "Read", {"file_path": f"f{i}"})
        (self.state / "submit.hold").write_text("x")
        r = self.run_hook("stop_handler.py", {"session_id": "s-h4"})
        self.assertEqual(r.returncode, 0, r.stderr)
        time.sleep(3)  # the detached submitter has started and exited by now
        self.wait_for(lambda: not lock_held(self.state))
        self.assertEqual(self.owner.calls, [])
        self.assertEqual(self.pending(), 3)


# Real payload shapes, captured from claude 2.1.334 -p and codex-cli 0.153 exec on 2026-12-02 (probe-202118);
# only ids, paths and message text are replaced. Codex SessionStart carries no turn_id, but Codex sends model on
# every event; Claude sends neither.
CLAUDE_SESSION_START = {
    "session_id": "S",
    "transcript_path": "C:/t.jsonl",
    "cwd": "C:/p",
    "hook_event_name": "SessionStart",
    "source": "startup",
}
CLAUDE_STOP = {
    "session_id": "S",
    "transcript_path": "C:/t.jsonl",
    "cwd": "C:/p",
    "prompt_id": "P",
    "permission_mode": "default",
    "effort": {"level": "medium"},
    "hook_event_name": "Stop",
    "stop_hook_active": False,
    "last_assistant_message": "m",
    "background_tasks": [],
    "session_crons": [],
}
CODEX_SESSION_START = {
    "session_id": "S",
    "transcript_path": None,
    "cwd": "C:/p",
    "hook_event_name": "SessionStart",
    "model": "gpt-6-luna",
    "permission_mode": "bypassPermissions",
    "source": "startup",
}
CODEX_STOP = {
    "session_id": "S",
    "turn_id": "T",
    "transcript_path": None,
    "cwd": "C:/p",
    "hook_event_name": "Stop",
    "model": "gpt-6-luna",
    "permission_mode": "bypassPermissions",
    "stop_hook_active": False,
    "last_assistant_message": "m",
}


class TestCodexProtocol(Base):
    """Codex round 3: a Stop block is a JSON decision (exit 2 ends a Codex turn unseen), and SessionStart is
    recognised as Codex (keel token, JSON form) though it has no turn_id. Claude stays exactly as it was.
    """

    def payload(self, base, sid):
        return dict(base, session_id=sid, cwd=str(self.tmp / "proj"))

    def test_codex_stop_blocks_with_a_json_decision(self):
        s = "s-cxstop"
        self.post(s, "apply_patch", {"patch": "x"}, turn_id="t")
        r = self.run_hook("stop_handler.py", self.payload(CODEX_STOP, s))
        self.assertEqual(
            r.returncode, 0, "Codex ends the turn on exit 2 and never shows stderr"
        )
        out = json.loads(r.stdout)
        self.assertEqual(out["decision"], "block")
        self.assertIn("mcp__memory_mcp__kv_set", out["reason"])
        self.assertIn(f"skip:{s}", out["reason"])
        self.assertNotIn("ToolSearch", out["reason"])
        self.assertTrue((self.state / "sessions" / s / "stop_nudge").exists())
        self.assertEqual({c[0] for c in self.owner.calls}, {"keel"})
        r2 = self.run_hook(
            "stop_handler.py", dict(self.payload(CODEX_STOP, s), stop_hook_active=True)
        )
        self.assertEqual(
            (r2.returncode, json.loads(r2.stdout)),
            (0, {}),
            "the continued turn may stop",
        )

    def test_claude_stop_block_unchanged(
        self,
    ):  # control: Claude keeps stderr + exit 2, byte for byte
        s = "s-clstop"
        self.post(s, "Edit", {"file_path": "a.py"})
        r = self.run_hook("stop_handler.py", self.payload(CLAUDE_STOP, s))
        self.assertEqual((r.returncode, r.stdout), (2, ""))
        self.assertEqual(
            r.stderr,
            (
                "Memory gate: this session has an edit newer than your last saved memory. Load a remedy with ToolSearch, "
                'then call mcp__memory-mcp__memory_store(text="<distilled lesson or decision>") or '
                f'mcp__memory-mcp__kv_set(key="skip:{s}", value="<reason>", ttl=86400) before stopping.\n'
            ),
        )
        self.assertEqual({c[0] for c in self.owner.calls}, {"countersign"})

    def test_codex_session_start_reads_as_keel_in_json_form(self):
        r = self.run_hook(
            "session_start_handler.py", self.payload(CODEX_SESSION_START, "s-cxss")
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        ctx = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(ctx.rstrip().endswith("## Memory Store: ARMED"))
        self.assertEqual({c[0] for c in self.owner.calls}, {"keel"})

    def test_claude_session_start_stays_countersign_plain_text(
        self,
    ):  # misdetection control
        r = self.run_hook(
            "session_start_handler.py", self.payload(CLAUDE_SESSION_START, "s-clss")
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("# Memory Context ["), r.stdout[:80])
        self.assertTrue(r.stdout.rstrip().endswith("## Memory Store: ARMED"))
        self.assertEqual({c[0] for c in self.owner.calls}, {"countersign"})


class TestStop(Base):
    def test_save_check_without_waiver(self):
        s = "s-nw"
        self.post(s, "Edit", {"file_path": "a.py"})
        r = self.run_hook("stop_handler.py", {"session_id": s})
        self.assertEqual(r.returncode, 2)
        self.assertIn("Memory gate", r.stderr)
        self.assertIn(f"skip:{s}", r.stderr)
        self.assertEqual(
            [c[2]["key"] for c in self.owner.named("kv_get")], [f"skip:{s}"]
        )
        self.post(
            s,
            STORE,
            {"text": "lesson"},
            [{"type": "text", "text": "Stored memory: lesson..."}],
        )
        self.assertEqual(
            self.run_hook("stop_handler.py", {"session_id": s}).returncode, 0
        )

    def test_save_check_with_waiver(self):
        s = "s-wv"
        self.post(s, "Edit", {"file_path": "a.py"})
        self.owner.kv[f"skip:{s}"] = "docs only"
        r = self.run_hook("stop_handler.py", {"session_id": s})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(f"skip:{s}", self.owner.kv, "waiver must be consumed")
        n = len(self.owner.calls)
        self.assertEqual(
            self.run_hook("stop_handler.py", {"session_id": s}).returncode, 0
        )
        self.assertEqual(
            len(self.owner.calls), n, "a saved session must not query the owner"
        )

    def test_stop_hook_active_never_blocks(self):
        s = "s-act"
        self.post(s, "Edit", {"file_path": "a.py"})
        self.assertEqual(
            self.run_hook(
                "stop_handler.py", {"session_id": s, "stop_hook_active": True}
            ).returncode,
            0,
        )

    def test_failed_store_is_not_a_save(self):
        s = "s-fs"
        self.post(s, "Edit", {"file_path": "a.py"})
        self.post(
            s,
            STORE,
            {"text": "x"},
            [{"type": "text", "text": "memory busy, call NOT STARTED"}],
        )
        self.assertEqual(
            self.run_hook("stop_handler.py", {"session_id": s}).returncode, 2
        )

    def test_owner_down_fails_open(self):
        self.url = dead_url()
        s = "s-sd"
        self.post(s, "Edit", {"file_path": "a.py"})
        r = self.run_hook("stop_handler.py", {"session_id": s})
        self.assertEqual(r.returncode, 0)
        self.assertIn("memory hooks:", r.stderr)

    def test_token_missing_fails_open_with_note(self):
        self.tokfile.unlink()
        s = "s-nt"
        self.post(s, "Edit", {"file_path": "a.py"})
        r = self.run_hook("stop_handler.py", {"session_id": s})
        self.assertEqual(r.returncode, 0)
        self.assertIn("token", r.stderr)
        r = self.run_hook(
            "session_start_handler.py", {"session_id": s, "cwd": str(self.tmp)}
        )
        self.assertEqual(r.returncode, 0)
        self.assertIn("DOWN (notoken)", r.stdout)

    def test_waiver_with_unwritable_receipt_still_fails_open(self):
        s = "s-rx"
        self.post(s, "Edit", {"file_path": "a.py"})
        self.owner.kv[f"skip:{s}"] = "docs only"
        (self.state / "sessions" / s / "last_save_at").mkdir(
            parents=True
        )  # the receipt cannot be written
        r = self.run_hook("stop_handler.py", {"session_id": s, "turn_id": "t"})
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        self.assertEqual(json.loads(r.stdout), {})
        self.assertNotIn("Traceback", r.stderr)

    def test_empty_token_sends_nothing_even_with_asserts_off(self):
        self.tokfile.write_text(json.dumps({"countersign": "", "keel": "k" * 43}))
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); import owner_client as oc\n"
            "try:\n    oc.call('kv_get', {'key': 'x'}, 'countersign')\n"
            "except oc.OwnerError as e:\n    print(e.kind)"
        )
        r = subprocess.run(
            [PY, "-O", "-s", "-B", "-c", code, str(HOOKS)],
            text=True,
            capture_output=True,
            env=self.env(),
            timeout=60,
            cwd=str(self.tmp),
        )
        self.assertEqual(r.stdout.strip(), "notoken", r.stderr[-400:])
        self.assertEqual(self.owner.posts, 0, "an empty token was sent to the owner")

    def test_codex_stop_prints_json(self):
        r = self.run_hook("stop_handler.py", {"session_id": "s-cx", "turn_id": "t1"})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout), {})

    def test_codex_uses_keel_token(self):
        s = "s-keel"
        self.post(s, "apply_patch", {"patch": "x"}, turn_id="t")
        self.run_hook("stop_handler.py", {"session_id": s, "turn_id": "t"})
        self.assertEqual({c[0] for c in self.owner.calls}, {"keel"})


class TestContext(Base):
    def test_session_start_injects_owner_context(self):
        r = self.run_hook(
            "session_start_handler.py",
            {"session_id": "s1", "cwd": str(self.tmp / "proj")},
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("PRIOR-SUMMARY-TEXT", r.stdout)
        self.assertIn("## Memory Store: ARMED", r.stdout)
        self.assertEqual(
            self.owner.named("context_retrieve")[0][2]["query"], "session summary proj"
        )
        r = self.run_hook(
            "session_start_handler.py",
            {"session_id": "s1", "turn_id": "t", "cwd": str(self.tmp)},
        )
        self.assertIn(
            "ARMED", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        )

    def test_session_start_owner_hang_is_bounded(self):
        # SessionStart alone reads with 10 s (team-lead 2026-12-02: warm context_retrieve on the g2 store is ~5.8 s),
        # under its 15 s hook entry timeout
        self.owner.mode, self.owner.hang_s = "hang", 20
        t0 = time.monotonic()
        r = self.run_hook(
            "session_start_handler.py", {"session_id": "s1", "cwd": str(self.tmp)}
        )
        self.assertLess(time.monotonic() - t0, 12)
        self.assertIn("DOWN (unknown)", r.stdout)
        self.assertEqual(
            self.owner.named("beads_ready_tasks"),
            [],
            "no second read after the owner failed",
        )

    def test_session_start_slow_owner_answered_within_10s(self):
        self.owner.mode, self.owner.hang_s, self.owner.hang_only = (
            "hang",
            6,
            "context_retrieve",
        )
        t0 = time.monotonic()
        r = self.run_hook(
            "session_start_handler.py", {"session_id": "s1", "cwd": str(self.tmp)}
        )
        self.assertLess(time.monotonic() - t0, 10)
        self.assertIn("## Memory Store: ARMED", r.stdout)
        self.assertIn("PRIOR-SUMMARY-TEXT", r.stdout)
        self.assertIn("BEADS-TASK-TEXT", r.stdout)

    def test_session_start_beads_through_owner(self):
        r = self.run_hook(
            "session_start_handler.py",
            {"session_id": "s1", "turn_id": "t", "cwd": str(self.tmp)},
        )
        ctx = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("## Ready Tasks (Beads)", ctx)
        self.assertTrue(
            ctx.rstrip().endswith("## Memory Store: ARMED"),
            "the verdict must stay last",
        )
        self.assertEqual(
            {c[0] for c in self.owner.named("beads_ready_tasks")}, {"keel"}
        )

    def test_session_start_budget_starts_in_main(self):
        # imported long before main() runs (as a tool or test would): the 13 s read budget must count from main()
        code = (
            "import io, sys, time; sys.path.insert(0, sys.argv[1]); import session_start_handler as h\n"
            "h.START = time.monotonic() - 100\n"
            "sys.stdin = io.StringIO(sys.argv[2]); h.main()"
        )
        r = subprocess.run(
            [
                PY,
                "-s",
                "-B",
                "-c",
                code,
                str(HOOKS),
                json.dumps({"session_id": "s1", "cwd": str(self.tmp)}),
            ],
            text=True,
            capture_output=True,
            env=self.env(),
            timeout=60,
            cwd=str(self.tmp),
        )
        self.assertIn("## Memory Store: ARMED", r.stdout, r.stderr[-400:])
        self.assertIn(
            "BEADS-TASK-TEXT",
            r.stdout,
            "the beads read was skipped: budget counted from import",
        )

    def test_session_start_owner_down(self):
        self.url = dead_url()
        r = self.run_hook(
            "session_start_handler.py", {"session_id": "s1", "cwd": str(self.tmp)}
        )
        self.assertEqual(r.returncode, 0)
        self.assertIn("DOWN (down)", r.stdout)

    def test_user_prompt_recent_observations(self):
        self.post("s-up", "Bash", {"command": "pytest widgets"})
        r = self.run_hook(
            "user_prompt_memory_handler.py",
            {
                "session_id": "s-up",
                "prompt": "rerun the widgets tests",
                "cwd": str(self.tmp / "proj"),
            },
        )
        self.assertIn(
            "widgets", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        )
        self.assertEqual(self.owner.calls, [])


class TestPackageImport(unittest.TestCase):
    def test_every_hook_imports_as_the_src_hooks_package(self):
        code = (
            "import importlib,sys; sys.path.insert(0, sys.argv[1]); "
            "[importlib.import_module('src.hooks.' + n) for n in sys.argv[2:]]; print('IMPORTED')"
        )
        names = [
            "owner_client",
            "submit_spool",
            "session_start_handler",
            "prompt_marker_handler",
            "user_prompt_memory_handler",
            "pre_tool_memory_gate",
            "post_tool_handler",
            "stop_handler",
        ]
        r = subprocess.run(
            [PY, "-s", "-B", "-c", code, str(HOOKS.parent.parent), *names],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=tempfile.gettempdir(),
        )
        self.assertIn("IMPORTED", r.stdout, r.stderr[-400:])


class TestDataDir(Base):
    def all_hooks(self):
        s = "s-dd"
        self.run_hook(
            "session_start_handler.py", {"session_id": s, "cwd": str(self.tmp)}
        )
        self.run_hook("prompt_marker_handler.py", {"session_id": s})
        self.run_hook(
            "user_prompt_memory_handler.py",
            {"session_id": s, "prompt": "hello world", "cwd": str(self.tmp)},
        )
        self.run_hook("pre_tool_memory_gate.py", {"session_id": s, "tool_name": "Edit"})
        for t in ("Edit", "Bash", SEARCH, STORE):
            self.post(s, t, {"x": 1})
        self.run_hook("stop_handler.py", {"session_id": s})
        self.submit()

    def test_no_hook_touches_data_dir(self):
        self.all_hooks()
        self.assertEqual(
            tree_digest(self.sentinel), self.before, "a hook touched the data dir"
        )
        self.assertFalse(
            (self.home / ".claude").exists(), "a hook wrote under the default data dir"
        )
        self.assertGreater(
            len(self.owner.calls), 0, "positive control: the run reached the owner"
        )

    @unittest.skipUnless(
        OLD_HOOK.exists() and OLD_PY.exists(), "old hook or its venv missing"
    )
    def test_red_control_old_hook_touches_data_dir(self):
        subprocess.run(
            [str(OLD_PY), "-s", "-B", str(OLD_HOOK)],
            input=json.dumps({"session_id": "s"}),
            text=True,
            capture_output=True,
            env=self.env(),
            timeout=120,
            cwd=str(self.tmp),
        )
        self.assertNotEqual(
            tree_digest(self.sentinel),
            self.before,
            "red control: the check cannot fire",
        )


if __name__ == "__main__":
    unittest.main()
