"""1C: idempotent memory_store (laneC oracle-v2 CONTRACT.md), on real Chroma, graph, KV and event stores.

A deterministic fixture embedder stands in for the model (nothing is loaded). The zero / non-finite vector tests
are the carried requirement of ORACLE-V2-FROZEN.md note 1: a stored vector that is all zeros or not finite is
refused on repeat and on repair, even when the sidecar holds the same bad vector (a plain comparison passes then).
"""
import hashlib
import json
import struct
from types import SimpleNamespace

import pytest

from src.hooks.post_tool_handler import _memory_store_succeeded
from src.indexing.vector_indexer import VectorIndexer
from src.memory.lifecycle_manager import MemoryLifecycleManager
from src.services.graph_service import GraphService
from src.services.memory_ingestion_service import MemoryIngestionService
from src.stores import durable_ack, idem_v2
from src.stores.event_log import EventLog
from src.stores.kv_store import KVStore

WIDTH = 8
META = {
    "project": ["alpha", "beta"],
    "who": "unit:author",
    "why": "unit test",
    "bead": "lane-u1",
}
TEXT = "Alice keeps the exact unit-test observation."


class Embedder:
    spec = {
        "model_id": "unit-fixture",
        "revision": "r1",
        "dimension": WIDTH,
        "dtype": "float32-le",
        "normalization": "none",
        "truncation": "none",
        "prompt_name": "document",
    }

    def __init__(self):
        self.calls = 0

    def encode(self, texts):
        self.calls += len(texts)
        return [
            [(b + 1) / 256.0 for b in hashlib.sha256(t.encode()).digest()[:WIDTH]]
            for t in texts
        ]


class Entities:
    def add_entities_to_graph(self, cid, text, graph):
        graph.add_entity_node("entity:unit", "PERSON", {"text": "Alice"})
        graph.add_relationship(cid, "entity:unit", "mentions")
        return {
            "entities_added": 1,
            "relationships_created": 1,
            "entity_types": ["PERSON"],
        }


class Crash(BaseException):
    pass


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "chroma"))
    monkeypatch.delenv("MEMORY_MCP_PROJECT", raising=False)

    def build():
        index = VectorIndexer(str(tmp_path / "chroma"))
        graph = GraphService(str(tmp_path))
        kv = KVStore(str(tmp_path / "agent_kv.db"))
        embed = Embedder()
        life = MemoryLifecycleManager(index, kv, embed)
        svc = MemoryIngestionService(
            embed,
            index,
            graph,
            Entities(),
            None,
            life,
            EventLog(str(tmp_path / "events.db")),
            None,
            kv,
        )
        svc._run_lifecycle_maintenance = lambda: None
        return svc

    return build


def receipts(root):
    return {
        str(p.relative_to(root)): p.read_bytes()
        for d in ("ingestion-v2", "lifecycle-v2", "generations")
        for p in sorted((root / d).rglob("*"))
        if p.is_file()
    }


def plant_vector(svc, cid, values):
    """Store `values` as the row's vector AND as its active sidecar vector, re-signing the manifest."""
    store = idem_v2.IdemStore(svc._indexer, svc._kv_store)
    m = store.manifest()
    key = svc._indexer.collection.get(ids=[cid])["metadatas"][0]["v2_note_key"]
    rel = m["sidecars"][key]
    sidecar = json.loads((store.data / rel).read_bytes())
    raw = struct.pack(f"<{len(values)}f", *values)
    vrel = f"generations/{m['generation']}/planted.f32"
    (store.data / vrel).write_bytes(raw)
    for entry in sidecar["entries"]:
        if entry["original_id"] == cid:
            entry["vector"] = vrel
    payload = json.dumps(sidecar).encode("ascii")
    (store.data / rel).write_bytes(payload)
    m["hashes"][rel], m["hashes"][vrel] = idem_v2.sha256(payload), idem_v2.sha256(raw)
    store.manifest_path.write_text(json.dumps(m), encoding="ascii")
    svc._indexer.collection.update(ids=[cid], embeddings=[values])


def test_first_write_then_verified_noop_repeat(make, tmp_path):
    first = make()
    stored = first.ingest(TEXT, dict(META))
    assert stored["success"] and stored["status"] == "stored"
    ids = stored["chunk_ids"]
    assert all(i.startswith("mc2:") for i in ids)
    before = receipts(tmp_path)
    again = make()  # a fresh process view: nothing is recomputed
    repeat = again.ingest(TEXT, {k.upper(): v for k, v in META.items()})
    assert (
        repeat["success"]
        and repeat["status"] == "already_stored"
        and repeat["chunk_ids"] == ids
    )
    assert repeat["resolutions"] == [
        {"original_id": ids[0], "state": "active", "current_ids": ids}
    ]
    assert again._embedder.calls == 0
    assert receipts(tmp_path) == before


def test_changed_non_key_field_is_a_conflict(make, tmp_path):
    svc = make()
    assert svc.ingest(TEXT, dict(META))["success"]
    before = receipts(tmp_path)
    result = svc.ingest(TEXT, dict(META, why="another reason"))
    assert result["success"] is False and result["status"] == "conflict"
    assert receipts(tmp_path) == before


@pytest.mark.parametrize(
    "bad",
    [
        {"project": ""},
        {"project": ["a\nb"]},
        {"who": 42},
        {"bead": "has space"},
        {"when": 5},
        {"WHO": "differs-from-lowercase"},
    ],
)
def test_invalid_identity_writes_nothing(make, tmp_path, bad):
    result = make().ingest(TEXT, dict(META, **bad))
    assert result["success"] is False and result["status"] == "invalid"
    assert not (tmp_path / "ingestion-v2").exists()


@pytest.mark.parametrize(
    "values",
    [[0.0] * WIDTH, [float("nan")] + [0.5] * (WIDTH - 1)],
    ids=["all-zero", "non-finite"],
)
def test_bad_stored_vector_on_repeat_is_uncertain(make, tmp_path, values):
    svc = make()
    cid = svc.ingest(TEXT, dict(META))["chunk_ids"][0]
    plant_vector(svc, cid, values)
    result = make().ingest(TEXT, dict(META))
    assert result["success"] is False and result["status"] == "uncertain"
    assert "zero" in result["error"] or "finite" in result["error"]


def test_bad_stored_vector_on_repair_is_uncertain(make, tmp_path):
    svc = make()

    def crash(step, cid=None):
        if step == "vector_fact":
            raise Crash()

    svc._idem_checkpoint = crash
    with pytest.raises(Crash):
        svc.ingest(TEXT, dict(META))
    cid = svc._indexer.collection.get()["ids"][0]
    plant_vector(svc, cid, [0.0] * WIDTH)
    result = make().ingest(TEXT, dict(META))
    assert (
        result["success"] is False
        and result["status"] == "uncertain"
        and "zero" in result["error"]
    )
    assert not list((tmp_path / "ingestion-v2").glob("*.complete.json"))


def test_crash_repair_uses_the_frozen_plan(make, tmp_path):
    svc = make()

    def crash(step, cid=None):
        if step == "graph_save":
            raise Crash()

    svc._idem_checkpoint = crash
    with pytest.raises(Crash):
        svc.ingest(TEXT, dict(META))
    again = make()
    result = again.ingest(TEXT, dict(META))
    assert result["success"] and result["status"] == "stored"
    assert again._embedder.calls == 0
    assert make().ingest(TEXT, dict(META))["status"] == "already_stored"


def test_data_root_conflict_is_refused_before_writing(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_MCP_DATA_DIR", str(tmp_path / "a"))
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "b" / "chroma"))
    with pytest.raises(ValueError):
        durable_ack.resolve_data_root()
    monkeypatch.delenv("CHROMA_PERSIST_DIR")
    with pytest.raises(
        ValueError
    ):  # round 2 (Keel F2): an explicit vector path outside the root, at once
        VectorIndexer(str(tmp_path / "b" / "chroma"))
    monkeypatch.delenv("MEMORY_MCP_DATA_DIR")
    index = VectorIndexer(str(tmp_path / "b" / "chroma"))
    monkeypatch.setenv(
        "MEMORY_MCP_DATA_DIR", str(tmp_path / "a")
    )  # the environment changes under a live indexer
    with pytest.raises(ValueError):
        durable_ack.data_root(index)
    svc = MemoryIngestionService(
        Embedder(), index, None, None, None, None, None, None, None
    )
    result = svc.ingest(TEXT, dict(META))
    assert result["success"] is False
    assert (
        not (tmp_path / "a" / "ingestion-v2").exists()
        and not (tmp_path / "b" / "ingestion-v2").exists()
    )


def test_repeat_reply_keeps_the_hook_success_prefix(make):
    from src.mcp import request_router

    tool = SimpleNamespace(
        config={"tagging": {"strict": False, "auto_fill": True}},
        _ingestion_service=make(),
    )
    first = request_router.handle_memory_store(
        {"text": TEXT, "metadata": dict(META)}, tool
    )
    repeat = request_router.handle_memory_store(
        {"text": TEXT, "metadata": dict(META)}, tool
    )
    assert first["isError"] is False and repeat["isError"] is False
    assert repeat["content"][0]["text"].startswith("Stored memory: ")
    assert "already stored" in repeat["content"][0]["text"]
    assert _memory_store_succeeded({"tool_response": repeat["content"]})


def test_document_embedder_serves_document_vectors_and_spec():
    """Production wiring: the pinned pipeline behind the store's encode(texts) contract, lazily."""
    from src.indexing import embedding_pipeline as ep

    calls = []

    class Pipe:
        model_name, revision, embedding_dim, max_seq_length = (
            ep.PIN_MODEL,
            ep.PIN_REVISION,
            4,
            2048,
        )

        def encode(self, texts, *, prompt_name):
            calls.append((list(texts), prompt_name))
            return [[0.5] * 4 for _ in texts]

    loads = []
    doc = ep.DocumentEmbedder(lambda: loads.append(1) or Pipe())
    assert loads == []  # wiring does not load the model
    assert doc.encode(["a", "b"]) == [[0.5] * 4, [0.5] * 4]
    assert calls == [(["a", "b"], ep.DOCUMENT)]
    assert doc.spec == {
        "model_id": ep.PIN_MODEL,
        "revision": ep.PIN_REVISION,
        "dimension": 4,
        "dtype": "float32-le",
        "normalization": "model",
        "truncation": "max_seq_length=2048",
        "prompt_name": ep.DOCUMENT,
    }
    assert idem_v2.embedder_spec(doc, 4) == doc.spec
    with pytest.raises(ep.EmbeddingProvenanceError):
        doc.encode(["q"], prompt_name=ep.QUERY)


def test_archive_and_rehydrate_keep_lineage(make):
    svc = make()
    cid = svc.ingest(TEXT, dict(META))["chunk_ids"][0]
    life = svc._lifecycle_manager
    assert life.demote_stale_chunks(-1) == 1 and life.archive_demoted_chunks(-1) == 1
    archived = make().ingest(TEXT, dict(META))
    assert archived["status"] == "already_stored"
    assert archived["resolutions"] == [
        {"original_id": cid, "state": "archived", "current_ids": []}
    ]
    assert life._idem_rehydrate(cid) is True
    back = make().ingest(TEXT, dict(META))
    assert back["status"] == "already_stored"
    assert back["resolutions"] == [
        {"original_id": cid, "state": "active", "current_ids": [cid]}
    ]
