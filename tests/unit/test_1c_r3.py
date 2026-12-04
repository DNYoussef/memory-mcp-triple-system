"""1C round 3: checks for Assayer's 1C review r2 and Keel's 1C audit r2 residuals, on real Chroma, graph, KV and events.

Each test was run RED against a copy of 47460ef (the reviewed head) before its fix
(laneC/work/p1c/BUILD-1C-R3-REPORT.md). The fixture embedder of round 2 stands in for the model; nothing is loaded.
"""
import json
import math
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from src.indexing import embedding_pipeline as ep
from src.indexing.vector_indexer import VectorIndexer
from src.services.graph_service import GraphService
from src.services.memory_ingestion_service import MemoryIngestionService
from src.stores import durable_ack
from tests.unit.test_1c_r2 import (  # noqa: F401  (env and make are fixtures)
    META,
    NOTES,
    WIDTH,
    Embedder,
    consolidate_all,
    env,
    make,
    marker,
    repeat,
    store,
)

FAKE = "mc2:" + "0" * 64


def uncertain(make, text, **meta):
    reply = make().ingest(text, dict(META, **meta))
    assert reply["success"] is False and reply["status"] == "uncertain", reply
    return reply


def merged_and_archived(make, env):
    svc = make()
    a, _ = store(svc, NOTES[0], who="unit:a"), store(svc, NOTES[1], who="unit:b")
    life = svc._lifecycle_manager
    assert consolidate_all(life) == 1
    survivor = svc._indexer.collection.get()["ids"][0]
    row = svc._indexer.collection.get(
        ids=[survivor], include=["documents", "metadatas", "embeddings"]
    )
    assert life.demote_stale_chunks(-1) == 1 and life.archive_demoted_chunks(-1) == 1
    other, who = (NOTES[1], "unit:b") if survivor == a else (NOTES[0], "unit:a")
    return svc, survivor, row, other, who


# ---------------------------------------------------------------- Assayer HIGH-1: HTTP key-case conflict
def test_http_and_stdio_treat_key_case_alike(make, env):
    from src.mcp import http_server, request_router

    svc = make()
    conflict = dict(META, WHO="someone-else")
    for normalize in (
        http_server._normalize_metadata,
        request_router._normalize_metadata_tags,
    ):
        assert svc.ingest(NOTES[0], normalize(dict(conflict)))["status"] == "invalid"
    # agreeing aliases and uppercase-only keys: both transports name the same note
    for i, meta in enumerate(
        [dict(META, WHO=META["who"]), {k.upper(): v for k, v in META.items()}]
    ):
        text = f"{NOTES[1]} case {i}"
        via_http = svc.ingest(text, http_server._normalize_metadata(dict(meta)))
        via_stdio = svc.ingest(
            text, request_router._normalize_metadata_tags(dict(meta))
        )
        assert (
            via_http["status"] == "stored" and via_stdio["status"] == "already_stored"
        )
        assert via_http["chunk_ids"] == via_stdio["chunk_ids"]


# ---------------------------------------------------------------- Assayer HIGH-2: repeat through the survivor
def test_merged_away_archived_original_sees_a_live_survivor(make, env):
    svc, survivor, row, other, who = merged_and_archived(make, env)
    assert repeat(make, other, who=who) == ("archived", [])
    svc._indexer.collection.add(
        ids=[survivor],
        documents=row["documents"],
        metadatas=row["metadatas"],
        embeddings=row["embeddings"],
    )  # the survivor is back, its lineage says archived
    uncertain(make, other, who=who)


def test_marker_with_extra_current_ids_is_uncertain(make, env):
    cid = store(make(), NOTES[0])
    path = env / "lifecycle-v2" / f"{cid[4:]}.json"
    mark = json.loads(path.read_bytes())
    mark["current_ids"] = [cid, "mc2:" + "1" * 64]
    path.write_text(json.dumps(mark), encoding="ascii")
    uncertain(make, NOTES[0])


# ---------------------------------------------------------------- Assayer MED-3 / Keel: K5 record inside the lock
def test_k5_record_waits_for_the_mutation_lock(make, env):
    svc = make()
    store(svc, NOTES[0])
    durable_ack.record_plan(svc._indexer, ["sentinel"], False)
    record = env / durable_ack.RECORD_FILE
    before = record.read_bytes()
    lock = svc._lifecycle_manager._mutation_lock
    lock.acquire()
    worker = threading.Thread(target=svc.ingest, args=(NOTES[1], dict(META)))
    try:
        worker.start()
        time.sleep(0.5)
        assert (
            record.read_bytes() == before
        )  # another call's record is untouched while the lock is held
    finally:
        lock.release()
        worker.join(60)


# ---------------------------------------------------------------- Assayer MED-4: one root for the graph
def test_graph_service_uses_the_one_data_root(tmp_path, monkeypatch):
    real_mkdir = Path.mkdir

    def inside(self, *args, **kwargs):
        assert (
            Path(self).resolve().is_relative_to(tmp_path.resolve())
        ), f"mkdir outside the test root: {self}"
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", inside)
    monkeypatch.delenv("MEMORY_MCP_DATA_DIR", raising=False)
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "root" / "chroma"))
    assert GraphService().data_dir == tmp_path / "root"
    monkeypatch.setenv("MEMORY_MCP_DATA_DIR", str(tmp_path / "other"))
    with pytest.raises(ValueError):
        GraphService()


def test_bare_relative_chroma_dir_has_a_real_parent(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMORY_MCP_DATA_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CHROMA_PERSIST_DIR", "vectors")
    root, chroma = durable_ack.resolve_storage()
    assert root and Path(root).resolve() == tmp_path.resolve()
    assert Path(chroma).resolve() == (tmp_path / "vectors").resolve()


# ---------------------------------------------------------------- Assayer MED-5: lifecycle loop, shared entities
def test_lifecycle_loop_stops_at_an_unsettled_v2_journal(make, env):
    svc = make()
    cid = store(svc, NOTES[0])
    col = svc._indexer.collection
    # P3 lifecycle cap: the pass runs oldest last_accessed_ts first (the v2 clock, naive utcnow), so the legacy
    # row is made newer (still stale under threshold -1) and the v2 row stays first in the loop
    newer = datetime.utcnow().timestamp() + 3600
    col.add(
        ids=["legacy-1"],
        documents=["Legacy note text."],
        embeddings=[[0.5] * WIDTH],
        metadatas=[
            {"stage": "active", "last_accessed_ts": newer, "file_path": "/legacy.md"}
        ],
    )
    got = col.get(where={"stage": "active"})
    order = [
        i
        for _, i in sorted(
            (m["last_accessed_ts"], i) for i, m in zip(got["ids"], got["metadatas"])
        )
    ]
    assert order == [
        cid,
        "legacy-1",
    ]  # precondition: the v2 row comes first in the loop
    life = svc._lifecycle_manager

    def fail(step):
        if step == "demote:journal":
            raise RuntimeError("planted failure after the journal was written")

    life._idem_lifecycle_checkpoint = fail
    with pytest.raises(Exception):
        life.demote_stale_chunks(-1)
    assert col.get(ids=["legacy-1"])["metadatas"][0]["stage"] == "active"
    assert (env / "lifecycle-v2" / "pending.json").exists()


def test_existing_shared_entity_keeps_its_attributes(make, env):
    svc = make()
    svc._graph_service.add_entity_node("entity:r2", "PERSON", {"text": "Alicia"})
    assert svc._graph_service.save_graph(force=True)
    store(svc, NOTES[0])
    nodes, _ = svc._disk_graph()
    assert nodes["entity:r2"]["metadata"] == {"text": "Alicia"}
    assert repeat(make, NOTES[0])[0] == "active"


# ---------------------------------------------------------------- Keel F3 residual: the injected verifier
def test_document_embedder_service_clears_an_injected_verifier(make, env):
    svc = make()
    store(svc, NOTES[0])
    MemoryIngestionService(
        ep.DocumentEmbedder(lambda: None),
        svc._indexer,
        None,
        None,
        None,
        None,
        None,
        None,
        svc._kv_store,
    )
    with pytest.raises(ep.EmbeddingProvenanceError):
        svc._indexer.search_similar(Embedder().encode(["q"])[0], top_k=1)


def test_injected_verifier_compares_the_revision(make, env):
    svc = make()
    store(svc, NOTES[0])
    col = svc._indexer.collection
    col.modify(
        metadata={
            **{k: v for k, v in col.metadata.items() if not k.startswith("hnsw:")},
            "embedding_revision": "r-other",
        }
    )
    with pytest.raises(ep.CollectionModelMismatchError):
        svc._indexer.search_similar(Embedder().encode(["q"])[0], top_k=1)


def test_injected_verifier_refuses_an_unrecorded_collection_with_vectors(make, env):
    svc = make()
    store(svc, NOTES[0])  # a published generation records its collection
    svc._indexer.use_collection("stray", metadata={"hnsw:space": "cosine"})
    svc._indexer.collection.add(
        ids=["legacy-1"],
        documents=["Legacy."],
        embeddings=[[0.5] * WIDTH],
        metadatas=[{"stage": "active"}],
    )
    with pytest.raises(ep.CollectionModelMismatchError):
        svc._indexer.search_similar([0.5] * WIDTH, top_k=1)


def test_before_any_v2_write_the_stored_width_is_checked(make, env):
    # frozen gate F queries rows added without the store: no manifest, no record; the width is still checked
    svc = make(
        type("NoSpec", (), {"encode": lambda self, texts: []})()
    )  # declares no spec, like the oracle's
    svc._indexer.collection.add(
        ids=["legacy-1"],
        documents=["Legacy."],
        embeddings=[[0.5] * WIDTH],
        metadatas=[{"stage": "active"}],
    )
    assert svc._indexer.search_similar([0.5] * WIDTH, top_k=1)
    with pytest.raises(ep.EmbeddingDimensionError):
        svc._indexer.search_similar([0.5] * (WIDTH + 1), top_k=1)


def test_unit_declaration_is_enforced_on_queries(make, env):
    unit = Embedder(normalization="unit", value=1 / math.sqrt(WIDTH))
    svc = make(unit)
    store(svc, NOTES[0])
    assert svc._indexer.search_similar(unit.encode(["q"])[0], top_k=1)
    with pytest.raises(ep.EmbeddingContractError):
        svc._indexer.search_similar([0.5] * WIDTH, top_k=1)  # length sqrt(2)


# ---------------------------------------------------------------- Keel F4 residual: membership is internal
def test_caller_cannot_supply_internal_membership(make, env):
    reply = make().ingest(NOTES[0], dict(META, v2_members="{}"))
    assert reply["success"] is False and reply["status"] == "invalid"


def test_survivor_membership_is_checked_against_the_plans(make, env):
    svc = make()
    store(svc, NOTES[0], who="unit:a"), store(svc, NOTES[1], who="unit:b")
    life = svc._lifecycle_manager
    assert consolidate_all(life) == 1
    col = svc._indexer.collection
    got = col.get(include=["metadatas"])
    meta = dict(got["metadatas"][0])
    members = json.loads(meta["v2_members"])
    members[FAKE] = "mi2:" + "0" * 64
    meta["v2_members"] = json.dumps(members, separators=(",", ":"))
    col.update(ids=got["ids"], metadatas=[meta])
    try:
        life.demote_stale_chunks(-1)
    except Exception:
        pass
    assert not (env / "lifecycle-v2" / f"{FAKE[4:]}.json").exists()
    assert col.get(ids=got["ids"])["metadatas"][0]["stage"] == "active"


# ---------------------------------------------------------------- flag (b) / LOW-6: metric and generation binding
def test_l2_distances_are_reported_as_cosine_distances(env):
    index = VectorIndexer(str(env / "chroma"))
    index.use_collection("probe_l2", metadata={"hnsw:space": "l2"})
    index.collection.add(
        ids=["u"], documents=["u"], embeddings=[[0.6, 0.8] + [0.0] * (WIDTH - 2)]
    )
    index.query_verifier = (
        lambda vector, collection: None
    )  # an explicitly trusted caller (this test)
    (hit,) = index.search_similar([1.0] + [0.0] * (WIDTH - 1), top_k=1)
    assert hit["distance"] == pytest.approx(
        0.4, abs=1e-6
    )  # 1 - cosine, as on the cosine collection


def test_standalone_indexer_binds_the_active_generation(make, env):
    svc = make()
    store(svc, NOTES[0])
    assert svc._idem_migrate("g2", Embedder("unit-fixture-2", width=5, value=0.25))[
        "success"
    ]
    assert VectorIndexer(str(env / "chroma")).collection_name == "memory_chunks_g2"


# ---------------------------------------------------------------- caller compatibility
def test_reply_keeps_its_entity_counts(make, env):
    want = {"entities_added": 1, "relationships_created": 1, "entity_types": ["PERSON"]}
    first = make().ingest(NOTES[0], dict(META))
    again = make().ingest(NOTES[0], dict(META))
    assert first["status"] == "stored" and again["status"] == "already_stored"
    assert first["entities"] == want and again["entities"] == want


# ---------------------------------------------------------------- F3: the opt-in never reaches production wiring
def ingestion_embedders(src_root):
    """(file, line, is_document_embedder) for every MemoryIngestionService(...) call under src_root."""
    import ast

    found = []
    for path in sorted(Path(src_root).rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            func = getattr(node, "func", None)
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            if not isinstance(node, ast.Call) or name != "MemoryIngestionService":
                continue
            given = next(
                (k.value for k in node.keywords if k.arg == "embedder"),
                node.args[0] if node.args else None,
            )
            ok = (
                isinstance(given, ast.Call)
                and getattr(given.func, "id", getattr(given.func, "attr", None))
                == "DocumentEmbedder"
            )
            found.append((path.name, node.lineno, ok))
    return found


def test_production_wiring_always_supplies_the_document_embedder(tmp_path):
    src = Path(__file__).resolve().parents[2] / "src"
    found = ingestion_embedders(src)
    assert {f for f, _, _ in found} >= {
        "http_server.py",
        "request_router.py",
    }  # both transports
    assert all(ok for _, _, ok in found), found
    # positive control: a wiring that injects the raw pipeline is caught
    planted = tmp_path / "http_server.py"
    text = (src / "mcp" / "http_server.py").read_text(encoding="utf-8")
    assert text.count("embedder=DocumentEmbedder(get_embedder)") == 1
    planted.write_text(
        text.replace(
            "embedder=DocumentEmbedder(get_embedder)", "embedder=get_embedder()"
        ),
        encoding="utf-8",
    )
    assert [ok for _, _, ok in ingestion_embedders(tmp_path)] == [False]


# ---------------------------------------------------------------- stdio reply names the project it recorded
def test_stdio_reply_names_the_recorded_project(make, env, monkeypatch):
    from types import SimpleNamespace

    from src.mcp import request_router

    monkeypatch.delenv("MEMORY_MCP_PROJECT", raising=False)
    tool = SimpleNamespace(
        config={"tagging": {"strict": False, "auto_fill": True}},
        _ingestion_service=make(),
    )
    meta = {k: v for k, v in META.items() if k != "project"}
    reply = request_router.handle_memory_store(
        {"text": NOTES[0], "metadata": meta}, tool
    )
    assert reply["isError"] is False, reply
    text = reply["content"][0]["text"]
    assert "PROJECT=untagged" in text and "memory-mcp-triple-system" not in text
