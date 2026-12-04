"""Phase 2: the production migration (MemoryIngestionService._idem_migrate) from a store no v2 write has published.

The live store was written by the pre-1C worker: one collection (memory_chunks), no active-generation.json, no
plans. Run RED on edb79c0 first: migrate raised Uncertain("no published generation to migrate from"), so the
rehearsal could not re-embed the real store through the production path (laneC/work/p2/PHASE2-REPORT.md).
A fixture embedder stands in for the model; nothing is loaded.
"""
import gc
import json

import chromadb
import pytest
from chromadb.api.client import SharedSystemClient
from chromadb.config import Settings

from src.indexing.vector_indexer import VectorIndexer
from src.stores import durable_ack, idem_v2
from tests.unit.test_1c_r2 import (
    Embedder,
    env,  # noqa: F401  (fixture)
    make,  # noqa: F401  (fixture)
)

LEGACY = {
    "ids": ["legacy-a", "legacy-b", "legacy-c"],
    "documents": ["first legacy note", "second legacy note", "third legacy note"],
    "metadatas": [
        {
            "project": "alpha",
            "stage": "active",
            "access_count": 3,
            "decay_score": 1.0,
            "is_fact": True,
        },
        {
            "project": "beta",
            "stage": "demoted",
            "access_count": 0,
            "decay_score": 0.5,
            "is_fact": False,
        },
        {
            "project": "alpha",
            "stage": "active",
            "access_count": 1,
            "decay_score": 1,
            "file_path": "/m.md",
        },
    ],
    "embeddings": [[0.6, 0.8, 0.0], [0.0, 0.6, 0.8], [0.8, 0.0, 0.6]],
}


def legacy_store(env):
    index = VectorIndexer(str(env / "chroma"))
    index.collection.add(**LEGACY)
    other = index.client.create_collection("test_other")
    other.add(
        ids=["t1"],
        documents=["test row"],
        metadatas=[{"k": 1}],
        embeddings=[[1.0, 0.0, 0.0]],
    )
    return index


def on_disk(env):
    """A client on a NEW Chroma backend for this folder (the one in use is stopped first): verification reads check
    what is on disk, not a backend's state. Chroma flake lane: a backend that wrote a collection can keep failing
    vector reads of it ("Nothing found on disk") while a new backend reads the data. Product objects made before
    this call must not be used after it."""
    ident = str(env / "chroma")
    system = SharedSystemClient._identifier_to_system.pop(ident, None)
    if system is not None:
        system.stop()
    del system
    gc.collect()
    return chromadb.PersistentClient(
        path=ident, settings=Settings(anonymized_telemetry=False)
    )


def typed(col, ids):
    got = col.get(ids=ids, include=["documents", "metadatas"])
    return {
        i: durable_ack.digest([d, m])
        for i, d, m in zip(got["ids"], got["documents"], got["metadatas"])
    }


def test_legacy_store_migrates_through_the_production_path(make, env):
    index = legacy_store(env)
    before = typed(index.collection, LEGACY["ids"])
    other_before = (
        on_disk(env)
        .get_collection("test_other")
        .get(include=["documents", "metadatas", "embeddings"])
    )
    svc = make()
    new = Embedder("unit-fixture-2", width=5, value=0.25)
    reply = svc._idem_migrate("g2", new)
    assert (
        reply["success"]
        and reply["rows"] == 3
        and reply["collection"] == "memory_chunks_g2"
    ), reply

    client = on_disk(env)
    g2 = client.get_collection("memory_chunks_g2")
    assert (
        typed(g2, LEGACY["ids"]) == before
    )  # ids, documents, typed metadata unchanged
    got = g2.get(ids=LEGACY["ids"], include=["embeddings"])
    assert all(len(v) == 5 for v in got["embeddings"])
    assert (
        g2.metadata["generation"] == "g2"
        and g2.metadata["embedding_model"] == "unit-fixture-2"
    )
    # the legacy collection and every other collection are left exactly as they were
    assert typed(client.get_collection("memory_chunks"), LEGACY["ids"]) == before
    old = client.get_collection("memory_chunks").get(
        ids=LEGACY["ids"], include=["embeddings"]
    )
    flat = [float(x) for v in old["embeddings"] for x in v]
    assert flat == pytest.approx([x for v in LEGACY["embeddings"] for x in v], abs=1e-6)
    other_after = client.get_collection("test_other").get(
        include=["documents", "metadatas", "embeddings"]
    )
    assert (
        other_after["ids"] == other_before["ids"]
        and other_after["metadatas"] == other_before["metadatas"]
    )
    # published: the manifest names g2; the legacy source is kept as g1's rollback record
    manifest = json.loads((env / "active-generation.json").read_bytes())
    assert (
        manifest["generation"] == "g2" and manifest["collection"] == "memory_chunks_g2"
    )
    rollback = json.loads((env / "generations" / "g1" / "rollback.json").read_bytes())
    assert (
        rollback["collection"] == "memory_chunks"
        and rollback["spec"]["model_id"] == "undeclared"
    )
    assert rollback["spec"]["dimension"] == 3
    # a fresh standalone indexer reads the migrated generation
    assert VectorIndexer(str(env / "chroma")).collection_name == "memory_chunks_g2"


def test_legacy_migration_is_refused_when_unpublished_plans_exist(make, env):
    legacy_store(env)
    plans = env / "ingestion-v2"
    plans.mkdir()
    (plans / ("0" * 64 + ".plan.json")).write_text("{}", encoding="ascii")
    with pytest.raises(idem_v2.Uncertain, match="plan receipts"):
        make()._idem_migrate("g2", Embedder("unit-fixture-2", width=5, value=0.25))
    assert not (env / "active-generation.json").exists()
