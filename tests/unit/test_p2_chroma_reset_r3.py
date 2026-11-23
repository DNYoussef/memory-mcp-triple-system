"""Chroma reset, review round 3 (keel-chroma-audit-r2.md R2-F1, R2-F2; assayer-chroma-review-r2.md finding 2).

The rules pinned here: read() is the one retry authority for a vector read, so a read error that is not Chroma's
reader error is raised once, unchanged, through both public searches, and db_retry replays only the SQLite lock errors
it was written for; an indexer that a failed reopen left on a stopped backend is reopened before the next call's read,
so that call still has its one read retry, and when the reopen fails again the call is Uncertain (marked) without
reading and the pending journal is untouched; /tools/raptor_cluster reads Chroma off the event loop.
Each test was run RED on 3593286 first (laneC/work/chroma-r3/). Fixture embedders only; nothing is loaded.
"""
import sqlite3

import pytest
from chromadb.api.models.Collection import Collection
from chromadb.errors import InternalError

from src.indexing.vector_indexer import READER_MARK, ChromaReaderBroken, db_retry
from tests.unit.test_1c_r2 import env, make  # noqa: F401  (env and make are fixtures)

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
def test_an_unrelated_first_read_error_is_raised_once_and_unchanged(make, monkeypatch, method):
    ix = make()._indexer
    monkeypatch.setattr(ix, "check_query", lambda v: None)
    error = InternalError("unrelated first read failure")
    calls = failing_query(monkeypatch, [error])
    with pytest.raises(InternalError) as caught:
        getattr(ix, method)([1.0, 0.0], top_k=1)
    assert caught.value is error
    assert len(calls) == 1, f"UNRELATED-READ-REPLAYED: {method} {len(calls)} attempts"


@pytest.mark.parametrize("method", ["search_similar", "search"])
def test_the_reader_error_gets_exactly_one_retry_through_the_public_searches(make, monkeypatch, method):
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
    assert caught.value is error and len(calls) == 1, f"DB-RETRY-REPLAYED-UNRELATED: {len(calls)} attempts"


def test_a_lock_error_on_a_search_is_retried_by_one_decorator_only(make, monkeypatch):
    ix = make()._indexer
    monkeypatch.setattr(ix, "check_query", lambda v: None)
    calls = failing_query(monkeypatch, [InternalError("error returned from database: (code: 5) database is locked")])
    with pytest.raises(InternalError, match="database is locked"):
        ix.search([1.0, 0.0], top_k=1)
    assert len(calls) == 3, f"STACKED-RETRY: {len(calls)} attempts"
