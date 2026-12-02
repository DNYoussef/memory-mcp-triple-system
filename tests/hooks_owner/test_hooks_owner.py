"""Memory hooks through the owner (laneC HK). Stdlib unittest; every hook runs as a subprocess against a fake owner.

Run:  C:/Python312/python.exe -s -B -m unittest discover -s tests/hooks_owner -v
Env:  HOOKS_DIR (default src/hooks of this checkout), HOOK_PY (default this interpreter).
Every hook process gets USERPROFILE/HOME pointed at a temp folder, so no default path can reach a real one.
"""
import hashlib
import json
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
OLD_HOOK = LANE / "wt-int" / "src" / "hooks" / "prompt_marker_handler.py"  # red control: a hook that opens the store
OLD_PY = LANE / "work" / "p1a" / "venv-d2c" / "Scripts" / "python.exe"
NOT_FOUND = "KEY NOT FOUND: no value is stored under this key"
SEARCH = "mcp__memory-mcp__unified_search"
STORE = "mcp__memory-mcp__memory_store"


class FakeOwner:
    """The owner's HTTP face: bearer check (401), tools/call, kv in a dict. mode: ok | busy | hang."""

    def __init__(self, tokens):
        self.tokens, self.kv, self.calls, self.mode, self.hang_s = tokens, {}, [], "ok", 0
        self.hang_only = None  # a tool name: only that tool hangs
        owner = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                who = [n for n, t in owner.tokens.items() if self.headers.get("Authorization") == "Bearer " + t]
                if not who:
                    self.send_response(401)
                    self.end_headers()
                    return
                p = body["params"]
                owner.calls.append((who[0], p["name"], p["arguments"]))
                text, err = owner.answer(p["name"], p["arguments"])
                out = json.dumps({"jsonrpc": "2.0", "id": body["id"],
                                  "result": {"content": [{"type": "text", "text": text}], "isError": err}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                try:
                    self.wfile.write(out)
                except ConnectionError:  # the hook gave up waiting (hang tests): expected
                    pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/mcp"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def answer(self, name, a):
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
            return ("deleted" if self.kv.pop(a["key"], None) is not None else "not found"), False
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


def tree_digest(folder):
    out = []
    for p in sorted(Path(folder).rglob("*")):
        st = p.stat()
        sha = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir"
        out.append((str(p.relative_to(folder)), st.st_size if p.is_file() else 0, st.st_mtime_ns, sha))
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hk-"))
        self.home, self.state, self.sentinel = self.tmp / "home", self.tmp / "hook-state", self.tmp / "sentinel-data"
        self.home.mkdir()
        self.sentinel.mkdir()
        (self.sentinel / "agent_kv.db").write_bytes(b"")  # an old hook would open (and initialise) this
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
        # the stop hook's detached submitter may still be closing its lock; give it a moment
        for _ in range(50):
            if not (self.state / "submit.lock").exists():
                break
            time.sleep(0.1)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("MEMORY_", "HF_"))}
        e.update({"USERPROFILE": str(self.home), "HOME": str(self.home), "MEMORY_OWNER_URL": self.url,
                  "MEMORY_OWNER_TOKENS": str(self.tokfile), "MEMORY_HOOK_STATE": str(self.state),
                  "MEMORY_MCP_DATA_DIR": str(self.sentinel), "MEMORY_MCP_DB": str(self.sentinel / "agent_kv.db"),
                  "MEMORY_HOOK_BATCH_N": "3", "MEMORY_HOOK_IDLE_S": "3600", "PYTHONDONTWRITEBYTECODE": "1"})
        e.update(self.extra)
        return e

    def run_hook(self, name, payload, timeout=30):
        return subprocess.run([PY, "-s", "-B", str(HOOKS / name)], input=json.dumps(payload), text=True,
                              capture_output=True, env=self.env(), timeout=timeout, cwd=str(self.tmp))

    def submit(self):
        return self.run_hook("submit_spool.py", {}, timeout=60)

    def post(self, sid, tool, tool_input=None, response="ok", **kw):
        return self.run_hook("post_tool_handler.py", dict(session_id=sid, tool_name=tool, cwd=str(self.tmp / "proj"),
                                                          tool_input=tool_input or {}, tool_response=response, **kw))

    def pending(self):
        return sum(len(list(d.glob("[0-9]*.json"))) for top in ("spool", "outbox")
                   for d in (self.state / top).glob("*") if d.is_dir())

    def held(self):
        return [d for d in (self.state / "held").glob("*") if d.is_dir()]

    def deny(self, r):
        return r.stdout.strip() and json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


class TestGate(Base):
    def test_gate_denies_once_then_allows_after_search(self):
        s = "s-gate"
        self.run_hook("prompt_marker_handler.py", {"session_id": s})
        self.assertTrue(self.deny(self.run_hook("pre_tool_memory_gate.py", {"session_id": s, "tool_name": "Edit"})))
        self.assertFalse(self.deny(self.run_hook("pre_tool_memory_gate.py", {"session_id": s, "tool_name": "Edit"})))
        self.run_hook("prompt_marker_handler.py", {"session_id": s})  # prompt 2: search first
        self.post(s, SEARCH, {"query": "x"}, [{"type": "text", "text": "1. hit"}])
        self.assertFalse(self.deny(self.run_hook("pre_tool_memory_gate.py", {"session_id": s, "tool_name": "Edit"})))
        self.run_hook("prompt_marker_handler.py", {"session_id": s})  # prompt 3: no search, denied again
        r = self.run_hook("pre_tool_memory_gate.py", {"session_id": s, "tool_name": "Write"})
        self.assertTrue(self.deny(r))
        self.assertIn("unified_search", r.stdout)
        self.assertEqual(self.owner.calls, [], "the gate path must not call the owner")

    def test_failed_search_gives_no_receipt(self):
        s = "s-gate2"
        self.run_hook("prompt_marker_handler.py", {"session_id": s})
        self.post(s, SEARCH, {"query": "x"}, {"isError": True, "content": []})
        self.assertTrue(self.deny(self.run_hook("pre_tool_memory_gate.py", {"session_id": s, "tool_name": "Edit"})))


class TestSpool(Base):
    def test_post_tool_spools_redacted_without_owner_calls(self):
        for i in range(5):
            self.post("s-sp", "Bash", {"command": f"echo {i} API_KEY=sk-abcdefghijklmnopqrstu"})
        files = list((self.state / "spool").rglob("[0-9]*.json"))
        self.assertEqual(len(files), 5)
        self.assertFalse(any("sk-abcdefghij" in f.read_text() for f in files), "secret reached the spool")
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
        self.assertEqual(len(self.owner.named("memory_store")), 1, "a stored batch was sent again")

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
        self.assertEqual(ok[0][2], ok[1][2], "the retry must send the frozen batch unchanged")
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
        self.assertEqual(len(self.owner.named("memory_store")), 1, "an unknown-outcome batch was resent")

    def test_broken_batches_do_not_block_the_queue(self):
        (self.state / "outbox" / "a-empty--1").mkdir(parents=True)  # crash after mkdir, before the moves
        bad = self.state / "outbox" / "b-corrupt--2"
        bad.mkdir()
        (bad / "1-1.json").write_text("{not json")
        for i in range(3):
            self.post("s-q", "Bash", {"command": f"q {i}"})
        self.submit()
        self.assertFalse((self.state / "outbox" / "a-empty--1").exists())
        self.assertEqual([d.name for d in self.held()], ["b-corrupt--2"])
        self.assertEqual(len(self.owner.named("memory_store")), 1, "the good batch behind them was not sent")

    def test_stop_starts_detached_submitter(self):
        for i in range(3):
            self.post("s-det", "Read", {"file_path": f"f{i}"})
        r = self.run_hook("stop_handler.py", {"session_id": "s-det"})
        self.assertEqual(r.returncode, 0, r.stderr)
        for _ in range(200):
            if self.pending() == 0 and not (self.state / "submit.lock").exists():
                break
            time.sleep(0.1)
        self.assertEqual(len(self.owner.named("memory_store")), 1)
        self.assertEqual(self.pending(), 0)


class TestStop(Base):
    def test_save_check_without_waiver(self):
        s = "s-nw"
        self.post(s, "Edit", {"file_path": "a.py"})
        r = self.run_hook("stop_handler.py", {"session_id": s})
        self.assertEqual(r.returncode, 2)
        self.assertIn("Memory gate", r.stderr)
        self.assertIn(f'skip:{s}', r.stderr)
        self.assertEqual([c[2]["key"] for c in self.owner.named("kv_get")], [f"skip:{s}"])
        self.post(s, STORE, {"text": "lesson"}, [{"type": "text", "text": "Stored memory: lesson..."}])
        self.assertEqual(self.run_hook("stop_handler.py", {"session_id": s}).returncode, 0)

    def test_save_check_with_waiver(self):
        s = "s-wv"
        self.post(s, "Edit", {"file_path": "a.py"})
        self.owner.kv[f"skip:{s}"] = "docs only"
        r = self.run_hook("stop_handler.py", {"session_id": s})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(f"skip:{s}", self.owner.kv, "waiver must be consumed")
        n = len(self.owner.calls)
        self.assertEqual(self.run_hook("stop_handler.py", {"session_id": s}).returncode, 0)
        self.assertEqual(len(self.owner.calls), n, "a saved session must not query the owner")

    def test_stop_hook_active_never_blocks(self):
        s = "s-act"
        self.post(s, "Edit", {"file_path": "a.py"})
        self.assertEqual(self.run_hook("stop_handler.py", {"session_id": s, "stop_hook_active": True}).returncode, 0)

    def test_failed_store_is_not_a_save(self):
        s = "s-fs"
        self.post(s, "Edit", {"file_path": "a.py"})
        self.post(s, STORE, {"text": "x"}, [{"type": "text", "text": "memory busy, call NOT STARTED"}])
        self.assertEqual(self.run_hook("stop_handler.py", {"session_id": s}).returncode, 2)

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
        r = self.run_hook("session_start_handler.py", {"session_id": s, "cwd": str(self.tmp)})
        self.assertEqual(r.returncode, 0)
        self.assertIn("DOWN (notoken)", r.stdout)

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
        r = self.run_hook("session_start_handler.py", {"session_id": "s1", "cwd": str(self.tmp / "proj")})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("PRIOR-SUMMARY-TEXT", r.stdout)
        self.assertIn("## Memory Store: ARMED", r.stdout)
        self.assertEqual(self.owner.named("context_retrieve")[0][2]["query"], "session summary proj")
        r = self.run_hook("session_start_handler.py", {"session_id": "s1", "turn_id": "t", "cwd": str(self.tmp)})
        self.assertIn("ARMED", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])

    def test_session_start_owner_hang_is_bounded(self):
        # SessionStart alone reads with 10 s (team-lead 2026-12-02: warm context_retrieve on the g2 store is ~5.8 s),
        # under its 15 s hook entry timeout
        self.owner.mode, self.owner.hang_s = "hang", 20
        t0 = time.monotonic()
        r = self.run_hook("session_start_handler.py", {"session_id": "s1", "cwd": str(self.tmp)})
        self.assertLess(time.monotonic() - t0, 12)
        self.assertIn("DOWN (unknown)", r.stdout)
        self.assertEqual(self.owner.named("beads_ready_tasks"), [], "no second read after the owner failed")

    def test_session_start_slow_owner_answered_within_10s(self):
        self.owner.mode, self.owner.hang_s, self.owner.hang_only = "hang", 6, "context_retrieve"
        t0 = time.monotonic()
        r = self.run_hook("session_start_handler.py", {"session_id": "s1", "cwd": str(self.tmp)})
        self.assertLess(time.monotonic() - t0, 10)
        self.assertIn("## Memory Store: ARMED", r.stdout)
        self.assertIn("PRIOR-SUMMARY-TEXT", r.stdout)
        self.assertIn("BEADS-TASK-TEXT", r.stdout)

    def test_session_start_beads_through_owner(self):
        r = self.run_hook("session_start_handler.py", {"session_id": "s1", "turn_id": "t", "cwd": str(self.tmp)})
        ctx = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("## Ready Tasks (Beads)", ctx)
        self.assertTrue(ctx.rstrip().endswith("## Memory Store: ARMED"), "the verdict must stay last")
        self.assertEqual({c[0] for c in self.owner.named("beads_ready_tasks")}, {"keel"})

    def test_session_start_owner_down(self):
        self.url = dead_url()
        r = self.run_hook("session_start_handler.py", {"session_id": "s1", "cwd": str(self.tmp)})
        self.assertEqual(r.returncode, 0)
        self.assertIn("DOWN (down)", r.stdout)

    def test_user_prompt_recent_observations(self):
        self.post("s-up", "Bash", {"command": "pytest widgets"})
        r = self.run_hook("user_prompt_memory_handler.py",
                          {"session_id": "s-up", "prompt": "rerun the widgets tests", "cwd": str(self.tmp / "proj")})
        self.assertIn("widgets", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.owner.calls, [])


class TestPackageImport(unittest.TestCase):
    def test_every_hook_imports_as_the_src_hooks_package(self):
        code = ("import importlib,sys; sys.path.insert(0, sys.argv[1]); "
                "[importlib.import_module('src.hooks.' + n) for n in sys.argv[2:]]; print('IMPORTED')")
        names = ["owner_client", "submit_spool", "session_start_handler", "prompt_marker_handler",
                 "user_prompt_memory_handler", "pre_tool_memory_gate", "post_tool_handler", "stop_handler"]
        r = subprocess.run([PY, "-s", "-B", "-c", code, str(HOOKS.parent.parent), *names], capture_output=True,
                           text=True, timeout=60, cwd=tempfile.gettempdir())
        self.assertIn("IMPORTED", r.stdout, r.stderr[-400:])


class TestDataDir(Base):
    def all_hooks(self):
        s = "s-dd"
        self.run_hook("session_start_handler.py", {"session_id": s, "cwd": str(self.tmp)})
        self.run_hook("prompt_marker_handler.py", {"session_id": s})
        self.run_hook("user_prompt_memory_handler.py", {"session_id": s, "prompt": "hello world", "cwd": str(self.tmp)})
        self.run_hook("pre_tool_memory_gate.py", {"session_id": s, "tool_name": "Edit"})
        for t in ("Edit", "Bash", SEARCH, STORE):
            self.post(s, t, {"x": 1})
        self.run_hook("stop_handler.py", {"session_id": s})
        self.submit()

    def test_no_hook_touches_data_dir(self):
        self.all_hooks()
        self.assertEqual(tree_digest(self.sentinel), self.before, "a hook touched the data dir")
        self.assertFalse((self.home / ".claude").exists(), "a hook wrote under the default data dir")
        self.assertGreater(len(self.owner.calls), 0, "positive control: the run reached the owner")

    @unittest.skipUnless(OLD_HOOK.exists() and OLD_PY.exists(), "old hook or its venv missing")
    def test_red_control_old_hook_touches_data_dir(self):
        subprocess.run([str(OLD_PY), "-s", "-B", str(OLD_HOOK)], input=json.dumps({"session_id": "s"}), text=True,
                       capture_output=True, env=self.env(), timeout=120, cwd=str(self.tmp))
        self.assertNotEqual(tree_digest(self.sentinel), self.before, "red control: the check cannot fire")


if __name__ == "__main__":
    unittest.main()
