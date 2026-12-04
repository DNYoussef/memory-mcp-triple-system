"""Chroma reset-connection fix (David 2026-11-22 18:45; laneC/work/p2/PHASE2-REPORT.md "Chroma flake lane").

Measured on chromadb 1.3.0: the reader error ("Error creating hnsw segment reader: Nothing found on disk") stays for
the life of the backend that raised it, and a NEW backend on the same folder reads the data. The fixture below models
exactly that: every read of stored vectors (a get that includes embeddings, or a query) fails while it goes through a
broken backend. Product reads must reset the connection and retry once; if the fresh backend fails too, the answer is
Uncertain carrying READER_MARK; any other error is never retried. Each test was run RED on 5f8cf04 first.
A fixture embedder and entity service stand in for the models; nothing is loaded.
"""
import json
import subprocess
import sys

import pytest
from chromadb.api.models.Collection import Collection
from chromadb.errors import InternalError

from src.indexing.vector_indexer import VectorIndexer
from tests.unit.test_1c_r2 import (
    META,
    NOTES,
    env,  # noqa: F401  (fixture)
    make,  # noqa: F401  (fixture)
)

FLAKE = "Error executing plan: Internal error: Error creating hnsw segment reader: Nothing found on disk"
MARK = "CHROMA-READER-BROKEN"


@pytest.fixture
def broken(monkeypatch):
    """broken.backends: Chroma backends (a client's _server, a collection's _client) whose vector reads fail; broken.always: every
    backend fails; broken.error: the exception raised (Chroma's reader error unless a test changes it); broken.seen:
    the backend of every vector read, in order."""
    state = type(
        "Broken",
        (),
        {"backends": [], "always": False, "error": None, "reads": 0, "seen": []},
    )()
    real_get, real_query = Collection.get, Collection.query

    def failing(col):
        state.seen.append(col._client)
        return state.always or any(col._client is b for b in state.backends)

    def get(self, *args, **kw):
        if "embeddings" in (kw.get("include") or []):
            state.reads += 1
            if failing(self):
                raise state.error or InternalError(FLAKE)
        return real_get(self, *args, **kw)

    def query(self, *args, **kw):
        state.reads += 1
        if failing(self):
            raise state.error or InternalError(FLAKE)
        return real_query(self, *args, **kw)

    monkeypatch.setattr(Collection, "get", get)
    monkeypatch.setattr(Collection, "query", query)
    return state


def test_repeat_store_reads_through_one_reset(make, env, broken):
    svc = make()
    assert svc.ingest(NOTES[0], dict(META))["status"] == "stored"
    old = svc._indexer.client
    broken.backends.append(old._server)  # this backend is now broken, as measured
    again = svc.ingest(NOTES[0], dict(META))
    assert again["success"] and again["status"] == "already_stored", again
    assert svc._indexer.client is not old  # the connection was replaced


def test_reader_error_on_the_fresh_connection_too_is_uncertain_with_the_marker(
    make, env, broken
):
    svc = make()
    assert svc.ingest(NOTES[0], dict(META))["status"] == "stored"
    broken.always = True
    again = svc.ingest(NOTES[0], dict(META))
    assert again["success"] is False and again["status"] == "uncertain", again
    assert MARK in again["error"], again
    assert not (
        env / "lifecycle-v2" / "pending.json"
    ).exists()  # a repeat writes nothing


def test_after_an_uncertain_answer_the_next_call_opens_its_own_fresh_connection(
    make, env, broken
):
    """David 2026-11-22 ~19:00: no restart; the next call that needs the read starts again with a fresh connection,
    so no broken backend may stay cached in the worker."""
    svc = make()
    assert svc.ingest(NOTES[0], dict(META))["status"] == "stored"
    broken.always = True
    assert svc.ingest(NOTES[0], dict(META))["status"] == "uncertain"
    failed, broken.always = list(broken.seen), False
    broken.backends.extend(
        failed
    )  # the backends the failed call read through stay broken, as measured
    again = svc.ingest(NOTES[0], dict(META))
    assert again["success"] and again["status"] == "already_stored", again
    # round 2 (Keel F2): the next call's FIRST vector read is already on a backend none of the failed reads used
    first = broken.seen[len(failed)]
    assert all(first is not b for b in failed), "NEXT-CALL-STARTED-ON-A-FAILED-BACKEND"


def test_any_other_error_is_never_retried(make, env, broken):
    svc = make()
    assert svc.ingest(NOTES[0], dict(META))["status"] == "stored"
    old = svc._indexer.client
    broken.always, broken.error, broken.reads = (
        True,
        InternalError("Error executing plan: something else"),
        0,
    )
    again = svc.ingest(NOTES[0], dict(META))
    assert again["status"] == "uncertain" and MARK not in again["error"], again
    assert broken.reads == 1 and svc._indexer.client is old  # one read, no reset


def test_consolidation_reads_through_one_reset(make, env, broken):
    svc = make()
    for note in NOTES:
        assert svc.ingest(note, dict(META))["status"] == "stored"
    broken.backends.append(svc._indexer.client._server)
    assert isinstance(svc._lifecycle_manager.consolidate_similar(0.99), int)


def test_vector_search_reads_through_one_reset(make, env, broken, monkeypatch):
    svc = make()
    assert svc.ingest(NOTES[0], dict(META))["status"] == "stored"
    index = svc._indexer
    vec = list(svc._embedder.encode([NOTES[0]])[0])
    monkeypatch.setattr(
        index, "check_query", lambda v: None
    )  # fixture vectors carry no model provenance
    broken.backends.append(index.client._server)
    hits = index.search_similar(vec, top_k=1)
    assert hits and hits[0]["id"].startswith("mc2:"), hits


def test_after_a_reset_every_indexer_uses_the_new_backend_and_the_next_write_is_on_disk(
    make, env, broken
):
    svc = make()
    other = VectorIndexer(
        str(env / "chroma")
    )  # a second indexer on the same folder (as in tests and tools)
    assert svc.ingest(NOTES[0], dict(META))["status"] == "stored"
    old = svc._indexer.client._server
    broken.backends.append(old)
    assert svc.ingest(NOTES[0], dict(META))["status"] == "already_stored"
    assert (
        svc._indexer.client._server is not old
        and other.client._server is svc._indexer.client._server
    )
    assert svc._lifecycle_manager.vector_indexer is svc._indexer
    second = svc.ingest(NOTES[1], dict(META))
    assert second["status"] == "stored", second
    assert other.collection.get(ids=second["chunk_ids"])["ids"] == second["chunk_ids"]
    # a fresh process reads the new row and its vector from disk
    code = (
        "import json, sys, chromadb; from chromadb.config import Settings; "
        "c = chromadb.PersistentClient(path=sys.argv[1], settings=Settings(anonymized_telemetry=False)); "
        "m = json.load(open(sys.argv[2]))['collection']; "
        "g = c.get_collection(m).get(ids=json.loads(sys.argv[3]), include=['embeddings']); "
        "print(json.dumps([g['ids'], [len(v) for v in g['embeddings']]]))"
    )
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            str(env / "chroma"),
            str(env / "active-generation.json"),
            json.dumps(second["chunk_ids"]),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    ids, widths = json.loads(out.stdout.strip().splitlines()[-1])
    assert ids == second["chunk_ids"] and all(w > 0 for w in widths)


def test_refresh_failing_twice_after_the_journal_keeps_the_journal_and_the_next_call_settles(
    make, env, broken, monkeypatch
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
    ):  # the journal is on disk by now; from here every vector read fails
        broken.always = True
        return real(self, *args, **kw)

    monkeypatch.setattr(idem_v2.IdemStore, "refresh", refresh)
    with pytest.raises(RuntimeError, match=MARK):
        life.demote_stale_chunks(-1)
    assert (
        journal.exists()
    )  # the redo journal is untouched: nothing replays a whole write
    monkeypatch.setattr(idem_v2.IdemStore, "refresh", real)
    broken.always = False
    life.demote_stale_chunks(-1)  # the next guarded call settles the journal first
    assert not journal.exists()
    again = svc.ingest(NOTES[0], dict(META))
    assert again["success"] and again["status"] == "already_stored", again
