"""Chroma flake lane (laneC/work/p2/PHASE2-REPORT.md, "Chroma flake lane"): chromadb 1.3.0 intermittently raises
InternalError "Error creating hnsw segment reader: Nothing found on disk" on an embeddings read (15/240 fresh runs
of the legacy-migration test; also 1.3.7 and 1.5.9). These tests make that read fail every time for the named
collections and check that (1) legacy_manifest and (2) the migration do not need an old vector at all, and (3)
consolidation reports the failed read instead of a clean "0 merged". Each was run RED on its parent commit first.
A fixture embedder stands in for the model; nothing is loaded.
"""
import pytest
from chromadb.api.models.Collection import Collection
from chromadb.errors import InternalError

from src.indexing.vector_indexer import ChromaReaderBroken

from tests.unit.test_1c_r2 import (
    Embedder,
    env,  # noqa: F401  (fixture)
    make,  # noqa: F401  (fixture)
)
from tests.unit.test_p2_legacy_migration import LEGACY, legacy_store, on_disk, typed

FLAKE = "Error executing plan: Internal error: Error creating hnsw segment reader: Nothing found on disk"


@pytest.fixture
def broken_vector_reads(monkeypatch):
    """Collection names whose every embeddings read raises Chroma's reader error (the flake, made certain)."""
    names = set()
    real = Collection.get

    def get(self, *args, **kw):
        if self.name in names and "embeddings" in (kw.get("include") or []):
            raise InternalError(FLAKE)
        return real(self, *args, **kw)

    monkeypatch.setattr(Collection, "get", get)
    return names


def test_legacy_manifest_reads_no_vector(make, env, broken_vector_reads):
    legacy_store(env)
    svc = make()
    broken_vector_reads.add("memory_chunks")
    m = svc._store().legacy_manifest()
    assert (
        m["generation"] == "g1"
        and m["collection"] == "memory_chunks"
        and m["spec"]["dimension"] == 3
    )


def test_legacy_manifest_of_an_empty_legacy_collection_has_width_zero(
    make, env, broken_vector_reads
):
    svc = make()  # creates the empty legacy collection
    broken_vector_reads.add("memory_chunks")
    assert svc._store().legacy_manifest()["spec"]["dimension"] == 0


def test_legacy_migration_reads_no_old_vector(make, env, broken_vector_reads):
    index = legacy_store(env)
    before = typed(index.collection, LEGACY["ids"])
    svc = make()
    broken_vector_reads.add("memory_chunks")
    reply = svc._idem_migrate("g2", Embedder("unit-fixture-2", width=5, value=0.25))
    assert (
        reply["success"]
        and reply["rows"] == 3
        and reply["collection"] == "memory_chunks_g2"
    ), reply
    g2 = on_disk(env).get_collection("memory_chunks_g2")
    assert typed(g2, LEGACY["ids"]) == before


def test_consolidation_surfaces_a_failed_vector_read(make, env, broken_vector_reads):
    legacy_store(env)
    svc = make()
    broken_vector_reads.add("memory_chunks")
    # reset lane: the read is retried once on a fresh connection; it fails there too, so the error surfaces marked
    with pytest.raises(
        ChromaReaderBroken, match="CHROMA-READER-BROKEN.*Nothing found on disk"
    ):
        svc._lifecycle_manager.consolidate_similar()
