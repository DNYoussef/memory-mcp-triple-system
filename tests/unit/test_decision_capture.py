"""Decision capture in the store handler (merge 2026-12-03, Keel F3).

main's PostToolUse hook wrote a decision observation, with its why, after a successful memory_store tagged
metadata type=decision. The owner is the only writer now, so handle_memory_store writes that row. These are the
retired hook-replay cases (T4a, T4b, T4c, the T10 halves) against the real handler and a real store.
"""

from types import SimpleNamespace

import pytest

from src.mcp.request_router import handle_memory_store
from src.stores.kv_store import KVStore
from tests.unit.v2_store import v2_service

META = {"who": "me", "when": "2026-12-03T00:00:00Z", "project": "p", "why": "chose X", "type": "decision"}


@pytest.fixture
def tool(tmp_path, monkeypatch):
    service = v2_service(tmp_path, monkeypatch)
    kv = KVStore(str(tmp_path / "obs.db"))
    yield SimpleNamespace(config={}, _ingestion_service=service, kv_store=kv)
    kv.close()


def _store(tool, text="we will ship the small version first", **meta):
    out = handle_memory_store({"text": text, "metadata": {**META, **meta}}, tool)
    return out, out["content"][0]["text"]


def _decisions(tool):
    return tool.kv_store.get_observations(obs_type="decision")


def test_decision_store_is_captured_with_why(tool):
    out, text = _store(tool)
    assert not out["isError"] and text.startswith("Stored memory: ")
    (row,) = _decisions(tool)
    assert row["why"] == "chose X" and row["project"] == "p" and row["tool_name"] == "memory_store"
    assert f"Chunks: {row['session_id']}" in text  # the row points at the note it came from
    assert text.count("\nDecision: captured") == 1


@pytest.mark.parametrize("kind", ["Decision", "DECISION"])
def test_type_value_is_case_insensitive(tool, kind):
    _store(tool, type=kind)
    assert len(_decisions(tool)) == 1


@pytest.mark.parametrize("meta", [{"type": "note"}, {"type": ""}, {"type": ["decision"]}])
def test_other_notes_are_not_captured(tool, meta):
    out, text = _store(tool, **meta)
    assert not out["isError"] and "Decision" not in text
    assert tool.kv_store.get_observations() == []


def test_repeat_adds_nothing(tool):
    _store(tool)
    out, text = _store(tool)
    assert "already stored" in text and "Decision" not in text
    assert len(_decisions(tool)) == 1


def test_two_decisions_with_the_same_opening_are_two_rows(tool):
    head = "x" * 400
    _store(tool, text=head + " first")
    _store(tool, text=head + " second")
    assert len(_decisions(tool)) == 2


def test_failed_store_captures_nothing(tool):
    out, text = _store(tool, text="")
    assert out["isError"] and tool.kv_store.get_observations() == []

    class Failing:
        def ingest(self, **kw):
            return {"success": False, "error": "boom"}

    tool._ingestion_service = Failing()
    out, text = _store(tool)
    assert out["isError"] and text.startswith("Storage failed: ")
    assert tool.kv_store.get_observations() == []


def test_secrets_and_private_spans_are_redacted(tool):
    secret = "sk-abcdefghijklmnopqrstuvwx"
    _store(tool, text=f"use token={secret} and <private>p1</private> then go", why=f"token={secret} <PRIVATE>p2</PRIVATE>")
    (row,) = _decisions(tool)
    for field in ("why", "content"):
        assert secret not in row[field] and "p1" not in row[field] and "p2" not in row[field]
        assert "[REDACTED]" in row[field]


def test_autofilled_why_is_not_the_decisions_why(tool):
    out = handle_memory_store({"text": "decide", "metadata": {"project": "p", "type": "decision"}}, tool)
    assert "Auto-filled: who, when, why" in out["content"][0]["text"]
    (row,) = _decisions(tool)
    assert row["why"] == "observation"


def test_capture_failure_is_reported_and_a_repeat_repairs_it(tool):
    real = tool.kv_store.store_observation
    tool.kv_store.store_observation = lambda obs: False  # how KVStore reports a failed write
    out, text = _store(tool)
    assert not out["isError"] and text.startswith("Stored memory: ")  # the note is stored either way
    assert "\nDecision capture failed (RuntimeError); repeat this call to retry" in text
    assert _decisions(tool) == []
    tool.kv_store.store_observation = real
    out, text = _store(tool)
    assert "already stored" in text and text.count("\nDecision: captured") == 1
    assert len(_decisions(tool)) == 1


def test_no_kv_store_is_reported_not_raised(tool):
    del tool.kv_store
    out, text = _store(tool)
    assert not out["isError"] and "\nDecision capture failed (AttributeError)" in text


def test_decision_line_comes_before_the_belief_lines(tool):
    belief = {"key": "t.x.causes_y", "claim": "x causes y", "value": True, "source_type": "inferred"}
    out, text = _store(tool, beliefs=[belief])
    assert text.index("\nDecision: captured") < text.index("\nBeliefs: recorded 1")
    assert out["beliefs_recorded"] == 1
