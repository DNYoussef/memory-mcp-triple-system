"""Chroma "Error finding id" (laneC keel-rollback-b9-audit-r3.md finding 2, assayer-rollback-b9-review-r3.md finding 1).

chromadb 1.3.0 also raises InternalError "Error executing plan: Internal error: Error finding id" on a by-id read of
stored vectors after a full embeddings scan, intermittently, and it stays for the life of the backend that raised it
(work/rollback-b9/p1-runs; qualified for VectorIndexer.reset_connection in work/chroma-findid/evidence.log, FI lines).
It must take the same read lane as the hnsw reader error: reset the connection, read once more, and if that fails too
answer Uncertain with READER_MARK. Nothing broader: any other InternalError text, or this text on another exception
type, is still not retried. Run RED on e79a3b4 first. A fixture embedder stands in for the model; nothing is loaded.
"""
import pytest
from chromadb.errors import InternalError

from src.indexing.vector_indexer import ChromaReaderBroken, is_reader_error
from tests.unit.test_1c_r2 import (
    META,
    NOTES,
    env,  # noqa: F401  (fixture)
    make,  # noqa: F401  (fixture)
)
from tests.unit.test_p2_chroma_reset import (
    MARK,
    broken,  # noqa: F401  (fixture)
)

FINDID = "Error executing plan: Internal error: Error finding id"


def test_find_id_error_is_a_reader_error_and_nothing_broader_is():
    assert is_reader_error(InternalError(FINDID))
    assert is_reader_error(
        InternalError(
            "Error executing plan: Internal error: Error creating hnsw segment reader: "
            "Nothing found on disk"
        )
    )  # the existing lane is kept
    assert not is_reader_error(
        InternalError("Error executing plan: Internal error: Error finding segment")
    )
    assert not is_reader_error(InternalError("Error executing plan: something else"))
    assert not is_reader_error(RuntimeError(FINDID))  # only chromadb's InternalError


def test_repeat_store_reads_through_one_reset_on_find_id(make, env, broken):
    svc = make()
    assert svc.ingest(NOTES[0], dict(META))["status"] == "stored"
    old = svc._indexer.client
    broken.error = InternalError(FINDID)
    broken.backends.append(old._server)  # sticky on this backend, as measured
    again = svc.ingest(NOTES[0], dict(META))
    assert again["success"] and again["status"] == "already_stored", again
    assert svc._indexer.client is not old  # the connection was replaced


def test_find_id_on_the_fresh_connection_too_is_uncertain_with_the_marker(
    make, env, broken
):
    svc = make()
    assert svc.ingest(NOTES[0], dict(META))["status"] == "stored"
    broken.error, broken.always = InternalError(FINDID), True
    again = svc.ingest(NOTES[0], dict(META))
    assert again["success"] is False and again["status"] == "uncertain", again
    assert MARK in again["error"] and "Error finding id" in again["error"], again
    assert not (
        env / "lifecycle-v2" / "pending.json"
    ).exists()  # a repeat writes nothing


def test_consolidation_reads_through_one_reset_on_find_id(make, env, broken):
    svc = make()
    for note in NOTES:
        assert svc.ingest(note, dict(META))["status"] == "stored"
    broken.error = InternalError(FINDID)
    broken.backends.append(svc._indexer.client._server)
    assert isinstance(svc._lifecycle_manager.consolidate_similar(0.99), int)


def test_consolidation_surfaces_find_id_marked_when_it_stays(make, env, broken):
    svc = make()
    for note in NOTES:
        assert svc.ingest(note, dict(META))["status"] == "stored"
    broken.error, broken.always = InternalError(FINDID), True
    with pytest.raises(
        ChromaReaderBroken, match="CHROMA-READER-BROKEN.*Error finding id"
    ):
        svc._lifecycle_manager.consolidate_similar(0.99)
