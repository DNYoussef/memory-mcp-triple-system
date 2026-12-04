"""Phase 2 round 2 (Assayer M1, laneC/assayer-p2-review.md). Run RED on 9b2a669 first.

A first write inherits an existing graph target's persisted attributes into its receipt (9b2a669); a damaged
persisted target (no type, a chunk node, an empty or non-string entity_type) must make the write uncertain before
the sidecar, manifest or plan is written, instead of being frozen as the receipt.
A fixture embedder and entity service stand in for the models; nothing is loaded.
"""
import pytest

from src.services.graph_service import GraphService
from tests.unit.test_1c_r2 import (
    META,
    NOTES,
    env,  # noqa: F401  (fixture)
    make,  # noqa: F401  (fixture)
)


def persisted_target(env, **attrs):
    graph = GraphService(str(env))
    graph.get_graph().add_node(
        "entity:r2", **attrs
    )  # the fixture extraction links every note to entity:r2
    assert graph.save_graph(force=True)


def nothing_written(env):
    v2 = [
        p
        for d in ("ingestion-v2", "generations")
        for p in (env / d).rglob("*")
        if p.is_file()
    ]
    return not v2 and not (env / "active-generation.json").exists()


@pytest.mark.parametrize(
    "attrs",
    [
        {"entity_type": "PERSON", "metadata": {}},  # no type
        {
            "type": "chunk",
            "entity_type": "PERSON",
            "metadata": {},
        },  # a chunk node under the entity id
        {"type": "entity", "entity_type": "", "metadata": {}},  # empty entity_type
        {"type": "entity", "metadata": {}},  # no entity_type
        {"type": "entity", "entity_type": 7, "metadata": {}},  # non-string entity_type
    ],
    ids=[
        "no-type",
        "chunk-node",
        "empty-entity-type",
        "no-entity-type",
        "int-entity-type",
    ],
)
def test_first_write_refuses_a_damaged_persisted_target(make, env, attrs):
    persisted_target(env, **attrs)
    reply = make().ingest(NOTES[0], dict(META))
    assert reply["success"] is False and reply["status"] == "uncertain", reply
    assert "not a valid entity" in reply["error"], reply
    assert nothing_written(env)


def test_first_write_still_inherits_a_valid_persisted_target(make, env):
    persisted_target(env, type="entity", entity_type="ORG", metadata={"text": "Alice"})
    reply = make().ingest(NOTES[0], dict(META))
    assert reply["success"] and reply["status"] == "stored", reply
