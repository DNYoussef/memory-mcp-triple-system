"""Hermetic state-machine tests for the Claude memory gate hooks.

Since the owner cutover (David 2026-12-02) the hooks keep their receipts in hook-state (owner_client.STATE), never in
the store; the only store state they touch is the skip:<session_id> waiver, through the owner's kv tools. Each test
here keeps its old property and checks it against hook-state, with the owner replaced by an in-process stub.
"""

import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
    """The owner's kv tools and reads, in memory. fail: an OwnerError kind every call raises."""

    def __init__(self, oc):
        self.oc, self.kv, self.calls, self.fail, self.delete_fails = (
            oc,
            {},
            [],
            None,
            False,
        )

    def call(self, tool, arguments, agent, timeout=5.0):
        self.calls.append((agent, tool, dict(arguments)))
        if self.fail:
            raise self.oc.OwnerError(self.fail, "stub owner")
        if tool == "kv_get":
            return self.kv.get(arguments["key"], self.oc.KV_NOT_FOUND)
        if tool == "kv_delete":
            if self.delete_fails:
                return "not found"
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
    monkeypatch.setattr(
        oc, "spawn_submitter", lambda: owner.calls.append(("-", "spawn", {})) or True
    )
    return oc, owner


def _invoke(module, payload, monkeypatch):
    stdout = _HookStdout()
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    module.main()
    return stdout.text(), stderr.getvalue()


def _names(oc, session_id, prefix):
    folder = oc.STATE / "sessions" / session_id
    return [p.name for p in folder.glob(prefix + "*")] if folder.exists() else []


def test_prompt_marker_and_recall_gate_are_prompt_scoped_and_one_shot(
    tmp_path, monkeypatch
):
    from src.hooks import pre_tool_memory_gate, prompt_marker_handler

    oc, owner = _state(tmp_path, monkeypatch)
    session_id = "hook-session-a"

    _invoke(prompt_marker_handler, {"session_id": session_id}, monkeypatch)
    marker = oc.get(session_id, "marker")
    assert marker

    edit_payload = {"session_id": session_id, "tool_name": "Edit"}
    stdout, _ = _invoke(pre_tool_memory_gate, edit_payload, monkeypatch)
    decision = json.loads(stdout)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert "successful retrieval" in decision["permissionDecisionReason"]
    assert oc.get(session_id, f"nudge-{marker}") == "1"

    stdout, _ = _invoke(pre_tool_memory_gate, edit_payload, monkeypatch)
    assert stdout == "", "the retry must fail open instead of denying forever"

    _invoke(prompt_marker_handler, {"session_id": session_id}, monkeypatch)
    next_marker = oc.get(session_id, "marker")
    assert next_marker and next_marker != marker
    oc.put(
        session_id, f"recall-{marker}", "1"
    )  # a receipt for the OLD prompt does not open the new one

    stdout, _ = _invoke(pre_tool_memory_gate, edit_payload, monkeypatch)
    assert json.loads(stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    oc.put(session_id, f"recall-{next_marker}", "1")
    stdout, _ = _invoke(pre_tool_memory_gate, edit_payload, monkeypatch)
    assert stdout == ""

    session_without_nudge = "non-edit-session"
    _invoke(prompt_marker_handler, {"session_id": session_without_nudge}, monkeypatch)
    stdout, _ = _invoke(
        pre_tool_memory_gate,
        {"session_id": session_without_nudge, "tool_name": "Read"},
        monkeypatch,
    )
    assert stdout == ""
    assert _names(oc, session_without_nudge, "nudge-") == []

    stdout, _ = _invoke(
        pre_tool_memory_gate,
        {"session_id": "session-without-marker", "tool_name": "Write"},
        monkeypatch,
    )
    assert stdout == "", "no marker is a fail-open path"
    assert owner.calls == [], "the gate path never calls the owner"


def test_post_tool_handler_records_receipts_and_dirty_save_timestamps(
    tmp_path, monkeypatch
):
    from src.hooks import post_tool_handler

    oc, owner = _state(tmp_path, monkeypatch)
    session_id = "hook-session-b"
    marker = "marker-b"
    oc.put(session_id, "marker", marker)

    success_with_error_words = {
        "session_id": session_id,
        "tool_name": "mcp__memory-mcp__unified_search",
        "tool_input": {"query": "failed error handling"},
        "tool_response": [
            {"type": "text", "text": "results about failed error handling"}
        ],
    }
    _invoke(post_tool_handler, success_with_error_words, monkeypatch)
    assert oc.get(session_id, f"recall-{marker}") == "1"
    (oc.STATE / "sessions" / session_id / f"recall-{marker}").unlink()

    failed = dict(success_with_error_words)
    failed["tool_response"] = {"content": [], "isError": True}
    _invoke(post_tool_handler, failed, monkeypatch)
    assert oc.get(session_id, f"recall-{marker}") is None

    edit = {
        "session_id": session_id,
        "tool_name": "Edit",
        "tool_input": {"file_path": "sample.py"},
        "tool_response": {"success": True},
    }
    _invoke(post_tool_handler, edit, monkeypatch)
    last_edit = oc.get(session_id, "last_edit_at")
    assert last_edit

    saved = {
        "session_id": session_id,
        "tool_name": "mcp__memory-mcp__memory_store",
        "tool_input": {"text": "fixed the error after the build failed"},
        "tool_response": [{"type": "text", "text": "Stored memory: fixed the error"}],
    }
    failed_save = dict(saved)
    failed_save["tool_response"] = [
        {"type": "text", "text": "Error: Empty text provided"}
    ]
    _invoke(post_tool_handler, failed_save, monkeypatch)
    assert oc.get(session_id, "last_save_at") is None

    _invoke(post_tool_handler, saved, monkeypatch)
    last_save = oc.get(session_id, "last_save_at")
    assert last_save and last_save >= last_edit
    assert owner.calls == [], "PostToolUse never calls the owner"


def test_stop_gate_dirty_save_skip_and_spool_handoff(tmp_path, monkeypatch):
    from src.hooks import stop_handler

    oc, owner = _state(tmp_path, monkeypatch)
    hook_session_id = "hook-session-c"

    # a waiver set while nothing is unsaved is not consumed
    owner.kv[f"skip:{hook_session_id}"] = "proactive waiver"
    _invoke(stop_handler, {"session_id": hook_session_id}, monkeypatch)
    assert owner.kv[f"skip:{hook_session_id}"] == "proactive waiver"
    del owner.kv[f"skip:{hook_session_id}"]

    dirty_at = datetime.now(timezone.utc) - timedelta(seconds=3)
    oc.put(hook_session_id, "last_edit_at", dirty_at.isoformat())
    with pytest.raises(SystemExit) as exc:
        _invoke(stop_handler, {"session_id": hook_session_id}, monkeypatch)
    assert exc.value.code == 2

    # saved: Stop passes and hands the session's spool to the submitter, leaving the spool in place (Stop fires
    # per turn; the submitter, not Stop, moves observations)
    oc.put(
        hook_session_id, "last_save_at", (dirty_at + timedelta(seconds=1)).isoformat()
    )
    oc.spool(
        hook_session_id,
        {"ts": dirty_at.isoformat(), "tool": "Edit", "project": "gate-test"},
    )
    _invoke(stop_handler, {"session_id": hook_session_id}, monkeypatch)
    assert ("-", "spawn", {}) in owner.calls
    assert oc.pending()[0] == 1, "Stop must not consume the spool itself"

    waived_edit_at = (dirty_at + timedelta(seconds=2)).isoformat()
    oc.put(hook_session_id, "last_edit_at", waived_edit_at)
    owner.kv[f"skip:{hook_session_id}"] = "test waiver"
    _invoke(
        stop_handler,
        {"session_id": hook_session_id, "stop_hook_active": True},
        monkeypatch,
    )
    assert f"skip:{hook_session_id}" not in owner.kv
    assert oc.get(hook_session_id, "last_save_at") >= waived_edit_at


def test_stop_gate_does_not_consume_skip_when_delete_fails(tmp_path, monkeypatch):
    from src.hooks import stop_handler

    oc, owner = _state(tmp_path, monkeypatch)
    session_id = "hook-session-d"
    oc.put(session_id, "last_edit_at", datetime.now(timezone.utc).isoformat())
    owner.kv[f"skip:{session_id}"] = "test waiver"
    owner.delete_fails = True

    _invoke(
        stop_handler,
        {"session_id": session_id, "stop_hook_active": True},
        monkeypatch,
    )
    assert oc.get(session_id, "last_save_at") is None


def test_session_start_always_emits_health_last(tmp_path, monkeypatch):
    from src.hooks import session_start_handler

    oc, owner = _state(tmp_path, monkeypatch)
    payload = {"session_id": "hook-one", "cwd": str(tmp_path / "gate-test")}

    stdout, _ = _invoke(session_start_handler, payload, monkeypatch)
    assert stdout.rstrip().endswith("## Memory Store: ARMED")
    assert owner.calls[0][1:] == (
        "context_retrieve",
        {"query": "session summary gate-test", "limit": 3, "mode": "execution"},
    )

    owner.fail = "notoken"  # was: the database file is missing
    stdout, _ = _invoke(
        session_start_handler, {**payload, "session_id": "hook-three"}, monkeypatch
    )
    assert stdout.rstrip().endswith("# Memory Store: DOWN (notoken)")

    owner.fail = "unknown"  # was: KVStore() raising (broken store)
    stdout, _ = _invoke(
        session_start_handler, {**payload, "session_id": "hook-four"}, monkeypatch
    )
    assert stdout.rstrip().endswith("# Memory Store: DOWN (unknown)")


def test_prompt_injection_is_read_only_gate_state(tmp_path, monkeypatch):
    from src.hooks import user_prompt_memory_handler

    oc, owner = _state(tmp_path, monkeypatch)
    project_dir = tmp_path / "gate-project"
    project_dir.mkdir()
    oc.spool(
        "earlier-session",
        {
            "ts": datetime.now(timezone.utc).isoformat(),
            "tool": "Bash",
            "input": json.dumps({"command": "alpha canary command"}),
            "project": "gate-project",
        },
    )

    stdout, _ = _invoke(
        user_prompt_memory_handler,
        {
            "session_id": "hook-session-e",
            "prompt": "alpha task",
            "cwd": str(project_dir),
        },
        monkeypatch,
    )
    context = json.loads(stdout)["hookSpecificOutput"]["additionalContext"]
    assert "alpha canary command" in context
    assert _names(oc, "hook-session-e", "recall-") == []
    assert owner.calls == []


def test_claude_md_documents_the_one_shot_gate_and_stop_waiver():
    claude_md = Path(__file__).resolve().parents[2] / "CLAUDE.md"
    text = claude_md.read_text(encoding="utf-8")
    assert "## Memory recall and save nudges" in text
    assert "The first Write/Edit/NotebookEdit attempt each prompt is denied" in text
    assert 'kv_set(key="skip:<session_id>", value="<reason>", ttl=86400)' in text
    assert "The edit denial is one-shot to prevent a hook deadlock" in text
    assert "Each\nsession-end attempt is blocked" in text
