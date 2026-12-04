"""Decision capture in the store handler (merge 2026-12-03, Keel F3).

main's PostToolUse hook wrote a decision observation, with its why, after a successful memory_store tagged
metadata type=decision. The owner is the only writer now, so handle_memory_store writes that row. These are the
retired hook-replay cases (T4a, T4b, T4c, the T10 halves) against the real handler and a real store.
"""

import sqlite3
from types import SimpleNamespace

import pytest

from src.mcp.request_router import handle_memory_store
from src.stores.kv_store import KVStore
from tests.unit.v2_store import v2_service

META = {
    "who": "me",
    "when": "2026-12-03T00:00:00Z",
    "project": "p",
    "why": "chose X",
    "type": "decision",
}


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
    assert (
        row["why"] == "chose X"
        and row["project"] == "p"
        and row["tool_name"] == "memory_store"
    )
    assert (
        f"Chunks: {row['session_id']}" in text
    )  # the row points at the note it came from
    assert text.count("\nDecision: captured") == 1


@pytest.mark.parametrize("kind", ["Decision", "DECISION"])
def test_type_value_is_case_insensitive(tool, kind):
    _store(tool, type=kind)
    assert len(_decisions(tool)) == 1


@pytest.mark.parametrize(
    "meta", [{"type": "note"}, {"type": ""}, {"type": ["decision"]}]
)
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
    _store(
        tool,
        text=f"use token={secret} and <private>p1</private> then go",
        why=f"token={secret} <PRIVATE>p2</PRIVATE>",
    )
    (row,) = _decisions(tool)
    for field in ("why", "content"):
        assert (
            secret not in row[field]
            and "p1" not in row[field]
            and "p2" not in row[field]
        )
        assert "[REDACTED]" in row[field]


def test_autofilled_why_is_not_the_decisions_why(tool):
    out = handle_memory_store(
        {"text": "decide", "metadata": {"project": "p", "type": "decision"}}, tool
    )
    assert "Auto-filled: who, when, why" in out["content"][0]["text"]
    (row,) = _decisions(tool)
    assert row["why"] == "observation"


def test_capture_failure_is_reported_and_a_repeat_repairs_it(tool):
    real = tool.kv_store.add_observation

    def broken(obs):
        raise sqlite3.OperationalError("disk I/O error")

    tool.kv_store.add_observation = broken
    out, text = _store(tool)
    assert not out["isError"] and text.startswith(
        "Stored memory: "
    )  # the note is stored either way
    assert (
        "\nDecision capture failed (OperationalError); repeat this call to retry"
        in text
    )
    assert _decisions(tool) == []
    tool.kv_store.add_observation = real
    out, text = _store(tool)
    # Keel r4 F9: a repair must not say that nothing changed
    assert (
        "\nStatus: note already stored and verified\n" in text
        and "nothing changed" not in text
    )
    assert (
        text.count(
            "\nDecision: captured (the observation was missing and is written now)"
        )
        == 1
    )
    assert len(_decisions(tool)) == 1
    out, text = _store(
        tool
    )  # and the repeat after the repair is an ordinary repeat again
    assert "nothing changed" in text and "Decision" not in text


def test_repeat_with_reordered_or_extra_arguments_adds_nothing(tool):
    """Keel r4 F7: the row's identity is the note, not how the call was written."""
    text = "we will ship the small version first"
    handle_memory_store({"text": text, "metadata": dict(META)}, tool)
    (first,) = _decisions(tool)
    assert first["observation_id"] == f"decision:{first['session_id']}"
    handle_memory_store({"metadata": dict(META), "text": text}, tool)
    handle_memory_store({"text": text, "metadata": dict(META), "detail": "full"}, tool)
    assert _decisions(tool) == [first]  # one row, and the original row is not replaced


def test_every_persisted_field_is_redacted(tool):
    """Keel r4 F6: the project label, a structured why and the argument keys, not only text and a string why."""
    import json

    canary = "sk-abcdefghijklmnopqrstuvwx"
    meta = {
        **META,
        "project": "proj <private>pp1</private>",
        "why": {"password": "hunter2canary", "note": "kept"},
    }
    out = handle_memory_store(
        {"text": "plain decision text", "metadata": meta, f"api_key={canary}": 1}, tool
    )
    assert not out["isError"] and "\nDecision: captured" in out["content"][0]["text"]
    (row,) = tool.kv_store.get_observations()
    blob = json.dumps(row)
    for leak in ("pp1", "hunter2canary", canary):
        assert leak not in blob
    assert (
        "kept" in row["why"]
        and "[REDACTED]" in row["why"]
        and "[REDACTED]" in row["project"]
    )


def test_add_observation_inserts_once_and_says_which(tmp_path):
    from src.models.observation_types import Observation

    kv = KVStore(str(tmp_path / "o.db"))
    first = Observation(
        observation_id="decision:n1", session_id="n1", content="first"
    ).to_dict()
    second = {**first, "content": "second"}
    assert kv.add_observation(first) is True and kv.add_observation(second) is False
    assert [r["content"] for r in kv.get_observations()] == ["first"]
    assert kv.store_observation(
        second
    )  # store_observation still replaces, as its other caller expects
    assert [r["content"] for r in kv.get_observations()] == ["second"]
    kv.close()


def test_repeat_never_claims_a_write_it_did_not_make(tool):
    """Keel r5 F9: the insert itself says whether a row was written; a failing read cannot turn a repeat into a
    claimed repair."""
    _store(tool)
    (first,) = _decisions(tool)
    real = tool.kv_store.get_observations
    tool.kv_store.get_observations = (
        lambda **kw: []
    )  # how KVStore reports a failed read
    out, text = _store(tool)
    tool.kv_store.get_observations = real
    assert "nothing changed" in text and "Decision" not in text
    assert _decisions(tool) == [first]


def test_long_project_labels_keep_their_whole_text(tool):
    """Keel r5 F8: the 200-character cut is for previews, never for a label that is matched exactly."""
    a, b = "p" * 250 + "-one", "p" * 250 + "-two"
    _store(tool, project=a)
    _store(tool, text="another decision entirely", project=[b, "short"])
    find = lambda p: tool.kv_store.get_observations(  # noqa: E731
        project=p, obs_type="decision"
    )
    (one,), (two,) = find(a), find(b)
    assert one != two and find("short") == [two] and find("p" * 200) == []


def test_projects_that_are_not_a_list_match_nothing_and_break_nothing(tmp_path):
    """Keel r5 F10: metadata.projects is read as membership only when it is an array."""
    from src.models.observation_types import Observation

    kv = KVStore(str(tmp_path / "o.db"))
    odd = {"scalar": "beta", "encoded": '["beta"]', "object": {"beta": 1}, "number": 7}
    for name, value in odd.items():
        row = Observation(
            observation_id=name,
            session_id="s",
            project="x",
            metadata={"projects": value},
        )
        kv.store_observation(row.to_dict())
    good = Observation(
        observation_id="good",
        session_id="s",
        project="x",
        metadata={"projects": ["beta", 7]},
    )
    kv.store_observation(good.to_dict())
    assert [r["observation_id"] for r in kv.get_observations(project="beta")] == [
        "good"
    ]
    assert (
        len(kv.get_observations(project="x")) == 5
        and kv.get_observations(project="7") == []
    )
    kv.close()


def test_project_filter_survives_rows_with_bad_metadata(tmp_path):
    """The membership test reads metadata as JSON; a row whose metadata is not JSON must not break the query."""
    from src.models.observation_types import Observation

    kv = KVStore(str(tmp_path / "o.db"))
    kv.store_observation(
        Observation(observation_id="bad", session_id="s", project="beta").to_dict()
    )
    kv.store_observation(
        Observation(
            observation_id="good",
            session_id="s",
            project="beta",
            metadata={"projects": ["beta", "gamma"]},
        ).to_dict()
    )
    with kv._transaction() as cursor:
        cursor.execute(
            "UPDATE observations SET metadata = 'not json' WHERE observation_id = 'bad'"
        )
    # the bad row is not in gamma, so it is never decoded; without the json_valid guard the whole query fails
    assert [r["observation_id"] for r in kv.get_observations(project="gamma")] == [
        "good"
    ]
    kv.close()


def test_multi_project_decision_is_found_under_each_project(tool):
    """Keel r4 F8: one row, found under each of its projects by exact membership; a comma is not a separator."""
    _store(tool, project=["beta", "gamma"])
    _store(tool, text="another decision entirely", project="alpha,beta")
    find = lambda p: tool.kv_store.get_observations(  # noqa: E731
        project=p, obs_type="decision"
    )
    (multi,) = find("gamma")
    assert find("beta") == [multi] and multi["metadata"]["projects"] == [
        "beta",
        "gamma",
    ]
    (literal,) = find("alpha,beta")
    assert literal != multi and find("alpha") == [] and find("beta,gamma") == []
    assert len(_decisions(tool)) == 2


def test_no_kv_store_is_reported_not_raised(tool):
    del tool.kv_store
    out, text = _store(tool)
    assert not out["isError"] and "\nDecision capture failed (AttributeError)" in text


def test_decision_line_comes_before_the_belief_lines(tool):
    belief = {
        "key": "t.x.causes_y",
        "claim": "x causes y",
        "value": True,
        "source_type": "inferred",
    }
    out, text = _store(tool, beliefs=[belief])
    assert text.index("\nDecision: captured") < text.index("\nBeliefs: recorded 1")
    assert out["beliefs_recorded"] == 1


def test_insert_that_leaves_no_row_is_a_failure(tool):
    tool.kv_store.add_observation = lambda obs: True
    out, text = _store(tool)
    assert (
        not out["isError"]
        and "\nDecision capture failed (RuntimeError); repeat this call to retry"
        in text
    )


@pytest.mark.parametrize(
    "item, label",
    [({"a": 1}, '{"a":1}'), (["beta"], '["beta"]'), ({}, "{}"), ([], "[]")],
)
def test_nested_items_are_not_project_labels(tmp_path, item, label):
    """Keel r6 F10: SQLite shows a nested list or object as JSON text, so only a text item counts as a label.
    A label that merely looks like JSON is still a label."""
    from src.models.observation_types import Observation

    kv = KVStore(str(tmp_path / "o.db"))
    for name, projects in (("good", [label]), ("bad", [item])):
        row = Observation(
            observation_id=name,
            session_id="s",
            project="other",
            metadata={"projects": projects},
        )
        assert kv.add_observation(row.to_dict())
    assert [r["observation_id"] for r in kv.get_observations(project=label)] == ["good"]
    kv.close()


def test_add_observation_raises_on_any_other_constraint(tmp_path):
    """Keel r6 F11: False means this id is already there, and nothing else."""
    from src.models.observation_types import Observation

    kv = KVStore(str(tmp_path / "o.db"))
    row = Observation(observation_id="n", session_id="s").to_dict()
    with pytest.raises(sqlite3.IntegrityError):
        kv.add_observation({**row, "content": None})
    assert kv.get_observations() == []
    kv.close()


def test_repair_whose_readback_fails_does_not_say_nothing_changed(tool):
    """Keel r6 F9: the row was written, the check after it failed; the reply must not say nothing changed."""
    real_add, real_get = tool.kv_store.add_observation, tool.kv_store.get_observations

    def broken(obs):
        raise sqlite3.OperationalError("disk I/O error")

    tool.kv_store.add_observation = broken
    _store(tool)
    tool.kv_store.add_observation = real_add
    tool.kv_store.get_observations = (
        lambda **kw: []
    )  # how KVStore reports a failed read
    out, text = _store(tool)
    tool.kv_store.get_observations = real_get
    assert len(_decisions(tool)) == 1 and not out["isError"]
    assert (
        "\nStatus: note already stored and verified\n" in text
        and "nothing changed" not in text
    )
    assert "\nDecision capture failed (RuntimeError); repeat this call to retry" in text
    out, text = _store(
        tool
    )  # the retry the reply asks for finds the row and is an ordinary repeat
    assert "nothing changed" in text and "Decision" not in text


def test_repeat_whose_insert_fails_is_scoped_to_the_note(tool):
    _store(tool)

    def broken(obs):
        raise sqlite3.OperationalError("disk I/O error")

    tool.kv_store.add_observation = broken
    out, text = _store(tool)
    assert (
        "\nStatus: note already stored and verified\n" in text
        and "nothing changed" not in text
    )
    assert (
        "\nDecision capture failed (OperationalError); repeat this call to retry"
        in text
    )


@pytest.mark.parametrize("kind", ["decision", "note"])
def test_repeat_that_records_a_belief_does_not_say_nothing_changed(
    tool, monkeypatch, kind
):
    """Keel r7 F12: the first call stored the note and failed its belief; the repeat writes the belief."""
    from src.belief_web.belief_store import BeliefStore

    belief = {
        "key": "t.x.causes_y",
        "claim": "x causes y",
        "value": True,
        "source_type": "inferred",
    }
    real = BeliefStore._insert_assertion

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(BeliefStore, "_insert_assertion", broken)
    out, text = _store(tool, type=kind, beliefs=[belief])
    assert (
        not out["isError"]
        and out["beliefs_recorded"] == 0
        and "\nBelief errors: " in text
    )
    monkeypatch.setattr(BeliefStore, "_insert_assertion", real)
    out, text = _store(tool, type=kind, beliefs=[belief])
    assert out["beliefs_recorded"] == 1 and "\nBeliefs: recorded 1" in text
    assert (
        "\nStatus: note already stored and verified\n" in text
        and "nothing changed" not in text
    )
    out, text = _store(
        tool, type=kind, beliefs=[belief]
    )  # now everything is in: an ordinary repeat
    assert (
        "\nStatus: already stored (verified, nothing changed)\n" in text
        and "(1 already recorded)" in text
    )


def test_repeat_whose_belief_fails_again_does_not_say_nothing_changed(
    tool, monkeypatch
):
    from src.belief_web.belief_store import BeliefStore

    belief = {
        "key": "t.x.causes_y",
        "claim": "x causes y",
        "value": True,
        "source_type": "inferred",
    }

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(BeliefStore, "_insert_assertion", broken)
    _store(tool, type="note", beliefs=[belief])  # the note is stored, its belief is not
    out, text = _store(tool, type="note", beliefs=[belief])
    assert (
        not out["isError"]
        and out["beliefs_recorded"] == 0
        and "\nBelief errors: " in text
    )
    assert (
        "\nStatus: note already stored and verified\n" in text
        and "nothing changed" not in text
    )
