"""Compatibility checks using captured Codex lifecycle hook payloads.

Since the owner cutover (David 2026-12-02) receipts live in hook-state (owner_client.STATE) and store reads go
through the owner (stubbed in-process here); each test keeps its old property.
"""

import io
import json
import sys
from datetime import datetime, timezone

import pytest


class _HookStdout:
    def __init__(self):
        self.buffer = io.BytesIO()

    def write(self, text):
        return self.buffer.write(text.encode("utf-8"))

    def flush(self):
        pass

    def text(self):
        return self.buffer.getvalue().decode("utf-8")


class _Owner:
    def __init__(self, oc):
        self.oc, self.kv, self.calls, self.fail = oc, {}, [], None

    def call(self, tool, arguments, agent, timeout=5.0):
        self.calls.append((agent, tool, dict(arguments)))
        if self.fail:
            raise self.oc.OwnerError(self.fail, "stub owner")
        if tool == "kv_get":
            return self.kv.get(arguments["key"], self.oc.KV_NOT_FOUND)
        if tool == "kv_delete":
            return (
                "deleted"
                if self.kv.pop(arguments["key"], None) is not None
                else "not found"
            )
        if tool == "context_retrieve":
            return "Relevant context to inject:\n[0.90] prior summary"
        if tool == "beads_ready_tasks":
            return "No ready tasks found"
        raise AssertionError(f"unexpected owner call {tool}")


def _state(tmp_path, monkeypatch):
    from src.hooks import owner_client as oc

    owner = _Owner(oc)
    monkeypatch.setattr(oc, "STATE", tmp_path / "hook-state")
    monkeypatch.setattr(oc, "call", owner.call)
    monkeypatch.setattr(oc, "spawn_submitter", lambda: True)
    return oc, owner


def _invoke(module, payload, monkeypatch):
    stdout = _HookStdout()
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    module.main()
    return stdout.text(), stderr.getvalue()


def test_codex_apply_patch_is_gated_and_recorded(tmp_path, monkeypatch):
    from src.hooks import post_tool_handler, pre_tool_memory_gate, session_start_handler

    oc, owner = _state(tmp_path, monkeypatch)
    session_id = "codex-edit-session"
    marker = "codex-edit-marker"
    stdout, _ = _invoke(
        session_start_handler,
        {
            "hook_event_name": "SessionStart",
            "session_id": session_id,
            "turn_id": "codex-turn-start",
            "cwd": str(tmp_path / "codex-test"),
        },
        monkeypatch,
    )
    start_output = json.loads(stdout)["hookSpecificOutput"]
    assert start_output["hookEventName"] == "SessionStart"
    assert start_output["additionalContext"].endswith("## Memory Store: ARMED")
    assert {c[0] for c in owner.calls} == {
        "keel"
    }, "a Codex payload reads with the keel token"

    oc.put(session_id, "marker", marker)
    payload = {
        "hook_event_name": "PreToolUse",
        "session_id": session_id,
        "turn_id": "codex-turn-edit",
        "tool_name": "apply_patch",
        "tool_input": {"command": "*** Begin Patch"},
    }

    stdout, _ = _invoke(pre_tool_memory_gate, payload, monkeypatch)
    decision = json.loads(stdout)["hookSpecificOutput"]
    assert decision["hookEventName"] == "PreToolUse"
    assert decision["permissionDecision"] == "deny"
    assert "mcp__memory_mcp__unified_search" in decision["permissionDecisionReason"]

    oc.put(session_id, f"recall-{marker}", "1")
    stdout, _ = _invoke(pre_tool_memory_gate, payload, monkeypatch)
    assert stdout == ""

    payload.update(
        {
            "hook_event_name": "PostToolUse",
            "tool_response": "Done!",
        }
    )
    _invoke(post_tool_handler, payload, monkeypatch)
    assert oc.get(session_id, "last_edit_at")
    (oc.STATE / "sessions" / session_id / "last_edit_at").unlink()

    payload["tool_response"] = {"content": [], "isError": True}
    _invoke(post_tool_handler, payload, monkeypatch)
    assert oc.get(session_id, "last_edit_at") is None


def test_codex_normalized_memory_tools_credit_recall_and_save(tmp_path, monkeypatch):
    from src.hooks import post_tool_handler

    oc, _ = _state(tmp_path, monkeypatch)
    session_id = "codex-memory-session"
    marker = "codex-memory-marker"
    oc.put(session_id, "marker", marker)
    base = {
        "hook_event_name": "PostToolUse",
        "session_id": session_id,
        "tool_response": {
            "content": [{"type": "text", "text": "results"}],
            "isError": False,
        },
    }

    _invoke(
        post_tool_handler,
        {**base, "tool_name": "mcp__memory_mcp__unified_search"},
        monkeypatch,
    )
    saved = {
        **base,
        "tool_name": "mcp__memory_mcp__memory_store",
        "tool_response": {
            "content": [{"type": "text", "text": "Stored memory: codex result"}],
            "isError": False,
        },
    }
    _invoke(post_tool_handler, saved, monkeypatch)

    assert oc.get(session_id, f"recall-{marker}") == "1"
    assert oc.get(session_id, "last_save_at")


def test_codex_stop_emits_json_on_success_and_exact_remedy_on_block(
    tmp_path, monkeypatch
):
    from src.hooks import stop_handler

    oc, owner = _state(tmp_path, monkeypatch)
    codex_stop = {
        "hook_event_name": "Stop",
        "turn_id": "codex-turn-stop",
        "stop_hook_active": False,
    }
    stdout, _ = _invoke(stop_handler, codex_stop, monkeypatch)
    assert json.loads(stdout) == {}

    # the store cannot be reached (was: the database file is missing / KVStore raising): still {} and a note
    session_id = "codex-stop-session"
    oc.put("owner-down", "last_edit_at", datetime.now(timezone.utc).isoformat())
    for kind in ("down", "unknown"):
        owner.fail = kind
        stdout, stderr = _invoke(
            stop_handler, {**codex_stop, "session_id": "owner-down"}, monkeypatch
        )
        assert json.loads(stdout) == {}
        assert "owner not reachable" in stderr
    owner.fail = None

    # nothing unsaved: {} and no owner call
    n = len(owner.calls)
    stdout, _ = _invoke(
        stop_handler, {**codex_stop, "session_id": session_id}, monkeypatch
    )
    assert json.loads(stdout) == {}
    assert len(owner.calls) == n

    # Codex blocks with a JSON decision on stdout, exit 0: codex-cli 0.153 ends the turn on exit 2 without showing
    # stderr to the model (real-client rehearsal 2026-12-02, work/hooks-owner/rc/probe-202118)
    oc.put(session_id, "last_edit_at", datetime.now(timezone.utc).isoformat())
    stdout, stderr = _invoke(
        stop_handler, {**codex_stop, "session_id": session_id}, monkeypatch
    )
    block = json.loads(stdout)
    assert block["decision"] == "block"
    assert "ToolSearch" not in block["reason"]
    assert "mcp__memory_mcp__memory_store" in block["reason"]
    assert "mcp__memory_mcp__kv_set" in block["reason"]
    assert stderr == ""
    assert oc.get(session_id, "stop_nudge") == "1"

    claude_session = "claude-stop-session"
    oc.put(claude_session, "last_edit_at", datetime.now(timezone.utc).isoformat())
    with pytest.raises(SystemExit) as exc:
        _invoke(
            stop_handler,
            {"hook_event_name": "Stop", "session_id": claude_session},
            monkeypatch,
        )
    assert exc.value.code == 2
    stderr = sys.stderr.getvalue()
    assert "ToolSearch" in stderr
    assert "mcp__memory-mcp__memory_store" in stderr
    assert "mcp__memory-mcp__kv_set" in stderr
