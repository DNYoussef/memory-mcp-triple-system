"""A1 retrieval: seeds, phrase matching, seed weights and reported scores.

Real GraphService / GraphQueryEngine / HippoRagService on small in-memory graphs.
Only NER is stubbed. The ingest-then-query guards (T1i, T1j) need real spaCy and
live in tests/integration/test_retrieval_ingest_query.py.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.nexus.processor import NexusProcessor
from src.services.graph_query_engine import GraphQueryEngine
from src.services.graph_service import GraphService
from src.services.hipporag_service import HippoRagService


class StubNER:
    """Reports each listed name that appears in the text, nothing else."""

    nlp = None

    def __init__(self, *names):
        self.names = names

    def extract_entities(
        self, text, strict=False
    ):  # the deployed query path asks for strict=True
        return [
            {"text": n, "type": "ORG", "start": 0, "end": len(n)}
            for n in self.names
            if n in text
        ]


def _graph(tmp_path, chunks, names=None):
    """chunks: [(chunk_id, [entity_id, ...])] in insertion order (oldest first)."""
    names = names or {}
    gs = GraphService(data_dir=str(tmp_path))
    for cid, ents in chunks:
        gs.add_chunk_node(cid, {"text": cid})
        for e in ents:
            if gs.get_node(e) is None:
                gs.add_entity_node(
                    e, "ORG", {"text": names.get(e, e.replace("_", " "))}
                )
            gs.add_relationship(cid, "mentions", e)
    return gs


def _ids(results):
    return [r.chunk_id if hasattr(r, "chunk_id") else r["chunk_id"] for r in results]


# ---- T1a / T1l / T1g: order of the primary score and of exact ties ----


def test_t1a_exact_ties_keep_insertion_order(tmp_path):
    gs = _graph(tmp_path, [("old", ["seed", "a1"]), ("new", ["seed", "b1"])])
    h = HippoRagService(gs, StubNER("Seed"))
    assert _ids(h.retrieve_multi_hop("Seed", top_k=5)) == ["old", "new"]


@pytest.mark.parametrize(
    "detailed, pings, ner, query",
    [
        (  # astra: migration runbook vs three newer status pings
            ["london", "paris", "migration", "cutover", "rollback", "dns"],
            ["london", "paris", "status"],
            ("London", "Paris"),
            "London Paris migration status",
        ),
        (  # sol: detailed failure note vs three newer near-duplicates
            ["deploy", "outage", "root_cause", "remediation", "rollback"],
            ["deploy", "outage", "update"],
            ("Deploy", "Outage"),
            "Deploy Outage",
        ),
    ],
)
def test_t1l_newer_repetitive_notes_do_not_crowd_out_detailed_note(
    tmp_path, detailed, pings, ner, query
):
    chunks = [("detailed", detailed)] + [(f"ping{i}", pings) for i in range(3)]
    h = HippoRagService(_graph(tmp_path, chunks), StubNER(*ner))
    assert _ids(h.retrieve_multi_hop(query, top_k=5))[0] == "detailed"


def test_t1g_higher_primary_outranks_older_chunk(tmp_path):
    gs = _graph(tmp_path, [("one_seed", ["alpha"]), ("two_seeds", ["alpha", "bravo"])])
    h = HippoRagService(gs, StubNER("Alpha", "Bravo"))
    assert _ids(h.retrieve_multi_hop("Alpha Bravo", top_k=5))[0] == "two_seeds"


# ---- T1h: reported scores ----


def _strictly_decreasing(xs):
    return all(a > b for a, b in zip(xs, xs[1:]))


@pytest.mark.parametrize(
    "hi, lo", [(0.432709765, 0.432669419), (0.484936586, 0.484934356)]
)
def test_t1h_scores_strictly_decrease_through_tier_and_hybrid_rank(tmp_path, hi, lo):
    gs = _graph(
        tmp_path,
        [("c_hi", ["alpha"]), ("c_lo", ["bravo"]), ("c_tie", ["bravo"])],
    )
    engine = GraphQueryEngine(gs)
    engine.personalized_pagerank = lambda **_kw: {"alpha": hi, "bravo": lo}
    raw = engine.retrieve_multi_hop("alpha bravo", top_k=10)
    assert _ids(raw) == ["c_hi", "c_lo", "c_tie"]
    scores = [r["score"] for r in raw]
    assert all(s > 0 for s in scores) and _strictly_decreasing(scores)

    proc = NexusProcessor(
        vector_indexer=MagicMock(),
        graph_query_engine=engine,
        probabilistic_query_engine=MagicMock(),
        embedding_pipeline=MagicMock(),
    )
    tier = proc._query_hipporag_tier("alpha bravo", 10)
    assert _strictly_decreasing([r["score"] for r in tier])
    assert [r["id"] for r in proc.rank(tier)] == ["c_hi", "c_lo", "c_tie"]


def test_t1h_thousand_results_stay_positive_and_decreasing(tmp_path):
    chunks = [(f"c{i:04d}", ["one"]) for i in range(1002)] + [("last", ["half"])]
    engine = GraphQueryEngine(_graph(tmp_path, chunks))
    ranked = engine.rank_chunks_by_ppr({"one": 1.0, "half": 0.499750623}, top_k=1003)
    scores = [s for _, s in ranked]
    assert len(scores) == 1003 and ranked[-1][0] == "last"
    assert all(s > 0 for s in scores) and _strictly_decreasing(scores)


# ---- T1b: word-boundary phrase matcher ----


def test_t1b_phrase_matcher(tmp_path):
    gs = _graph(
        tmp_path,
        [
            ("c1", ["proprioceptive_ai", "united_states", "guardspine", "auditor"]),
            ("c2", ["a", "in", "the", "2", "planning"]),
        ],
        names={"proprioceptive_ai": "Proprioceptive AI", "guardspine": "GuardSpine"},
    )
    gs.graph.add_node("python", type="entity", text="Python", metadata={})
    gs.graph.add_node("us_alias", type="entity", metadata={"name": "United States"})
    m = GraphQueryEngine(gs)._extract_query_entities
    assert m("What is Proprioceptive AI?") == ["proprioceptive_ai"]
    assert m("what happened in United States") == ["united_states"]
    assert m("united-states policy") == ["united_states"]
    assert sorted(m("GuardSpine's auditor, validation")) == ["auditor", "guardspine"]
    assert m("I write Python") == ["python"]
    assert m("what are the holes in the plan") == []


def test_t1b_name_only_in_metadata_name_matches(tmp_path):
    gs = GraphService(data_dir=str(tmp_path))
    gs.graph.add_node("usa_node", type="entity", metadata={"name": "United States"})
    assert GraphQueryEngine(gs)._extract_query_entities("visit United States") == [
        "usa_node"
    ]


# ---- T1c / T1k: bounded, name-deduplicated fallback ----


def test_t1c_fallback_fills_second_seed_and_skips_same_name_junk(tmp_path):
    gs = _graph(
        tmp_path,
        [
            ("c1", ["guardspine", "holes"]),
            ("c2", ["guardspine", "holes"]),
            ("c3", ["guardspine", "##_guardspine"]),
        ],
        names={"guardspine": "GuardSpine", "##_guardspine": "## GuardSpine"},
    )
    h = HippoRagService(gs, StubNER("GuardSpine"))
    assert h._get_query_nodes("what are the holes in GuardSpine") == [
        "guardspine",
        "holes",
    ]


def test_t1c_fallback_skips_other_node_with_the_ner_seeds_name(tmp_path):
    # The NER seed 'guardspine,_inc' is not the canonical node for its name
    # "guardspine inc"; the rarer canonical node 'guardspine_inc' must not take
    # the second slot from 'holes'.
    gs = _graph(
        tmp_path,
        [
            ("c1", ["guardspine,_inc", "holes"]),
            ("c2", ["guardspine,_inc", "holes"]),
            ("c3", ["guardspine_inc"]),
        ],
        names={
            "guardspine,_inc": "GuardSpine, Inc.",
            "guardspine_inc": "GuardSpine Inc",
        },
    )
    h = HippoRagService(gs, StubNER("GuardSpine, Inc."))
    assert h._get_query_nodes("what are the holes in GuardSpine, Inc.") == [
        "guardspine,_inc",
        "holes",
    ]


PHRASES = ["amber", "birch", "cedar", "delta", "ember"]
PHRASES += ["fjord", "grove", "harbor", "iris", "jade"]


def test_t1k_fallback_cannot_multiply_one_seed(tmp_path):
    chunks = [("target", ["xenon", "own1"])]
    chunks += [("other_x1", ["xenon", "misc1"]), ("other_x2", ["xenon", "misc2"])]
    chunks += [(f"distract_{p}", [p, f"miscd{i}"]) for i, p in enumerate(PHRASES)]
    h = HippoRagService(_graph(tmp_path, chunks), StubNER("Xenon"))
    query = "Xenon " + " ".join(PHRASES)
    assert len(h._get_query_nodes(query)) == 2
    assert _ids(h.retrieve_multi_hop(query, top_k=20)).index("target") < 2


# ---- T1d: the handler prints the seeds retrieval used ----


def test_t1d_handler_lists_real_seeds(tmp_path):
    from src.mcp.request_router import handle_hipporag_retrieve

    gs = _graph(tmp_path, [("chunk_one", ["auditor"])])
    tool = SimpleNamespace(
        hipporag_service=HippoRagService(gs, StubNER("ANALYSIS")), graph_service=gs
    )
    out = handle_hipporag_retrieve({"query": "ANALYSIS of the auditor"}, tool)
    text = "".join(c["text"] for c in out["content"])
    assert "Seeds: auditor" in text


# ---- T1e: seeds go straight to PPR ----


def test_t1e_multi_hop_matches_single_hop(tmp_path):
    gs = _graph(tmp_path, [("old", ["seed", "a1"]), ("new", ["seed", "b1"])])
    gs.add_relationship("a1", "related_to", "far")
    h = HippoRagService(gs, StubNER("Seed"))
    assert _ids(h.retrieve_multi_hop("Seed", max_hops=3)) == _ids(h.retrieve("Seed"))


# ---- T1f: 1/degree seed weights ----


def test_t1f_rare_seed_outweighs_hub(tmp_path):
    chunks = [(f"h{i}", ["hub"]) for i in range(19)] + [("both", ["hub", "rare"])]
    engine = GraphQueryEngine(_graph(tmp_path, chunks))
    w = engine._create_personalization_vector(["hub", "rare"])
    assert w["rare"] == pytest.approx(20 * w["hub"])
    assert sum(w.values()) == pytest.approx(1.0)


# ---- merge 2026-12-03: the deployed token fallback survives Plan A's seed top-up ----


def test_node_id_query_without_ner_falls_back_to_token_match(tmp_path):
    """NER finds nothing and the query is a node id (oracle gate F queries "entity:a"): the deployed keyword
    fallback seeds PPR from it, so the multi-hop read is not empty."""
    gs = _graph(
        tmp_path,
        [("c1", ["entity:a"]), ("c2", ["entity:a", "entity:b"])],
        {"entity:a": "a", "entity:b": "b"},
    )
    h = HippoRagService(gs, StubNER())
    assert set(_ids(h.retrieve_multi_hop("entity:a", max_hops=1, top_k=100))) == {
        "c1",
        "c2",
    }


# ---- fix 2026-12-04: a fill seed refines the named seeds, it does not outweigh them ----


def test_fill_seed_does_not_outrank_the_named_seed(tmp_path):
    # 'guardspine' is a hub (12 chunks), 'status' a rare word (3 chunks): by 1/degree
    # alone the rare fill word would take 80 percent of the restart mass.
    chunks = [(f"g{i}", ["guardspine"]) for i in range(10)]
    chunks += [("s_only", ["status", "other"])]
    chunks += [("both1", ["guardspine", "status"]), ("both2", ["guardspine", "status"])]
    gs = _graph(tmp_path, chunks, names={"guardspine": "GuardSpine"})
    h = HippoRagService(gs, StubNER("GuardSpine"))
    query = "What is the status of GuardSpine?"
    fill = []
    assert h._get_query_nodes(query, fill) == ["guardspine", "status"]
    assert fill == ["status"]
    # both seeds first, then the named entity's chunks, the fill word's own chunk last
    expected = ["both1", "both2"] + [f"g{i}" for i in range(10)] + ["s_only"]
    assert _ids(h.retrieve_multi_hop(query, top_k=13)) == expected


def test_fill_seed_weight_is_at_most_half_the_weakest_named_seed(tmp_path):
    chunks = [(f"h{i}", ["hub"]) for i in range(19)] + [("both", ["hub", "rare"])]
    engine = GraphQueryEngine(_graph(tmp_path, chunks))
    w = engine._create_personalization_vector(["hub", "rare"], fill=["rare"])
    assert w["hub"] == pytest.approx(2 * w["rare"])
    assert sum(w.values()) == pytest.approx(1.0)
    # a fill seed that is itself the hub keeps its smaller 1/degree weight
    w = engine._create_personalization_vector(["hub", "rare"], fill=["hub"])
    assert w["rare"] == pytest.approx(20 * w["hub"])
    # no named seed, nothing to protect: 1/degree as before
    w = engine._create_personalization_vector(["hub", "rare"], fill=["hub", "rare"])
    assert w["rare"] == pytest.approx(20 * w["hub"])
    # two named seeds: the cap comes from the weaker one (the hub), not from 'mid'
    chunks = [(f"h{i}", ["hub"]) for i in range(8)]
    chunks += [("m1", ["mid"]), ("m2", ["mid"]), ("r", ["rare"])]
    engine = GraphQueryEngine(_graph(tmp_path / "three", chunks))
    w = engine._create_personalization_vector(["hub", "mid", "rare"], fill=["rare"])
    assert w["hub"] == pytest.approx(2 * w["rare"])
    assert w["mid"] == pytest.approx(4 * w["hub"])


# ---- review 2026-12-05 (Keel r20): no-fill callers, the retry path, call isolation ----


def test_no_fill_public_engine_keeps_the_one_over_degree_vector(tmp_path):
    chunks = [(f"h{i}", ["hub"]) for i in range(19)] + [("both", ["hub", "rare"])]
    engine = GraphQueryEngine(_graph(tmp_path, chunks))
    weights = {"hub": 1 / 20, "rare": 1.0}
    total = sum(weights.values())
    old = {n: w / total for n, w in weights.items()}
    expected = engine._execute_pagerank(old, 0.85, 100, 1e-6)
    assert engine.personalized_pagerank(["hub", "rare"]) == expected
    # a fill id that is not a seed neither creates nor suppresses one
    assert engine.personalized_pagerank(["hub", "rare"], fill=["missing"]) == expected


def test_no_ner_token_seeds_are_not_fill(tmp_path):
    chunks = [(f"h{i}", ["hub"]) for i in range(19)] + [("both", ["hub", "rare"])]
    h = HippoRagService(_graph(tmp_path, chunks), StubNER())
    fill = []
    assert h._get_query_nodes("hub rare", fill) == ["hub", "rare"]
    assert fill == []
    real = h.graph_query_engine.personalized_pagerank
    seen = []

    def recording(*args, **kwargs):
        seen.append(kwargs.get("fill"))
        return real(*args, **kwargs)

    h.graph_query_engine.personalized_pagerank = recording
    assert h.retrieve_multi_hop("hub rare")
    assert seen == [[]]


def test_convergence_retry_keeps_the_capped_vector(tmp_path, monkeypatch):
    import networkx as nx

    chunks = [(f"h{i}", ["hub"]) for i in range(19)] + [("both", ["hub", "rare"])]
    engine = GraphQueryEngine(_graph(tmp_path, chunks))
    expected = engine._create_personalization_vector(["hub", "rare"], fill=["rare"])

    def fail_first(*args, **kwargs):
        raise nx.PowerIterationFailedConvergence(100)

    engine._execute_pagerank = fail_first
    monkeypatch.setattr(nx, "pagerank", lambda graph, **kw: kw["personalization"])
    assert engine.personalized_pagerank(["hub", "rare"], fill=["rare"]) == expected


def test_fill_does_not_leak_between_calls(tmp_path):
    # 'status' is a fill seed in the second call and a primary (token) seed in the third
    chunks = [(f"g{i}", ["guardspine"]) for i in range(5)]
    chunks += [("both", ["guardspine", "status"]), ("status_only", ["status"])]
    h = HippoRagService(_graph(tmp_path, chunks), StubNER("GuardSpine"))
    real = h.graph_query_engine.personalized_pagerank
    seen = []

    def recording(*args, **kwargs):
        seen.append(list(kwargs["fill"]))
        return real(*args, **kwargs)

    h.graph_query_engine.personalized_pagerank = recording
    h.retrieve_multi_hop("GuardSpine")
    h.retrieve_multi_hop("GuardSpine status")
    h.retrieve_multi_hop("guardspine status")
    assert seen == [[], ["status"], []]


def test_no_ner_single_token_seed_is_primary_and_its_phrase_fill_is_capped(tmp_path):
    chunks = [(f"h{i}", ["hub"]) for i in range(10)]
    chunks += [("both", ["hub", "rare_phrase"])]
    h = HippoRagService(_graph(tmp_path, chunks), StubNER())
    fill = []
    nodes = h._get_query_nodes("hub rare phrase", fill)
    assert nodes == ["hub", "rare_phrase"]
    assert fill == ["rare_phrase"]
    w = h.graph_query_engine._create_personalization_vector(nodes, fill)
    assert w["hub"] == pytest.approx(2 * w["rare_phrase"])


# ---- fix 2026-12-05: keyword seeds (NER named nothing) weigh the same ----


def test_keyword_seeds_rank_by_words_matched_then_by_rarity(tmp_path):
    # NER finds nothing, so every matching token is a keyword seed. By 1/degree alone
    # 'pilot' (1 chunk) would hold about 70 percent of the restart mass and its chunk
    # would lead; the chunk that matches two of the three words must lead instead,
    # then the chunks of one word, the rarer word first.
    chunks = [(f"g{i}", ["guardspine"]) for i in range(10)]
    chunks += [("two_words", ["guardspine", "status"])]
    chunks += [("s1", ["status"]), ("s2", ["status"]), ("rare_word", ["pilot"])]
    h = HippoRagService(_graph(tmp_path, chunks), StubNER())
    query = "guardspine pilot status"
    keyword = []
    nodes = h._get_query_nodes(query, keyword=keyword)
    assert nodes == ["guardspine", "pilot", "status"]
    assert keyword == nodes
    ids = _ids(h.retrieve_multi_hop(query, top_k=14))
    assert ids[:2] == ["two_words", "rare_word"]
    assert set(ids[2:4]) == {"s1", "s2"}


def test_keyword_seed_weights(tmp_path):
    chunks = [(f"h{i}", ["hub"]) for i in range(19)] + [("both", ["hub", "rare"])]
    engine = GraphQueryEngine(_graph(tmp_path, chunks))
    # hub has degree 20 and rare degree 1; a keyword seed weighs 1 + 1/degree
    w = engine._create_personalization_vector(["hub", "rare"], keyword=["hub", "rare"])
    assert w["rare"] / w["hub"] == pytest.approx(2.0 / 1.05)
    assert sum(w.values()) == pytest.approx(1.0)
    # a fill seed beside one keyword seed is still held to half of it
    w = engine._create_personalization_vector(
        ["hub", "rare"], fill=["rare"], keyword=["hub"]
    )
    assert w["hub"] == pytest.approx(2 * w["rare"])
    # a seed that is not a keyword seed keeps 1/degree beside one that is
    w = engine._create_personalization_vector(["hub", "rare"], keyword=["rare"])
    assert w["rare"] == pytest.approx(40 * w["hub"])


def test_keyword_bonus_is_one_whatever_the_number_of_seeds(tmp_path):
    chunks = [("two_rare", ["rare_a", "rare_b"])]
    chunks += [(f"common{i}", ["one", "first", "david"]) for i in range(20)]
    engine = GraphQueryEngine(_graph(tmp_path, chunks))
    seeds = ["rare_a", "rare_b", "one", "first", "david"]
    w = engine._create_personalization_vector(seeds, keyword=seeds)
    # degree 1 gives 1 + 1 = 2.0; degree 20 gives 1 + 1/20 = 1.05
    raw = {s: 2.0 if s.startswith("rare") else 1.05 for s in seeds}
    total = sum(raw.values())
    assert w == pytest.approx({s: v / total for s, v in raw.items()})
    # two rare seeds outweigh three common ones
    assert w["rare_a"] + w["rare_b"] > w["one"] + w["first"] + w["david"]


def test_keyword_seeds_keep_a_rare_exact_word(tmp_path):
    # twenty older chunks hold the common word, one newer chunk the exact word
    chunks = [(f"status{i}", ["status"]) for i in range(20)] + [("exact", ["xenolith"])]
    h = HippoRagService(_graph(tmp_path, chunks), StubNER())
    assert _ids(h.retrieve_multi_hop("xenolith status", top_k=10))[0] == "exact"


def test_ner_named_seeds_are_not_keyword_seeds(tmp_path):
    # the same instance: a keyword query, a query NER names, a keyword query again
    chunks = [(f"g{i}", ["guardspine"]) for i in range(5)]
    chunks += [("both", ["guardspine", "status"]), ("status_only", ["status"])]
    h = HippoRagService(_graph(tmp_path, chunks), StubNER("GuardSpine"))
    real = h.graph_query_engine.personalized_pagerank
    seen = []

    def recording(*args, **kwargs):
        seen.append(list(kwargs["keyword"]))
        return real(*args, **kwargs)

    h.graph_query_engine.personalized_pagerank = recording
    h.retrieve_multi_hop("guardspine status")
    h.retrieve_multi_hop("GuardSpine status")
    h.retrieve_multi_hop("guardspine status")
    assert seen == [["guardspine", "status"], [], ["guardspine", "status"]]


# ---- review 2026-12-05 (Keel r23): keyword seeds at the edges ----


def test_ner_names_missing_from_the_graph_still_give_keyword_seeds(tmp_path):
    chunks = [(f"g{i}", ["guardspine"]) for i in range(10)]
    chunks += [("both", ["guardspine", "status"]), ("s", ["status"])]
    h = HippoRagService(_graph(tmp_path, chunks), StubNER("Missing"))
    query = "Missing guardspine status"
    fill, keyword = [], []
    assert h._get_query_nodes(query, fill, keyword) == ["guardspine", "status"]
    assert keyword == ["guardspine", "status"] and fill == []
    named_nothing = _ids(h.retrieve_multi_hop("guardspine status", top_k=10))
    assert _ids(h.retrieve_multi_hop(query, top_k=10)) == named_nothing


def test_single_keyword_seed_keeps_its_phrase_fill_as_fill(tmp_path):
    chunks = [(f"h{i}", ["hub"]) for i in range(10)]
    chunks += [(f"r{i}", ["rare_phrase"]) for i in range(4)]
    h = HippoRagService(_graph(tmp_path, chunks), StubNER())
    fill, keyword = [], []
    nodes = h._get_query_nodes("hub rare phrase", fill, keyword)
    assert nodes == ["hub", "rare_phrase"]
    assert fill == ["rare_phrase"] and keyword == ["hub"]
    real = h.graph_query_engine._execute_pagerank
    seen = []

    def recording(personalization, *args, **kwargs):
        seen.append(dict(personalization))
        return real(personalization, *args, **kwargs)

    h.graph_query_engine._execute_pagerank = recording
    h.retrieve_multi_hop("hub rare phrase")
    # keyword seed 1 + 1/10; fill seed 1/degree = 1/4, under the cap of half of that
    assert len(seen) == 1
    assert seen[0] == pytest.approx({"hub": 1.1 / 1.35, "rare_phrase": 0.25 / 1.35})


def test_keyword_vector_on_retry_and_with_unknown_ids(tmp_path, monkeypatch):
    import networkx as nx

    chunks = [(f"h{i}", ["hub"]) for i in range(19)] + [("both", ["hub", "rare"])]
    engine = GraphQueryEngine(_graph(tmp_path, chunks))
    expected = engine.personalized_pagerank(["hub", "rare"])
    # a keyword id that is not a seed changes nothing
    unknown = engine.personalized_pagerank(["hub", "rare"], keyword=["missing"])
    assert unknown == expected

    def fail_first(*args, **kwargs):
        raise nx.PowerIterationFailedConvergence(100)

    engine._execute_pagerank = fail_first
    monkeypatch.setattr(nx, "pagerank", lambda graph, **kw: kw["personalization"])
    retried = engine.personalized_pagerank(["hub", "rare"], keyword=["hub", "rare"])
    assert retried == pytest.approx({"hub": 1.05 / 3.05, "rare": 2.0 / 3.05})
