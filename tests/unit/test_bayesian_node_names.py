"""A name as a person writes it reaches its network node, for every caller of the Bayesian engines.

The fused search asks the engine for the entity text it extracted ("Wilhelmina"); the node is "wilhelmina". Until
the engines mapped names, the Bayesian tier never answered inside unified_search for a name written with capitals.
The mapping is the whole name only (as given, then lower case with underscores). A word of the name is never
matched alone: an audit showed "New York" answered with the posterior of an unrelated node "york"."""
import networkx as nx
import pytest

from src.bayesian.node_names import node_for

NODES = {"wilhelmina", "guardspine", "reactor", "new_york", "york", "about", "st_louis"}


@pytest.mark.parametrize(
    "name, node",
    [
        ("wilhelmina", "wilhelmina"),  # the node's own spelling
        (
            "Wilhelmina",
            "wilhelmina",
        ),  # what the search path extracts from the acceptance query
        ("New York", "new_york"),  # normalized whole name
        ("St. Louis", "st_louis"),  # the graph drops periods from an entity id
        (None, None),  # not text: no node, and no exception
        (7, None),
        ("Old York", None),  # a word of the name is a node; the name is not
        ("York Minster", None),
        ("Wilhelmina Ashgrove", None),  # stored under one token: no partial match
        ("about york", None),
        ("Ashgrove", None),
        ("", None),
    ],
)
def test_node_for(name, node):
    assert node_for(name, NODES) == node


@pytest.mark.parametrize("name", ["New York", "St. Louis", "U.S. Steel", "Wilhelmina"])
def test_node_for_uses_the_id_rule_of_the_graph(name):
    """The second candidate is the id EntityService gives an entity of that name. If the two rules drift
    apart this fails."""
    from src.services.entity_service import EntityService

    node = EntityService._normalize_entity_text(None, name)
    assert node_for(name, {node}) == node


def test_node_for_prefers_the_name_as_given():
    assert node_for("New York", {"New York", "new_york", "york"}) == "New York"


def _graph():
    g = nx.DiGraph()
    g.add_edge("guardspine", "reactor", confidence=0.8, weight=2.0)
    g.add_edge("wilhelmina", "reactor", confidence=0.7, weight=1.5)
    g.add_edge("wilhelmina", "guardspine", confidence=0.6, weight=1.0)
    g.add_edge("york", "reactor", confidence=0.6, weight=1.0)
    return g


def _engine_with_network():
    pytest.importorskip("pgmpy")
    from src.bayesian import NetworkBuilder, ProbabilisticQueryEngine

    network = NetworkBuilder(max_nodes=1000).build_network(_graph())
    assert {"wilhelmina", "york"} <= set(network.nodes())
    return ProbabilisticQueryEngine(timeout_seconds=5.0, network=network)


def _ask(engine, name):
    return engine.query_conditional(network=None, query_vars=[name], evidence={})


@pytest.mark.parametrize("name", ["wilhelmina", "Wilhelmina"])
def test_engine_answers_for_a_name_as_written(name):
    answer = _ask(_engine_with_network(), name)
    assert answer is not None, f"no answer for {name!r}"
    probabilities = answer["results"]["wilhelmina"]["probabilities"]
    assert set(probabilities) == {"true", "false"}
    assert abs(sum(probabilities.values()) - 1.0) < 1e-6


@pytest.mark.parametrize(
    "name", ["New York", "Old York", "Wilhelmina Ashgrove", "Ashgrove Zebra"]
)
def test_engine_has_no_answer_for_a_name_that_is_no_node(name):
    """Control: a name that only shares a word with a node gets nothing. "york" itself still answers."""
    engine = _engine_with_network()
    assert _ask(engine, name) is None
    assert _ask(engine, "york") is not None


@pytest.mark.parametrize("name", [None, 7, ["york"]])
def test_engine_has_no_answer_and_does_not_raise_for_a_name_that_is_not_text(name):
    """As before the mapping existed: such a call gets None."""
    assert _ask(_engine_with_network(), name) is None


def _processor(entity, sync=None):
    from src.nexus.processor import NexusProcessor

    processor = NexusProcessor(
        vector_indexer=None,
        graph_query_engine=None,
        probabilistic_query_engine=_engine_with_network(),
        embedding_pipeline=None,
        reranker=None,
        rerank_enabled=False,
        bayesian_graph_sync=sync,
    )
    processor._extract_query_entity = lambda query: entity
    return processor


def test_search_path_bayesian_tier_answers_for_a_name_as_written():
    """The fused search's own tier, with the real engine: rows come back and the tier is not reported degraded.
    "Wilhelmina" is what the tier extracted on the GPU from "Wilhelmina Ashgrove zebra-quasar reactor"
    (tools/tritier/fusion-probe-r6.txt, 2026-12-04)."""
    status = {}
    rows = _processor("Wilhelmina")._query_bayesian_tier("any query", 5, status)
    assert "bayesian" not in status, status
    assert rows and {row["metadata"]["variable"] for row in rows} == {"wilhelmina"}
    assert abs(sum(row["score"] for row in rows) - 1.0) < 1e-6


class _Sync:
    """Stands where BayesianGraphSync stands; records what the tier feeds back to the graph."""

    def __init__(self):
        self.fed = []

    def update_graph_from_inference(self, results):
        self.fed.append(results)
        return {"edges_updated": 0}


@pytest.mark.parametrize("entity", ["New York", "Old York", "Wilhelmina Ashgrove"])
def test_search_path_reports_no_result_and_feeds_nothing_back_for_a_name_that_is_no_node(
    entity,
):
    """The audit's counterexample: the tier must stay degraded and must not push a posterior for another node
    into the graph. Positive control: for "york" the same tier answers and does feed back.
    """
    sync, status = _Sync(), {}
    assert _processor(entity, sync)._query_bayesian_tier("any query", 5, status) is None
    assert status == {"bayesian": "no result"} and sync.fed == []

    sync, status = _Sync(), {}
    assert _processor("York", sync)._query_bayesian_tier("any query", 5, status)
    assert status == {} and len(sync.fed) == 1


def _lightweight_engine():
    from src.bayesian.lightweight_bayesian import (
        LightweightBayesianNetwork,
        LightweightCPD,
    )
    from src.bayesian.lightweight_query_engine import LightweightQueryEngine

    network = LightweightBayesianNetwork([("york", "reactor")])
    states = ["true", "false"]
    network.add_cpds(
        LightweightCPD("york", 2, [[0.6], [0.4]], state_names={"york": states}),
        LightweightCPD(
            "reactor",
            2,
            [[0.8, 0.2], [0.2, 0.8]],
            state_names={"reactor": states, "york": states},
            evidence=["york"],
            evidence_card=[2],
        ),
    )
    return LightweightQueryEngine(network=network)


def test_lightweight_engine_maps_the_whole_name_only():
    engine = _lightweight_engine()
    answer = engine.query_conditional(query_vars=["York"], evidence={})
    assert answer is not None and set(answer["results"]) == {"york"}
    for name in ("New York", "Old York", "Ashgrove"):
        assert engine.query_conditional(query_vars=[name], evidence={}) is None
