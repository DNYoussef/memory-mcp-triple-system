"""
Unit tests for the pinned EmbeddingPipeline (laneC step 1A).

Needs CUDA and the pinned model in the local Hugging Face cache; skipped otherwise. The refusal paths
(second instance, other model, CPU, foreign vectors, collection records) are covered end to end by
laneC/work/p1a/gate_1a.py, each in its own process.
"""

import pytest
import numpy as np

from src.indexing import embedding_pipeline as ep


def _available():
    try:
        import torch

        return torch.cuda.is_available()
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _available(), reason="pinned embedder needs CUDA")


@pytest.fixture(scope="module")
def pipeline():
    return ep.get_embedder()


class TestEmbeddingPipeline:
    def test_initialization(self, pipeline):
        assert pipeline.model_name == ep.PIN_MODEL
        assert pipeline.revision == ep.PIN_REVISION
        assert (
            pipeline.embedding_dim == pipeline.model.get_sentence_embedding_dimension()
        )
        assert pipeline.record()["embedding_dim"] == pipeline.embedding_dim

    def test_shared_instance(self, pipeline):
        assert ep.get_embedder() is pipeline
        with pytest.raises(ep.EmbedderAlreadyLoadedError):
            ep.EmbeddingPipeline()

    def test_encode_single_text(self, pipeline):
        v = pipeline.encode_single("Hello world", prompt_name=ep.DOCUMENT)
        assert isinstance(v, np.ndarray) and v.shape == (pipeline.embedding_dim,)
        assert abs(float(np.linalg.norm(v)) - 1.0) < 1e-4

    def test_encode_multiple_texts(self, pipeline):
        v = pipeline.encode(["one", "two", "three"], prompt_name=ep.QUERY)
        assert v.shape == (3, pipeline.embedding_dim)

    def test_prompt_is_required_and_checked(self, pipeline):
        with pytest.raises(TypeError):
            pipeline.encode(["x"])
        with pytest.raises(ValueError):
            pipeline.encode(["x"], prompt_name="Clustering")

    def test_encode_empty_text_raises(self, pipeline):
        with pytest.raises(ValueError, match="Text cannot be empty"):
            pipeline.encode_single("", prompt_name=ep.DOCUMENT)

    def test_encode_empty_list_raises(self, pipeline):
        with pytest.raises(ValueError, match="Cannot encode empty list"):
            pipeline.encode([], prompt_name=ep.DOCUMENT)

    def test_encode_list_with_empty_string_raises(self, pipeline):
        with pytest.raises(ValueError, match="Texts cannot be empty"):
            pipeline.encode(["valid text", ""], prompt_name=ep.DOCUMENT)

    def test_identical_vector_single_and_batch(self, pipeline):
        a = pipeline.encode_single("the same text", prompt_name=ep.DOCUMENT)
        b = pipeline.encode(
            ["other", "the same text", "a much longer third text here"],
            prompt_name=ep.DOCUMENT,
        )[1]
        assert np.array_equal(a, b)

    def test_prompts_give_different_vectors(self, pipeline):
        q = pipeline.encode_single("harbour", prompt_name=ep.QUERY)
        d = pipeline.encode_single("harbour", prompt_name=ep.DOCUMENT)
        assert not np.array_equal(q, d)

    def test_provenance_ledger(self, pipeline):
        v = pipeline.encode_single("ledger probe", prompt_name=ep.DOCUMENT)
        assert ep.check_vectors([v.tolist()], ep.DOCUMENT) is pipeline
        with pytest.raises(ep.EmbeddingProvenanceError):
            ep.check_vectors([v.tolist()], ep.QUERY)
        with pytest.raises(ep.EmbeddingProvenanceError):
            ep.check_vectors([(v * 0.5).tolist()], ep.DOCUMENT)
        with pytest.raises(ep.EmbeddingDimensionError):
            ep.check_vectors([v[:10].tolist()], ep.DOCUMENT)
