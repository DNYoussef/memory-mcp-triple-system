"""
Shared Memory Ingestion Service.

Single write path for both HTTP and stdio transports.
Prevents the original bug: HTTP was a stub that skipped 80% of the pipeline.

Pipeline:
1. Validate + normalize metadata
2. Classify hot/cold
3. Generate embedding
4. Index to vector store (with stable chunk ID)
5. Extract entities → populate graph
6. Log event
7. Run lifecycle maintenance

Non-negotiable rule: HTTP and stdio MUST NOT have separate ingestion logic.
"""

import hashlib
import time
from datetime import datetime
from typing import Any, Dict, List

from loguru import logger

from ..stores import durable_ack
from ..indexing.embedding_pipeline import DOCUMENT


class MemoryIngestionService:
    """Orchestrates the full memory ingestion pipeline."""

    # Minimum text length (in chars) to attempt semantic chunking.
    # Below this, store as single chunk (no point splitting a sentence).
    MIN_CHUNKING_LENGTH = 300

    def __init__(
        self,
        embedder,
        indexer,
        graph_service,
        entity_service,
        classifier,
        lifecycle_manager,
        event_log,
        chunker=None,
        kv_store=None,
    ):
        self._embedder = embedder
        self._indexer = indexer
        self._graph_service = graph_service
        self._entity_service = entity_service
        self._classifier = classifier
        self._lifecycle_manager = lifecycle_manager
        self._event_log = event_log
        self._chunker = chunker
        self._kv_store = kv_store

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def ingest(
        self,
        text: str,
        metadata: Dict[str, Any],
        source: str = "http_api",
    ) -> Dict[str, Any]:
        """
        Full ingestion pipeline. Called by both HTTP and stdio transports.

        Returns dict with ingestion stats.
        """
        # K5: the outcome record belongs to the owner front; this call only adds what it has verified
        durable_ack.record_plan(self._indexer, [], False)
        try:
            result = self._ingest(text, metadata, source)
        except Exception as e:
            result = {"success": False, "error": f"Memory store error: {e}"}
        if not result.get("success"):
            # a failure after the first write must still say what is in the stores
            error = str(result.get("error", "unknown error"))
            outcome = durable_ack.worker_outcome(self._indexer, self._graph_service)
            if outcome and durable_ack.MARK not in error:  # writes were planned: nothing is confirmed whole
                error = f"{durable_ack.MARK}: {error}"
            result["error"] = f"{error}.{outcome}"
        return result

    def _ingest(self, text: str, metadata: Dict[str, Any], source: str) -> Dict[str, Any]:
        t0 = time.monotonic()

        if self._graph_service:
            try:
                self._graph_service.ensure_loaded()
            except RuntimeError as e:
                return {"success": False, "error": str(e)}

        # 0. Validate input
        if not text or not text.strip():
            return {"success": False, "error": "Empty text — nothing to ingest"}

        # 1. Stamp metadata
        now = datetime.utcnow()
        now_iso = now.isoformat()
        metadata = {**metadata, "stored_at": now_iso, "source": source}

        # 2. Classify hot/cold
        classification = self._classify(text, metadata)
        metadata["lifecycle_tier"] = classification.get("tier", "hot")
        metadata["decay_score"] = classification.get("decay_score", 1.0)
        metadata["stage"] = classification.get("lifecycle_stage", "active")
        metadata["last_accessed"] = now_iso
        # Numeric ts the demote query filters on ({"last_accessed_ts": {"$lt": cutoff}}).
        # Without it, ingested chunks never match the demote query and never age (A2).
        metadata["last_accessed_ts"] = now.timestamp()
        metadata["access_count"] = 0

        # 3. Chunk text (semantic chunking for long texts, single chunk for short)
        text_chunks = self._chunk_text(text, metadata)
        if not text_chunks:
            text_chunks = [text]  # Fallback: use original text as single chunk

        # 4. Process each chunk: ID → embed → index → graph
        all_entity_stats: Dict[str, Any] = {
            "entities_added": 0,
            "relationships_created": 0,
            "entity_types": [],
        }
        # K5: every chunk id is known, and recorded, before the first write
        chunk_ids = [
            self._make_chunk_id(chunk_text, source, f"{now_iso}:{idx}")
            for idx, chunk_text in enumerate(text_chunks)
        ]
        durable_ack.record_plan(
            self._indexer, chunk_ids, bool(self._entity_service and self._graph_service)
        )

        for idx, chunk_text in enumerate(text_chunks):
            chunk_id = chunk_ids[idx]

            # Generate embedding
            embedding = self._encode_single_chunk(chunk_text)

            # Index to vector store
            chunk_meta = {
                **metadata,
                "chunk_index": idx,
                "total_chunks": len(text_chunks),
                "parent_text_length": len(text),
            }
            chunk = {
                "text": chunk_text,
                "file_path": metadata.get("file_path", "/memory/stored.md"),
                "chunk_index": idx,
                "metadata": chunk_meta,
                "id": chunk_id,
            }
            digests = self._indexer.index_chunks([chunk], [embedding])
            if isinstance(digests, dict):  # verified from a fresh read inside the indexer
                durable_ack.record_fact(self._indexer, chunk_id, "vector", digests.get(chunk_id))

            # Entity extraction → graph population
            stats = self._populate_graph(chunk_id, chunk_text, chunk_meta)
            if stats.get("error"):
                return {
                    "success": False,
                    "error": f"Partial ingestion: vector chunks may already be stored; {stats['error']}",
                    "chunk_ids": chunk_ids[: idx + 1],
                }
            all_entity_stats["entities_added"] += stats.get("entities_added", 0)
            all_entity_stats["relationships_created"] += stats.get(
                "relationships_created", 0
            )
            for et in stats.get("entity_types", []):
                if et not in all_entity_stats["entity_types"]:
                    all_entity_stats["entity_types"].append(et)

        entity_stats = all_entity_stats

        # K5: no acknowledgement while any planned chunk lacks a verified read-back
        missing = durable_ack.unverified_chunks(self._indexer)
        if missing:
            return {
                "success": False,
                "error": f"{durable_ack.MARK}: no verified read-back for chunk(s) {', '.join(missing)}",
                "chunk_ids": chunk_ids,
            }

        # 7. Log event (log all chunk IDs, not just last)
        self._log_event(
            text, metadata, ",".join(chunk_ids) if chunk_ids else "none", entity_stats
        )

        # 8. Lifecycle maintenance (non-critical)
        self._run_lifecycle_maintenance()

        elapsed_ms = (time.monotonic() - t0) * 1000
        return {
            "success": True,
            "chunk_id": chunk_ids[0] if chunk_ids else None,
            "chunk_ids": chunk_ids,
            "chunks_stored": len(text_chunks),
            "stored_at": now_iso,
            "text_length": len(text),
            "metadata": metadata,
            "entities": entity_stats,
            "lifecycle_tier": metadata["lifecycle_tier"],
            "elapsed_ms": round(elapsed_ms, 1),
        }

    # ------------------------------------------------------------------
    # Pipeline steps
    # ------------------------------------------------------------------

    def _chunk_text(self, text: str, metadata: Dict[str, Any]) -> List[str]:
        """Split text into semantic chunks. Falls back to single chunk for short texts."""
        if not self._chunker or len(text) < self.MIN_CHUNKING_LENGTH:
            return [text]
        try:
            file_path = metadata.get("file_path", "/memory/stored.md")
            chunks = self._chunker.chunk_text(text, file_path)
            if chunks:
                return [c["text"] for c in chunks if c.get("text")]
            return [text]
        except Exception as e:
            logger.warning(f"Semantic chunking failed, using single chunk: {e}")
            return [text]

    def _encode_single_chunk(self, text: str) -> List[float]:
        """Encode one chunk and normalize common ndarray/list return shapes."""
        embeddings = self._embedder.encode([text], prompt_name=DOCUMENT)
        if hasattr(embeddings, "tolist"):
            values = embeddings.tolist()
            return values[0] if values and isinstance(values[0], list) else values

        embedding = embeddings[0]
        if hasattr(embedding, "tolist"):
            return embedding.tolist()
        return list(embedding)

    @staticmethod
    def _make_chunk_id(text: str, source: str, timestamp: str) -> str:
        """Stable, collision-safe chunk ID used across vector + graph stores."""
        raw = f"{source}:{text}:{timestamp}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    def _classify(self, text: str, metadata: Dict[str, Any]) -> Dict[str, Any]:
        """Hot/cold classification. Graceful fallback."""
        if not self._classifier:
            return {"tier": "hot", "decay_score": 1.0, "lifecycle_stage": "active"}
        try:
            return self._classifier.classify(text, metadata)
        except Exception as e:
            logger.warning(f"Hot/cold classification failed: {e}")
            return {"tier": "hot", "decay_score": 1.0, "lifecycle_stage": "active"}

    def _populate_graph(
        self, chunk_id: str, text: str, metadata: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Extract entities and persist the graph, reporting graph failures."""
        if not self._entity_service or not self._graph_service:
            return {"entities_added": 0, "relationships_created": 0, "entity_types": []}
        try:
            # Add chunk node to graph
            self._graph_service.add_chunk_node(
                chunk_id,
                {
                    "text": text[:500],
                    "file_path": metadata.get("file_path", "/memory/stored.md"),
                    "timestamp": metadata.get("stored_at"),
                },
            )

            # Use EntityService's built-in method (extracts + creates nodes + edges)
            stats = self._entity_service.add_entities_to_graph(
                chunk_id, text, self._graph_service
            )

            # Persist graph to disk (batch save, not per-entity)
            if not self._graph_service.save_graph():
                self._graph_service.ensure_loaded()
                return {"error": "Graph save failed"}

            # K5: graph.json must hold exactly this chunk's node and mention edges
            problem, graph_digest = durable_ack.graph_problem(self._graph_service, chunk_id)
            if problem:
                return {"error": problem}
            durable_ack.record_fact(self._indexer, chunk_id, "graph", graph_digest)

            return stats
        except Exception as e:
            logger.warning(f"Graph population failed: {e}")
            return {"error": f"Graph population failed: {e}"}

    def _log_event(
        self,
        text: str,
        metadata: Dict[str, Any],
        chunk_id: str,
        entity_stats: Dict[str, Any],
    ) -> None:
        """Log ingestion event. Non-critical."""
        if not self._event_log:
            return
        try:
            from src.stores.event_log import EventType

            self._event_log.log_event(
                EventType.CHUNK_ADDED,
                {
                    "chunk_id": chunk_id,
                    "text_length": len(text),
                    "project": metadata.get("project"),
                    "entities_added": entity_stats.get("entities_added", 0),
                    "lifecycle_tier": metadata.get("lifecycle_tier", "hot"),
                    "timestamp": metadata.get("stored_at"),
                },
            )
        except Exception as e:
            logger.warning(f"Event logging failed: {e}")

    def _run_lifecycle_maintenance(self) -> None:
        """Demote stale + archive demoted. Non-critical."""
        if not self._lifecycle_manager:
            return
        try:
            if self._kv_store and self._kv_store.set_if_absent(
                "lifecycle:cleanup:claim", "1", ttl=86400
            ):
                self._lifecycle_manager.cleanup_expired()
            self._lifecycle_manager.demote_stale_chunks()
            self._lifecycle_manager.archive_demoted_chunks()
        except Exception as e:
            logger.warning(f"Lifecycle maintenance failed: {e}")
