"""Memory owner front (Lane C step 2, Position A v1).

One process owns the memory data dir: it serves MCP Streamable HTTP on 127.0.0.1, checks a
per-agent bearer token, serializes every tool call (one in flight) and supervises ONE worker
(the existing stdio server) with deadlines, bounded restarts and a circuit breaker.
Imports no storage code. Usage: python owner.py <config.json>

Config keys: data_dir, port, tokens_file ({"agent": "token"}), registry_path (tool_registry.py),
worker_cmd (list), worker_cwd, worker_env (dict), log_dir, and optional numbers:
init_deadline_s (120), first_call_deadline_s (300), call_deadline_s (120), breaker_threshold (3),
max_waiting (5: calls admitted and not yet answered, the running one included, so 1 running + 4 waiting).
"""
import contextlib
import ctypes
import hmac
import importlib.util
import json
import msvcrt
import os
import queue
import subprocess
import sys
import threading
import time
import uuid
from ctypes import wintypes

import anyio
import mcp.types as types
import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

BACKOFF_S = (0, 1, 2, 4)


def log(msg):
    # Never log tokens or tool arguments (private memory content).
    sys.stderr.write(time.strftime("%H:%M:%S ") + msg + "\n")
    sys.stderr.flush()


def forwardable(res, name):
    """The worker result keys that may travel to the client beside content and isError.
    The tool contract has one: degraded_tiers, forwarded only as a list of plain ASCII names. Nothing
    else from the worker reaches the SDK serializer, so no worker value can replace an acknowledgment
    with a validation or serialization error."""
    tiers = res.get("degraded_tiers")
    if isinstance(tiers, list) and all(isinstance(t, str) and t.isascii() for t in tiers):
        return {"degraded_tiers": tiers}
    if tiers is not None:
        log(f"dropped malformed degraded_tiers from the worker reply to {name}")
    return {}


# ---- K1: ownership lock keyed by the canonical data dir -------------------------------------
def load_ack(cfg):
    """The worker's own durability module (stdlib only), loaded by path so the front and the worker judge
    stored state with ONE implementation. Default: beside the tool registry, ../stores/durable_ack.py.
    A worker source without it predates K5: the front then runs without outcome records and says so."""
    path = cfg.get("ack_module_path")
    if not path and cfg.get("registry_path"):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(cfg["registry_path"]))),
                            "stores", "durable_ack.py")
    if not path or not os.path.exists(path):
        log(f"no durability module at {path}: outcome records are OFF (worker source predates K5)")
        return None
    spec = importlib.util.spec_from_file_location("durable_ack", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def take_ownership(data_dir):
    path = os.path.join(os.path.realpath(data_dir), ".memory-owner.lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        os.close(fd)
        return None
    return fd  # held for the life of the process


# ---- K2: Windows Job Object so the worker tree dies with the owner --------------------------
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateJobObjectW.restype = wintypes.HANDLE
_k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
_k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
_k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
_k32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                           ctypes.c_void_p]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.GetCurrentProcess.restype = wintypes.HANDLE
_ntdll = ctypes.WinDLL("ntdll")
_ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
CREATE_SUSPENDED = 0x4


class _BasicLimits(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD)]


class _ExtLimits(ctypes.Structure):
    _fields_ = [("Basic", _BasicLimits), ("IoInfo", ctypes.c_uint64 * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


def _kill_on_close_job(process_handle):
    job = _k32.CreateJobObjectW(None, None)
    if not job:
        raise OSError(f"CreateJobObject failed: {ctypes.get_last_error()}")
    info = _ExtLimits()
    info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (_k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
            and _k32.AssignProcessToJobObject(job, process_handle)):
        err = ctypes.get_last_error()
        _k32.CloseHandle(job)
        raise OSError(f"job object setup failed: {err}")
    return job


def job_for(proc):
    """Per-generation job, nested in the owner job, used to kill one worker tree."""
    return _kill_on_close_job(int(proc._handle))


class _JobAccounting(ctypes.Structure):  # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
    _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]


def job_active(job):
    """How many processes a job still holds (its nested jobs included), or None when that cannot be read."""
    info = _JobAccounting()
    if not _k32.QueryInformationJobObject(job, 1, ctypes.byref(info), ctypes.sizeof(info), None):
        return None
    return info.ActiveProcesses


# The tools whose work is known to happen inside the worker's own process tree (checked in the worker source
# for k5r11: in-process stores, threads and local files only). SETTLED is offered for these and for nothing else:
# a tool that is not listed (the three beads tools run an outside program that may hand work to a daemon; any
# tool added later) gets no such assurance until it is checked and listed here.
LOCAL_TOOLS = frozenset({
    "vector_search", "unified_search", "memory_store", "graph_query", "bayesian_inference", "entity_extraction",
    "hipporag_retrieve", "detect_mode", "lifecycle_status", "obsidian_sync", "observation_timeline", "kv_get",
    "kv_set", "kv_delete", "context_retrieve"})
RECORDED_WRITES = frozenset({"memory_store", "obsidian_sync"})  # multi-chunk writes with an outcome record (K5)


def unknown_reply(name, why, generation_gone, available=True, record=""):
    """The text for a dispatched call whose worker faulted.
    SETTLED is said only when the whole worker generation that received the call is confirmed gone AND the tool
    is one whose work stays inside that generation. SETTLED means the old worker can write nothing more; it never
    means the call was applied. What to do next depends on the tool, so the advice is per tool.
    available: False when the owner will not start another worker (breaker open). record: the outcome record
    text for a recorded write, appended last."""
    head = ("OUTCOME UNKNOWN: the call was dispatched and may or may not have changed stored state. "
            "It was not retried automatically.")
    if not generation_gone:
        return (f"memory worker FAULTED and is NOT confirmed stopped ({why}). {head} NOT SETTLED: the worker "
                "that received this call may still be running and may still change stored state. Do not retry "
                "and do not rely on a read. Stop and report. This owner starts no other worker until it is "
                "restarted." + record)
    lead = (f"memory worker stopped ({why}); it is not running now. The next call will attempt to start a new "
            "worker; if the worker cannot be restarted, that call answers NOT STARTED." if available else
            f"memory worker stopped and will NOT be restarted ({why}): this owner has given up after repeated "
            "failures and answers NOT STARTED until the owner itself is restarted.")
    if name not in LOCAL_TOOLS:
        return (f"{lead} {head} NOT SETTLED: the worker is confirmed stopped, but this tool is not one whose work "
                "is known to end with the worker (it may run or reach another program). Its outcome, and any work "
                "still going on, are not confirmed. Do not retry until that is established. A later call that "
                "succeeds, even one served by a new worker, does not show what this call did." + record)
    settled = ("SETTLED: the worker generation that received this call is confirmed stopped and can make no "
               "further writes. SETTLED means only that; it does not say whether this call was applied.")
    if name in RECORDED_WRITES:
        return (f"{lead} {head} {settled} This call may have stored some, all or none of its chunks. Do NOT "
                "repeat the whole call: a repeat can duplicate what was stored. A search that finds nothing does "
                "not prove nothing was stored. " + ("The fault alone does not establish the outcome; outcome "
                                                    "information follows." if record else
                                                    "No outcome record is available for this call; stop and "
                                                    "report.") + record)
    text = f"{lead} {head} For a write, read back before retrying. {settled}"
    if name == "kv_set":
        text += (" Read the same key back through this owner; retry only after a successful read shows the key "
                 "is not stored. A read that fails never permits a retry.")
    elif name == "kv_delete":
        text += (" Read the same key back through this owner. If it is not stored, the state the delete asked "
                 "for holds at that moment and nothing more is needed. If it is stored, the key is present now; "
                 "whether the timed-out delete ran is still unknown, because another call may have written the "
                 "key since. A read that fails shows neither.")
    return text + record


def contain_owner():
    """Put the owner itself in a kill-on-close job BEFORE any worker exists. Children are born
    inside it, so there is no window in which a worker can outlive the owner."""
    return _kill_on_close_job(_k32.GetCurrentProcess())


# ---- worker: the stdio server, spoken to in line-delimited JSON-RPC -------------------------
class WorkerFault(Exception):
    pass


class Unreaped(WorkerFault):
    """A started worker could not be confirmed dead: no replacement may ever start."""


def valid_reply(r, tool_call):
    """A JSON-RPC envelope carries exactly one of result/error; a tool result must be MCP-shaped."""
    if ("result" in r) == ("error" in r):
        return False
    if "error" in r:
        e = r["error"]
        return (isinstance(e, dict) and isinstance(e.get("code"), int) and not isinstance(e.get("code"), bool)
                and isinstance(e.get("message"), str))
    res = r["result"]
    if not isinstance(res, dict):
        return False
    if not tool_call:
        return True
    content = res.get("content")
    return (isinstance(content, list)  # an empty list is a valid "no matches" result
            and all(isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str) for c in content)
            and isinstance(res.get("isError", False), bool))


class Worker:
    def __init__(self, cfg, generation):
        env = dict(os.environ, **cfg.get("worker_env", {}))
        self.reap_wait = cfg.get("reap_wait_s", 10)  # how long to wait for an exit, and for the job to drain
        os.makedirs(cfg["log_dir"], exist_ok=True)
        # Worker stderr is DISCARDED: the worker logs queries and other argument text there.
        # This file gets only lifecycle lines written by the front.
        self.life = open(os.path.join(cfg["log_dir"], f"worker-gen{generation}.stderr.log"), "a", encoding="ascii")
        # Created suspended: no worker code (and so no descendant) runs before the generation job holds it.
        self.p = subprocess.Popen(cfg["worker_cmd"], cwd=cfg.get("worker_cwd"), env=env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=CREATE_SUSPENDED)
        try:
            self.job = job_for(self.p)
            if _ntdll.NtResumeProcess(int(self.p._handle)) != 0:
                _k32.TerminateJobObject(self.job, 1)
                _k32.CloseHandle(self.job)
                raise OSError("could not resume the suspended worker")
        except OSError as e:  # never leave a started child untracked; it never ran, so it has no descendants
            self.p.kill()
            reaped = self._reaped()
            self._note(f"containment setup failed ({e}); child {'reaped' if reaped else 'NOT REAPED'}")
            self.life.close()
            raise (WorkerFault if reaped else Unreaped)(f"worker containment setup failed: {e}")
        self._note(f"generation {generation} started pid {self.p.pid}")
        self.q = queue.Queue()
        self.out = queue.Queue()
        self.next_id = 0
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._write, daemon=True).start()

    def _note(self, text):
        self.life.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
        self.life.flush()

    def _reaped(self):
        try:
            self.p.wait(timeout=self.reap_wait)
            return True
        except subprocess.TimeoutExpired:
            return False

    def _job_drained(self):
        """The generation job's active process count once it reaches 0; otherwise the last count seen after
        waiting, or None when the count cannot be read."""
        end = time.monotonic() + self.reap_wait
        while True:
            n = job_active(self.job)
            if n == 0 or n is None or time.monotonic() >= end:
                return n
            time.sleep(0.05)

    def _read(self):
        for raw in self.p.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                ok = isinstance(obj, dict) and obj.get("jsonrpc") == "2.0"
            except json.JSONDecodeError:
                ok = False
            self.q.put(("msg", obj) if ok else ("garbage", None))
        self.q.put(("eof", None))

    def _write(self):
        # Writes happen here so a worker that stops reading cannot block the caller past its deadline.
        while True:
            data = self.out.get()
            if data is None:
                return
            try:
                self.p.stdin.write(data)
                self.p.stdin.flush()
            except (OSError, ValueError):
                self.q.put(("eof", None))
                return

    def rpc(self, method, params, deadline_s):
        end = time.monotonic() + deadline_s  # one deadline covers send, processing and reply
        self.next_id += 1
        rid = self.next_id
        self.out.put((json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n").encode())
        while True:
            try:
                kind, obj = self.q.get(timeout=max(0.0, end - time.monotonic()))
            except queue.Empty:
                raise WorkerFault(f"deadline of {deadline_s:g}s exceeded")
            if kind == "eof":
                raise WorkerFault("worker exited")
            if kind == "garbage":
                raise WorkerFault("worker wrote non-protocol output")
            if obj.get("id") == rid:  # anything else is a stale reply or a notification
                if not valid_reply(obj, method == "tools/call"):
                    raise WorkerFault("worker sent a malformed reply")
                return obj

    def notify(self, method):
        self.out.put((json.dumps({"jsonrpc": "2.0", "method": method}) + "\n").encode())

    def kill(self):
        """True only when the WHOLE generation is confirmed gone: the worker process has exited AND its job
        reports no active process. A count that cannot be read, or a process still in the job, is False."""
        _k32.TerminateJobObject(self.job, 1)
        exited = self._reaped()  # a replacement starts only after this handle signals exit
        active = self._job_drained() if exited else None
        self.out.put(None)
        _k32.CloseHandle(self.job)  # kill-on-close: a last attempt on anything still inside; not counted as proof
        gone = exited and active == 0
        if gone:
            self._note(f"killed; exit code {self.p.returncode}; generation job empty")
        elif exited:
            self._note(f"worker exited (code {self.p.returncode}) but its job is not confirmed empty "
                       f"(active={active}); NOT REAPED")
        else:
            self._note("kill requested; NOT REAPED")
        self.life.close()
        return gone


class Supervisor:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()  # exactly one operation touches the worker at a time
        self.worker = None
        self.generation = 0
        self.streak = 0          # consecutive failures
        self.state = "stopped"   # stopped | ready | failed
        self.fresh = True        # first call of this generation gets the long deadline
        self.last_fault = ""
        self.ack = load_ack(cfg)  # K5 outcome records; None with a pre-K5 worker source
        if self.ack:
            kept = self.ack.set_aside(cfg["data_dir"])  # OSError here stops the owner: evidence must not be lost
            if kept:
                log(f"an outcome record from an earlier owner was kept as {os.path.basename(str(kept))}")

    def _fault(self, why, unreaped=False):
        """Returns True only when the worker is positively gone (storage is settled)."""
        self.last_fault = why
        self.streak += 1
        reaped = not unreaped
        if unreaped:
            self.state = "failed"
            log("a started worker could not be reaped; staying failed")
        if self.worker and not self.worker.kill():
            self.state = "failed"  # could not reap: never start a second worker beside it
            reaped = False
            log("worker could not be reaped; staying failed")
        self.worker = None
        if self.streak >= self.cfg.get("breaker_threshold", 3):
            self.state = "failed"
            log(f"breaker open after {self.streak} consecutive failures")
        elif self.state != "failed":
            self.state = "stopped"
        return reaped

    def _outcome(self, op, reaped):
        """K5: for a memory_store whose worker died, what settled storage shows for its planned chunks.
        Only this operation's record counts, only after a positive reap, and only against the authority
        paths from the owner's own configuration."""
        if not op:
            return ""
        if not reaped:
            return " The worker could not be reaped, so storage is not settled; the outcome record is retained."
        data = self.cfg["data_dir"]
        try:  # nothing in here may escape: the caller must always get its OUTCOME UNKNOWN reply
            record = self.ack.record_load(data)
            if record.get("op") != op:
                return " No outcome record for this call was found."
            chroma_db = self.cfg.get("chroma_db") or os.path.join(data, "chroma", "chroma.sqlite3")
            text = self.ack.outcome(record, chroma_db, self.cfg.get("collection", "memory_chunks"),
                                    os.path.join(data, "graph.json"))
            if text == self.ack.UNEVALUATED:  # keep the record: it is the only evidence there is
                return f" {self.ack.MARK}:" + text
            if self.ack.foreign_authority(record, chroma_db):
                text = f" {self.ack.MARK}: the outcome record names a different vector store than this owner's." + text
            else:  # the caller never got the worker's own acknowledgement
                text = f" {self.ack.MARK}: no acknowledgement was received; settled storage shows:" + text
            # the partition is evaluated, but the client does not have it yet: reply_sent ends the record only
            # after this reply has gone out to a connected client (Assayer 1E r1 finding 1)
            self.reply_op = op
            return text
        except Exception as e:
            log(f"outcome evaluation failed: {type(e).__name__}")
            return f" {self.ack.MARK}:" + self.ack.UNEVALUATED

    def _ensure(self):
        if self.state == "failed":
            raise WorkerFault("memory degraded: worker failed repeatedly; restart the owner to recover")
        if self.worker:
            return
        time.sleep(BACKOFF_S[min(self.streak, len(BACKOFF_S) - 1)])
        self.generation += 1
        log(f"starting worker generation {self.generation}")
        self.worker = Worker(self.cfg, self.generation)
        r = self.worker.rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                           "clientInfo": {"name": "memory-owner", "version": "0.1"}},
                            self.cfg.get("init_deadline_s", 120))
        if "error" in r:
            raise WorkerFault("worker initialize failed")
        self.worker.notify("notifications/initialized")
        self.state, self.fresh = "ready", True

    def warm(self):
        with self.lock:
            try:
                self._ensure()
            except (WorkerFault, OSError) as e:
                self._fault(f"start failed: {e}", isinstance(e, Unreaped))
                log(f"warm start failed: {e}")

    def call(self, name, arguments):
        """Returns (text_blocks, is_error). Never retries: a faulted write is reported as unknown."""
        with self.lock:
            self.extras = {}  # result keys beyond content/isError (degraded_tiers); read by the HTTP layer
            self.reply_op = None  # a recorded write whose reply is in hand; its record ends once that reply is sent
            try:
                self._ensure()
            except (WorkerFault, OSError) as e:
                if self.state != "failed":
                    self._fault(f"start failed: {e}", isinstance(e, Unreaped))
                return [f"memory unavailable, call NOT STARTED: {e}"], True
            deadline = self.cfg.get("first_call_deadline_s", 300) if self.fresh else self.cfg.get("call_deadline_s", 120)
            op = None
            if name in ("memory_store", "obsidian_sync") and self.ack:
                op = uuid.uuid4().hex
                try:  # an older record is set aside as unresolved, never attributed to this call
                    self.ack.record_begin(self.cfg["data_dir"], op, self.generation)
                except OSError as e:
                    return [f"memory unavailable, call NOT STARTED: cannot create the outcome record ({e})"], True
            try:
                r = self.worker.rpc("tools/call", {"name": name, "arguments": arguments}, deadline)
            except WorkerFault as e:
                gone = self._fault(str(e))  # True only when the whole generation is confirmed gone
                chunks = self._outcome(op, gone)
                # No tool is proved pure (searches record access and traces), so every dispatched
                # call that faults is an unknown outcome, never an invitation to retry blindly.
                return [unknown_reply(name, str(e), gone, self.state != "failed", chunks)], True
            # The reply (success or error, with the worker's own partition) is in hand, but the client does not have
            # it yet: the record is ended by reply_sent only after the HTTP reply has gone out.
            self.reply_op = op
            self.fresh, self.streak = False, 0  # only reached with a validated reply
            if "error" in r:
                return [f"worker reported an error: {r['error'].get('message', 'unknown')}. If this was a write it "
                        "may be partly applied; read back before retrying."], True
            res = r["result"]
            self.extras = forwardable(res, name)
            return [c["text"] for c in res["content"]], bool(res.get("isError", False))

    def reply_sent(self, op, sent):
        """After the HTTP reply to recorded write `op`: end its record only when that reply went out to a client that
        was still connected. Otherwise the record stays as evidence; the next recorded write sets it aside as
        unresolved (shown in /health). Only this call's own record is ever ended."""
        with self.lock:
            if not sent:
                log("a recorded write's reply did not reach its client; its outcome record is kept")
            elif self.ack.record_load(self.cfg["data_dir"]).get("op") == op:
                with contextlib.suppress(OSError):
                    self.ack.record_end(self.cfg["data_dir"])


# ---- HTTP + MCP layer ------------------------------------------------------------------------
def load_tools(registry_path):
    spec = importlib.util.spec_from_file_location("tool_registry", registry_path)  # pure module: typing only
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return [types.Tool(name=d["name"], description=d.get("description", ""), inputSchema=d["inputSchema"],
                       annotations=types.ToolAnnotations(readOnlyHint=False,  # searches write access tracking
                                                         destructiveHint=d["name"] == "kv_delete",
                                                         openWorldHint=False))
            for d in mod.get_tool_definitions()]


def identity_of(header_value, tokens):
    """Constant-time bearer check. Returns the agent name or None."""
    if not header_value.startswith("Bearer "):
        return None
    given, who = header_value[7:].encode(), None
    for name, tok in tokens.items():
        if hmac.compare_digest(given, tok.encode()):
            who = name
    return who


AFTER_REPLY = "memory_owner.after_reply"  # ASGI scope key: what the tool handler leaves for after its HTTP reply


async def client_left(receive):
    """True when the client has already disconnected: a look that does not wait (as starlette's is_disconnected)."""
    msg = {}
    with anyio.CancelScope() as cs:
        cs.cancel()
        msg = await receive()
    return msg.get("type") == "http.disconnect"


def build_app(cfg, sup, tokens, boot_id):
    tools = load_tools(cfg["registry_path"])
    names = {t.name for t in tools}
    server = Server("memory-mcp-owner", version="0.1.0")
    fifo = anyio.Lock()  # FIFO admission; the supervisor lock is the hard guarantee
    waiting = {"n": 0}
    last_reply = {"done": None}  # set once the last recorded write's reply has gone out and its record is settled

    async def take_turn(request):
        """Wait in FIFO order for this call's turn, then up to 10 s for the previous recorded write's record to
        settle; True with the fifo held. False when the client leaves during either wait: the waiter gives up its
        turn and its slot at once (David 2026-11-21: DROP AT ONCE)."""
        held = ready = False
        try:
            async with anyio.create_task_group() as tg:
                async def watch():
                    while (await request.receive())["type"] != "http.disconnect":
                        pass
                    tg.cancel_scope.cancel()
                tg.start_soon(watch)
                await fifo.acquire()
                held = True
                if last_reply["done"] is not None:  # the previous recorded write's record is settled first
                    with anyio.move_on_after(10):
                        await last_reply["done"].wait()
                ready = True
                tg.cancel_scope.cancel()
        except BaseException:
            if held:
                fifo.release()
            raise
        if held and not ready:  # the client left during the settle wait
            fifo.release()
        return ready

    @server.list_tools()
    async def _list():
        return tools  # served from the registry file, so it answers while the worker starts or restarts

    @server.call_tool(validate_input=True)
    async def _call(name, arguments):
        def result(blocks, is_error, extras=None):  # extras: the worker's own extra result keys, unchanged
            return types.CallToolResult(content=[types.TextContent(type="text", text=b) for b in blocks],
                                        isError=is_error, **(extras or {}))
        who = identity_of(server.request_context.request.headers.get("authorization", ""), tokens)
        if who is None:
            return result(["unauthorized"], True)
        if name not in names:
            return result([f"unknown tool: {name}"], True)
        arguments = dict(arguments or {})
        if name == "memory_store":  # server-side identity overrides anything the caller claims
            meta = {k: v for k, v in dict(arguments.get("metadata") or {}).items() if k not in ("WHO", "who", "agent")}
            arguments["metadata"] = dict(meta, who=who, agent=who)
        # waiting["n"] counts the running call too. David 2026-11-21: up to 4 WAITING callers, the running call not
        # among them, so the default 5 admits 1 running + 4 queued and refuses the 6th.
        if waiting["n"] >= cfg.get("max_waiting", 5):
            return result(["memory busy, call NOT STARTED: too many calls queued"], True)
        waiting["n"] += 1
        t0 = time.monotonic()
        request = server.request_context.request
        try:
            if not await take_turn(request):
                log(f"call tool={name} agent={who} NOT STARTED: the client left while it was queued")
                return result(["call NOT STARTED: the client disconnected while the call was queued"], True)
            try:
                # a caller that left while queued (or during the settle wait) has already seen a failure and may
                # retry, so its call must not run late (uvicorn reports the closed connection on every receive)
                if await server.request_context.request.is_disconnected():
                    log(f"call tool={name} agent={who} NOT STARTED: the client left while it was queued")
                    return result(["call NOT STARTED: the client disconnected while the call was queued"], True)
                blocks, is_error = await anyio.to_thread.run_sync(sup.call, name, arguments)
                extras = dict(sup.extras)  # still inside the fifo: belongs to this call
                after = request.scope.get(AFTER_REPLY)
                if sup.reply_op and after is not None and not after.get("closed"):
                    after["op"], after["done"] = sup.reply_op, anyio.Event()
                    last_reply["done"] = after["done"]
            finally:
                fifo.release()
        finally:
            waiting["n"] -= 1
        log(f"call tool={name} agent={who} gen={sup.generation} error={is_error} {time.monotonic() - t0:.1f}s")
        return result(blocks, is_error, extras)

    port = cfg["port"]
    manager = StreamableHTTPSessionManager(
        app=server, json_response=True, stateless=True,  # stateless: no session id to take over
        security_settings=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[f"127.0.0.1:{port}", f"localhost:{port}"],
            allowed_origins=[f"http://127.0.0.1:{port}", f"http://localhost:{port}"]))

    class McpApp:
        async def __call__(self, scope, receive, send):
            auths = [v for k, v in scope["headers"] if k == b"authorization"]
            if len(auths) != 1 or identity_of(auths[0].decode("latin-1"), tokens) is None:
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
            after = scope[AFTER_REPLY] = {}  # a recorded write's handler leaves its op here
            sent = {"ok": False, "status": None}

            async def send_reply(msg):  # forwards every message unchanged; notes whether the reply went out
                if msg["type"] == "http.response.start":
                    sent["status"] = msg.get("status")
                if msg["type"] == "http.response.body" and not msg.get("more_body", False):
                    gone = await client_left(receive)
                    await send(msg)
                    sent["ok"] = not gone and sent["status"] == 200  # an error response is not the tool's reply
                    return
                await send(msg)
            try:
                await manager.handle_request(scope, receive, send_reply)
            finally:
                after["closed"] = True
                if after.get("op"):
                    # shielded: a cancelled request still settles its record (bounded by the supervisor lock)
                    with anyio.CancelScope(shield=True):
                        try:
                            await anyio.to_thread.run_sync(sup.reply_sent, after["op"], sent["ok"])
                        finally:
                            after["done"].set()

    async def health(request):  # no storage call, no memory content
        # ok is False once this owner will start no worker (breaker open, or a worker it could not reap); a stopped
        # worker that the next call will try to restart is still ok.
        return JSONResponse({"ok": sup.state != "failed", "boot_id": boot_id, "pid": os.getpid(),
                             "worker": {"state": sup.state, "generation": sup.generation,
                                        "pid": sup.worker.p.pid if sup.worker else None,
                                        "last_fault": sup.last_fault},
                             "waiting": waiting["n"],  # calls admitted and not yet answered, the running one included
                             "durable_ack": bool(sup.ack),
                             "unresolved_records": sup.ack.unresolved_count(cfg["data_dir"]) if sup.ack else None})

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with manager.run():
            yield

    return Starlette(routes=[Route("/mcp", endpoint=McpApp()), Route("/health", endpoint=health)], lifespan=lifespan)


def main():
    cfg = json.load(open(sys.argv[1], encoding="utf-8"))
    if take_ownership(cfg["data_dir"]) is None:
        log("another owner holds this data dir; refusing to start")
        return 3
    tokens = json.load(open(cfg["tokens_file"], encoding="utf-8"))
    if len(tokens) < 1 or any(len(t) < 32 for t in tokens.values()) or len(set(tokens.values())) != len(tokens):
        log("tokens file needs at least one token, each 32+ characters and distinct")
        return 4
    try:
        owner_job = contain_owner()  # noqa: F841  held for the life of the process
    except OSError as e:
        log(f"cannot contain the owner in a job object ({e}); refusing to start")
        return 5
    sup = Supervisor(cfg)
    app = build_app(cfg, sup, tokens, uuid.uuid4().hex)
    threading.Thread(target=sup.warm, daemon=True).start()  # protocol answers while the worker loads
    uvicorn.run(app, host="127.0.0.1", port=cfg["port"], log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
