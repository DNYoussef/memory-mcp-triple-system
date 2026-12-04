"""Phase 2 finding: a first write that mentions an entity the graph already holds with another entity_type.

Found by the rehearsal on the restored live store (laneC/work/p2/PHASE2-REPORT.md): storing a note after migration
returned "uncertain: graph target ... differs from its receipt" although every effect was committed. The plan froze
target attributes from a scratch graph (the new extraction), _apply_graph keeps an existing shared target as it is,
and the first-write check compares entity_type, so every mention of an existing entity that spaCy labels
differently in this note (live graph: 14290 nodes) made the store uncertain, and every repeat stayed uncertain.
Run RED on ef07201 first. A fixture embedder and entity service stand in for the models; nothing is loaded.
"""
from src.services.graph_service import GraphService
from tests.unit.test_1c_r2 import (
    META,
    NOTES,
    env,  # noqa: F401  (fixture)
    make,  # noqa: F401  (fixture)
)


def existing_entity(env, entity_type):
    graph = GraphService(str(env))
    graph.add_entity_node(
        "entity:r2", entity_type, {"text": "Alice", "start": 7, "end": 12}
    )
    assert graph.save_graph(force=True)


def test_first_write_mentioning_an_existing_entity_of_another_type_is_stored(make, env):
    existing_entity(
        env, "ORG"
    )  # the fixture's extraction labels the same entity PERSON
    first = make().ingest(NOTES[0], dict(META))
    assert first["success"] and first["status"] == "stored", first
    again = make().ingest(NOTES[0], dict(META))
    assert again["success"] and again["status"] == "already_stored", again
    node = GraphService(str(env))
    node.load_graph()
    assert (
        node.get_node("entity:r2")["entity_type"] == "ORG"
    )  # the shared target keeps what it had


def test_changed_target_type_after_the_write_is_still_uncertain(make, env):
    reply = make().ingest(NOTES[0], dict(META))
    assert reply["status"] == "stored", reply
    graph = GraphService(str(env))
    graph.load_graph()
    graph.get_graph().nodes["entity:r2"][
        "entity_type"
    ] = "ORG"  # tampered after the receipt was written
    assert graph.save_graph(force=True)
    again = make().ingest(NOTES[0], dict(META))
    assert again["success"] is False and again["status"] == "uncertain", again
