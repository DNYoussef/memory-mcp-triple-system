"""Consolidation round 3 (Keel r2 F1/F2, Assayer r2): a query never mixes graph generations, no graph write or save
lands between consolidation's copy and its swap, and the HTTP Bayesian network follows a consolidated graph.

Scenario (Keel's reproducer): acme_corps is absorbed into acme_corp; mc2:pin mentions acme_corp; acme_corp ->
unrelated_target carries confidence 0.5.
"""
import asyncio
import json
import threading
from types import SimpleNamespace

import networkx as nx
import pytest

from src.mcp import http_server as h
from src.services.entity_service import EntityConsolidator
from src.services.graph_query_engine import GraphQueryEngine
from src.services.graph_service import GraphService


def _service(path):
    svc = GraphService(str(path))
    for n in (
        "acme_corps",
        "acme_corp",
        "unrelated_target",
    ):  # absorbed node first: a reader visits it first
        svc.add_entity_node(n, "ORG", {"text": n})
    svc.add_chunk_node("mc2:pin")
    svc.add_relationship("mc2:pin", "mentions", "acme_corp")
    svc.add_relationship("acme_corp", "related_to", "unrelated_target")
    svc.graph.edges["acme_corp", "unrelated_target"]["confidence"] = 0.5
    assert svc.save_graph(force=True)
    return svc


# ------------------------------------------------------------------ F1: one graph per query


def test_a_query_spanning_the_swap_reads_one_graph(tmp_path, monkeypatch):
    """Keel F1 interleaving: the reader iterates the old nodes, consolidation publishes, the reader resumes."""
    svc, paused, resume, seen = (
        _service(tmp_path),
        threading.Event(),
        threading.Event(),
        {},
    )
    engine, old = GraphQueryEngine(svc), svc.graph
    view_cls = type(old.nodes)
    original = view_cls.__iter__

    def iterator(view):
        if view._nodes is old._node and threading.current_thread().name == "r3-reader":
            paused.set()
            assert resume.wait(10)
        return original(view)

    monkeypatch.setattr(view_cls, "__iter__", iterator)

    def read():
        try:
            seen["result"] = engine.rank_chunks_by_ppr({"acme_corp": 1.0})
        except Exception as exc:
            seen["error"] = repr(exc)

    t = threading.Thread(target=read, name="r3-reader")
    t.start()
    try:
        assert paused.wait(10)
        assert svc.consolidate_entities(EntityConsolidator(0.85))["saved"]
    finally:
        resume.set()
        t.join(10)
    assert not t.is_alive()
    assert "error" not in seen, "QUERY_MIXED_GRAPH_GENERATIONS " + seen.get("error", "")
    assert seen["result"] == [("mc2:pin", 1.0)]
    assert (
        engine.graph is svc.graph and svc.graph is not old
    )  # between queries it follows the live graph


def test_the_ppr_cache_key_is_the_graph_it_scored(tmp_path, monkeypatch):
    """The structure signature and nx.pagerank read the same graph even when the swap lands between them."""
    svc = _service(tmp_path)
    engine, old = GraphQueryEngine(svc), svc.graph
    real = engine._calculate_pagerank

    def swap_then_score(cache_key):
        assert svc.consolidate_entities(EntityConsolidator(0.85))["saved"]
        return real(cache_key)

    monkeypatch.setattr(engine, "_calculate_pagerank", swap_then_score)
    scores = engine.personalized_pagerank(["acme_corps", "acme_corp"])
    (key,) = engine._ppr_cache
    signature_nodes = set(key[-1][0])
    assert signature_nodes == {str(n) for n in old}
    assert set(scores) == set(old), "PPR_SCORED_ANOTHER_GRAPH_THAN_ITS_CACHE_KEY"


# ------------------------------------------------------------------ F2: writes and saves serialize with the swap


def test_a_bayesian_write_during_consolidation_is_kept(tmp_path, monkeypatch):
    """Keel F2: an unlocked feedback write made while consolidation works on its copy must not be dropped by the
    swap. It waits for the publication, then lands on the published graph and stays pending (dirty).
    """
    from src.bayesian.bayesian_graph_sync import BayesianGraphSync

    svc = _service(tmp_path)
    c = EntityConsolidator(0.85)
    real = c.consolidate_all
    copied, finished, seen = threading.Event(), threading.Event(), {}

    def writer():
        try:
            assert copied.wait(10)
            seen["receipt"] = BayesianGraphSync(svc).update_graph_from_inference(
                {"results": {"unrelated_target": {"probabilities": {"true": 0.9}}}}
            )
        except Exception as exc:
            seen["error"] = repr(exc)
        finally:
            finished.set()

    def after_copy(graph):
        copied.set()
        seen["finished_inside_merge"] = finished.wait(0.5)
        return real(graph)

    monkeypatch.setattr(c, "consolidate_all", after_copy)
    t = threading.Thread(target=writer)
    t.start()
    result = svc.consolidate_entities(c)
    t.join(10)
    assert not t.is_alive() and "error" not in seen and result["saved"]
    assert seen["finished_inside_merge"] is False, "WRITE_NOT_SERIALIZED_WITH_SWAP"
    assert seen["receipt"]["edges_updated"] == 1
    confidence = svc.graph.edges["acme_corp", "unrelated_target"]["confidence"]
    assert confidence == pytest.approx(0.62), "ACKNOWLEDGED_BAYESIAN_WRITE_LOST"
    assert svc._persistence._dirty is True  # acknowledged, not yet saved: still pending


def test_a_bayesian_update_reads_back_from_the_graph_it_wrote(tmp_path, monkeypatch):
    """BayesianGraphSync holds write_lock from update to read-back: a swap between them would re-point the absorbed
    node's edge and the read-back would find no edge (AttributeError on None)."""
    from src.bayesian.bayesian_graph_sync import BayesianGraphSync

    svc = _service(tmp_path)
    svc.add_entity_node("zeta_target", "PERSON", {"text": "zeta_target"})
    svc.add_relationship("acme_corps", "related_to", "zeta_target")
    real, updated, consolidated, seen = (
        svc.update_edge_from_bayesian,
        threading.Event(),
        threading.Event(),
        {},
    )

    def update_then_pause(**kwargs):
        ok = real(**kwargs)
        updated.set()
        seen["swapped_before_read_back"] = consolidated.wait(0.5)
        return ok

    monkeypatch.setattr(svc, "update_edge_from_bayesian", update_then_pause)

    def writer():
        try:
            seen["receipt"] = BayesianGraphSync(svc).update_graph_from_inference(
                {"results": {"acme_corps": {"probabilities": {"true": 0.9}}}}
            )
        except Exception as exc:
            seen["error"] = repr(exc)

    def consolidate():
        seen["result"] = svc.consolidate_entities(EntityConsolidator(0.85))
        consolidated.set()

    w, c = threading.Thread(target=writer), threading.Thread(target=consolidate)
    w.start()
    assert updated.wait(10)
    c.start()
    w.join(10)
    c.join(10)
    assert not w.is_alive() and not c.is_alive() and seen["result"]["saved"]
    assert "error" not in seen, "READ_BACK_FROM_ANOTHER_GRAPH " + seen.get("error", "")
    assert (
        seen["swapped_before_read_back"] is False
        and seen["receipt"]["edges_updated"] >= 1
    )
    assert svc.graph.edges["acme_corp", "zeta_target"]["confidence"] == pytest.approx(
        0.7 * 0.5 + 0.3 * 0.9
    )


@pytest.mark.parametrize("route", ["save_graph", "persistence"])
def test_an_uncoordinated_save_cannot_land_between_save_and_swap(
    tmp_path, monkeypatch, route
):
    """Keel F2 second half: another save right after consolidation's save, before its swap, would write the old
    graph over the merged one (disk != memory). It must wait for the swap."""
    svc = _service(tmp_path)
    real = svc._persistence.save
    other = (
        (lambda: svc.save_graph(force=True))
        if route == "save_graph"
        else (lambda: real(force=True))
    )
    seen = {}

    def interleaved_save(*args, **kwargs):
        saved = real(*args, **kwargs)
        if kwargs.get("graph") is not None:
            seen["thread"] = t = threading.Thread(target=other)
            t.start()
            t.join(0.5)
            seen["landed_before_swap"] = not t.is_alive()
        return saved

    monkeypatch.setattr(svc._persistence, "save", interleaved_save)
    result = svc.consolidate_entities(EntityConsolidator(0.85))
    seen["thread"].join(10)
    assert result["saved"] and not seen["thread"].is_alive()
    fresh = GraphService(str(tmp_path))
    assert fresh.load_graph()
    equal = nx.node_link_data(fresh.graph) == json.loads(
        json.dumps(nx.node_link_data(svc.graph))
    )
    assert seen["landed_before_swap"] is False and equal, "SAVE_AND_SWAP_NOT_SERIALIZED"


# ------------------------------------------------------------------ the HTTP Bayesian network


def _wire_http(monkeypatch, svc, build):
    indexer, built, engine = object(), [], SimpleNamespace(networks=[])
    engine.set_network = engine.networks.append
    monkeypatch.setattr(h, "get_graph_service", lambda: (svc.ensure_loaded(), svc)[1])
    monkeypatch.setattr(h, "get_indexer", lambda: indexer)
    monkeypatch.setattr(h, "write_lock", lambda ix: threading.RLock(), raising=False)

    class Builder:
        def __init__(self, max_nodes):
            pass

        def build_network(self, graph):
            built.append(graph)
            return build(graph)

    monkeypatch.setattr(h, "NetworkBuilder", Builder)
    monkeypatch.setattr(h, "ProbabilisticQueryEngine", object)
    monkeypatch.setattr(
        h, "_nexus_processor", SimpleNamespace(probabilistic_query_engine=engine)
    )
    return built, engine


def test_http_consolidation_refreshes_the_bayesian_network(tmp_path, monkeypatch):
    svc = _service(tmp_path)
    built, engine = _wire_http(monkeypatch, svc, lambda g: ("net", set(g)))
    reply = asyncio.run(h.consolidate_entities())
    assert reply["saved"] is True and reply["bayesian_network_refreshed"] is True
    assert built == [svc.graph] and engine.networks == [("net", set(svc.graph))]
    assert "acme_corps" not in engine.networks[0][1]


def test_http_a_failed_network_rebuild_keeps_the_saved_reply(tmp_path, monkeypatch):
    svc = _service(tmp_path)

    def boom(graph):
        raise ValueError("BUILD_FAILED")

    built, engine = _wire_http(monkeypatch, svc, boom)
    reply = asyncio.run(h.consolidate_entities())
    assert reply["saved"] is True and reply["bayesian_network_refreshed"] is False
    assert engine.networks == []  # the old network stays in place
