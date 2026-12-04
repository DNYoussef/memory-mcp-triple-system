"""K8 r4 (Keel r3 finding 1): the HTTP server names the entity extractor fault like the stdio worker.

When EntityService fails to start, a store over HTTP is refused naming the real exception (nothing written) and
/tools/lifecycle_status shows entity_extraction faulted; the fault is not retried in-process. After a restart (fresh
module state) with a working extractor the same store succeeds and the fault is no longer shown.
"""
import asyncio
from types import SimpleNamespace

from src.mcp import http_server as h
from src.services import entity_service as es

from tests.unit.test_k8_boot_graph_fault import (  # noqa: F401  (env is a fixture)
    META,
    TEXT,
    Embedder,
    Entities,
    boot,
    env,
    no_entities,
    rows,
    seed_graph,
)


def _restart(monkeypatch, tool, extractor):
    life = SimpleNamespace(get_stage_stats=lambda: {"active": 0})
    for name, value in {
        "_entity_service": None,
        "_entity_service_error": None,
        "_ingestion_service": None,
        "DocumentEmbedder": Embedder,
        "load_config": lambda: {},
        "get_embedder": lambda: Embedder(),
        "get_indexer": lambda: tool.vector_search_tool.indexer,
        "get_graph_service": lambda: tool.graph_service,
        "get_classifier": lambda: None,
        "get_lifecycle_manager": lambda: life,
        "get_event_log": lambda: None,
        "get_kv_store": lambda: None,
    }.items():
        monkeypatch.setattr(h, name, value, raising=False)
    monkeypatch.setattr(es, "EntityService", extractor)


def _store():
    h.get_ingestion_service()._run_lifecycle_maintenance = lambda: None
    return asyncio.run(
        h.memory_store(h.MemoryStoreRequest(text=TEXT, metadata=dict(META)))
    )


def test_http_names_entity_fault_until_restart(env, monkeypatch):
    seed_graph(env)
    tool = boot()
    calls = []

    def failing():
        calls.append(1)
        no_entities()

    fault = {
        "status": "faulted",
        "error": "RuntimeError: unit: entity extractor unavailable",
    }
    _restart(monkeypatch, tool, failing)
    assert (
        asyncio.run(h.lifecycle_status())["entity_extraction"] == fault
    )  # known before the first store
    for _ in range(2):
        reply = _store()
        assert reply["success"] is False and fault["error"] in reply["error"]
    assert h.get_entity_service() is None and calls == [
        1
    ]  # kept until restart, not retried
    assert asyncio.run(h.lifecycle_status())["entity_extraction"] == fault
    assert rows(tool) == 0 and not list(env.rglob("*.plan.json"))

    _restart(monkeypatch, tool, Entities)
    reply = _store()
    assert reply["success"] is True, reply
    assert rows(tool) == 1
    assert "entity_extraction" not in asyncio.run(h.lifecycle_status())
