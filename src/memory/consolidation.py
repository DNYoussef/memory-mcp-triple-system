"""
Consolidation Module: Chunk merging and consolidation logic.

Extracted from lifecycle_manager.py for modularity.
NASA Rule 10 Compliant: All functions <=60 LOC
"""

from typing import Dict, List, Any, Optional
import json
from datetime import datetime
import numpy as np
from loguru import logger

from ._mutation_lock import guarded_mutation
from ..stores import durable_ack, idem_v2
from ..indexing.vector_indexer import VectorIndexer, chroma_read
from ..indexing.embedding_pipeline import CONSOLIDATION_THRESHOLD


def _tag_list(value) -> List[str]:
    """Stored tags are a JSON string (sanitize_metadata); a set() of that string would be its characters."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return [value]
        return [str(t) for t in value] if isinstance(value, list) else [str(value)]
    return list(value or [])


class ConsolidationMixin:
    """
    Mixin providing consolidation methods for MemoryLifecycleManager.

    Requires:
        - self.vector_indexer
    """

    @guarded_mutation
    def consolidate_similar(self, threshold: float = CONSOLIDATION_THRESHOLD) -> int:
        """
        Consolidate similar chunks (merge if cosine >threshold).

        Args:
            threshold: Cosine similarity threshold (default: CONSOLIDATION_THRESHOLD, calibrated in 1A)

        Returns:
            Number of chunks consolidated
        """
        active_chunks = self._get_active_chunks()
        if not active_chunks:
            return 0

        consolidated_count = self._find_and_merge_similar(active_chunks, threshold)

        logger.info(
            f"Consolidated {consolidated_count} chunks (threshold: {threshold})"
        )
        return consolidated_count

    def _get_active_chunks(self) -> Optional[Dict]:
        """Get all active chunks with embeddings. A failed read raises (Chroma flake lane: it used to be logged and
        reported as "0 consolidated", hiding chromadb's "Nothing found on disk" reader error).
        """
        active_chunks = chroma_read(
            self.vector_indexer,
            lambda c: c.get(
                where={"stage": "active"},
                include=["documents", "embeddings", "metadatas"],
            ),
        )

        chunk_ids = active_chunks.get("ids", [])
        if len(chunk_ids) < 2:
            logger.info("Not enough chunks to consolidate")
            return None

        embeddings = active_chunks.get("embeddings")
        if embeddings is None or len(embeddings) == 0:
            logger.warning("No embeddings available for consolidation")
            return None

        return active_chunks

    def _find_and_merge_similar(self, active_chunks: Dict, threshold: float) -> int:
        """Find and merge similar chunk pairs."""
        chunk_ids = active_chunks["ids"]
        documents = active_chunks["documents"]
        embeddings = active_chunks["embeddings"]
        metadatas = active_chunks["metadatas"]

        consolidated_count = 0
        processed = set()

        # F9: compute all pairwise cosine similarities in one matmul instead of
        # N^2 per-pair Python calls. Greedy merge order/semantics are unchanged;
        # the loop just reads sim_matrix[i, j] instead of recomputing.
        sim_matrix = self._pairwise_cosine(embeddings)

        for i in range(len(chunk_ids)):
            if chunk_ids[i] in processed:
                continue

            for j in range(i + 1, len(chunk_ids)):
                if chunk_ids[j] in processed:
                    continue

                similarity = float(sim_matrix[i, j])

                if similarity >= threshold:
                    self._merge_chunk_pair(
                        chunk_ids[i],
                        chunk_ids[j],
                        documents[i],
                        documents[j],
                        metadatas[i],
                        metadatas[j],
                        similarity,
                    )
                    # 1C r2 (Keel F1): disjoint pairs per pass. Row i now holds merged text and a new vector,
                    # so the snapshot's documents[i] / sim_matrix[i] are stale: merging i again in this pass
                    # wrote i+k over i+j and deleted j's content. The next pass sees the survivor afresh.
                    processed.update((chunk_ids[i], chunk_ids[j]))
                    consolidated_count += 1
                    break

        return consolidated_count

    def _merge_chunk_pair(
        self,
        id1: str,
        id2: str,
        doc1: str,
        doc2: str,
        meta1: Dict,
        meta2: Dict,
        similarity: float,
    ):
        """Merge two similar chunks."""
        v2 = idem_v2.is_v2(id1) or idem_v2.is_v2(id2)
        if v2 and not idem_v2.is_v2(id1):
            # 1C r2 (Keel F4): a mixed legacy/v2 merge keeps the v2 row, so every later transition of the
            # merged content runs through the journal with lineage (a legacy archive would keep a summary only)
            id1, id2, doc1, doc2, meta1, meta2 = id2, id1, doc2, doc1, meta2, meta1
        merged_text, merged_metadata = self._merge_chunks(doc1, doc2, meta1, meta2)
        # Chroma takes scalar metadata only: the merged tag list is stored as JSON, like every other write
        merged_metadata = VectorIndexer.sanitize_metadata(merged_metadata)
        if v2:
            # 1C: one journaled transaction. The survivor lists every original it now holds (both rows' members,
            # so a repeated merge loses none) and every original's lineage points at it.
            members = {**self._v2_members(id1, meta1), **self._v2_members(id2, meta2)}
            merged_metadata["v2_members"] = idem_v2.canonical(
                dict(sorted(members.items()))
            )
            vector = self._v2_document_vector(merged_text)
            self._v2_transact(
                "consolidate",
                {
                    id1: {
                        "text": merged_text,
                        "metadata": merged_metadata,
                        "embedding": vector,
                    },
                    id2: None,
                },
                # every merged-away original names the CURRENT survivor (a record from an earlier merge is replaced)
                {
                    f"consolidated:{cid}": {
                        "survivor": id1,
                        "text_sha256": idem_v2.sha256(merged_text),
                    }
                    for cid in sorted((set(members) | {id2}) - {id1})
                },
                {cid: idem_v2.marker(cid, "consolidated", [id1]) for cid in members},
                [meta1, meta2, merged_metadata],
            )
            logger.debug(
                f"Consolidated {id2} into {id1} (similarity: {similarity:.2f})"
            )
            return
        # 1A: the merged text always gets its own vector from the shared embedder, checked before the write
        merged_embedding = self._embed_text(merged_text)
        self.vector_indexer.check_write([merged_embedding])

        # Update first chunk
        self.vector_indexer.collection.update(
            ids=[id1],
            documents=[merged_text],
            metadatas=[merged_metadata],
            embeddings=[merged_embedding],
        )
        # K5: the second row is deleted only after the merged row reads back exactly
        problem = durable_ack.update_problem(
            self.vector_indexer,
            [id1],
            documents=[merged_text],
            metadatas=[merged_metadata],
        )
        if problem:
            raise durable_ack.Unverified(problem)

        # Delete second chunk
        self.vector_indexer.collection.delete(ids=[id2])
        problem = durable_ack.absent_problem(self.vector_indexer, [id2])
        if problem:
            raise durable_ack.Unverified(problem)

        logger.debug(f"Consolidated {id2} into {id1} (similarity: {similarity:.2f})")

    @staticmethod
    def _pairwise_cosine(embeddings) -> "np.ndarray":
        """Full cosine-similarity matrix for a list of embeddings (one matmul).

        Zero-norm rows yield 0 similarity, matching _calculate_similarity.
        """
        E = np.asarray(embeddings, dtype=float)
        norms = np.linalg.norm(E, axis=1)
        safe = np.where(norms == 0, 1.0, norms)
        En = E / safe[:, None]
        return En @ En.T

    def _calculate_similarity(
        self, embedding1: List[float], embedding2: List[float]
    ) -> float:
        """
        Calculate cosine similarity between two embeddings.

        Args:
            embedding1: First embedding
            embedding2: Second embedding

        Returns:
            Cosine similarity (0-1)
        """
        vec1 = np.array(embedding1)
        vec2 = np.array(embedding2)

        dot_product = np.dot(vec1, vec2)
        norm1 = np.linalg.norm(vec1)
        norm2 = np.linalg.norm(vec2)

        if norm1 == 0 or norm2 == 0:
            return 0.0

        return float(dot_product / (norm1 * norm2))

    def _merge_chunks(
        self,
        text1: str,
        text2: str,
        metadata1: Dict[str, Any],
        metadata2: Dict[str, Any],
    ) -> tuple:
        """
        Merge two chunks into one.

        Args:
            text1: First chunk text
            text2: Second chunk text
            metadata1: First chunk metadata
            metadata2: Second chunk metadata

        Returns:
            (merged_text, merged_metadata)
        """
        # Combine text
        merged_text = f"{text1}\n\n{text2}"

        # Merge metadata (union of tags, max scores, newer timestamp)
        merged_metadata = metadata1.copy()

        # Merge tags
        tags1 = set(_tag_list(metadata1.get("tags")))
        tags2 = set(_tag_list(metadata2.get("tags")))
        merged_metadata["tags"] = list(tags1 | tags2)

        # Take max score
        score1 = metadata1.get("score", 0)
        score2 = metadata2.get("score", 0)
        merged_metadata["score"] = max(score1, score2)

        # Take newer timestamp
        ts1 = metadata1.get("last_accessed", "")
        ts2 = metadata2.get("last_accessed", "")
        merged_metadata["last_accessed"] = max(ts1, ts2)

        # Add consolidation marker
        merged_metadata["consolidated"] = True
        merged_metadata["consolidated_at"] = datetime.utcnow().isoformat()

        return merged_text, merged_metadata
