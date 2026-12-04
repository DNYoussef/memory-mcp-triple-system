"""1A: Chroma never embeds text itself; a document-only update is re-embedded by the pinned pipeline.

No weights are loaded: the real EmbeddingPipeline encode/provenance code runs over a fake model object.
Chroma's default embedding function is trapped so any implicit embedding is counted, never run.
"""
import hashlib
from collections import OrderedDict
import threading

import numpy as np
import pytest

from src.indexing import embedding_pipeline as ep
from src.indexing.vector_indexer import VectorIndexer

DIM = 8


class _FakeModel:
    prompts = {ep.QUERY: "q: ", ep.DOCUMENT: "d: "}

    def encode(self, texts, prompt_name, **_):
        rows = []
        for t in texts:
            seed = int.from_bytes(
                hashlib.sha1((prompt_name + t).encode()).digest()[:4], "little"
            )
            v = np.random.default_rng(seed).normal(size=DIM)
            rows.append(v / np.linalg.norm(v))
        return np.asarray(rows, dtype=np.float32)


@pytest.fixture(autouse=True)
def _temp_store_is_the_configuration(monkeypatch):
    """1C r2: an explicit store path must be the configured one; these temp stores are the only configuration."""
    monkeypatch.delenv("MEMORY_MCP_DATA_DIR", raising=False)
    monkeypatch.delenv("CHROMA_PERSIST_DIR", raising=False)


@pytest.fixture
def pinned(monkeypatch):
    pipe = object.__new__(ep.EmbeddingPipeline)
    pipe.model, pipe.model_name, pipe.revision = (
        _FakeModel(),
        ep.PIN_MODEL,
        ep.PIN_REVISION,
    )
    pipe.embedding_dim, pipe.batch_size, pipe.max_seq_length = DIM, 1, 2048
    pipe._issued, pipe._issued_lock = OrderedDict(), threading.Lock()
    monkeypatch.setattr(ep, "_shared", pipe)
    return pipe


@pytest.fixture
def implicit_calls(monkeypatch):
    from chromadb.utils import embedding_functions as efs

    calls = []

    def trap(self, input):
        calls.append(len(input))
        raise RuntimeError("TEST-TRAP: Chroma default embedding called")

    monkeypatch.setattr(efs.DefaultEmbeddingFunction, "__call__", trap)
    monkeypatch.setattr(efs.ONNXMiniLM_L6_V2, "__call__", trap)
    return calls


@pytest.fixture
def indexer(tmp_path, pinned):
    idx = VectorIndexer(
        persist_directory=str(tmp_path / "chroma"), collection_name="t1a_docs"
    )
    v = pinned.encode(["before"], prompt_name=ep.DOCUMENT)[0].tolist()
    idx.index_chunks(
        [{"id": "row", "text": "before", "file_path": "/t", "chunk_index": 0}], [v]
    )
    return idx


def test_document_only_update_is_reembedded_by_the_pin(indexer, pinned, implicit_calls):
    assert indexer.update_chunks(["row"], documents=["after"]) is True
    got = indexer.collection.get(ids=["row"], include=["embeddings", "documents"])
    want = pinned.model.encode(["after"], prompt_name=ep.DOCUMENT)[0]
    assert got["documents"] == ["after"]
    assert np.array_equal(np.asarray(got["embeddings"][0], dtype=np.float32), want)
    assert implicit_calls == []


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.update(ids=["row"], documents=["raw after"]),
        lambda c: c.add(ids=["new"], documents=["raw new"]),
        lambda c: c.upsert(ids=["up"], documents=["raw up"]),
        lambda c: c.query(query_texts=["raw query"], n_results=1),
    ],
    ids=["update", "add", "upsert", "query_texts"],
)
def test_raw_collection_never_embeds_implicitly(indexer, implicit_calls, call):
    with pytest.raises(ep.EmbeddingProvenanceError):
        call(indexer.collection)
    assert implicit_calls == []
    assert indexer.collection.get(ids=["row"])["documents"] == ["before"]


def test_reopened_default_collection_also_refuses(tmp_path, pinned, implicit_calls):
    """A collection created by older code carries Chroma's default function in its configuration."""
    import chromadb
    from chromadb.config import Settings

    path = str(tmp_path / "legacy")
    chromadb.PersistentClient(
        path=path, settings=Settings(anonymized_telemetry=False)
    ).create_collection("t1a_old")
    idx = VectorIndexer(persist_directory=path, collection_name="t1a_old")
    with pytest.raises(ep.EmbeddingProvenanceError):
        idx.collection.add(ids=["x"], documents=["raw"])
    assert implicit_calls == []


def test_document_update_without_a_loaded_embedder_is_refused(
    indexer, monkeypatch, implicit_calls
):
    monkeypatch.setattr(ep, "_shared", None)
    with pytest.raises(ep.EmbeddingProvenanceError):
        indexer.update_chunks(["row"], documents=["after"])
    assert indexer.collection.get(ids=["row"])["documents"] == ["before"]
    assert implicit_calls == []
