"""1C round 4: after a failed graph save, the in-memory graph holds only saved state (final reviews of 7e3b168).

Run RED against a copy of 7e3b168 before the fix (laneC/work/p1c/BUILD-1C-R4-REPORT.md); nothing is loaded.
"""
from tests.unit.test_1c_r2 import (
    META,
    NOTES,
    env,  # noqa: F401  (fixture)
    make,  # noqa: F401  (fixture)
    repeat,
    store,
)


def failed_note(make):
    """A service whose first note is saved, then a note whose graph save fails. (svc, first, failed, switch)."""
    svc = make()
    first = store(
        svc, NOTES[0]
    )  # on disk: its chunk node, the shared entity, the edge between them
    real, switch = svc._graph_service.save_graph, {"fail": True}
    svc._graph_service.save_graph = (
        lambda *a, **k: False if switch["fail"] else real(*a, **k)
    )
    reply = svc.ingest(NOTES[1], dict(META))
    assert reply["success"] is False and reply["status"] == "uncertain", reply
    (failed,) = [
        cid for cid in svc._indexer.collection.get()["ids"] if cid != first
    ]  # its vector row was written
    return svc, first, failed, switch


def test_reader_after_a_failed_save_sees_no_unsaved_graph(make, env):
    svc, first, failed, _ = failed_note(make)
    graph = svc._graph_service.get_graph()
    assert failed not in graph and not any(failed in edge for edge in graph.edges)
    assert first in graph and graph.has_edge(
        first, "entity:r2"
    )  # saved state is untouched


def test_next_unrelated_save_does_not_persist_unsaved_graph(make, env):
    svc, first, failed, switch = failed_note(make)
    switch["fail"] = False
    store(svc, NOTES[2])
    nodes, edges = svc._disk_graph()
    assert failed not in nodes and not any(failed in edge for edge in edges)


def test_same_service_repair_completes_the_note(make, env):
    svc, first, failed, switch = failed_note(make)
    switch["fail"] = False
    assert svc.ingest(NOTES[1], dict(META))["status"] == "stored"
    nodes, edges = svc._disk_graph()
    assert failed in nodes and (failed, "entity:r2") in edges
    assert repeat(make, NOTES[1]) == ("active", [failed])
    assert repeat(make, NOTES[0]) == (
        "active",
        [first],
    )  # the earlier note's graph survived the rollback
