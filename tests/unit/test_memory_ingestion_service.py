"""Tests for the shared MemoryIngestionService (1C: the idempotent write path).

The pre-1C tests asserted the removed pipeline (timestamp chunk ids, one index_chunks call per chunk, a mocked
vector store). The idempotent store needs real authorities to verify, so these use real Chroma, graph and event
stores in tmp_path with a fixture embedder; the receipt behaviour itself is in test_1c_idempotent_store.py.
"""
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.indexing.vector_indexer import VectorIndexer
from src.services.graph_service import GraphService
from src.services.memory_ingestion_service import MemoryIngestionService
from src.stores import idem_v2
from src.stores.event_log import EventLog


class Embedder:
    def __init__(self):
        self.calls = []

    def encode(self, texts):
        self.calls.append(list(texts))
        return [[0.25, 0.5, float(len(t) % 7 + 1)] for t in texts]


@pytest.fixture
def mock_services(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "chroma"))
    entity_service = MagicMock()

    def add_entities(cid, text, graph):
        graph.add_entity_node("david", "PERSON", {"text": "David"})
        graph.add_relationship(cid, "mentions", "david")
        return {
            "entities_added": 1,
            "relationships_created": 1,
            "entity_types": ["PERSON"],
        }

    entity_service.add_entities_to_graph.side_effect = add_entities
    classifier = MagicMock()
    classifier.classify.return_value = {
        "tier": "hot",
        "decay_score": 1.0,
        "lifecycle_stage": "active",
    }
    return {
        "embedder": Embedder(),
        "indexer": VectorIndexer(str(tmp_path / "chroma")),
        "graph_service": GraphService(str(tmp_path)),
        "entity_service": entity_service,
        "classifier": classifier,
        "lifecycle_manager": MagicMock(),
        "event_log": EventLog(str(tmp_path / "events.db")),
    }


@pytest.fixture
def service(mock_services):
    return MemoryIngestionService(**mock_services)


def test_ingest_returns_success(service):
    result = service.ingest("Test memory text", {"who": "test"})
    assert result["success"] is True and result["status"] == "stored"
    assert result["text_length"] == 16
    assert result["chunk_id"].startswith("mc2:") and len(result["chunk_id"]) == 68


def test_ingest_calls_embedder_once_per_note(service, mock_services):
    service.ingest("Hello world", {})
    service.ingest("Hello world", {})  # a verified repeat embeds nothing
    assert mock_services["embedder"].calls == [["Hello world"]]


def test_ingest_writes_the_planned_row(service, mock_services):
    result = service.ingest("Test text", {})
    got = mock_services["indexer"].collection.get(
        ids=[result["chunk_id"]], include=["documents", "metadatas"]
    )
    assert got["documents"] == ["Test text"]
    assert got["metadatas"][0]["v2_chunk_id"] == result["chunk_id"]


def test_ingest_populates_and_saves_the_graph(service, mock_services):
    result = service.ingest("David built GuardSpine", {})
    graph = mock_services["graph_service"].graph
    assert graph.has_edge(result["chunk_id"], "david")
    assert (mock_services["graph_service"].data_dir / "graph.json").exists()
    mock_services["entity_service"].add_entities_to_graph.assert_called_once()


def test_ingest_calls_classifier(service, mock_services):
    result = service.ingest("Important data", {})
    mock_services["classifier"].classify.assert_called_once()
    assert result["lifecycle_tier"] == "hot"


def test_ingest_calls_lifecycle_maintenance_after_a_fresh_write_only(
    service, mock_services
):
    service.ingest("Some text", {})
    service.ingest("Some text", {})
    mock_services["lifecycle_manager"].demote_stale_chunks.assert_called_once_with(
        limit=25
    )  # P3 cap
    mock_services["lifecycle_manager"].archive_demoted_chunks.assert_called_once_with(
        limit=25
    )  # P3 cap


def test_ingest_refuses_without_entity_service(mock_services):
    # K8 r3 (David, Q6): no note is stored without its graph links; nothing is planned, embedded or written
    mock_services["entity_service"] = None
    svc = MemoryIngestionService(
        **mock_services, entity_fault="OSError: unit spaCy model missing"
    )
    result = svc.ingest("No entities here", {})
    assert result["success"] is False and result["status"] == "refused", result
    assert (
        "Entity extraction failed to start" in result["error"]
        and "unit spaCy model missing" in result["error"]
    )
    assert (
        mock_services["embedder"].calls == []
        and mock_services["indexer"].collection.count() == 0
    )
    assert not list(Path(mock_services["graph_service"].data_dir).rglob("*.plan.json"))


def test_a_crashed_plan_is_not_repaired_without_entity_service(mock_services):
    class Crash(BaseException):
        pass

    def crash(step, cid=None):
        if step == "vector_write":
            raise Crash()

    first = MemoryIngestionService(**mock_services)
    first._idem_checkpoint = crash
    with pytest.raises(
        Crash
    ):  # the plan is frozen with its graph effects, then the process dies
        first.ingest("David built GuardSpine", {})
    rows = mock_services["indexer"].collection.count()
    result = MemoryIngestionService(**dict(mock_services, entity_service=None)).ingest(
        "David built GuardSpine", {}
    )
    assert result["success"] is False and result["status"] == "refused", result
    assert mock_services["indexer"].collection.count() == rows
    assert not list(
        Path(mock_services["graph_service"].data_dir).rglob("*.complete.json")
    )
    result = MemoryIngestionService(**mock_services).ingest(
        "David built GuardSpine", {}
    )  # extractor back
    assert result["success"] is True and result["status"] == "stored", result


def test_ingest_without_entity_service_only_on_explicit_opt_in(mock_services):
    mock_services["entity_service"] = None
    svc = MemoryIngestionService(**mock_services, store_without_graph=True)
    result = svc.ingest("No entities here", {})
    assert result["success"] is True
    assert mock_services["graph_service"].graph.number_of_nodes() == 0


def test_ingest_graceful_without_classifier(mock_services):
    mock_services["classifier"] = None
    svc = MemoryIngestionService(**mock_services)
    result = svc.ingest("Unclassified", {})
    assert result["success"] is True
    assert result["lifecycle_tier"] == "hot"


def test_chunk_id_is_deterministic():
    """Same identity and chunk produce the same id; generated clocks are not part of it."""
    caller = idem_v2.caller_metadata({"who": "a"}, None)
    ident = idem_v2.identity("text", caller)
    assert idem_v2.chunk_ids(ident, ["text"]) == idem_v2.chunk_ids(
        list(ident), ["text"]
    )


def test_chunk_id_differs_for_different_input():
    caller = idem_v2.caller_metadata({"who": "a"}, None)
    assert idem_v2.chunk_ids(
        idem_v2.identity("text1", caller), ["text1"]
    ) != idem_v2.chunk_ids(idem_v2.identity("text2", caller), ["text2"])


def test_metadata_has_lifecycle_fields(service):
    """Ingested metadata must include lifecycle fields."""
    result = service.ingest("Test", {})
    meta = result["metadata"]
    for key in (
        "lifecycle_tier",
        "decay_score",
        "stage",
        "last_accessed",
        "last_accessed_ts",
        "access_count",
    ):
        assert key in meta
    assert meta["access_count"] == 0
