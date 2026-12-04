"""HTTP /tools/consolidate_entities and EntityConsolidator (David, 2026-11-24 22:15 ET: fix before cutover).

The defect on the g2 copy: chunk nodes were merged like entities, nothing marked the graph changed so the save was
skipped (a 200 claiming 1761 merges while graph.json stayed byte-identical and the in-memory graph disagreed with
it), the merge ran outside the folder write lock, and it took 1546 s. Here: only entity nodes of one entity_type are
merged; every edge to a node outside a merged group is re-pointed; attributes merge deterministically; an entity a
v2 note's receipt points at is never merged away; the merge runs under the write lock, refuses a faulted graph, and
the reply reports what was saved (a failed save is an error and is taken back).
"""
import asyncio
import json
import random
import re
import threading
from difflib import SequenceMatcher

import networkx as nx
import pytest
from fastapi import HTTPException

from src.mcp import http_server as h
from src.services.entity_service import EntityConsolidator
from src.services.graph_service import GraphService


def _entity(g, nid, kind="ORG", **attrs):
    g.add_node(nid, type="entity", entity_type=kind, metadata={"text": nid}, **attrs)


def _chunk(g, cid):
    g.add_node(cid, type="chunk", metadata={})


def _sample():
    g = nx.DiGraph()
    for cid in (
        "chunk_a",
        "chunk_b",
        "chunk_c",
        "python_language",
    ):  # the last: a chunk named like an entity
        _chunk(g, cid)
    _entity(g, "python_languag")  # ORG, similar to the chunk id and to the two below
    _entity(g, "python_languages")
    _entity(
        g, "python_languagez", "PERSON"
    )  # same name family, other entity_type: never merged across
    _entity(g, "acme_corporation")
    _entity(g, "acme_corporatio", chunk_ids=["x1"])
    _entity(g, "acme_corporations", chunk_ids=["x2", "x1"])
    _entity(g, "unrelated")
    for c, e in (
        ("chunk_a", "python_languag"),
        ("chunk_a", "python_languages"),
        ("chunk_b", "python_languages"),
        ("chunk_b", "acme_corporatio"),
        ("chunk_c", "acme_corporation"),
        ("chunk_c", "acme_corporations"),
        ("python_language", "python_languag"),
        ("chunk_c", "unrelated"),
    ):
        g.add_edge(c, e, type="mentions", metadata={"from": c})
    g.add_edge("acme_corporatio", "unrelated", type="belongs_to", metadata={})
    g.add_edge(
        "acme_corporation", "acme_corporations", type="related_to", metadata={}
    )  # inside one group
    return g


def _mapping(before, after):
    """Each node of before -> the node of after that holds it (itself, or the canonical that absorbed it)."""
    owner = {n: n for n in after}
    for n, attrs in after.nodes(data=True):
        for m in attrs.get("merged_from", []):
            owner[m] = n
    return owner


def test_only_entity_nodes_of_one_entity_type_are_merged():
    g = _sample()
    before = g.copy()
    groups = EntityConsolidator(0.85).find_duplicate_entities(g)
    for group in groups:
        assert {before.nodes[n]["type"] for n in group} == {"entity"}
        assert len({before.nodes[n]["entity_type"] for n in group}) == 1
    result = EntityConsolidator(0.85).consolidate_all(g)
    assert result["entities_merged"] == 3  # python_languag+python_languages, acme x3
    assert all(
        c in g and g.nodes[c] == before.nodes[c]
        for c in ("chunk_a", "chunk_b", "chunk_c", "python_language")
    )
    assert "python_languagez" in g and "unrelated" in g


def test_every_outside_edge_is_repointed_and_nothing_else_appears():
    g = _sample()
    before = g.copy()
    EntityConsolidator(0.85).consolidate_all(g)
    owner = _mapping(before, g)
    assert set(owner) == set(
        before
    )  # every removed node is named by exactly one canonical
    want = {(owner[u], owner[v]) for u, v in before.edges if owner[u] != owner[v]}
    assert set(g.edges) == want
    for u, v, data in g.edges(data=True):  # the data is one of the original edges' data
        assert any(
            data == before.edges[a, b]
            for a, b in before.edges
            if (owner[a], owner[b]) == (u, v)
        )


def test_attributes_merge_deterministically_whatever_the_insertion_order():
    g1 = _sample()
    g2 = nx.DiGraph()
    g2.add_nodes_from(reversed(list(g1.nodes(data=True))))
    g2.add_edges_from(reversed(list(g1.edges(data=True))))
    r1, r2 = EntityConsolidator(0.85).consolidate_all(g1), EntityConsolidator(
        0.85
    ).consolidate_all(g2)
    assert r1 == r2
    dump = lambda g: json.dumps(  # noqa: E731
        nx.node_link_data(g), sort_keys=True, default=str
    )
    assert sorted(json.loads(dump(g1))["nodes"], key=str) == sorted(
        json.loads(dump(g2))["nodes"], key=str
    )
    assert {(u, v): d for u, v, d in g1.edges(data=True)} == {
        (u, v): d for u, v, d in g2.edges(data=True)
    }
    canon = [n for n in g1 if n.startswith("acme")]
    assert len(canon) == 1
    assert g1.nodes[canon[0]]["chunk_ids"] == ["x1", "x2"]
    assert (
        g1.nodes[canon[0]]["type"] == "entity"
        and g1.nodes[canon[0]]["entity_type"] == "ORG"
    )


def test_entity_a_v2_receipt_points_at_is_never_merged_away():
    g = nx.DiGraph()
    for cid in ("mc2:aaa", "mc2:bbb", "legacy"):
        _chunk(g, cid)
    for e in ("widget_factory", "widget_factori", "widget_factorys"):
        _entity(g, e)
    g.add_edge("mc2:aaa", "widget_factori", type="mentions", metadata={})
    g.add_edge("mc2:bbb", "widget_factorys", type="mentions", metadata={})
    g.add_edge("legacy", "widget_factory", type="mentions", metadata={})
    g.add_edge("legacy", "widget_factorys", type="mentions", metadata={})
    EntityConsolidator(0.85).consolidate_all(g)
    assert (
        "widget_factori" in g and "widget_factorys" in g
    )  # both pinned: neither absorbed
    assert "widget_factory" not in g  # the unpinned one went into a pinned canonical
    assert set(g.successors("mc2:aaa")) == {"widget_factori"} and set(
        g.successors("mc2:bbb")
    ) == {"widget_factorys"}


def test_numbers_must_match_but_name_variants_still_merge():
    """David 2026-11-24 22:45 ET: never merge two entities whose ordered digit runs differ."""
    g = nx.DiGraph()
    _entity(g, "2026-11-20", "DATE")
    _entity(
        g, "2026-11-21", "DATE"
    )  # ratio 0.9: the name rule alone folds two different days
    _entity(g, "$12,500_million", "MONEY")
    _entity(g, "$12,600_million", "MONEY")  # ratio 0.93: two different amounts
    _entity(g, "acme_corp_2026")
    _entity(g, "acme_corps_2026")  # same number, a name variant: still merges
    _entity(g, "rule_10_2026", "LAW")
    _entity(g, "rule_2026_10", "LAW")  # same digits, other order: different
    c = EntityConsolidator(0.85)
    assert (
        c._calculate_similarity("2026-11-20", "2026-11-21") >= 0.85
    )  # the pair is a name-rule match
    assert c._calculate_similarity("$12,500_million", "$12,600_million") >= 0.85
    assert c.find_duplicate_entities(g) == [{"acme_corp_2026", "acme_corps_2026"}]


def _reference_groups(graph, t):
    """All-pairs greedy rule, numbers must match, no pruning: what the fast path must reproduce exactly."""
    norm = lambda s: s.lower().replace("_", " ").strip()  # noqa: E731
    blocks = {}
    for n, a in graph.nodes(data=True):
        if a.get("type") == "entity":
            blocks.setdefault(a.get("entity_type"), []).append(n)
    groups = []
    for kind in sorted(blocks, key=str):
        ids, claimed = sorted(blocks[kind]), set()
        for i, seed in enumerate(ids):
            if seed in claimed:
                continue
            group = {seed}
            for other in ids[i + 1 :]:
                if (
                    other not in claimed
                    and re.findall(r"\d+", other) == re.findall(r"\d+", seed)
                    and SequenceMatcher(None, norm(seed), norm(other)).ratio() >= t
                ):  # seed first, as the old rule
                    group.add(other)
            claimed |= group
            if len(group) > 1:
                groups.append(group)
    return groups


def test_pruned_search_finds_exactly_the_all_pairs_groups():
    rnd = random.Random(7)
    g = nx.DiGraph()
    stems = [
        "".join(rnd.choice("abcde_") for _ in range(rnd.randint(2, 14)))
        for _ in range(120)
    ]
    for i in range(600):
        s = list(rnd.choice(stems))
        for _ in range(rnd.randint(0, 2)):
            s.insert(rnd.randint(0, len(s)), rnd.choice("abcde"))
        _entity(g, "".join(s) + ("" if i % 3 else "x"), rnd.choice(["ORG", "PERSON"]))
    want = _reference_groups(g, 0.85)
    assert len(want) > 20
    assert EntityConsolidator(0.85).find_duplicate_entities(g) == want


def test_similarity_is_seed_first_as_the_old_rule():
    """SequenceMatcher is not symmetric. The old rule scored _calculate_similarity(seed, other): this pair is 0.8
    seed-first (rejected at 0.85) and 0.9 the other way round (Keel F2)."""
    seed, other = "aaabdcbaba", "aaabdcbbda"
    c = EntityConsolidator(0.85)
    assert (
        c._calculate_similarity(seed, other)
        < 0.85
        <= c._calculate_similarity(other, seed)
    )
    g = nx.DiGraph()
    _entity(g, seed)
    _entity(g, other)
    assert c.find_duplicate_entities(g) == []


def test_an_absorbed_nodes_outgoing_edge_is_repointed():
    """The absorbed node carries the only outgoing edge (Assayer LOW 1)."""
    g = nx.DiGraph()
    _chunk(g, "chunk_a")
    _chunk(g, "chunk_b")
    _entity(g, "acme_corp")
    _entity(g, "acme_corps")
    _entity(g, "unrelated")
    g.add_edge("chunk_a", "acme_corp", type="mentions", metadata={})
    g.add_edge(
        "chunk_b", "acme_corp", type="mentions", metadata={}
    )  # degree 2: acme_corp is the canonical
    g.add_edge(
        "acme_corps", "unrelated", type="belongs_to", metadata={"why": "outgoing"}
    )
    EntityConsolidator(0.85).consolidate_all(g)
    assert "acme_corps" not in g
    assert g.edges["acme_corp", "unrelated"] == {
        "type": "belongs_to",
        "metadata": {"why": "outgoing"},
    }


def test_merged_from_never_lists_the_canonical_itself():
    """A once-absorbed name re-ingested with more edges absorbs its former canonical (Assayer LOW 2)."""
    g = nx.DiGraph()
    _entity(g, "acme_corp", merged_from=["acme_corps"])
    _entity(g, "acme_corps")
    for c in ("chunk_a", "chunk_b"):
        _chunk(g, c)
        g.add_edge(c, "acme_corps", type="mentions", metadata={})
    EntityConsolidator(0.85).consolidate_all(g)
    assert g.nodes["acme_corps"]["merged_from"] == ["acme_corp"]


def test_entity_type_none_and_the_string_none_sort_apart():
    """Block order must not depend on insertion order when one entity_type is None and another is "None"."""

    def build(kinds):
        g = nx.DiGraph()
        for kind in kinds:
            stem = "nil" if kind is None else "str"
            _entity(g, f"acme_corp_{stem}", kind)
            _entity(g, f"acme_corps_{stem}", kind)
        return g

    c = EntityConsolidator(0.85)
    assert c.find_duplicate_entities(
        build([None, "None"])
    ) == c.find_duplicate_entities(build(["None", None]))


# ------------------------------------------------------------------ GraphService: saved, or taken back


def _service(tmp_path):
    svc = GraphService(data_dir=str(tmp_path))
    g = _sample()
    svc.graph.add_nodes_from(g.nodes(data=True))
    svc.graph.add_edges_from(g.edges(data=True))
    assert svc.save_graph(force=True)
    return svc


def _disk(tmp_path):
    return (tmp_path / "graph.json").read_bytes()


def test_merge_is_saved_and_reloads_equal(tmp_path):
    svc = _service(tmp_path)
    nodes_before = svc.graph.number_of_nodes()
    result = svc.consolidate_entities(EntityConsolidator(0.85))
    assert result["saved"] is True and result["entities_merged"] == 3
    assert (
        result["nodes_before"] == nodes_before
        and result["nodes_after"] == nodes_before - 3
    )
    fresh = GraphService(data_dir=str(tmp_path))
    assert fresh.load_graph()
    assert nx.node_link_data(fresh.graph) == json.loads(
        json.dumps(nx.node_link_data(svc.graph))
    )


def test_nothing_to_merge_writes_nothing(tmp_path):
    svc = GraphService(data_dir=str(tmp_path))
    _entity(svc.graph, "alone")
    assert svc.save_graph(force=True)
    disk = _disk(tmp_path)
    result = svc.consolidate_entities(EntityConsolidator(0.85))
    assert result["entities_merged"] == 0 and result["saved"] is False
    assert _disk(tmp_path) == disk


def test_failed_save_is_an_error_and_is_taken_back(tmp_path, monkeypatch):
    svc = _service(tmp_path)
    disk, before = _disk(tmp_path), nx.node_link_data(svc.graph)
    graph_obj = svc.graph
    monkeypatch.setattr(svc._persistence, "save", lambda *a, **k: False)
    with pytest.raises(RuntimeError, match="save failed"):
        svc.consolidate_entities(EntityConsolidator(0.85))
    assert svc.graph is graph_obj and nx.node_link_data(svc.graph) == before
    assert _disk(tmp_path) == disk


def _state(svc):
    return json.dumps(nx.node_link_data(svc.graph), sort_keys=True, default=str), dict(
        svc.graph.graph
    )


def test_a_fault_in_the_second_group_leaves_memory_disk_and_dirty_unchanged(
    tmp_path, monkeypatch
):
    """Keel F1: the first group merged, the second raised; nothing of the first may survive."""
    svc = _service(tmp_path)
    svc.graph.graph["origin"] = "test"
    svc._persistence.mark_dirty()  # an unsaved change already pending: it must stay pending
    disk, before = _disk(tmp_path), _state(svc)
    c = EntityConsolidator(0.85)
    real, calls = c.merge_entities, []

    def second_fails(*args):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("SECOND_GROUP_FAILURE")
        return real(*args)

    monkeypatch.setattr(c, "merge_entities", second_fails)
    with pytest.raises(RuntimeError, match="SECOND_GROUP_FAILURE"):
        svc.consolidate_entities(c)
    assert len(calls) == 2
    assert _state(svc) == before, "PARTIAL_MERGE_STATE_SURVIVES_EXCEPTION"
    assert svc._persistence._dirty is True and _disk(tmp_path) == disk


def test_a_reader_during_a_slow_save_sees_the_old_graph(tmp_path, monkeypatch):
    """Assayer MED 2: unlocked readers must never see unsaved merges (nor an emptied graph)."""
    svc = _service(tmp_path)
    nodes_before = set(svc.graph)
    real_save, in_save, seen = svc._persistence.save, threading.Event(), {}

    def reader():
        in_save.wait(10)
        seen["nodes"] = set(svc.graph)

    def slow_save(*a, **k):
        in_save.set()
        t.join(10)
        return real_save(*a, **k)

    t = threading.Thread(target=reader)
    t.start()
    monkeypatch.setattr(svc._persistence, "save", slow_save)
    result = svc.consolidate_entities(EntityConsolidator(0.85))
    assert result["saved"] is True and seen["nodes"] == nodes_before
    assert set(svc.graph) != nodes_before  # after the save the merged graph is live


def test_a_query_engine_made_before_consolidation_sees_the_saved_graph(tmp_path):
    """The merged graph is swapped in whole; long-lived holders (GraphQueryEngine) must follow the service."""
    from src.services.graph_query_engine import GraphQueryEngine

    svc = _service(tmp_path)
    engine = GraphQueryEngine(svc)
    svc.consolidate_entities(EntityConsolidator(0.85))
    assert engine.graph is svc.graph


def _multigraph_service(tmp_path):
    g = nx.MultiDiGraph()
    _entity(g, "acme_corp")
    _entity(g, "acme_corps")
    _chunk(g, "outside")
    g.add_edge("outside", "acme_corps", key="one", type="mentions", metadata={"a": 1})
    g.add_edge("outside", "acme_corps", key="two", type="related_to", metadata={"b": 2})
    (tmp_path / "graph.json").write_text(json.dumps(nx.node_link_data(g)))
    svc = GraphService(data_dir=str(tmp_path))
    assert svc.load_graph() and svc.graph.is_multigraph()
    return svc


def test_a_multi_edge_graph_is_refused_before_any_change(tmp_path):
    """Keel F3: load_graph accepts MultiDiGraph JSON; keyed edge transfer is not built, so it is refused."""
    svc = _multigraph_service(tmp_path)
    disk, before = _disk(tmp_path), _state(svc)
    with pytest.raises(RuntimeError, match="multi-edge"):
        svc.consolidate_entities(EntityConsolidator(0.85))
    assert _state(svc) == before and _disk(tmp_path) == disk


def test_http_refuses_a_multi_edge_graph(tmp_path, monkeypatch):
    svc = _multigraph_service(tmp_path)
    _wire(monkeypatch, svc)
    disk = _disk(tmp_path)
    with pytest.raises(HTTPException) as e:
        asyncio.run(h.consolidate_entities())
    assert (
        e.value.status_code == 500
        and "multi-edge" in e.value.detail
        and "Refused" in e.value.detail
    )
    assert _disk(tmp_path) == disk


def test_faulted_graph_is_refused(tmp_path):
    (tmp_path / "graph.json").write_text("{not json")
    svc = GraphService(data_dir=str(tmp_path))
    assert not svc.load_graph()
    with pytest.raises(RuntimeError, match="Graph load failed"):
        svc.consolidate_entities(EntityConsolidator(0.85))
    assert (tmp_path / "graph.json").read_text() == "{not json"


# ------------------------------------------------------------------ the HTTP route


class _Lock:
    def __init__(self):
        self.held = 0
        self._lock = threading.RLock()

    def __enter__(self):
        self._lock.acquire()
        self.held += 1

    def __exit__(self, *exc):
        self.held -= 1
        self._lock.release()


def _wire(monkeypatch, svc):
    lock, seen = _Lock(), []
    indexer = object()
    monkeypatch.setattr(h, "get_graph_service", lambda: (svc.ensure_loaded(), svc)[1])
    monkeypatch.setattr(h, "get_indexer", lambda: indexer)
    monkeypatch.setattr(
        h, "write_lock", lambda ix: lock if ix is indexer else None, raising=False
    )
    real_all, real_save = EntityConsolidator.consolidate_all, svc._persistence.save
    monkeypatch.setattr(
        EntityConsolidator,
        "consolidate_all",
        lambda self, g: (seen.append(("merge", lock.held)), real_all(self, g))[1],
    )
    monkeypatch.setattr(
        svc._persistence,
        "save",
        lambda *a, **k: (seen.append(("save", lock.held)), real_save(*a, **k))[1],
    )
    return seen


def test_http_reply_reports_what_was_saved_under_the_write_lock(tmp_path, monkeypatch):
    svc = _service(tmp_path)
    seen = _wire(monkeypatch, svc)
    reply = asyncio.run(h.consolidate_entities())
    assert reply["saved"] is True and reply["entities_merged"] == 3
    assert reply["nodes_before"] - reply["nodes_after"] == reply["entities_merged"]
    assert seen and all(held > 0 for _, held in seen) and ("save", 1) in seen
    on_disk = json.loads(_disk(tmp_path))
    assert len(on_disk["nodes"]) == reply["nodes_after"]


def test_http_failed_save_is_an_error_not_a_claim(tmp_path, monkeypatch):
    svc = _service(tmp_path)
    _wire(monkeypatch, svc)
    disk = _disk(tmp_path)
    monkeypatch.setattr(svc._persistence, "save", lambda *a, **k: False)
    with pytest.raises(HTTPException) as e:
        asyncio.run(h.consolidate_entities())
    assert e.value.status_code == 500 and "save failed" in e.value.detail
    assert _disk(tmp_path) == disk


def test_http_refuses_a_faulted_graph(tmp_path, monkeypatch):
    (tmp_path / "graph.json").write_text("{not json")
    svc = GraphService(data_dir=str(tmp_path))
    assert not svc.load_graph()
    _wire(monkeypatch, svc)
    with pytest.raises(HTTPException) as e:
        asyncio.run(h.consolidate_entities())
    assert (
        e.value.status_code == 503
        and "Refused" in e.value.detail
        and "Graph load failed" in e.value.detail
    )
    assert (tmp_path / "graph.json").read_text() == "{not json"
