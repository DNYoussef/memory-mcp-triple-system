"""K8 at boot: a graph.json that fails to load when the stdio worker starts must not switch graph features off.

The real wiring (NexusSearchTool) boots on a temp data dir with graph.json truncated. A store is refused with the
graph load fault named, graph.json stays byte-identical and no plan is frozen; after a valid graph.json is restored
and the worker restarts, the same store succeeds with its graph effects. A fixture embedder and a stub entity
extractor stand in for the models; nothing is loaded.
"""
import json

import pytest

from src.indexing import embedding_pipeline as ep
from src.mcp import request_router, service_wiring
from src.services.graph_service import GraphService

WIDTH = 8
META = {"project": ["alpha"], "who": "unit:k8", "why": "boot graph fault", "bead": "lane-k8"}
TEXT = "Alice keeps the boot-time graph fault observation."


class Embedder:
    def __init__(self, provider=None):
        self.spec = {"model_id": "unit-fixture", "revision": "r1", "dimension": WIDTH, "dtype": "float32-le",
                     "normalization": "none", "truncation": "none", "prompt_name": "document"}

    def encode(self, texts):
        return [[0.5] * WIDTH for _ in texts]


class Entities:
    def add_entities_to_graph(self, cid, text, graph):
        graph.add_entity_node("entity:k8", "PERSON", {"text": "Alice"})
        graph.add_relationship(cid, "entity:k8", "mentions")
        return {"entities_added": 1, "relationships_created": 1, "entity_types": ["PERSON"]}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "chroma"))
    monkeypatch.delenv("MEMORY_MCP_PROJECT", raising=False)
    monkeypatch.setattr(ep, "_shared", None)  # no pinned model in this process
    monkeypatch.setattr(ep, "DocumentEmbedder", Embedder)  # the router's ingestion wiring gets the fixture
    monkeypatch.setattr(service_wiring, "EntityService", Entities)
    return tmp_path


def boot():
    tool = service_wiring.NexusSearchTool(service_wiring.load_config())
    tool.config = {**tool.config, "tagging": {"strict": False, "auto_fill": True}}
    tool.vector_search_tool._embedder = Embedder()  # the chunker's embedder: never the real model
    return tool


def store(tool):
    request_router._get_ingestion_service(tool)._run_lifecycle_maintenance = lambda: None
    return request_router.handle_memory_store({"text": TEXT, "metadata": dict(META)}, tool)


def test_graph_load_fault_at_boot_refuses_the_store_until_restart(env):
    seed = GraphService(str(env))
    seed.add_chunk_node("seed", {"text": "seed", "file_path": "/seed.md", "timestamp": "2026-01-01T00:00:00"})
    assert seed.save_graph(force=True)
    graph = env / "graph.json"
    good = graph.read_bytes()
    graph.write_bytes(good[: len(good) // 2])
    bad = graph.read_bytes()

    tool = boot()
    reply = store(tool)
    text = reply["content"][0]["text"]
    assert reply["isError"] is True, reply
    assert "Stored memory" not in text and "graph.json unreadable" in text, text  # the fault, named
    assert graph.read_bytes() == bad
    assert list(env.rglob("*.plan.json")) == []  # no plan frozen without its graph effects
    assert "Graph load failed" in request_router.handle_lifecycle_status({}, tool)["content"][0]["text"]
    assert tool.entity_service is not None  # a graph load fault is not an entity extractor failure
    for args in ({"query": "Alice"}, {"query": "Alice", "bead": "lane-k8"}):  # graph retrieval names the fault
        recall = request_router.handle_hipporag_retrieve(args, tool)
        assert recall["isError"] is True and "Graph load failed" in recall["content"][0]["text"], recall

    graph.write_bytes(good)
    tool = boot()  # restart
    reply = store(tool)
    assert reply["isError"] is False, reply
    (line,) = [ln for ln in reply["content"][0]["text"].splitlines() if ln.startswith("Chunks: ")]
    ids = line[len("Chunks: "):].split(", ")
    nodes = {n["id"] for n in json.loads(graph.read_bytes())["nodes"]}
    assert {"seed", "entity:k8", *ids} <= nodes
