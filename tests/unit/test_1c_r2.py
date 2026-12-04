"""1C round 2: checks for Keel's 1C audit r1 findings F1-F6 and flag (b), on real Chroma, graph, KV and events.

Each test was run RED on b2a506d (the audited head) before its fix (laneC/work/p1c/BUILD-1C-R2-REPORT.md).
A deterministic fixture embedder stands in for the model; nothing is loaded.
"""
import json
import math
import sqlite3
from pathlib import Path

import pytest

from src.indexing import embedding_pipeline as ep
from src.indexing.vector_indexer import VectorIndexer, resolve_persist_dir
from src.memory.lifecycle_manager import MemoryLifecycleManager
from src.services.graph_service import GraphService
from src.services.memory_ingestion_service import MemoryIngestionService
from src.stores.event_log import EventLog
from src.stores.kv_store import KVStore

WIDTH = 8
META = {"project": ["alpha"], "who": "unit:r2", "why": "round 2", "bead": "lane-r2"}
NOTES = [
    "Alice keeps the first observation.",
    "Bob keeps the second observation.",
    "Carol keeps the third observation.",
]


def spec(model="unit-fixture", width=WIDTH, normalization="none"):
    return {
        "model_id": model,
        "revision": "r1",
        "dimension": width,
        "dtype": "float32-le",
        "normalization": normalization,
        "truncation": "none",
        "prompt_name": "document",
    }


class Embedder:
    """Every text gets the same vector: every pair of notes is a consolidation candidate."""

    def __init__(
        self, model="unit-fixture", width=WIDTH, value=0.5, normalization="none"
    ):
        self.spec, self.value, self.calls = spec(model, width, normalization), value, 0

    def encode(self, texts):
        self.calls += len(texts)
        return [[self.value] * self.spec["dimension"] for _ in texts]


class Entities:
    def add_entities_to_graph(self, cid, text, graph):
        graph.add_entity_node("entity:r2", "PERSON", {"text": "Alice"})
        graph.add_relationship(cid, "entity:r2", "mentions")
        return {
            "entities_added": 1,
            "relationships_created": 1,
            "entity_types": ["PERSON"],
        }


class Crash(BaseException):
    pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "chroma"))
    monkeypatch.delenv("MEMORY_MCP_PROJECT", raising=False)
    monkeypatch.setattr(ep, "_shared", None)  # no pinned model in this process
    return tmp_path


@pytest.fixture
def make(env):
    def build(embed=None):
        index = VectorIndexer(str(env / "chroma"))
        kv = KVStore(str(env / "agent_kv.db"))
        embed = embed or Embedder()
        life = MemoryLifecycleManager(index, kv, embed)
        svc = MemoryIngestionService(
            embed,
            index,
            GraphService(str(env)),
            Entities(),
            None,
            life,
            EventLog(str(env / "events.db")),
            None,
            kv,
        )
        svc._run_lifecycle_maintenance = lambda: None
        return svc

    return build


def store(svc, text, **meta):
    reply = svc.ingest(text, dict(META, **meta))
    assert reply["success"], reply
    return reply["chunk_ids"][0]


def repeat(make, text, **meta):
    reply = make().ingest(text, dict(META, **meta))
    assert reply["success"] and reply["status"] == "already_stored", reply
    (res,) = reply["resolutions"]
    return res["state"], res["current_ids"]


def marker(root, cid):
    return json.loads((root / "lifecycle-v2" / f"{cid[4:]}.json").read_bytes())


def consolidate_all(life):
    total = 0
    for _ in range(5):
        n = life.consolidate_similar(0.99)
        if n == 0:
            return total
        total += n
    raise AssertionError("consolidation did not converge")


# ---------------------------------------------------------------- F1: three similar notes
def test_three_similar_notes_keep_all_content_and_one_lineage(make, env):
    svc = make()
    ids = [store(svc, text, who=f"unit:{i}") for i, text in enumerate(NOTES)]
    assert consolidate_all(svc._lifecycle_manager) == 2
    rows = svc._indexer.collection.get()
    assert len(rows["ids"]) == 1
    survivor, document = rows["ids"][0], rows["documents"][0]
    for text in NOTES:  # nothing merged earlier is dropped by a later merge
        assert document.count(text) == 1
    for i, (cid, text) in enumerate(zip(ids, NOTES)):
        assert marker(env, cid)["current_ids"] == [survivor]
        assert repeat(make, text, who=f"unit:{i}") == ("consolidated", [survivor])


def test_every_consolidated_record_names_the_current_survivor(make, env):
    # four similar notes: pass 1 merges two disjoint pairs, pass 2 merges the survivors, so one pair's merged-away
    # original would keep naming a survivor that was itself merged away
    svc = make()
    ids = [
        store(svc, f"Note {i} keeps an observation.", who=f"unit:{i}") for i in range(4)
    ]
    assert consolidate_all(svc._lifecycle_manager) == 3
    (survivor,) = svc._indexer.collection.get()["ids"]
    for cid in ids:
        if cid != survivor:
            assert (
                json.loads(svc._kv_store.get(f"consolidated:{cid}"))["survivor"]
                == survivor
            )


# ---------------------------------------------------------------- F4: lifecycle of a survivor
def test_survivor_demote_archive_rehydrate_compose_lineage(make, env):
    svc = make()
    a, b = store(svc, NOTES[0], who="unit:a"), store(svc, NOTES[1], who="unit:b")
    life = svc._lifecycle_manager
    assert consolidate_all(life) == 1
    survivor = svc._indexer.collection.get()["ids"][0]
    other = b if survivor == a else a
    assert life.demote_stale_chunks(-1) == 1
    for text, who in ((NOTES[0], "unit:a"), (NOTES[1], "unit:b")):
        assert repeat(make, text, who=who) == ("consolidated", [survivor])
    assert life.archive_demoted_chunks(-1) == 1
    for text, who in ((NOTES[0], "unit:a"), (NOTES[1], "unit:b")):
        assert repeat(make, text, who=who) == ("archived", [])
    assert (
        life.rekindle_archived([], other) is True
    )  # rehydrating through the merged-away original
    rows = svc._indexer.collection.get()
    assert rows["ids"] == [survivor] and all(
        t in rows["documents"][0] for t in NOTES[:2]
    )
    for text, who in ((NOTES[0], "unit:a"), (NOTES[1], "unit:b")):
        assert repeat(make, text, who=who) == ("consolidated", [survivor])


def test_mixed_legacy_and_v2_merge_keeps_a_v2_survivor(make, env):
    svc = make()
    svc._indexer.collection.add(
        ids=["legacy-1"],
        documents=["Legacy note text."],
        embeddings=[[0.5] * WIDTH],
        metadatas=[
            {"stage": "active", "last_accessed_ts": 0.0, "file_path": "/legacy.md"}
        ],
    )
    cid = store(svc, NOTES[0])
    life = svc._lifecycle_manager
    assert consolidate_all(life) == 1
    assert svc._indexer.collection.get()["ids"] == [cid]
    assert life.demote_stale_chunks(-1) == 1 and life.archive_demoted_chunks(-1) == 1
    assert repeat(make, NOTES[0]) == ("archived", [])
    held = json.loads(KVStore(str(env / "agent_kv.db")).get(f"archived:{cid}"))
    assert "Legacy note text." in held["text"] and NOTES[0] in held["text"]


# ---------------------------------------------------------------- F5: exact event payload
@pytest.mark.parametrize("tamper", ["extra-id", "note-key"])
def test_event_payload_must_match_the_plan_exactly(make, env, tamper):
    svc = make()
    cid = store(svc, NOTES[0])
    with sqlite3.connect(env / "events.db") as con:
        (data,) = con.execute(
            "SELECT data FROM event_log WHERE event_type='chunk_added'"
        ).fetchone()
        data = json.loads(data)
        if tamper == "extra-id":
            data["chunk_ids"] = [cid, "mc2:" + "0" * 64]
        else:
            data["v2_note_key"] = "mi2:" + "0" * 64
        con.execute(
            "UPDATE event_log SET data=? WHERE event_type='chunk_added'",
            (json.dumps(data),),
        )
    reply = make().ingest(NOTES[0], dict(META))
    assert reply["success"] is False and reply["status"] == "uncertain"


# ---------------------------------------------------------------- F3: query refusal, explicit verifier
def test_query_without_provenance_is_refused(env):
    index = VectorIndexer(str(env / "chroma"))
    index.collection.add(
        ids=["x"],
        documents=["x"],
        embeddings=[[0.5] * WIDTH],
        metadatas=[{"stage": "active"}],
    )
    with pytest.raises(ep.EmbeddingProvenanceError):
        index.search_similar([0.5] * WIDTH, top_k=1)


def test_injected_embedder_verifies_queries_and_the_collection_record(make, env):
    svc = make()
    cid = store(svc, NOTES[0])
    hits = svc._indexer.search_similar(Embedder().encode(["q"])[0], top_k=1)
    assert [h["id"] for h in hits] == [cid]
    with pytest.raises(ep.EmbeddingDimensionError):
        svc._indexer.search_similar([0.5] * (WIDTH + 1), top_k=1)
    col = svc._indexer.collection
    col.modify(
        metadata={
            **{k: v for k, v in col.metadata.items() if not k.startswith("hnsw:")},
            "embedding_model": "another-model",
        }
    )
    with pytest.raises(ep.CollectionModelMismatchError):
        svc._indexer.search_similar(Embedder().encode(["q"])[0], top_k=1)


# ---------------------------------------------------------------- F2: one data root
def test_chroma_env_alone_puts_every_store_under_its_parent(tmp_path, monkeypatch):
    from src.mcp import http_server, service_wiring

    monkeypatch.delenv("MEMORY_MCP_DATA_DIR", raising=False)
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "x" / "vectors"))
    config = {"storage": {"data_dir": str(tmp_path / "other")}}
    assert Path(http_server._get_data_dir(config)) == tmp_path / "x"
    assert Path(service_wiring._get_data_dir(config)) == tmp_path / "x"
    assert resolve_persist_dir() == str(tmp_path / "x" / "vectors")


def test_inconsistent_config_pair_is_refused(tmp_path, monkeypatch):
    from src.mcp import http_server, service_wiring
    from src.mcp.tools.vector_search import VectorSearchTool

    monkeypatch.delenv("MEMORY_MCP_DATA_DIR", raising=False)
    monkeypatch.delenv("CHROMA_PERSIST_DIR", raising=False)
    config = {
        "embeddings": {},
        "storage": {
            "data_dir": str(tmp_path / "a"),
            "vector_db": {"persist_directory": str(tmp_path / "b" / "chroma")},
        },
    }
    with pytest.raises(ValueError):
        service_wiring._get_data_dir(config)
    with pytest.raises(ValueError):
        http_server._get_data_dir(config)
    with pytest.raises(ValueError):
        VectorSearchTool(config).indexer
    assert not (tmp_path / "b").exists()


def test_explicit_vector_path_must_be_the_configured_one(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_MCP_DATA_DIR", str(tmp_path / "a"))
    monkeypatch.delenv("CHROMA_PERSIST_DIR", raising=False)
    with pytest.raises(ValueError):
        VectorIndexer(str(tmp_path / "b" / "chroma"))
    assert not (tmp_path / "b").exists()
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "c" / "chroma"))
    with pytest.raises(ValueError):
        resolve_persist_dir(str(tmp_path / "a" / "chroma"))


# ---------------------------------------------------------------- F6: journal, migration, recovery
def archived_note(svc):
    cid = store(svc, NOTES[0])
    life = svc._lifecycle_manager
    assert life.demote_stale_chunks(-1) == 1 and life.archive_demoted_chunks(-1) == 1
    return cid, life


def crash_at(life, step):
    def hook(name):
        if name == step:
            raise Crash()

    life._idem_lifecycle_checkpoint = hook


def test_migration_settles_an_interrupted_rehydrate_first(make, env):
    svc = make()
    cid, life = archived_note(svc)
    crash_at(life, "rehydrate:journal")
    with pytest.raises(Crash):
        life._idem_rehydrate(cid)
    life._idem_lifecycle_checkpoint = lambda step: None
    assert (env / "lifecycle-v2" / "pending.json").exists()
    new = Embedder("unit-fixture-2", width=5, value=0.25)
    assert svc._idem_migrate("g2", new)["success"]
    assert not (env / "lifecycle-v2" / "pending.json").exists()
    assert repeat(
        lambda: make(Embedder("unit-fixture-2", width=5, value=0.25)), NOTES[0]
    ) == ("active", [cid])
    got = svc._indexer.collection.get(ids=[cid], include=["embeddings"])
    assert [round(float(x), 6) for x in got["embeddings"][0]] == [0.25] * 5


def test_journal_of_another_generation_is_refused(make, env):
    svc = make()
    cid = store(svc, NOTES[0])
    life = svc._lifecycle_manager
    assert life.demote_stale_chunks(-1) == 1
    crash_at(life, "archive:journal")
    with pytest.raises(Crash):
        life.archive_demoted_chunks(-1)
    journal = env / "lifecycle-v2" / "pending.json"
    tx = json.loads(journal.read_bytes())
    tx["generation"] = "g9"
    journal.write_text(json.dumps(tx), encoding="ascii")
    reply = make().ingest(NOTES[0], dict(META))
    assert reply["success"] is False and reply["status"] == "uncertain"
    assert journal.exists() and svc._indexer.collection.get(ids=[cid])["ids"] == [cid]


def test_failed_startup_recovery_refuses_every_later_operation(make, env):
    svc = make()
    store(svc, NOTES[0])
    journal = env / "lifecycle-v2" / "pending.json"
    journal.parent.mkdir(exist_ok=True)
    journal.write_bytes(b"{not json")
    again = make()
    reply = again.ingest(NOTES[1], dict(META))
    assert reply["success"] is False and "journal" in reply["error"]
    with pytest.raises(Exception):
        again._lifecycle_manager.demote_stale_chunks(-1)
    assert len(list((env / "ingestion-v2").glob("*.plan.json"))) == 1


# ---------------------------------------------------------------- flag (b): declared normalization
def test_unit_length_declaration_is_enforced_at_write(make, env):
    bad = make(Embedder(normalization="unit", value=0.5))  # norm sqrt(2), not 1
    reply = bad.ingest(NOTES[0], dict(META))
    assert reply["success"] is False
    assert not list(env.glob("ingestion-v2/*.plan.json"))
    good = make(Embedder(normalization="unit", value=1 / math.sqrt(WIDTH)))
    assert good.ingest(NOTES[0], dict(META))["success"]
