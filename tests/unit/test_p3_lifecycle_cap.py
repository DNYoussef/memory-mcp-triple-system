"""P3 lifecycle cap (owner 11-29, "Cap cleanup per store"): one memory_store does at most CAP chunks of demote work
and CAP of archive work, oldest first, so a backlog drains over later stores and no reply waits on all of it
(P3 run 2 row 13: one store demoted 371 chunks and passed the 120 s deadline). Red on c017f3b, green after.
Real Chroma, KV, graph and events in tmp_path; a deterministic fixture embedder stands in for the model.
Round 2 (Keel F1/F2, Assayer 1/2): a row that keeps failing does not starve the rows behind it; the work bound is
counted (attempted writes and read-backs, failures included), not timed; limit < 0, None stamps, missing
metadatas; a capped pass over v2 rows. Wall time is measured only by work/p3-lifecap/probe.py.
Round 3 (Keel r2 F1, Assayer r2): no expiry; rows that never failed go first, failed rows after them, least
recently failed first, so stores an hour apart still reach the tail; an uncapped pass retries and clears a
marked row; the record only holds current candidates.
"""
import json
import random
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.indexing import embedding_pipeline as ep
from src.indexing.vector_indexer import VectorIndexer
from src.memory.lifecycle_manager import MemoryLifecycleManager
from src.memory import stage_transitions as st
from src.memory.stage_transitions import _oldest_first
from src.services.graph_service import GraphService
from src.services.memory_ingestion_service import MemoryIngestionService
from src.stores import durable_ack
from src.stores.event_log import EventLog
from src.stores.kv_store import KVStore

CAP = 25  # the owner's number
WIDTH = 8
META = {
    "project": ["alpha"],
    "who": "unit:p3cap",
    "why": "lifecycle cap",
    "bead": "lane-p3cap",
}


class Embedder:
    def __init__(self):
        self.spec = {
            "model_id": "unit-fixture",
            "revision": "r1",
            "dimension": WIDTH,
            "dtype": "float32-le",
            "normalization": "none",
            "truncation": "none",
            "prompt_name": "document",
        }

    def encode(self, texts):
        return [[0.5] * WIDTH for _ in texts]


class Entities:
    def add_entities_to_graph(self, cid, text, graph):
        graph.add_entity_node("entity:p3cap", "PERSON", {"text": "Alice"})
        graph.add_relationship(cid, "entity:p3cap", "mentions")
        return {
            "entities_added": 1,
            "relationships_created": 1,
            "entity_types": ["PERSON"],
        }


@pytest.fixture
def svc(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "chroma"))
    monkeypatch.delenv("MEMORY_MCP_PROJECT", raising=False)
    monkeypatch.setattr(ep, "_shared", None)
    index, kv, embed = (
        VectorIndexer(str(tmp_path / "chroma")),
        KVStore(str(tmp_path / "agent_kv.db")),
        Embedder(),
    )
    s = MemoryIngestionService(
        embed,
        index,
        GraphService(str(tmp_path)),
        Entities(),
        None,
        MemoryLifecycleManager(index, kv, embed),
        EventLog(str(tmp_path / "events.db")),
        None,
        kv,
    )
    store(s, "The first note records the collection.")
    return s


def store(svc, text):
    reply = svc.ingest(text, dict(META))
    assert reply["success"] and reply["status"] == "stored", reply


def legacy(svc, n, stage):
    """n legacy rows; ids[0] is the oldest (by last_accessed_ts and demoted_at_ts). Added in shuffled order, so
    Chroma's get order is not the age order."""
    now = datetime.utcnow().timestamp()
    ids = [f"legacy-{i:03d}" for i in range(n)]
    rows = list(range(n))
    random.Random(7).shuffle(rows)
    old = {i: now - (100 + n - i) * 86400 for i in rows}
    svc._indexer.collection.add(
        ids=[ids[i] for i in rows],
        documents=[f"Legacy note {i}." for i in rows],
        embeddings=[[0.1 * (1 + i % 5)] * WIDTH for i in rows],
        metadatas=[
            {
                "stage": stage,
                "last_accessed_ts": old[i],
                "demoted_at_ts": old[i],
                "file_path": f"/legacy/{i}.md",
            }
            for i in rows
        ],
    )
    return ids


def demoted(svc, ids):
    got = svc._indexer.collection.get(ids=ids, include=["metadatas"])
    return sorted(
        i for i, m in zip(got["ids"], got["metadatas"]) if m["stage"] == "demoted"
    )


def archived(svc, ids):
    left = set(svc._indexer.collection.get(ids=ids)["ids"])
    return sorted(
        i
        for i in ids
        if i not in left and svc._kv_store.get(f"archived:{i}") is not None
    )


def test_each_store_demotes_the_cap_oldest_first_and_the_backlog_drains(svc):
    ids = legacy(svc, 2 * CAP + 10, "active")
    store(svc, "The second note.")
    assert demoted(svc, ids) == ids[:CAP]
    store(svc, "The third note.")
    assert demoted(svc, ids) == ids[: 2 * CAP]
    store(svc, "The fourth note.")
    assert demoted(svc, ids) == ids  # the tail is reached: nothing starves


def test_each_store_archives_the_cap_oldest_first_and_the_backlog_drains(svc):
    ids = legacy(svc, 2 * CAP + 10, "demoted")
    store(svc, "The second note.")
    assert archived(svc, ids) == ids[:CAP]
    store(svc, "The third note.")
    assert archived(svc, ids) == ids[: 2 * CAP]
    store(svc, "The fourth note.")
    assert archived(svc, ids) == ids


@pytest.mark.parametrize(
    "stage,operation,readback",
    [("active", "update", "update_problem"), ("demoted", "delete", "absent_problem")],
)
def test_store_work_is_capped_with_failed_work_counted(
    svc, monkeypatch, stage, operation, readback
):
    # Keel F2: count the work instead of timing it. 200 eligible rows; every third write raises.
    ids = legacy(svc, 200, stage)
    ours, writes, reads = set(ids), [], []
    real_op, real_rb = getattr(svc._indexer.collection, operation), getattr(
        durable_ack, readback
    )

    def op(**kw):
        hit = [i for i in kw["ids"] if i in ours]
        writes.extend(hit)
        if hit and len(writes) % 3 == 0:
            raise RuntimeError("planted row failure")
        return real_op(**kw)

    def rb(indexer, cids, *a, **k):
        reads.extend(i for i in cids if i in ours)
        return real_rb(indexer, cids, *a, **k)

    monkeypatch.setattr(svc._indexer.collection, operation, op)
    monkeypatch.setattr(durable_ack, readback, rb)
    store(svc, "The second note.")
    assert len(writes) == len(set(writes)) == CAP  # every attempt, the failed ones too
    assert len(reads) == CAP - CAP // 3  # one read-back per write that did not raise


@pytest.mark.parametrize(
    "stage,operation,inspect",
    [("active", "update", demoted), ("demoted", "delete", archived)],
)
def test_failed_oldest_batch_does_not_starve_writable_tail(
    svc, monkeypatch, stage, operation, inspect
):
    # Keel F1, copied from work/keel-lifecap-audit/ee8d7c0-backlog/tests/unit/test_failure_backlog.py (red on ee8d7c0)
    ids = legacy(svc, 26, stage)
    blocked = set(ids[:25])
    real = getattr(svc._indexer.collection, operation)
    calls = []

    def fail_oldest(**kwargs):
        calls.extend(kwargs["ids"])
        if blocked.intersection(kwargs["ids"]):
            raise RuntimeError("planted persistent row failure")
        return real(**kwargs)

    monkeypatch.setattr(svc._indexer.collection, operation, fail_oldest)
    store(svc, "A note after the first failed maintenance batch.")
    store(svc, "A note after the second failed maintenance batch.")
    assert calls.count(ids[-1]) == 1
    assert inspect(svc, ids) == [ids[-1]], "the writable tail starved"


def test_direct_calls_without_a_limit_keep_todays_whole_pass(svc):
    ids = legacy(svc, CAP + 5, "active")
    life = svc._lifecycle_manager
    assert life.demote_stale_chunks() == len(
        ids
    )  # the scheduler's call: unchanged, every stale chunk
    assert life.archive_demoted_chunks(-1) == len(ids)


def test_negative_limit_is_refused(svc):
    life = svc._lifecycle_manager
    with pytest.raises(ValueError):
        life.demote_stale_chunks(limit=-1)
    with pytest.raises(ValueError):
        life.archive_demoted_chunks(limit=-1)


def test_a_missing_or_none_stamp_orders_as_zero():
    assert _oldest_first(["c", "b", "a"], [{"t": 5.0}, {"t": None}, {}], "t", None) == [
        2,
        1,
        0,
    ]


def test_archive_tolerates_a_reply_without_metadatas():
    life = MemoryLifecycleManager(Mock(), Mock())
    life.vector_indexer.collection.get.return_value = {
        "ids": ["x1"],
        "documents": ["text"],
        "metadatas": None,
    }
    assert (
        life.archive_demoted_chunks(limit=CAP) == 1
    )  # metadatas None reads as {}; every mock call succeeds


def test_capped_passes_over_v2_rows_go_oldest_first(svc):
    # Assayer 2: the capped path through _v2_restage and _v2_transact
    texts = ["The first note records the collection."] + [
        f"Version two note number {i}." for i in range(CAP + 5)
    ]
    for text in texts[1:]:
        store(svc, text)
    col, life = svc._indexer.collection, svc._lifecycle_manager

    def by_age(stage, field):
        got = col.get(where={"stage": stage}, include=["metadatas"])
        return [
            i
            for _, i in sorted(
                (m[field], i) for i, m in zip(got["ids"], got["metadatas"])
            )
        ]

    active = by_age("active", "last_accessed_ts")
    assert len(active) == CAP + 6 and all(i.startswith("mc2:") for i in active)
    assert life.demote_stale_chunks(-1, limit=CAP) == CAP
    assert set(by_age("demoted", "demoted_at_ts")) == set(active[:CAP])
    assert by_age("active", "last_accessed_ts") == active[CAP:]
    longest = by_age("demoted", "demoted_at_ts")
    assert life.archive_demoted_chunks(-1, limit=10) == 10
    assert by_age("demoted", "demoted_at_ts") == longest[10:]
    assert col.get(ids=longest[:10])["ids"] == []
    assert all(
        json.loads(svc._kv_store.get(f"archived:{cid}"))["text"] in texts
        for cid in longest[:10]
    )


CASES = [
    ("active", "update", "demote_stale_chunks", demoted),
    ("demoted", "delete", "archive_demoted_chunks", archived),
]


def failing(svc, monkeypatch, operation, blocked):
    """Every `operation` call on a blocked id raises; returns the list of ids each call was made for."""
    col, calls = svc._indexer.collection, []
    real = getattr(col, operation)

    def call(**kw):
        calls.extend(kw["ids"])
        if blocked.intersection(kw["ids"]):
            raise RuntimeError("planted persistent row failure")
        return real(**kw)

    monkeypatch.setattr(col, operation, call)
    return calls


@pytest.mark.parametrize("stage,operation,method,inspect", CASES)
def test_stores_an_hour_apart_do_not_starve_the_tail(
    svc, monkeypatch, stage, operation, method, inspect
):
    # Keel r2 F1, ported from work/keel-lifecap-audit/r2/retry-checks/tests/unit/test_retry_audit.py (red on 36aa132):
    # the clock moves 3601 s between stores; raising=False because the fixed module needs no clock
    ids = legacy(svc, 26, stage)
    now = [100.0]
    monkeypatch.setattr(
        st, "time", SimpleNamespace(monotonic=lambda: now[0]), raising=False
    )
    calls = failing(svc, monkeypatch, operation, set(ids[:25]))
    for n in range(3):
        store(svc, f"Hourly maintenance note number {n}")
        now[0] += 3601
    assert calls.count(ids[-1]) == 1
    assert inspect(svc, ids) == [ids[-1]], "the writable tail starved"


@pytest.mark.parametrize("stage,operation,method,inspect", CASES)
def test_rows_that_keep_failing_are_retried_in_turn(
    svc, monkeypatch, stage, operation, method, inspect
):
    ids = legacy(svc, CAP + 5, stage)
    calls = failing(svc, monkeypatch, operation, set(ids))
    store(svc, "The second note.")
    assert calls == ids[:CAP]
    store(
        svc, "The third note."
    )  # the 5 never tried come first, then the failed, least recently failed first
    assert calls[CAP:] == ids[CAP:] + ids[: CAP - 5]


@pytest.mark.parametrize("stage,operation,method,inspect", CASES)
def test_an_uncapped_pass_retries_a_marked_row_and_clears_it(
    svc, monkeypatch, stage, operation, method, inspect
):
    ids = legacy(svc, 2, stage)
    life, col = svc._lifecycle_manager, svc._indexer.collection
    real = getattr(col, operation)
    failing(svc, monkeypatch, operation, set(ids))
    assert getattr(life, method)(limit=1) == 0
    assert life._lifecycle_failed == {(stage, ids[0]): None}
    monkeypatch.setattr(col, operation, real)
    assert (
        getattr(life, method)() == 2
    )  # the scheduler's pass: every candidate, the marked one included
    assert inspect(svc, ids) == ids and life._lifecycle_failed == {}


@pytest.mark.parametrize("stage,operation,method,inspect", CASES)
def test_the_record_holds_only_current_candidates(
    svc, monkeypatch, stage, operation, method, inspect
):
    ids = legacy(svc, CAP + 5, stage)
    life, col = svc._lifecycle_manager, svc._indexer.collection
    real_delete = col.delete
    failing(svc, monkeypatch, operation, set(ids))
    assert getattr(life, method)(limit=CAP) == 0
    assert set(life._lifecycle_failed) == {(stage, i) for i in ids[:CAP]}
    real_delete(ids=ids[:10])  # rows that left the candidate set some other way
    assert getattr(life, method)(limit=CAP) == 0
    left = set(col.get(ids=ids)["ids"])
    assert {i for s, i in life._lifecycle_failed} <= left and len(
        life._lifecycle_failed
    ) == len(left)
    real_delete(ids=ids)
    assert getattr(life, method)(limit=CAP) == 0
    assert life._lifecycle_failed == {}


@pytest.mark.parametrize(
    "method,stage",
    [("demote_stale_chunks", "active"), ("archive_demoted_chunks", "demoted")],
)
def test_the_record_is_only_touched_under_the_write_lock(
    svc, monkeypatch, method, stage
):
    # ported from Keel r2 test_retry_state_is_inside_write_lock, renamed to this round's record methods
    life = svc._lifecycle_manager
    lock, held, events = life._mutation_lock, [], []

    @contextmanager
    def observed():
        with lock:
            held.append(True)
            try:
                yield
            finally:
                held.pop()

    monkeypatch.setattr(life, "_mutation_lock", observed())
    for name in ("_failed_order", "_attempting", "_succeeded"):
        real = getattr(life, name)

        def wrapped(*a, _real=real, _name=name, **kw):
            assert held, "record touched outside the write lock"
            events.append(_name)
            return _real(*a, **kw)

        monkeypatch.setattr(life, name, wrapped)
    legacy(svc, 1, stage)
    assert getattr(life, method)(limit=1) == 1
    assert events == ["_failed_order", "_attempting", "_succeeded"]


@pytest.mark.parametrize("stage,operation,method,inspect", CASES)
def test_a_query_error_keeps_the_rotation(
    svc, monkeypatch, stage, operation, method, inspect
):
    # Keel r3 F3, ported from work/keel-lifecap-audit/r3/retry-checks/tests/unit/test_retry_audit_r3.py
    # ::test_query_error_preserves_rotation (archive red on d8879de): a failed candidate query must not prune the record
    ids = legacy(svc, 26, stage)
    col = svc._indexer.collection
    real_get = col.get
    calls, broken = failing(svc, monkeypatch, operation, set(ids[:25])), [False]

    def query(*a, **kw):
        if broken[0] and {"stage": stage} in (kw.get("where") or {}).get("$and", []):
            raise RuntimeError("planted transient query failure")
        return real_get(*a, **kw)

    monkeypatch.setattr(col, "get", query)
    for n in range(3):
        broken[0] = False
        store(svc, f"Query recovery successful pass {n}")
        broken[0] = True
        store(svc, f"Query recovery failed query {n}")
    assert calls.count(ids[-1]) == 1
    assert inspect(svc, ids) == [ids[-1]], "the writable tail starved"


@pytest.mark.parametrize("stage,operation,method,inspect", CASES)
def test_a_direct_call_with_a_query_error_returns_zero_and_keeps_the_record(
    svc, monkeypatch, stage, operation, method, inspect
):
    ids = legacy(svc, 2, stage)
    life, col = svc._lifecycle_manager, svc._indexer.collection
    failing(svc, monkeypatch, operation, set(ids))
    assert getattr(life, method)(limit=1) == 0
    marked = dict(life._lifecycle_failed)
    assert marked == {(stage, ids[0]): None}

    def broken(*a, **kw):
        raise RuntimeError("planted query failure")

    monkeypatch.setattr(col, "get", broken)
    assert (
        getattr(life, method)(limit=1) == 0
    )  # as before the cap: logged, nothing raised
    assert life._lifecycle_failed == marked
