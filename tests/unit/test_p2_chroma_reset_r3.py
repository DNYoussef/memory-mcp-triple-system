"""Chroma reset, review round 3 (keel-chroma-audit-r2.md R2-F1, R2-F2; assayer-chroma-review-r2.md finding 2).

The rules pinned here: read() is the one retry authority for a vector read, so a read error that is not Chroma's
reader error is raised once, unchanged, through both public searches, and db_retry replays only the SQLite lock errors
it was written for; an indexer that a failed reopen left on a stopped backend is reopened before the next call's read,
so that call still has its one read retry, and when the reopen fails again the call is Uncertain (marked) without
reading and the pending journal is untouched; /tools/raptor_cluster reads Chroma off the event loop.
Each test was run RED on 3593286 first (laneC/work/chroma-r3/). Fixture embedders only; nothing is loaded.
"""
import asyncio
import sqlite3
import threading

import pytest
from chromadb.api.models.Collection import Collection
from chromadb.errors import InternalError

from src.indexing.vector_indexer import (
    READER_MARK,
    ChromaReaderBroken,
    VectorIndexer,
    db_retry,
)
from tests.unit.test_1c_r2 import (
    META,
    NOTES,
    env,  # noqa: F401  (fixture)
    make,  # noqa: F401  (fixture)
)
from tests.unit.test_p2_chroma_reset import broken  # noqa: F401  (fixture)

FLAKE = "Error creating hnsw segment reader: Nothing found on disk"


def failing_query(monkeypatch, errors):
    """Collection.query raises errors[i] on its i-th call (the last one from then on); returns the calls' backends."""
    calls = []

    def query(self, **kwargs):
        calls.append(self._client)
        raise errors[min(len(calls), len(errors)) - 1]

    monkeypatch.setattr(Collection, "query", query)
    return calls


# ---------------------------------------------------------------- R2-F1: read() is the one retry authority


@pytest.mark.parametrize("method", ["search_similar", "search"])
def test_an_unrelated_first_read_error_is_raised_once_and_unchanged(
    make, monkeypatch, method
):
    ix = make()._indexer
    monkeypatch.setattr(ix, "check_query", lambda v: None)
    error = InternalError("unrelated first read failure")
    calls = failing_query(monkeypatch, [error])
    with pytest.raises(InternalError) as caught:
        getattr(ix, method)([1.0, 0.0], top_k=1)
    assert caught.value is error
    assert len(calls) == 1, f"UNRELATED-READ-REPLAYED: {method} {len(calls)} attempts"


@pytest.mark.parametrize("method", ["search_similar", "search"])
def test_the_reader_error_gets_exactly_one_retry_through_the_public_searches(
    make, monkeypatch, method
):
    ix = make()._indexer
    monkeypatch.setattr(ix, "check_query", lambda v: None)
    calls = failing_query(monkeypatch, [InternalError(FLAKE)])
    with pytest.raises(ChromaReaderBroken, match=READER_MARK):
        getattr(ix, method)([1.0, 0.0], top_k=1)
    assert len(calls) == 2, f"READER-RETRY-COUNT: {method} {len(calls)} attempts"
    assert calls[0] is not calls[1]  # the retry ran on a fresh backend


def test_db_retry_replays_only_a_sqlite_lock_error():
    calls = []

    @db_retry
    def locked_twice():
        calls.append(1)
        if len(calls) < 3:
            raise sqlite3.OperationalError("database is locked")
        return "ok"

    assert locked_twice() == "ok" and len(calls) == 3
    calls.clear()
    error = InternalError("unrelated failure")

    @db_retry
    def unrelated():
        calls.append(1)
        raise error

    with pytest.raises(InternalError) as caught:
        unrelated()
    assert (
        caught.value is error and len(calls) == 1
    ), f"DB-RETRY-REPLAYED-UNRELATED: {len(calls)} attempts"


def test_a_lock_error_on_a_search_is_retried_by_one_decorator_only(make, monkeypatch):
    ix = make()._indexer
    monkeypatch.setattr(ix, "check_query", lambda v: None)
    calls = failing_query(
        monkeypatch,
        [InternalError("error returned from database: (code: 5) database is locked")],
    )
    with pytest.raises(InternalError, match="database is locked"):
        ix.search([1.0, 0.0], top_k=1)
    assert len(calls) == 3, f"STACKED-RETRY: {len(calls)} attempts"


# ---------------------------------------------------------------- R2-F2: a stale indexer is reopened first


@pytest.fixture
def opens(monkeypatch):
    """opens.fail: the numbers (1-based) of reset_connection calls in which every reopen (_open) raises OSError;
    opens.count: reset_connection calls so far."""
    state = type("Opens", (), {"fail": set(), "count": 0, "failing": False})()
    real_reset, real_open = VectorIndexer.reset_connection, VectorIndexer._open

    def reset_connection(self, *args, **kw):
        state.count += 1
        state.failing = state.count in state.fail
        try:
            return real_reset(self, *args, **kw)
        finally:
            state.failing = False

    def _open(self):
        if state.failing:
            raise OSError(f"planted reopen failure in reset {state.count}")
        return real_open(self)

    monkeypatch.setattr(VectorIndexer, "reset_connection", reset_connection)
    monkeypatch.setattr(VectorIndexer, "_open", _open)
    return state


def leave_stale(ix, opens):
    """A read whose retry fails too, and whose terminal reopen fails: ix is left on a stopped backend."""
    opens.fail = {opens.count + 2}

    def reader_error(col):
        raise InternalError(FLAKE)

    with pytest.raises(ChromaReaderBroken, match=READER_MARK):
        ix.read(reader_error)
    assert ix._replaced(ix.collection), "setup: the indexer is not stale"


def test_after_a_failed_terminal_reopen_the_next_read_has_its_full_retry(make, opens):
    ix = make()._indexer
    leave_stale(ix, opens)
    seen, stale = [], []

    def next_read(col):
        seen.append(col._client)
        stale.append(ix._replaced(col))
        if len(seen) == 1:
            raise InternalError(FLAKE)
        return col.get(include=["embeddings"])

    assert ix.read(next_read)["ids"] == []
    assert stale[0] is False, "NEXT-CALL-TOUCHED-STOPPED-BACKEND"
    assert (
        stale == [False, False] and seen[0] is not seen[1]
    ), f"NEXT-CALL-LOST-READ-RETRY: {len(seen)} attempts"


def test_a_stale_indexer_whose_reopen_fails_again_is_uncertain_without_reading(
    make, opens
):
    ix = make()._indexer
    leave_stale(ix, opens)
    opens.fail = {opens.count + 1}
    seen = []

    def next_read(col):
        seen.append(col._client)
        return col.get(include=["embeddings"])

    with pytest.raises(ChromaReaderBroken, match=READER_MARK):
        ix.read(next_read)
    assert seen == [], "READ-ON-A-STOPPED-BACKEND"
    assert (
        ix.read(next_read)["ids"] == [] and len(seen) == 1
    )  # the call after that opens its own backend
    assert not ix._replaced(ix.collection)


def test_refresh_left_stale_keeps_the_journal_until_a_call_reopens_and_settles(
    make, env, broken, opens, monkeypatch
):
    from src.stores import idem_v2

    svc = make()
    assert svc.ingest(NOTES[0], dict(META))["status"] == "stored"
    life, journal, real = (
        svc._lifecycle_manager,
        env / "lifecycle-v2" / "pending.json",
        idem_v2.IdemStore.refresh,
    )

    def refresh(
        self, *args, **kw
    ):  # journal on disk; every vector read fails and the terminal reopen fails
        broken.always = True
        opens.fail = {opens.count + 2}
        return real(self, *args, **kw)

    monkeypatch.setattr(idem_v2.IdemStore, "refresh", refresh)
    with pytest.raises(RuntimeError, match=READER_MARK):
        life.demote_stale_chunks(-1)
    assert journal.exists()
    monkeypatch.setattr(idem_v2.IdemStore, "refresh", real)
    broken.always = False
    opens.fail = {
        opens.count + 1
    }  # the next call's reopen fails too: Uncertain, journal untouched
    with pytest.raises(RuntimeError, match=READER_MARK):
        life.demote_stale_chunks(-1)
    assert journal.exists()
    life.demote_stale_chunks(-1)  # this call reopens, settles the journal first
    assert not journal.exists()
    again = svc.ingest(NOTES[0], dict(META))
    assert again["success"] and again["status"] == "already_stored", again


def test_a_store_left_stale_with_a_pending_journal_reopens_before_it_settles(
    make, env, broken, opens, monkeypatch
):
    from src.stores import idem_v2

    svc = make()
    assert svc.ingest(NOTES[0], dict(META))["status"] == "stored"
    life, journal, real = (
        svc._lifecycle_manager,
        env / "lifecycle-v2" / "pending.json",
        idem_v2.IdemStore.refresh,
    )

    def refresh(
        self, *args, **kw
    ):  # as above: the journal stays and the indexer is left on a stopped backend
        broken.always = True
        opens.fail = {opens.count + 2}
        return real(self, *args, **kw)

    monkeypatch.setattr(idem_v2.IdemStore, "refresh", refresh)
    with pytest.raises(RuntimeError, match=READER_MARK):
        life.demote_stale_chunks(-1)
    monkeypatch.setattr(idem_v2.IdemStore, "refresh", real)
    broken.always = False
    opens.fail = {
        opens.count + 1
    }  # the store's reopen fails too: Uncertain with the marker, journal untouched
    reply = svc.ingest(NOTES[0], dict(META))
    assert reply["status"] == "uncertain" and READER_MARK in reply["error"], reply
    assert journal.exists()
    again = svc.ingest(
        NOTES[0], dict(META)
    )  # this store reopens, settles the journal, then verifies
    assert again["success"] and again["status"] == "already_stored", again
    assert not journal.exists()


# ---------------------------------------------------------------- Assayer r2 finding 2: off the event loop


def test_raptor_cluster_reads_chroma_off_the_event_loop(monkeypatch):
    import src.mcp.http_server as hs

    threads = []

    def chroma_read(indexer, fn):
        threads.append(threading.get_ident())
        return {"documents": []}

    monkeypatch.setattr(hs, "get_indexer", lambda: object())
    monkeypatch.setattr(hs, "chroma_read", chroma_read)
    assert asyncio.run(hs.raptor_cluster()) == {"status": "no_chunks", "clusters": 0}
    assert threads and threads[0] != threading.get_ident(), "CHROMA-READ-ON-EVENT-LOOP"
