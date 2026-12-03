"""A1 ingest-then-query guards (T1i, T1j): ingestion and query share one NER pipeline,
so a new memory naming the query's entities ranks first. Needs the real spaCy model.
"""

import pytest

from src.services.entity_service import EntityService
from src.services.hipporag_service import HippoRagService
from tests.unit.v2_store import v2_service


# ---- T1i / T1j: real ingestion, then query with the same NER ----


def _ingest_all(tmp_path, monkeypatch, texts):
    """Real ingestion on the 1C store (real Chroma, graph and event stores in tmp_path) with the real NER."""
    ner = EntityService()
    if ner.nlp is None:
        pytest.skip("spaCy model not available")
    svc = v2_service(tmp_path, monkeypatch, entity_service=ner)
    ids = []
    for t in texts:
        reply = svc.ingest(t, {})
        assert reply["success"] is True, reply
        ids.append(reply["chunk_id"])
    return HippoRagService(svc._graph_service, ner), ids


def test_t1i_new_memory_ranks_first_over_legacy_chunks(tmp_path, monkeypatch):
    texts = [f"GuardSpine, Inc. filed report {i}." for i in range(3)]
    texts += [f"Google shipped release {i} of the app." for i in range(20)]
    new = "GuardSpine, Inc. met Google about n8n."
    h, ids = _ingest_all(tmp_path, monkeypatch, texts + [new])
    assert h.retrieve_multi_hop(new, top_k=10)[0].chunk_id == ids[-1]


def test_t1j_new_memory_ranks_first_over_shared_city_chunks(tmp_path, monkeypatch):
    texts = [f"London and Paris office note {i}." for i in range(5)]
    new = "London and Paris tested WeRAI Research."
    h, ids = _ingest_all(tmp_path, monkeypatch, texts + [new])
    assert h.retrieve_multi_hop(new, top_k=10)[0].chunk_id == ids[-1]
