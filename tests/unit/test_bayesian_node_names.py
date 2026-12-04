"""A name as a person writes it reaches its network node, for every caller of the Bayesian engines.

The fused search asks the engine for the entity text it extracted ("Wilhelmina"); the node is "wilhelmina". Until
the engines mapped names, only the stand-alone bayesian_inference handler did, so the Bayesian tier never answered
inside unified_search for a name written with capitals."""
import networkx as nx
import pytest

from src.bayesian.node_names import node_for

NODES = {"wilhelmina", "guardspine", "reactor", "new_york", "project"}


@pytest.mark.parametrize(
    "name, node",
    [
        ("wilhelmina", "wilhelmina"),  # the node's own spelling
        (
            "Wilhelmina",
            "wilhelmina",
        ),  # what the search path extracts from "Wilhelmina Ashgrove zebra-quasar reactor"
        (
            "Wilhelmina Ashgrove",
            "wilhelmina",
        ),  # a multi-word name stored under one token
        ("New York", "new_york"),  # normalized form
        ("Ashgrove", None),  # a word that is no node
        ("the project", "project"),  # a longer word of the name
        ("the", None),  # a stop word is never tried alone
        ("tell", None),
        ("", None),
    ],
)
def test_node_for(name, node):
    assert node_for(name, NODES) == node


def test_node_for_prefers_the_name_as_given():
    assert node_for("New York", {"New York", "new_york", "york"}) == "New York"


def _graph():
    g = nx.DiGraph()
    g.add_edge("guardspine", "reactor", confidence=0.8, weight=2.0)
    g.add_edge("wilhelmina", "reactor", confidence=0.7, weight=1.5)
    g.add_edge("wilhelmina", "guardspine", confidence=0.6, weight=1.0)
    return g


def _engine_with_network():
    pytest.importorskip("pgmpy")
    from src.bayesian import NetworkBuilder, ProbabilisticQueryEngine

    network = NetworkBuilder(max_nodes=1000).build_network(_graph())
    assert "wilhelmina" in set(network.nodes())
    return ProbabilisticQueryEngine(timeout_seconds=5.0, network=network)


@pytest.mark.parametrize("name", ["wilhelmina", "Wilhelmina", "Wilhelmina Ashgrove"])
def test_engine_answers_for_a_name_as_written(name):
    answer = _engine_with_network().query_conditional(
        network=None, query_vars=[name], evidence={}
    )
    assert answer is not None, f"no answer for {name!r}"
    probabilities = answer["results"]["wilhelmina"]["probabilities"]
    assert (
        set(probabilities) == {"true", "false"}
        and abs(sum(probabilities.values()) - 1.0) < 1e-6
    )


def test_engine_still_has_no_answer_for_a_name_that_is_no_node():
    """Control: the mapping does not invent a node."""
    assert (
        _engine_with_network().query_conditional(
            network=None, query_vars=["Ashgrove Zebra"], evidence={}
        )
        is None
    )


@pytest.mark.parametrize("entity", ["Wilhelmina", "Wilhelmina Ashgrove"])
def test_search_path_bayesian_tier_answers_for_a_name_as_written(entity):
    """The fused search's own tier, with the real engine: rows come back and the tier is not reported degraded.
    The two entities are what the tier extracted on the GPU from "Wilhelmina Ashgrove zebra-quasar reactor" and
    from "Wilhelmina Ashgrove" (tools/tritier/fusion-probe-r6.txt, 2026-12-04)."""
    from src.nexus.processor import NexusProcessor

    processor = NexusProcessor(
        vector_indexer=None,
        graph_query_engine=None,
        probabilistic_query_engine=_engine_with_network(),
        embedding_pipeline=None,
        reranker=None,
        rerank_enabled=False,
    )
    processor._extract_query_entity = lambda query: entity
    status = {}
    rows = processor._query_bayesian_tier("any query", 5, status)
    assert "bayesian" not in status, status
    assert rows and {row["metadata"]["variable"] for row in rows} == {"wilhelmina"}
    assert abs(sum(row["score"] for row in rows) - 1.0) < 1e-6


def test_lightweight_engine_answers_for_a_name_as_written():
    from src.bayesian.lightweight_bayesian import (
        LightweightBayesianNetwork,
        LightweightCPD,
    )
    from src.bayesian.lightweight_query_engine import LightweightQueryEngine

    network = LightweightBayesianNetwork([("wilhelmina", "reactor")])
    states = ["true", "false"]
    network.add_cpds(
        LightweightCPD(
            "wilhelmina", 2, [[0.6], [0.4]], state_names={"wilhelmina": states}
        ),
        LightweightCPD(
            "reactor",
            2,
            [[0.8, 0.2], [0.2, 0.8]],
            state_names={"reactor": states, "wilhelmina": states},
            evidence=["wilhelmina"],
            evidence_card=[2],
        ),
    )
    engine = LightweightQueryEngine(network=network)
    answer = engine.query_conditional(query_vars=["Wilhelmina Ashgrove"], evidence={})
    assert answer is not None and set(answer["results"]) == {"wilhelmina"}
    assert engine.query_conditional(query_vars=["Ashgrove"], evidence={}) is None
