"""P3 lifecycle cap (owner 11-29, "Cap cleanup per store"): one memory_store does at most CAP chunks of demote work
and CAP of archive work, oldest first, so a backlog drains over later stores and no reply waits on all of it
(P3 run 2 row 13: one store demoted 371 chunks and passed the 120 s deadline). Red on c017f3b, green after.
Real Chroma, KV, graph and events in tmp_path; a deterministic fixture embedder stands in for the model.
"""
import random
import time
from datetime import datetime

import pytest

from src.indexing import embedding_pipeline as ep
from src.indexing.vector_indexer import VectorIndexer
from src.memory.lifecycle_manager import MemoryLifecycleManager
from src.services.graph_service import GraphService
from src.services.memory_ingestion_service import MemoryIngestionService
from src.stores import durable_ack
from src.stores.event_log import EventLog
from src.stores.kv_store import KVStore

CAP = 25  # the owner's number
WIDTH = 8
META = {"project": ["alpha"], "who": "unit:p3cap", "why": "lifecycle cap", "bead": "lane-p3cap"}


class Embedder:
    def __init__(self):
        self.spec = {"model_id": "unit-fixture", "revision": "r1", "dimension": WIDTH, "dtype": "float32-le",
                     "normalization": "none", "truncation": "none", "prompt_name": "document"}

    def encode(self, texts):
        return [[0.5] * WIDTH for _ in texts]


class Entities:
    def add_entities_to_graph(self, cid, text, graph):
        graph.add_entity_node("entity:p3cap", "PERSON", {"text": "Alice"})
        graph.add_relationship(cid, "entity:p3cap", "mentions")
        return {"entities_added": 1, "relationships_created": 1, "entity_types": ["PERSON"]}


@pytest.fixture
def svc(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "chroma"))
    monkeypatch.delenv("MEMORY_MCP_PROJECT", raising=False)
    monkeypatch.setattr(ep, "_shared", None)
    index, kv, embed = VectorIndexer(str(tmp_path / "chroma")), KVStore(str(tmp_path / "agent_kv.db")), Embedder()
    s = MemoryIngestionService(embed, index, GraphService(str(tmp_path)), Entities(), None,
                               MemoryLifecycleManager(index, kv, embed), EventLog(str(tmp_path / "events.db")),
                               None, kv)
    store(s, "The first note records the collection.")
    return s


def store(svc, text):
    reply = svc.ingest(text, dict(META))
    assert reply["success"] and reply["status"] == "stored", reply


def legacy(svc, n, stage):
    """n legacy rows; ids[0] is the oldest (by last_accessed_ts and demoted_at_ts). Added in shuffled order, so
    Chroma's get order is not the age order."""
    now = datetime.utcnow().timestamp()
    ids = [f"legacy-{i:03d}" for i in range(n)]
    rows = list(range(n))
    random.Random(7).shuffle(rows)
    old = {i: now - (100 + n - i) * 86400 for i in rows}
    svc._indexer.collection.add(
        ids=[ids[i] for i in rows], documents=[f"Legacy note {i}." for i in rows],
        embeddings=[[0.1 * (1 + i % 5)] * WIDTH for i in rows],
        metadatas=[{"stage": stage, "last_accessed_ts": old[i], "demoted_at_ts": old[i],
                    "file_path": f"/legacy/{i}.md"} for i in rows])
    return ids


def demoted(svc, ids):
    got = svc._indexer.collection.get(ids=ids, include=["metadatas"])
    return sorted(i for i, m in zip(got["ids"], got["metadatas"]) if m["stage"] == "demoted")


def archived(svc, ids):
    left = set(svc._indexer.collection.get(ids=ids)["ids"])
    return sorted(i for i in ids if i not in left and svc._kv_store.get(f"archived:{i}") is not None)


def test_each_store_demotes_the_cap_oldest_first_and_the_backlog_drains(svc):
    ids = legacy(svc, 2 * CAP + 10, "active")
    store(svc, "The second note.")
    assert demoted(svc, ids) == ids[:CAP]
    store(svc, "The third note.")
    assert demoted(svc, ids) == ids[:2 * CAP]
    store(svc, "The fourth note.")
    assert demoted(svc, ids) == ids  # the tail is reached: nothing starves


def test_each_store_archives_the_cap_oldest_first_and_the_backlog_drains(svc):
    ids = legacy(svc, 2 * CAP + 10, "demoted")
    store(svc, "The second note.")
    assert archived(svc, ids) == ids[:CAP]
    store(svc, "The third note.")
    assert archived(svc, ids) == ids[:2 * CAP]
    store(svc, "The fourth note.")
    assert archived(svc, ids) == ids


def test_store_wall_time_does_not_grow_with_the_backlog(svc, monkeypatch):
    # every K5 read-back costs 50 ms: 200 stale chunks are >= 10 s uncapped, about 1.25 s at the cap
    ids = legacy(svc, 200, "active")
    real = durable_ack.update_problem

    def slow(*a, **k):
        time.sleep(0.05)
        return real(*a, **k)
    monkeypatch.setattr(durable_ack, "update_problem", slow)
    start = time.perf_counter()
    store(svc, "The second note.")
    took = time.perf_counter() - start
    assert took < 5.0, f"one store took {took:.1f} s"
    assert len(demoted(svc, ids)) == CAP


def test_direct_calls_without_a_limit_keep_todays_whole_pass(svc):
    ids = legacy(svc, CAP + 5, "active")
    life = svc._lifecycle_manager
    assert life.demote_stale_chunks() == len(ids)  # the scheduler's call: unchanged, every stale chunk
    assert life.archive_demoted_chunks(-1) == len(ids)
