"""P3 (owner 11-29, "Decode on output", Option 1 "String if one label"): a reply shows a note's project in the form
its caller sent: one label as the bare string, several as the sorted list. Storage keeps the canonical JSON array
(1C, memory_ingestion_service._row_metadata); legacy scalar rows pass through unchanged. Real Chroma, graph, KV.
"""
import hashlib

import numpy as np
import pytest

from src.indexing.vector_indexer import VectorIndexer
from src.mcp.request_router import _recorded_project
from src.mcp.tools.vector_search import VectorSearchTool
from src.memory.lifecycle_manager import MemoryLifecycleManager
from src.nexus.processor import NexusProcessor
from src.services.hipporag_service import HippoRagService
from src.services.graph_service import GraphService
from src.services.memory_ingestion_service import MemoryIngestionService
from src.stores import idem_v2
from src.stores.event_log import EventLog
from src.stores.kv_store import KVStore

WIDTH = 8
NOTES = {  # text -> (project the caller sends, project the reply must show, bytes the row must hold)
    "Scalar caller note about the g2m fixture.": (
        "g2m-project",
        "g2m-project",
        '["g2m-project"]',
    ),
    "One-label list caller note about solo work.": (["solo"], "solo", '["solo"]'),
    "Several-label caller note about beta and alpha.": (
        ["beta", "alpha", "beta"],
        ["alpha", "beta"],
        '["alpha","beta"]',
    ),
}
LEGACY = {  # rows written before 1C: no v2 keys; project passes through as stored, even one that parses as JSON
    "legacy-scalar": ("Legacy scalar row from before 1C.", "legacy-x"),
    "legacy-jsonish": (
        "Legacy row whose label looks like JSON.",
        '["looks-like-a-list"]',
    ),
}


def vec(text):
    return [(b + 1) / 256.0 for b in hashlib.sha256(text.encode()).digest()[:WIDTH]]


class Embedder:
    spec = {
        "model_id": "unit-fixture",
        "revision": "r1",
        "dimension": WIDTH,
        "dtype": "float32-le",
        "normalization": "none",
        "truncation": "none",
        "prompt_name": "document",
    }

    def encode(self, texts, prompt_name=None):
        return [vec(t) for t in texts]

    def encode_single(self, text, prompt_name=None):
        return np.array(vec(text))


class Entities:
    def add_entities_to_graph(self, cid, text, graph):
        return {"entities_added": 0, "relationships_created": 0, "entity_types": []}


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "chroma"))
    monkeypatch.delenv("MEMORY_MCP_PROJECT", raising=False)
    index = VectorIndexer(str(tmp_path / "chroma"))
    index.query_verifier = (
        lambda q, c: None
    )  # the fixture embedder stands in for the pinned model
    kv = KVStore(str(tmp_path / "agent_kv.db"))
    embed = Embedder()
    svc = MemoryIngestionService(
        embed,
        index,
        GraphService(str(tmp_path)),
        Entities(),
        None,
        MemoryLifecycleManager(index, kv, embed),
        EventLog(str(tmp_path / "events.db")),
        None,
        kv,
    )
    svc._run_lifecycle_maintenance = lambda: None
    replies = {}
    for text, (sent, _, _) in NOTES.items():
        replies[text] = svc.ingest(
            text=text, metadata={"project": sent, "who": "unit:p3"}, source="unit"
        )
        assert replies[text]["success"], replies[text]
    for cid, (text, project) in LEGACY.items():
        index.collection.add(
            ids=[cid],
            embeddings=[vec(text)],
            documents=[text],
            metadatas=[
                {"project": project, "file_path": "/legacy.md", "chunk_index": 0}
            ],
        )
    return index, embed, replies, svc


def stored(index):
    got = index.collection.get(include=["documents", "metadatas"])
    return {
        doc: meta["project"] for doc, meta in zip(got["documents"], got["metadatas"])
    }


def test_store_reply_shows_the_callers_form(world):
    index, _, replies, _ = world
    for text, (_, shown, row) in NOTES.items():
        assert replies[text]["metadata"]["project"] == shown, text
        assert stored(index)[text] == row, "storage keeps the canonical JSON array"
    assert (
        _recorded_project(replies["Scalar caller note about the g2m fixture."])
        == "g2m-project"
    )
    assert (
        _recorded_project(replies["Several-label caller note about beta and alpha."])
        == "alpha,beta"
    )
    assert (
        _recorded_project(replies["One-label list caller note about solo work."])
        == "solo"
    )


def test_stdio_reply_names_the_label_the_caller_sent(world):
    """Round 3 (Keel F1): the stdio success text names the recorded project from the store reply, which is already
    in the caller's form. A label that looks like JSON is a label: it is shown verbatim, never decoded again.
    """
    from types import SimpleNamespace

    from src.mcp.request_router import handle_memory_store

    _, _, _, svc = world
    tool = SimpleNamespace(
        config={"tagging": {"strict": False, "auto_fill": True}}, _ingestion_service=svc
    )
    cases = {  # text -> (project the caller sends, PROJECT= the reply must name)
        "Literal list-looking label.": ('["alpha"]', '["alpha"]'),
        "Literal empty-brackets label.": ("[]", "[]"),
        "Two labels, one list-looking.": (["zeta", '["b"]'], '["b"],zeta'),
        "Ordinary scalar label.": ("plain-x", "plain-x"),
        "Ordinary one-label list.": (["solo-y"], "solo-y"),
        "Ordinary several labels.": (["beta", "alpha"], "alpha,beta"),
    }
    named = {}
    for text, (sent, _) in cases.items():
        reply = handle_memory_store(
            {"text": text, "metadata": {"project": sent, "who": "unit:p3"}}, tool
        )
        assert reply["isError"] is False, reply
        named[text] = (
            reply["content"][0]["text"].split("PROJECT=", 1)[1].split("\n", 1)[0]
        )
    assert named == {text: shown for text, (_, shown) in cases.items()}


def test_nexus_search_reply_shows_the_callers_form(world):
    index, embed, _, _ = world
    nexus = NexusProcessor(
        vector_indexer=index, embedding_pipeline=embed, rerank_enabled=False
    )
    expected = {t: shown for t, (_, shown, _) in NOTES.items()}
    expected.update({text: project for text, project in LEGACY.values()})
    for text, shown in expected.items():
        out = nexus.process(query=text, mode="execution", top_k=10)
        hit = [r for r in out["core"] + out["extended"] if r["text"] == text]
        assert hit, text
        assert hit[0]["metadata"]["project"] == shown, (
            text,
            hit[0]["metadata"]["project"],
        )
    assert stored(index) == {
        **{t: row for t, (_, _, row) in NOTES.items()},
        **{text: project for text, project in LEGACY.values()},
    }, "the read changed no row"


def test_vector_tool_fallback_reply_shows_the_callers_form(world):
    index, embed, _, _ = world
    tool = VectorSearchTool({"embeddings": {}, "storage": {}})
    tool._indexer, tool._embedder = index, embed
    expected = {t: shown for t, (_, shown, _) in NOTES.items()}
    expected.update({text: project for text, project in LEGACY.values()})
    for text, shown in expected.items():
        hit = [r for r in tool.execute(text, limit=10) if r["text"] == text]
        assert hit and hit[0]["metadata"]["project"] == shown, text


def test_reply_metadata_rule():
    v2 = {"v2_chunk_id": "mc2:x", "v2_note_key": "mi2:y"}
    assert idem_v2.reply_metadata(dict(v2, project='["a"]'))["project"] == "a"
    assert idem_v2.reply_metadata(dict(v2, project='["a","b"]'))["project"] == [
        "a",
        "b",
    ]
    for odd in (
        "[]",
        "[1]",
        "not json",
        '"a"',
    ):  # never a decoded form the store does not write
        assert idem_v2.reply_metadata(dict(v2, project=odd))["project"] == odd
    legacy = {"project": '["a"]', "file_path": "/x.md"}
    assert idem_v2.reply_metadata(legacy) is legacy
    row = dict(v2, project='["a"]')
    idem_v2.reply_metadata(row)
    assert row["project"] == '["a"]', "the row itself is never changed"


def test_task_recall_reply_shows_the_callers_form(world, tmp_path):
    """Round 2 (Assayer F2): HippoRagService.retrieve_from_task is public and returns row metadata; the reply shows
    the caller's form, the project filter still decides on the stored labels, legacy rows pass unchanged.
    """
    index, _, _, svc = world
    for text, (sent, _, _) in NOTES.items():
        assert svc.ingest(
            text=text + " Task copy.",
            metadata={"project": sent, "who": "unit:p3", "bead": "lane-p3"},
            source="unit",
        )["success"]
    index.collection.add(
        ids=["legacy-task"],
        embeddings=[vec("Legacy task row.")],
        documents=["Legacy task row."],
        metadatas=[
            {
                "project": '["looks-like-a-list"]',
                "bead": "lane-p3",
                "file_path": "/legacy.md",
                "chunk_index": 0,
            }
        ],
    )
    hippo = HippoRagService(GraphService(str(tmp_path)), Entities())
    got = hippo.retrieve_from_task("lane-p3", index, max_hops=0, top_k=10)
    want = {t + " Task copy.": shown for t, (_, shown, _) in NOTES.items()}
    want["Legacy task row."] = '["looks-like-a-list"]'
    assert {r["text"]: r["metadata"]["project"] for r in got["results"]} == want
    got = hippo.retrieve_from_task("lane-p3", index, project="alpha", max_hops=0)
    assert [r["metadata"]["project"] for r in got["results"]] == [["alpha", "beta"]]
    assert (
        index.collection.get(ids=[r["chunk_id"] for r in got["results"]])["metadatas"][
            0
        ]["project"]
        == '["alpha","beta"]'
    ), "the read changed no row"
