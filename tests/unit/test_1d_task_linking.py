"""1D unit tests: metadata filters (nexus/metadata_filter.py), task recall (HippoRagService.retrieve_from_task) and
the vector-only fallback's n_results clamp. No model, no Chroma: plain fakes over the exact calls the code makes."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import networkx as nx
import numpy as np
import pytest

from src.mcp.tools.vector_search import VectorSearchTool
from src.nexus import metadata_filter as mf
from src.services.hipporag_service import (
    MAX_TASK_HOPS,
    MAX_TASK_RESULTS,
    HippoRagService,
)


# ------------------------------------------------------------------ metadata_filter.parse


def test_parse_no_filter_no_offset_is_the_old_call():
    assert mf.parse({"query": "q"}) == (None, 0, None)
    assert mf.parse({"query": "q", "project": None, "bead": None, "offset": None}) == (
        None,
        0,
        None,
    )


def test_parse_offset_none_skips_the_limit_check_like_an_absent_offset():
    assert mf.parse({"offset": None, "limit": 0}) == (None, 0, None)
    assert mf.parse({"limit": 0}) == (None, 0, None)


def test_parse_filters_and_offset():
    assert mf.parse({"project": "alpha", "who": "me", "offset": 7, "limit": 3}) == (
        {"project": "alpha", "who": "me"},
        7,
        None,
    )
    assert mf.parse({"offset": mf.MAX_OFFSET})[1:] == (mf.MAX_OFFSET, None)


@pytest.mark.parametrize(
    "args",
    [
        {"project": ""},
        {"project": " "},
        {"project": ["alpha"]},
        {"project": "a\nb"},
        {"project": "a\x7f"},
        {"bead": "has space"},
        {"bead": ""},
        {"who": 5},
        {"when": ""},
        {"offset": -1},
        {"offset": True},
        {"offset": "1"},
        {"offset": 1.0},
        {"offset": mf.MAX_OFFSET + 1},
        {"project": "alpha", "limit": 0},
        {"project": "alpha", "limit": True},
        {"project": "alpha", "limit": 101},
        {"offset": 0, "limit": "5"},
    ],
)
def test_parse_refuses(args):
    filters, offset, problem = mf.parse(args)
    assert (filters, offset) == (None, 0)
    assert problem and problem.startswith("invalid")


# ------------------------------------------------------------------ matches / eligible_ids / empty_reason


def test_project_membership_is_exact_for_v2_and_legacy_rows():
    v2 = {"project": '["guard","guardspine"]'}
    assert mf.matches(v2, {"project": "guard"}) and mf.matches(
        v2, {"project": "guardspine"}
    )
    assert not mf.matches(v2, {"project": "guar"})
    assert not mf.matches(v2, {"project": '["guard","guardspine"]'})
    assert mf.matches({"project": "guardspine"}, {"project": "guardspine"})
    assert not mf.matches({"project": "guardspine"}, {"project": "guard"})
    assert not mf.matches({}, {"project": "guard"})


def test_scalar_keys_are_exact_and_and_together():
    meta = {"project": "alpha", "bead": "lane-a1", "who": "me", "when": "2026-11-20"}
    assert mf.matches(meta, {"bead": "lane-a1", "who": "me", "project": "alpha"})
    assert not mf.matches(meta, {"bead": "lane-a"})
    assert not mf.matches(meta, {"bead": "lane-a1", "who": "you"})


def test_eligible_ids_sorted_and_fail_closed():
    collection = MagicMock()
    collection.get.return_value = {
        "ids": ["c", "a", "b"],
        "metadatas": [{"project": "x"}, {"project": "x"}, None],
    }
    assert mf.eligible_ids(
        SimpleNamespace(collection=collection), {"project": "x"}
    ) == ["a", "c"]
    collection.get.assert_called_once_with(include=["metadatas"])
    assert mf.eligible_ids(SimpleNamespace(collection=None), {"project": "x"}) == []
    assert mf.eligible_ids(object(), {"project": "x"}) == []


def test_empty_reason():
    assert (
        mf.empty_reason({"project": "x"}, 0)
        == "No memories match the filter (project=x) for this query."
    )
    assert mf.empty_reason(None, 20) == "No results at offset 20."
    # an explicit offset 0 and no filter: no empty "filter ()" in the reason
    assert mf.empty_reason(None, 0) == "No results for this query."
    assert mf.empty_reason({}, 0) == "No results for this query."


# ------------------------------------------------------------------ retrieve_from_task


class Rows:
    """The two collection.get shapes retrieve_from_task uses: where={"bead": ...} and ids=[...]."""

    def __init__(self, rows):
        self.rows = rows  # id -> (text, metadata)

    def get(self, where=None, ids=None, include=None):
        keep = [
            i
            for i in sorted(self.rows)
            if (ids is None or i in ids)
            and (where is None or self.rows[i][1].get("bead") == where["bead"])
        ]
        return {
            "ids": keep,
            "documents": [self.rows[i][0] for i in keep],
            "metadatas": [self.rows[i][1] for i in keep],
        }


def chain_world(length=4):
    """seed -> e0 -> e1 -> ... ; chunk ci mentions ei. seed is alpha, c1 is beta, others alpha."""
    g = nx.DiGraph()
    rows = {"seed": ("seed text", {"bead": "lane-t1", "project": '["alpha"]'})}
    g.add_node("seed", type="chunk")
    for i in range(length):
        g.add_node(f"e{i}", type="entity")
        if i:
            g.add_edge(f"e{i - 1}", f"e{i}")
        g.add_node(f"c{i}", type="chunk")
        g.add_edge(f"c{i}", f"e{i}")
        rows[f"c{i}"] = (f"text {i}", {"project": "beta" if i == 1 else '["alpha"]'})
    g.add_edge("seed", "e0")
    service = HippoRagService(
        graph_service=SimpleNamespace(get_graph=lambda: g), entity_service=object()
    )
    return service, SimpleNamespace(collection=Rows(rows)), g


def ids(got):
    return [r["chunk_id"] for r in got["results"]]


def test_task_recall_hops_scores_and_project():
    service, index, _ = chain_world()
    got = service.retrieve_from_task("lane-t1", index, max_hops=2)
    assert got["status"] == "ok" and got["seed_ids"] == ["seed"]
    assert ids(got) == ["seed", "c0", "c1", "c2"]
    assert [r["score"] for r in got["results"]] == [1.0, 0.5, 1 / 3, 0.25]
    assert ids(service.retrieve_from_task("lane-t1", index, max_hops=0)) == [
        "seed",
        "c0",
    ]
    assert ids(
        service.retrieve_from_task("lane-t1", index, project="alpha", max_hops=2)
    ) == ["seed", "c0", "c2"]
    assert ids(service.retrieve_from_task("lane-t1", index, max_hops=2, top_k=2)) == [
        "seed",
        "c0",
    ]
    assert service.retrieve_from_task("lane-t1", index, project="alph")["results"] == []


def test_task_recall_max_hops_past_the_end_of_the_graph():
    service, index, _ = chain_world(length=2)
    got = service.retrieve_from_task("lane-t1", index, max_hops=MAX_TASK_HOPS)
    assert ids(got) == ["seed", "c0", "c1"]


def test_task_recall_degraded_and_absent():
    service, index, g = chain_world()
    assert service.retrieve_from_task("lane-zz", index) == {
        "status": "ok",
        "results": [],
        "seed_ids": [],
    }
    g.remove_node("seed")
    got = service.retrieve_from_task("lane-t1", index)
    assert got["status"] == "degraded" and ids(got) == ["seed"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"bead": "has space"},
        {"bead": 5},
        {"project": ""},
        {"project": ["alpha"]},
        {"max_hops": -1},
        {"max_hops": True},
        {"max_hops": False},
        {"max_hops": MAX_TASK_HOPS + 1},
        {"max_hops": 1.0},
        {"top_k": 0},
        {"top_k": True},
        {"top_k": MAX_TASK_RESULTS + 1},
        {"top_k": "5"},
    ],
)
def test_task_recall_refuses(kwargs):
    service, index, _ = chain_world()
    args = dict({"bead": "lane-t1"}, **kwargs)
    bead = args.pop("bead")
    assert service.retrieve_from_task(bead, index, **args) == {
        "status": "invalid",
        "results": [],
        "seed_ids": [],
    }


def test_task_recall_accepts_the_bounds():
    service, index, _ = chain_world()
    assert (
        service.retrieve_from_task(
            "lane-t1", index, max_hops=MAX_TASK_HOPS, top_k=MAX_TASK_RESULTS
        )["status"]
        == "ok"
    )
    assert (
        service.retrieve_from_task("lane-t1", index, max_hops=0, top_k=1)["status"]
        == "ok"
    )


# ------------------------------------------------------------------ vector-only fallback n_results


def fallback_tool():
    tool = VectorSearchTool.__new__(VectorSearchTool)
    collection = MagicMock()
    collection.query.return_value = {
        "ids": [[]],
        "documents": [[]],
        "metadatas": [[]],
        "distances": [[]],
    }
    embedder = MagicMock()
    embedder.encode_single.return_value = np.zeros(3)
    tool.config, tool._embedder, tool._chunker = {}, embedder, None
    tool._indexer = SimpleNamespace(collection=collection, check_query=lambda q: None)
    return tool, collection


POOL = mf.MAX_OFFSET + mf.MAX_LIMIT


@pytest.mark.parametrize(
    "ids_, limit, offset, wanted",
    [
        (None, 5, None, 5),  # the old call (no offset): unchanged, n_results = limit
        (None, 5, 0, POOL),
        (None, 5, 20, POOL),
        (["a", "b", "c"], 10, 0, 3),
        (["a", "b", "c"], 2, 0, 3),
        (["a", "b", "c"], 10, 1000, 3),
        ([f"i{n}" for n in range(2000)], 10, 0, POOL),
    ],
)
def test_fallback_asks_for_one_fixed_pool_never_more_than_eligible(
    ids_, limit, offset, wanted
):
    tool, collection = fallback_tool()
    paged = {} if offset is None else {"offset": offset}
    assert tool.execute("q", limit, ids=ids_, **paged) == []
    assert collection.query.call_args.kwargs["n_results"] == wanted
    assert ("ids" in collection.query.call_args.kwargs) == (ids_ is not None)


def ann_tool(n_rows):
    """A collection whose answer depends on n_results, the way an approximate index can: every n gives its own
    order. Pages are slices of one ranking only if every page asks the same n_results.
    """
    tool, collection = fallback_tool()
    rows = [f"r{i}" for i in range(n_rows)]

    def query(query_embeddings, n_results, ids=None):
        pick = sorted(
            ids if ids is not None else rows,
            key=lambda r: (int(r[1:]) * (n_results + 7)) % 101,
        )[:n_results]
        return {
            "ids": [pick],
            "documents": [pick],
            "metadatas": [[{} for _ in pick]],
            "distances": [[0.0 for _ in pick]],
        }

    collection.query.side_effect = query
    return tool, rows


@pytest.mark.parametrize("filtered", [False, True])
def test_fallback_pages_are_disjoint_slices_of_one_ranking(filtered):
    tool, rows = ann_tool(60)
    only = {"ids": rows[:50]} if filtered else {}
    whole = [r["text"] for r in tool.execute("q", 30, offset=0, **only)]
    assert len(whole) == 30
    pages = [
        [r["text"] for r in tool.execute("q", 10, offset=o, **only)]
        for o in (0, 10, 20)
    ]
    assert sum(pages, []) == whole
    assert len(set(whole)) == 30
    every = [r["text"] for r in tool.execute("q", 60, offset=0, **only)]
    assert len(every) == (50 if filtered else 60)
    assert [r["text"] for r in tool.execute("q", 10, offset=45, **only)] == every[45:55]


def test_fallback_empty_ids_ranks_nothing():
    tool, collection = fallback_tool()
    assert tool.execute("q", 5, ids=[]) == []
    collection.query.assert_not_called()
