"""A real idempotent store in tmp_path for tests that drive memory_store (Plan B belief tests after the 1C merge).

The idempotent store verifies real authorities, so it cannot run on a mocked vector store: this builds real Chroma,
graph and event stores under tmp_path, a stub entity extractor and a deterministic embedder unless one is given.
pin_clock() fixes the store's clock (idem_v2.utcnow), which stamps stored_at and so a belief's recorded_at.
"""
from datetime import datetime
from unittest.mock import MagicMock

from src.indexing.vector_indexer import VectorIndexer
from src.services.graph_service import GraphService
from src.services.memory_ingestion_service import MemoryIngestionService
from src.stores import idem_v2
from src.stores.event_log import EventLog
from src.stores.kv_store import KVStore


class FakeEmbedder:
    """Deterministic 8-wide vectors; model_name tags linked claim vectors."""

    model_name = "test-embedder"

    def __init__(self):
        self.calls = []

    def encode(self, texts):
        self.calls.append(list(texts))
        return [
            [0.25, 0.5, float(len(t) % 7 + 1), 1.0, 0.0, 0.0, 0.0, float(len(t) % 3)]
            for t in texts
        ]


def pin_clock(monkeypatch, iso):
    """Pin the store clock to iso (a trailing Z is accepted); returns the naive UTC datetime."""
    fixed = datetime.fromisoformat(iso.replace("Z", ""))
    monkeypatch.setattr(idem_v2, "utcnow", lambda: fixed)
    return fixed


def v2_service(
    tmp_path,
    monkeypatch,
    embedder=None,
    entity_service=None,
    chunker=None,
    kv=True,
    **kw,
):
    """MemoryIngestionService on real stores in tmp_path. kv=True opens a KVStore there, so the belief store is
    opened lazily next to it (agent_kv.db), as in production."""
    monkeypatch.setenv("MEMORY_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "chroma"))
    if entity_service is None:
        entity_service = MagicMock()
        entity_service.extract_entities.return_value = []
        entity_service.add_entities_to_graph.return_value = {
            "entities_added": 0,
            "relationships_created": 0,
            "entity_types": [],
        }
    classifier = MagicMock()
    classifier.classify.return_value = {
        "tier": "hot",
        "decay_score": 1.0,
        "lifecycle_stage": "active",
    }
    return MemoryIngestionService(
        embedder=embedder or FakeEmbedder(),
        indexer=VectorIndexer(str(tmp_path / "chroma")),
        graph_service=GraphService(str(tmp_path)),
        entity_service=entity_service,
        classifier=classifier,
        lifecycle_manager=MagicMock(),
        event_log=EventLog(str(tmp_path / "events.db")),
        chunker=chunker,
        **{"kv_store": KVStore(str(tmp_path / "agent_kv.db")) if kv else None, **kw},
    )
