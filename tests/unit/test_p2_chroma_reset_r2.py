"""Chroma reset, review round 2 (keel-chroma-audit-r1.md F1-F3, assayer-chroma-review-r1.md 1-4).

The rules pinned here: a reset never stops a backend under a writer in another thread (it waits on the folder's write
lock; a writer's own read re-enters it); no handle a write section keeps outlives a reset; two readers failing on one
backend stop it once; an indexer joins its folder only once its collection is bound; after a read fails on a fresh
backend too, that backend is released and the next call starts on another one; a read that went through a reset is
never replayed by db_retry; Chroma's recorded vector width is refused when unreadable or not positive.
Each test was run RED on 74de1f4 first (laneC/work/chroma-r2/). Fixture embedders only; nothing is loaded.
"""
import sqlite3
import threading

import pytest
from chromadb.api.models.Collection import Collection
from chromadb.config import System
from chromadb.errors import InternalError

from src.indexing.vector_indexer import VectorIndexer
from src.stores import durable_ack
from tests.unit.test_1c_r2 import (
    META,
    NOTES,
    Embedder,
    env,  # noqa: F401  (fixture)
    make,  # noqa: F401  (fixture)
)
from tests.unit.test_p2_chroma_reset import broken  # noqa: F401  (fixture)
from tests.unit.test_p2_legacy_migration import LEGACY, legacy_store

FLAKE = "Error creating hnsw segment reader: Nothing found on disk"
WAIT = 5


def watch_reset(monkeypatch, ix):
    """An event set when a reset of ix's folder is entered (before it takes any lock)."""
    reached, real = threading.Event(), ix.reset_connection

    def reset(*args, **kw):
        reached.set()
        return real(*args, **kw)

    monkeypatch.setattr(ix, "reset_connection", reset)
    return reached


def in_thread(fn):
    """Run fn in a thread; returns (thread, done event, result list, error list)."""
    done, out, errors = threading.Event(), [], []

    def run():
        try:
            out.append(fn())
        except BaseException as e:  # reported by the test, never swallowed
            errors.append(repr(e))
        finally:
            done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, done, out, errors


# ---------------------------------------------------------------- F1: a reset waits for writers


def test_a_search_reset_waits_for_a_writer_in_another_thread(
    make, env, broken, monkeypatch
):
    svc = make()
    assert svc.ingest(NOTES[0], dict(META))["status"] == "stored"
    ix = svc._indexer
    monkeypatch.setattr(ix, "check_query", lambda v: None)
    broken.backends.append(ix.client._server)
    reached = watch_reset(monkeypatch, ix)
    with svc._mutation_lock():
        thread, done, hits, errors = in_thread(
            lambda: ix.search_similar([0.5] * 8, top_k=1)
        )
        assert reached.wait(WAIT), "the search never reached its reset"
        crossed = done.wait(1.5)
    thread.join(WAIT)
    assert not crossed, "RESET-CROSSED-WRITER-LOCK"
    assert not errors and hits and hits[0][0]["id"].startswith("mc2:"), (errors, hits)


def test_a_reset_waits_for_an_indexer_write(make, env, broken, monkeypatch):
    """The indexer's own writes (index_chunks: the Obsidian sync) are inside the folder's write boundary too."""
    ix = make()._indexer
    other = VectorIndexer(str(env / "chroma"), collection_name="r2_other")
    other.collection.add(ids=["o1"], documents=["o"], embeddings=[[1.0, 0.0]])
    broken.backends.append(ix.client._server)
    seen = {}
    real = durable_ack.rows_problem

    def rows_problem(indexer, *args, **kw):  # runs after the add, inside the write
        if "thread" not in seen:
            seen["thread"] = in_thread(
                lambda: other.read(lambda c: c.get(include=["embeddings"]))
            )
            seen["crossed"] = seen["thread"][1].wait(1.5)
        return real(indexer, *args, **kw)

    monkeypatch.setattr(durable_ack, "rows_problem", rows_problem)
    monkeypatch.setattr(ix, "check_write", lambda embeddings: None)
    ix.index_chunks(
        [{"id": "w1", "text": "written", "metadata": {"stage": "active"}}], [[0.5] * 8]
    )
    thread, done, out, errors = seen["thread"]
    thread.join(WAIT)
    assert not seen["crossed"], "RESET-CROSSED-INDEXER-WRITE"
    assert not errors and out[0]["ids"] == ["o1"], (errors, out)
    assert ix.collection.get(ids=["w1"])["ids"] == ["w1"]


def test_a_reader_waits_for_a_migration_then_reads_the_published_generation(
    make, env, broken, monkeypatch
):
    """Keel r1's interleaving: a reader thread hits the error while the migration holds the write lock. It must wait
    (not stop the backend the migration writes through), and then read the published generation on a fresh one.
    """
    legacy_store(env)
    svc = make()
    ix = svc._indexer
    reached, seen = watch_reset(monkeypatch, ix), {}

    def checkpoint(step):
        if step == "migration:collection":
            broken.backends.append(ix.client._server)
            seen["thread"] = in_thread(
                lambda: ix.read(lambda c: c.get(include=["embeddings"]))
            )
            seen["reached"] = reached.wait(WAIT)
            seen["crossed"] = seen["thread"][1].wait(1.5)

    monkeypatch.setattr(svc, "_idem_checkpoint", checkpoint)
    reply = svc._idem_migrate("g2", Embedder("unit-fixture-2", width=5, value=0.25))
    assert reply["success"] and reply["rows"] == 3, reply
    thread, done, out, errors = seen["thread"]
    thread.join(WAIT)
    assert seen["reached"] and not seen["crossed"], "RESET-CROSSED-MIGRATION"
    assert not errors, errors
    assert sorted(out[0]["ids"]) == LEGACY["ids"] and all(
        len(v) == 5 for v in out[0]["embeddings"]
    )
    assert ix.collection_name == "memory_chunks_g2"


def test_a_writers_own_reset_mid_migration_leaves_no_stale_target(
    make, env, broken, monkeypatch
):
    """A read in the migrating thread resets (the lock re-enters); publication must use a handle on the new backend."""
    legacy_store(env)
    svc = make()
    ix = svc._indexer

    def checkpoint(step):
        if step == "migration:collection":
            broken.backends.append(ix.client._server)
            assert len(ix.read(lambda c: c.get(include=["embeddings"]))["ids"]) == 3

    monkeypatch.setattr(svc, "_idem_checkpoint", checkpoint)
    reply = svc._idem_migrate("g2", Embedder("unit-fixture-2", width=5, value=0.25))
    assert reply["success"] and reply["rows"] == 3, reply
    got = ix.read(lambda c: c.get(include=["embeddings"]))
    assert (
        ix.collection_name == "memory_chunks_g2" and sorted(got["ids"]) == LEGACY["ids"]
    )
    assert ix.collection.metadata["generation"] == "g2"


def test_two_readers_failing_on_one_backend_stop_it_once(make, monkeypatch):
    ix = make()._indexer
    first = ix.client._server
    stops, real_stop = [], System.stop

    def stop(self):
        stops.append(self)
        return real_stop(self)

    monkeypatch.setattr(System, "stop", stop)
    gate, retried = threading.Barrier(2, timeout=WAIT), threading.Barrier(
        2, timeout=WAIT
    )
    attempts = threading.local()

    def fn(col):
        attempts.n = getattr(attempts, "n", 0) + 1
        if attempts.n == 1:
            gate.wait()  # both readers fail on the same backend before either resets
            raise InternalError(FLAKE)
        retried.wait()  # both retries are running before either returns
        return col._client

    readers = [in_thread(lambda: ix.read(fn)) for _ in range(2)]
    for thread, *_ in readers:
        thread.join(WAIT)
    errors = [e for *_, errs in readers for e in errs]
    assert not errors, errors
    servers = [out[0] for _, _, out, _ in readers]
    assert len(stops) == 1, f"BACKEND-STOPPED-{len(stops)}-TIMES"
    assert servers[0] is servers[1] is ix.client._server and servers[0] is not first
    assert hasattr(servers[0], "bindings"), "A-READER-STOPPED-THE-OTHERS-FRESH-BACKEND"


def test_an_indexer_joins_its_folder_only_once_its_collection_is_bound(
    env, monkeypatch
):
    """Assayer r1 #2: a reset during another indexer's construction must neither fail on its unbound collection nor
    leave it on the stopped backend."""
    first = VectorIndexer(str(env / "chroma"))
    seen, real = {}, VectorIndexer.create_collection

    def create_collection(self, *args, **kw):
        if self.collection_name == "r2_late" and "thread" not in seen:
            seen["thread"] = in_thread(first.reset_connection)
            seen["crossed"] = seen["thread"][1].wait(1.5)
        return real(self, *args, **kw)

    monkeypatch.setattr(VectorIndexer, "create_collection", create_collection)
    late = VectorIndexer(str(env / "chroma"), collection_name="r2_late")
    thread, done, out, errors = seen["thread"]
    thread.join(WAIT)
    assert not seen["crossed"], "RESET-CROSSED-CONSTRUCTION"
    assert not errors, errors
    assert late.collection._client is first.collection._client is first.client._server
    assert late.collection.name == "r2_late" and hasattr(
        late.client._server, "bindings"
    )


# ---------------------------------------------------------------- F2: the failed backend is released


def test_after_a_failed_fresh_read_the_failed_backends_are_released(make, env, broken):
    svc = make()
    assert svc.ingest(NOTES[0], dict(META))["status"] == "stored"
    broken.always = True
    reply = svc.ingest(NOTES[0], dict(META))
    assert (
        reply["status"] == "uncertain" and "CHROMA-READER-BROKEN" in reply["error"]
    ), reply
    assert "restart" not in reply["error"], reply
    failed = list(broken.seen)
    assert len({id(b) for b in failed}) == 2
    assert not any(hasattr(b, "bindings") for b in failed), "FAILED-BACKEND-KEPT"
    assert all(svc._indexer.client._server is not b for b in failed)


# ---------------------------------------------------------------- F3: one retry authority


def test_a_read_that_went_through_a_reset_is_not_replayed_by_db_retry(
    make, monkeypatch
):
    """Keel r1 F3 (work/keel-chroma-audit-r1/product/tests/unit/test_audit_retry.py), through the public search."""
    index = make()._indexer
    monkeypatch.setattr(index, "check_query", lambda v: None)
    calls = []

    def query(self, **kwargs):
        calls.append(self._client)
        if len(calls) % 2:
            raise InternalError(FLAKE)
        raise InternalError("unrelated second failure")

    monkeypatch.setattr(Collection, "query", query)
    with pytest.raises(InternalError, match="unrelated second failure"):
        index.search_similar([1.0, 0.0], top_k=1)
    assert len(calls) == 2, f"OUTER-RETRY-REPLAYED-READ: {len(calls)} attempts"
    calls.clear()
    with pytest.raises(InternalError, match="unrelated second failure"):
        index.search([1.0, 0.0], top_k=1)
    assert len(calls) == 2, f"OUTER-RETRY-REPLAYED-READ: {len(calls)} attempts"


# ---------------------------------------------------------------- Assayer 4: the recorded width


def test_recorded_width_refuses_an_unreadable_database_and_a_width_that_is_not_positive(
    tmp_path,
):
    bad = tmp_path / "not-sqlite.sqlite3"
    bad.write_bytes(b"this is not a database" * 64)
    with pytest.raises(ValueError, match="cannot read"):
        durable_ack.collection_dimension(bad, "memory_chunks")
    db = tmp_path / "chroma.sqlite3"
    con = sqlite3.connect(db)
    with con:
        con.execute("CREATE TABLE collections (name TEXT, dimension INTEGER)")
        con.executemany(
            "INSERT INTO collections VALUES (?, ?)",
            [("zero", 0), ("minus", -3), ("ok", 384), ("none", None)],
        )
    con.close()
    for name in ("zero", "minus"):
        with pytest.raises(ValueError, match="not a positive"):
            durable_ack.collection_dimension(db, name)
    assert durable_ack.collection_dimension(db, "ok") == 384
    assert durable_ack.collection_dimension(db, "none") is None
    assert durable_ack.collection_dimension(db, "absent") is None


def test_a_legacy_store_with_a_recorded_width_that_is_not_positive_is_uncertain(
    make, env
):
    from src.stores import idem_v2

    legacy_store(env)
    svc = make()
    con = sqlite3.connect(env / "chroma" / "chroma.sqlite3")
    with con:
        con.execute("UPDATE collections SET dimension=0 WHERE name='memory_chunks'")
    con.close()
    with pytest.raises(idem_v2.Uncertain, match="not a positive integer"):
        svc._store().legacy_manifest()
