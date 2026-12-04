"""Consolidation round 4 (Keel r3 F1/F2, Assayer r3 LOW): the first HTTP Bayesian network cannot be published from a
graph that consolidation replaced while it was being built, and a HippoRagService request reads one graph from seed
matching to formatting.

Scenario (Keel's reproducers): acme_corps is absorbed into acme_corp.
"""
import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from src.mcp import http_server as h
from src.services.entity_service import EntityConsolidator
from src.services.graph_query_engine import GraphQueryEngine
from src.services.graph_service import GraphService
from src.services.hipporag_service import HippoRagService


# ------------------------------------------------------------------ F1: the lazily built HTTP Bayesian network


@pytest.mark.parametrize("swap", [False, True])
def test_lazy_http_network_cannot_publish_premerge_graph(tmp_path, monkeypatch, swap):
    """The first get_nexus_processor builds its network from the old graph; consolidation saves while the processor
    is not yet published (so it has nothing to refresh); the published network must still be the merged graph's.
    """
    svc = GraphService(str(tmp_path))
    for n in ("acme_corp", "acme_corps"):
        svc.add_entity_node(n, "ORG")
    svc.add_chunk_node("mc2:pin")
    svc.add_relationship("mc2:pin", "mentions", "acme_corp")
    assert svc.save_graph(force=True)
    captured, resume, seen = threading.Event(), threading.Event(), {}
    folder = threading.RLock()

    class Builder:
        def __init__(self, **kwargs):
            pass

        def build_network(self, graph):
            nodes = set(graph)
            captured.set()
            assert resume.wait(10)
            return nodes

    class Engine:
        def __init__(self, network, **kwargs):
            self.network = network

        def set_network(self, network):
            self.network = network

    monkeypatch.setattr(h, "_nexus_processor", None)
    monkeypatch.setattr(h, "get_graph_service", lambda: svc)
    monkeypatch.setattr(h, "get_graph_query_engine", lambda: GraphQueryEngine(svc))
    monkeypatch.setattr(h, "get_indexer", lambda: object())
    monkeypatch.setattr(h, "get_embedder", lambda: object())
    monkeypatch.setattr(h, "write_lock", lambda ix: folder)
    monkeypatch.setattr(h, "NetworkBuilder", Builder)
    monkeypatch.setattr(h, "ProbabilisticQueryEngine", Engine)
    monkeypatch.setattr(h, "NexusProcessor", lambda **kwargs: SimpleNamespace(**kwargs))

    def initialize():
        try:
            seen["processor"] = h.get_nexus_processor()
        except Exception as exc:
            seen["error"] = repr(exc)

    thread = threading.Thread(target=initialize)
    thread.start()
    try:
        assert captured.wait(10)
        if swap:
            seen["reply"] = asyncio.run(h.consolidate_entities())
            assert seen["reply"]["saved"]
    finally:
        resume.set()
        thread.join(10)
    assert not thread.is_alive() and "error" not in seen
    network = seen["processor"].probabilistic_query_engine.network
    print(
        "HTTP_LAZY_NETWORK "
        + json.dumps(dict(swap=swap, stale_nodes=sorted(network - set(svc.graph))))
    )
    assert network == set(svc.graph), "LAZY_HTTP_NETWORK_PUBLISHED_ABSORBED_ENTITY"


# ------------------------------------------------------------------ F2: one graph per HippoRagService request


def _rag(path):
    svc = GraphService(str(path))
    for name in ("acme_corp", "acme_corps"):
        svc.add_entity_node(name, "ORG")
    svc.add_chunk_node("legacy_memory", {"text": "acme evidence"})
    svc.add_relationship("legacy_memory", "mentions", "acme_corps")
    svc.add_chunk_node("mc2:pin")
    svc.add_relationship("mc2:pin", "mentions", "acme_corp")
    assert svc.save_graph(force=True)
    ner = SimpleNamespace(extract_entities=lambda *a, **k: [{"text": "acme_corps"}])
    return svc, HippoRagService(svc, ner)


@pytest.mark.parametrize("method", ["retrieve", "retrieve_multi_hop"])
@pytest.mark.parametrize("swap", [False, True])
def test_compound_retrieval_uses_one_generation(tmp_path, monkeypatch, method, swap):
    """Consolidation publishes after seed matching and expansion, before PPR: the request keeps its seed."""
    svc, rag = _rag(tmp_path)
    control = getattr(rag, method)("acme_corps")
    assert any(r.chunk_id == "legacy_memory" for r in control)
    real = rag.graph_query_engine.personalized_pagerank

    def score_after_publication(*args, **kwargs):
        if swap:
            assert svc.consolidate_entities(EntityConsolidator(0.85))["saved"]
        return real(*args, **kwargs)

    monkeypatch.setattr(
        rag.graph_query_engine, "personalized_pagerank", score_after_publication
    )
    observed = getattr(rag, method)("acme_corps")
    assert any(
        r.chunk_id == "legacy_memory" for r in observed
    ), "COMPOUND_QUERY_LOST_ITS_SEED_AT_SWAP"
    assert rag.graph_query_engine._pin.graph is None  # the request's pin is released
    assert "acme_corps" not in svc.graph or not swap  # the swap really happened


@pytest.mark.parametrize("method", ["retrieve", "retrieve_multi_hop"])
def test_seed_matching_and_formatting_read_the_request_graph(
    tmp_path, monkeypatch, method
):
    """A graph published before seed matching (consolidation) or before formatting (a reload) is not read by the
    request that began before it: the seed still matches and the chunk text is the request graph's.
    """
    svc, rag = _rag(tmp_path)
    extract = rag.entity_service.extract_entities

    def extract_then_consolidate(*args, **kwargs):
        assert svc.consolidate_entities(EntityConsolidator(0.85))["saved"]
        return extract(*args, **kwargs)

    monkeypatch.setattr(
        rag.entity_service, "extract_entities", extract_then_consolidate
    )
    rank = rag.graph_query_engine.rank_chunks_by_ppr

    def rank_then_reload(*args, **kwargs):
        ranked = rank(*args, **kwargs)
        reloaded = svc.graph.copy()
        reloaded.nodes["legacy_memory"]["metadata"] = {"text": "RELOADED"}
        svc._adopt(reloaded)
        return ranked

    monkeypatch.setattr(rag.graph_query_engine, "rank_chunks_by_ppr", rank_then_reload)
    texts = {r.chunk_id: r.text for r in getattr(rag, method)("acme_corps")}
    assert texts.get("legacy_memory") == "acme evidence", (
        "REQUEST_READ_A_LATER_GRAPH %r" % texts
    )
    assert (
        svc.graph.nodes["legacy_memory"]["metadata"]["text"] == "RELOADED"
    )  # both publications really happened


def test_the_next_request_reads_the_merged_graph(tmp_path):
    svc, rag = _rag(tmp_path)
    assert svc.consolidate_entities(EntityConsolidator(0.85))["saved"]
    assert rag.retrieve("acme_corps") == []  # absorbed: no longer a seed
    assert rag.graph_query_engine._pin.graph is None


def test_a_failed_request_releases_its_pin(tmp_path, monkeypatch):
    svc, rag = _rag(tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("PPR_FAILED")

    monkeypatch.setattr(rag.graph_query_engine, "personalized_pagerank", boom)
    assert rag.retrieve("acme_corps") == []  # retrieve logs and returns []
    with pytest.raises(RuntimeError, match="PPR_FAILED"):
        rag.retrieve_multi_hop("acme_corps")  # retrieve_multi_hop re-raises
    engine = rag.graph_query_engine
    assert engine._pin.graph is None and engine.graph is svc.graph


def test_an_engine_pin_nests_inside_a_request_pin(tmp_path):
    svc, rag = _rag(tmp_path)
    engine, old = rag.graph_query_engine, svc.graph
    with engine.one_graph() as outer:
        assert outer is old
        assert svc.consolidate_entities(EntityConsolidator(0.85))["saved"]
        with engine.one_graph() as inner:
            assert inner is old and engine.graph is old
        assert (
            engine.get_entity_neighbors("acme_corps") == [] and engine.graph is old
        )  # nested public query
    assert engine._pin.graph is None and engine.graph is svc.graph is not old
