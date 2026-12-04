"""K8 at boot: a graph.json that fails to load when the stdio worker starts must not switch graph features off.

The real wiring (NexusSearchTool) boots on a temp data dir with a faulted graph.json. A store is refused with the
graph load fault named before anything is written (graph.json unchanged, no plan, no vector row), whether or not the
entity extractor could start; after a valid graph.json is restored and the worker restarts, the same store succeeds
with its graph effects and HippoRAG task recall works. A refused store pays no embedding (K8 r3).

K8 r3 (David, 2026-11-24, Q6): while the entity extractor failed to start, a new store is refused the same way (the
fault named, nothing written) and lifecycle_status names the fault; a repeat of a note already stored is unaffected;
after a restart with the extractor working the same store succeeds with its graph effects. Only a caller that opts
in (store_without_graph=True, never the production wiring) stores without graph links. A fixture embedder and a
stub entity extractor stand in for the models; nothing is loaded.
"""
import json
from pathlib import Path

import pytest

from src.indexing import embedding_pipeline as ep
from src.mcp import request_router, service_wiring
from src.services.graph_service import GraphService

WIDTH = 8
META = {
    "project": ["alpha"],
    "who": "unit:k8",
    "why": "boot graph fault",
    "bead": "lane-k8",
}
TEXT = "Alice keeps the boot-time graph fault observation."
ENCODED = []  # every text any fixture embedder was asked to encode


class Embedder:
    def __init__(self, provider=None):
        self.spec = {
            "model_id": "unit-fixture",
            "revision": "r1",
            "dimension": WIDTH,
            "dtype": "float32-le",
            "normalization": "none",
            "truncation": "none",
            "prompt_name": "document",
        }

    def encode(self, texts):
        ENCODED.extend(texts)
        return [[0.5] * WIDTH for _ in texts]


class Entities:
    def add_entities_to_graph(self, cid, text, graph):
        graph.add_entity_node("entity:k8", "PERSON", {"text": "Alice"})
        graph.add_relationship(cid, "entity:k8", "mentions")
        return {
            "entities_added": 1,
            "relationships_created": 1,
            "entity_types": ["PERSON"],
        }


def no_entities():
    raise RuntimeError("unit: entity extractor unavailable")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "chroma"))
    monkeypatch.delenv("MEMORY_MCP_PROJECT", raising=False)
    monkeypatch.setattr(ep, "_shared", None)  # no pinned model in this process
    monkeypatch.setattr(
        ep, "DocumentEmbedder", Embedder
    )  # the router's ingestion wiring gets the fixture
    monkeypatch.setattr(service_wiring, "EntityService", Entities)
    ENCODED.clear()
    return tmp_path


def seed_graph(env):
    seed = GraphService(str(env))
    seed.add_chunk_node(
        "seed",
        {"text": "seed", "file_path": "/seed.md", "timestamp": "2026-01-01T00:00:00"},
    )
    assert seed.save_graph(force=True)
    return env / "graph.json"


def boot():
    tool = service_wiring.NexusSearchTool(service_wiring.load_config())
    tool.config = {**tool.config, "tagging": {"strict": False, "auto_fill": True}}
    tool.vector_search_tool._embedder = (
        Embedder()
    )  # the chunker's embedder: never the real model
    return tool


def store(tool):
    request_router._get_ingestion_service(
        tool
    )._run_lifecycle_maintenance = lambda: None
    return request_router.handle_memory_store(
        {"text": TEXT, "metadata": dict(META)}, tool
    )


def rows(tool):
    return tool.vector_search_tool.indexer.collection.count()


def assert_refused(tool, env, graph, before):
    reply = store(tool)
    text = reply["content"][0]["text"]
    assert reply["isError"] is True, reply
    assert (
        "Stored memory" not in text
        and "graph.json unreadable" in text
        and "Graph load failed" in text
    ), text
    assert (graph.read_bytes() if graph.exists() else None) == before
    assert (
        list(env.rglob("*.plan.json")) == []
    )  # no plan frozen without its graph effects
    assert rows(tool) == 0  # and no vector row written for a refused store
    assert ENCODED == []  # r3 (Assayer LOW 1): refused before chunking or embedding


def test_graph_load_fault_at_boot_refuses_the_store_until_restart(env):
    graph = seed_graph(env)
    good = graph.read_bytes()
    graph.write_bytes(good[: len(good) // 2])
    bad = graph.read_bytes()

    tool = boot()
    assert_refused(tool, env, graph, bad)
    assert (
        "Graph load failed"
        in request_router.handle_lifecycle_status({}, tool)["content"][0]["text"]
    )
    assert (
        tool.entity_service is not None
    )  # a graph load fault is not an entity extractor failure
    for args in (
        {"query": "Alice"},
        {"query": "Alice", "bead": "lane-k8"},
    ):  # graph retrieval names the fault
        recall = request_router.handle_hipporag_retrieve(args, tool)
        assert (
            recall["isError"] is True
            and "Graph load failed" in recall["content"][0]["text"]
        ), recall
    tool.vector_search_tool.execute = (
        lambda *a, **k: []
    )  # no embedding: only the fault notice is under test
    for handler in (
        request_router.handle_unified_search,
        request_router.handle_vector_search,
    ):
        for detail in ("full", "compact"):
            got = handler({"query": "Alice", "detail": detail}, tool)
            assert "Graph load failed" in json.dumps(got), (
                handler.__name__,
                detail,
                got,
            )

    graph.write_bytes(good)
    tool = boot()  # restart
    assert (
        tool.hipporag_service is not None
    ), "HippoRAG still unavailable after repair and restart"
    reply = store(tool)
    assert reply["isError"] is False, reply
    (line,) = [
        ln
        for ln in reply["content"][0]["text"].splitlines()
        if ln.startswith("Chunks: ")
    ]
    ids = line[len("Chunks: ") :].split(", ")
    data = json.loads(graph.read_bytes())
    nodes = {n["id"] for n in data["nodes"]}
    edges = {
        (e["source"], e["target"]) for e in data.get("links", data.get("edges", []))
    }
    assert {"seed", "entity:k8", *ids} <= nodes
    assert {
        (cid, "entity:k8") for cid in ids
    } <= edges  # the mention edges, not only the nodes
    recall = request_router.handle_hipporag_retrieve(
        {"query": "Alice", "bead": "lane-k8"}, tool
    )
    text = "".join(c["text"] for c in recall["content"])
    assert (
        recall["isError"] is False
        and "[task]" in text
        and TEXT[:30] in text
        and "DEGRADED" not in text
    ), recall


# A graph.json that NetworkX rejects although it is valid JSON (3.5 reads "links", not "edges").
NX_REJECTS = b'{"directed": true, "multigraph": false, "graph": {}, "nodes": [{"id": "seed"}], "edges": []}'


@pytest.mark.parametrize("entities", ["available", "unavailable"])
@pytest.mark.parametrize("shape", ["truncated", "nx-rejects", "removed-after-boot"])
def test_every_graph_fault_shape_refuses_the_store_before_any_write(
    env, monkeypatch, shape, entities
):
    if entities == "unavailable":
        monkeypatch.setattr(service_wiring, "EntityService", no_entities)
    graph = seed_graph(env)
    good = graph.read_bytes()
    graph.write_bytes(NX_REJECTS if shape == "nx-rejects" else good[: len(good) // 2])
    tool = boot()
    assert (tool.entity_service is None) == (entities == "unavailable")
    if shape == "removed-after-boot":
        graph.unlink()
    assert_refused(tool, env, graph, graph.read_bytes() if graph.exists() else None)


def test_entity_extractor_fault_at_boot_refuses_the_store_until_restart(
    env, monkeypatch
):
    monkeypatch.setattr(service_wiring, "EntityService", no_entities)
    graph = seed_graph(env)
    good = graph.read_bytes()
    tool = boot()
    assert tool.entity_service is None
    reply = store(tool)
    text = reply["content"][0]["text"]
    assert reply["isError"] is True, reply
    assert (
        "Stored memory" not in text and "Entity extraction failed to start" in text
    ), text
    assert (
        "unit: entity extractor unavailable" in text and "nothing was written" in text
    ), text
    assert (
        graph.read_bytes() == good
        and list(env.rglob("*.plan.json")) == []
        and rows(tool) == 0
    )
    assert ENCODED == []  # refused before chunking or embedding
    status = json.loads(
        request_router.handle_lifecycle_status({}, tool)["content"][0]["text"]
    )
    assert status["entity_extraction"]["status"] == "faulted", status
    assert (
        "unit: entity extractor unavailable" in status["entity_extraction"]["error"]
    ), status

    monkeypatch.setattr(
        service_wiring, "EntityService", Entities
    )  # the extractor is fixed
    tool = boot()  # restart
    assert (
        "entity_extraction"
        not in request_router.handle_lifecycle_status({}, tool)["content"][0]["text"]
    )
    reply = store(tool)
    assert (
        reply["isError"] is False
        and "already stored" not in reply["content"][0]["text"]
    ), reply
    data = json.loads(graph.read_bytes())
    assert "entity:k8" in {n["id"] for n in data["nodes"]}
    assert any(
        e["target"] == "entity:k8" for e in data.get("links", data.get("edges", []))
    )


def test_entity_extractor_fault_leaves_a_stored_note_repeatable(env, monkeypatch):
    seed_graph(env)
    tool = boot()
    assert store(tool)["isError"] is False
    count, graph = rows(tool), (env / "graph.json").read_bytes()
    monkeypatch.setattr(service_wiring, "EntityService", no_entities)
    tool = boot()  # restart with the extractor broken
    reply = store(tool)
    assert (
        reply["isError"] is False and "already stored" in reply["content"][0]["text"]
    ), reply
    assert (
        rows(tool) == count and (env / "graph.json").read_bytes() == graph
    )  # the repeat wrote nothing


def test_store_without_graph_is_an_opt_in_the_production_wiring_never_makes():
    src = Path(__file__).resolve().parents[2] / "src"
    using = sorted(
        p.name
        for p in src.rglob("*.py")
        if "store_without_graph" in p.read_text(encoding="utf-8")
    )
    assert using == ["memory_ingestion_service.py"], using
