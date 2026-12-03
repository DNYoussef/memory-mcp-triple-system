"""A7a/A7b: graph.json is replaced atomically.

T7a partial write, T7b replace failure, T7c overlapping writers, all on the deployed save (1B: sibling temp file,
fsync, replace). T7d (a failed save reported by ingest and retried) asserted the pre-1C reply fields graph_persisted
and warnings; the 1C store replaced them with a stricter contract, covered in test_1c_r4.py (a failed graph save
replies success False, status uncertain, keeps no unsaved graph and is completed by the next store) and
test_k8_boot_graph_fault.py (no graph refuses the store before any write). Retired at the 2026-12-03 merge.
"""

import json
import threading

import networkx as nx

from src.services import graph_persistence
from src.services.graph_persistence import GraphPersistence


def _graph(n, prefix="n"):
    g = nx.DiGraph()
    for i in range(n):
        g.add_node(f"{prefix}{i}", type="entity")
    return g


def _saved(tmp_path):
    p = GraphPersistence(_graph(3), tmp_path)
    assert p.save(force=True)
    return p, (tmp_path / "graph.json").read_bytes()


def test_partial_write_keeps_original(tmp_path, monkeypatch):
    p, before = _saved(tmp_path)
    p.graph.add_node("new")

    def half_dump(obj, f, **kw):
        f.write(json.dumps(obj, **kw)[:50])
        raise OSError("disk full")

    monkeypatch.setattr(graph_persistence.json, "dump", half_dump)
    assert p.save(force=True) is False
    assert (tmp_path / "graph.json").read_bytes() == before
    assert list(tmp_path.glob("graph.*.tmp")) == []


def test_replace_failure_keeps_original_and_dirty(tmp_path, monkeypatch):
    p, before = _saved(tmp_path)
    p.graph.add_node("new")
    p.mark_dirty()

    def deny(*_a, **_kw):
        raise PermissionError("file in use")

    monkeypatch.setattr(graph_persistence.os, "replace", deny)
    assert p.save() is False
    assert (tmp_path / "graph.json").read_bytes() == before
    assert list(tmp_path.glob("graph.*.tmp")) == []
    assert p._dirty is True


def test_overlapping_writers_publish_one_complete_graph(tmp_path):
    small, big = _graph(20, "s"), _graph(200, "b")
    writers = [GraphPersistence(small, tmp_path), GraphPersistence(big, tmp_path)]

    def loop(w):
        for _ in range(50):
            w.save(force=True)

    threads = [threading.Thread(target=loop, args=(w,)) for w in writers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    with open(tmp_path / "graph.json", encoding="utf-8") as f:
        nodes = {n["id"] for n in json.load(f)["nodes"]}
    assert nodes in (set(small.nodes), set(big.nodes))
    assert list(tmp_path.glob("graph.*.tmp")) == []
