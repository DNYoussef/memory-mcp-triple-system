"""
Memory Lifecycle Manager: 4-stage lifecycle with rekindling.

Implements gradual memory degradation:
1. Active (100% score, <7 days)
2. Demoted (50% score, 7-30 days, decay applied)
3. Archived (10% score, 30-90 days, compressed to bounded summary)
4. Rehydratable (1% score, >90 days, lossy key only)

Rekindling: Query matches archived -> rehydrate -> promote to active

NASA Rule 10 Compliant: All methods <=60 LOC

Refactored: Extracted stage transitions and consolidation into separate modules.
See: stage_transitions.py, consolidation.py
"""

from typing import Dict, List, Any, Optional
from datetime import datetime
import ast
import json
from loguru import logger

# Import mixins for modular architecture (ISS-006 fix)
from .stage_transitions import StageTransitionsMixin
from .consolidation import ConsolidationMixin
from ._mutation_lock import guarded_mutation
from ..stores import durable_ack, idem_v2
from ..indexing.embedding_pipeline import DOCUMENT
from ..indexing.vector_indexer import reopen_if_stale, write_lock

# Archival keeps ONLY the summary (the chunk is deleted from the vector store),
# so this budget is the bound on irreversible loss. A document within budget is
# kept verbatim - truncating it to save a few dozen bytes of cold storage is not
# worth the loss; only larger documents are compressed down to this length.
SUMMARY_MAX_LEN = 200


class MemoryLifecycleManager(StageTransitionsMixin, ConsolidationMixin):
    """
    4-stage lifecycle with rekindling and consolidation.

    Stages:
    1. Active (100% score, accessed <7 days)
    2. Demoted (50% score, 7-30 days no access, decay applied)
    3. Archived (10% score, 30-90 days, compressed to summary)
    4. Rehydratable (1% score, >90 days, lossy key only)

    Rekindling: Query matches archived → rehydrate → promote to active
    Consolidation: Merge similar chunks (cosine >= CONSOLIDATION_THRESHOLD)

    NASA Rule 10 Compliant: All methods ≤60 LOC
    """

    def __init__(self, vector_indexer, kv_store, embedding_pipeline=None):
        """
        Initialize lifecycle manager.

        Args:
            vector_indexer: VectorIndexer instance
            kv_store: KeyValueStore instance
            embedding_pipeline: Optional embedder for merged/rehydrated documents
        """
        self.vector_indexer = vector_indexer
        self.kv_store = kv_store
        self.embedding_pipeline = embedding_pipeline

        # Cross-subsystem mutation lock (E7). Every mutating entry point on this
        # manager - demote/archive/cleanup/rekindle/make_rehydratable across the
        # mixins, plus consolidate - acquires this lock (via @guarded_mutation)
        # so concurrent to_thread workers cannot interleave Chroma mutations.
        # RLock so a guarded method calling another on the same thread re-enters
        # instead of self-deadlocking. Chroma reset round 2 (Keel F1): it is the
        # Chroma folder's write lock, so a connection reset waits for these
        # mutations (and for ingestion's, which share it).
        self._mutation_lock = write_lock(vector_indexer)

        # Stage configuration
        self.stages = {
            "active": 1.0,
            "demoted": 0.5,
            "archived": 0.1,
            "rehydratable": 0.01,
        }

        # Thresholds (days)
        self.demote_threshold = 7
        self.archive_threshold = 30
        self.rehydrate_threshold = 90

        # 1C: v2 rows (ids mc2:...) carry receipts; their transitions go through idem_v2's redo journal and keep
        # lineage markers and generation sidecars current. Legacy rows keep the code paths below unchanged.
        # P3 lifecycle cap (Keel F1): ordered {(stage, chunk_id): None} of attempts not yet succeeded, least
        # recently failed first; process-local (stage_transitions ponytail note)
        self._lifecycle_failed: Dict[tuple, None] = {}
        self._idem = None
        try:
            self._idem = idem_v2.IdemStore.for_indexer(vector_indexer, kv_store)
        except ValueError as e:
            logger.error(f"1C receipts disabled for lifecycle: {e}")
        try:
            with self._mutation_lock:
                self._settle_journal()
        except Exception as e:
            # The server still starts, but nothing runs around the unfinished work: every lifecycle mutation
            # (guarded_mutation) and every memory_store retries this recovery first and is refused while it fails.
            logger.error(
                f"Lifecycle journal recovery failed; lifecycle and store operations are refused "
                f"until it succeeds: {e}"
            )

        logger.info("MemoryLifecycleManager initialized")

    def _settle_journal(self) -> None:
        """Finish a v2 lifecycle transaction an earlier call or process left in the redo journal. Raises when it
        cannot be finished (unreadable, or written for another generation): the caller must not proceed.
        """
        # Keel r2 F2: every guarded mutation settles first, so none writes through a handle a failed reopen left
        # on a stopped backend; still unopenable, it is refused with READER_MARK and the journal stays.
        reopen_if_stale(self.vector_indexer)
        if self._idem is None:
            return
        self._idem.bind()
        if self._idem.recover(self._idem_checkpoint_now):
            logger.warning(
                "Finished a lifecycle transaction an earlier process left in its journal"
            )

    def _v2_failed(self, chunk_id: str, error: Exception) -> None:
        """A transition failed inside a lifecycle pass. While a v2 redo journal is pending nothing may change
        around it (1C r3, Assayer MED-5): the pass stops here, and every later call settles or refuses first.
        """
        if self._idem is not None and self._idem.journal_path.exists():
            raise RuntimeError(
                f"lifecycle pass stopped at {chunk_id}: its v2 journal is unsettled ({error})"
            ) from error

    def _idem_lifecycle_checkpoint(self, step: str) -> None:
        """Post-durability boundary hook of a v2 lifecycle transaction (CONTRACT), under the mutation lock. No-op."""

    def _idem_checkpoint_now(self, step: str) -> None:
        self._idem_lifecycle_checkpoint(
            step
        )  # looked up per call, so an installed hook is always the one used

    def _v2_transact(
        self,
        operation: str,
        rows: Dict[str, Any],
        kv: Dict[str, Any],
        markers: Dict[str, Any],
        metadatas: List[Dict[str, Any]],
    ) -> None:
        """One journaled v2 transition. metadatas: the rows' metadata, naming the notes whose sidecars change."""
        if self._idem is None:
            raise RuntimeError("v2 row without a receipt directory; not transitioned")
        notes = set()
        for (
            m
        ) in (
            metadatas
        ):  # F4: every original a survivor holds has a sidecar entry bound to it
            if isinstance(m, dict):
                notes.update(self._v2_members("", m).values())
                if m.get("v2_note_key"):
                    notes.add(m["v2_note_key"])
        self._idem.transact(
            {
                "operation": operation,
                "rows": rows,
                "kv": kv,
                "markers": markers,
                "notes": sorted(notes),
            },
            self._idem_checkpoint_now,
        )

    def _v2_members(self, row_id: str, metadata: Dict[str, Any]) -> Dict[str, str]:
        """{original chunk id: its note key} for every v2 original whose content this row holds. A consolidation
        survivor lists them in v2_members (only the store writes it: callers cannot, idem_v2.INTERNAL_KEYS); any
        other v2 row holds only itself. 1C r3 (Keel F4): every listed member must be planned by its note's plan
        receipt, and a v2 survivor must list itself; anything else refuses the transition.
        """
        raw = (metadata or {}).get("v2_members")
        if raw is not None:
            members = json.loads(raw) if isinstance(raw, str) else raw
            if (
                not isinstance(members, dict)
                or (idem_v2.is_v2(row_id) and row_id not in members)
                or self._idem is None
                or not all(
                    idem_v2.is_v2(k) and self._idem.plan_lists(v, k)
                    for k, v in members.items()
                )
            ):
                raise RuntimeError(
                    f"row {row_id} has a v2_members list its plan receipts do not back"
                )
            return dict(members)
        if idem_v2.is_v2(row_id) and (metadata or {}).get("v2_note_key"):
            return {row_id: metadata["v2_note_key"]}
        return {}

    def _v2_lineage(
        self, row_id: str, metadata: Dict[str, Any], state: str
    ) -> Dict[str, Dict[str, Any]]:
        """F4: the lineage markers of every original this row holds once the row is in `state`. Originals of a
        survivor stay 'consolidated' while it is a vector row; in a KV state each names the survivor's KV key.
        """
        survivor = "v2_members" in (metadata or {})
        marks = {}
        for cid in self._v2_members(row_id, metadata):
            if state in idem_v2.KV_STATES:
                mark = idem_v2.marker(cid, state, [])
                if cid != row_id:
                    mark["via"] = row_id
            else:
                mark = idem_v2.marker(
                    cid, "consolidated" if survivor else state, [row_id]
                )
            marks[cid] = mark
        return marks

    def _v2_row(self, chunk_id: str) -> Dict[str, Any]:
        row = (
            self._idem.rows([chunk_id]).get(chunk_id)
            if self._idem is not None
            else None
        )
        if row is None:
            raise RuntimeError(
                f"v2 row {chunk_id} could not be read from both vector authorities"
            )
        return row

    def _v2_document_vector(self, text: str) -> List[float]:
        """Embed a document under the ACTIVE generation; an embedder of another configuration is refused."""
        if self.embedding_pipeline is None:
            raise RuntimeError("no embedder: a document cannot be (re)embedded")
        vector = idem_v2.as_vectors(self.embedding_pipeline.encode([text]), 1)[0]
        manifest = self._idem.manifest()
        spec = idem_v2.embedder_spec(self.embedding_pipeline, len(vector))
        idem_v2.conform(spec, [vector])
        if manifest is not None and idem_v2.canonical(spec) != idem_v2.canonical(
            manifest["spec"]
        ):
            raise RuntimeError(
                f"embedder {spec['model_id']} is not the active generation's "
                f"{manifest['spec']['model_id']}"
            )
        return vector

    @guarded_mutation
    def cleanup_expired(self) -> int:
        """Clean up expired entries from KV store.

        Delegates to kv_store.cleanup_expired() which purges
        entries past their TTL. Called by LifecycleScheduler daily at midnight.
        """
        try:
            return self.kv_store.cleanup_expired()
        except Exception as e:
            logger.error(f"cleanup_expired failed: {e}")
            return 0

    # ISS-006 FIX: Stage transition methods extracted to StageTransitionsMixin:
    # - demote_stale_chunks, archive_demoted_chunks, _query_old_demoted,
    #   _archive_chunks_batch, make_rehydratable
    # Consolidation methods extracted to ConsolidationMixin:
    # - consolidate_similar, _get_active_chunks, _find_and_merge_similar,
    #   _merge_chunk_pair, _calculate_similarity, _merge_chunks
    # This reduces lifecycle_manager.py from ~614 LOC to ~280 LOC (54% reduction)

    @guarded_mutation
    def rekindle_archived(self, query_embedding: List[float], chunk_id: str) -> bool:
        """
        Rekindle archived chunk (rehydrate full text).

        Query matches lossy key → retrieve full text from Obsidian →
        re-index in vector store → promote to active

        Args:
            query_embedding: unused since 1A (a query vector is never stored as a document's); kept for callers
            chunk_id: Chunk ID to rekindle

        Returns:
            True if rekindled successfully, False otherwise
        """
        if idem_v2.is_v2(
            chunk_id
        ):  # 1C: a v2 archive holds its full text; no file read, no summary
            return self._idem_rehydrate(chunk_id)
        # Retrieve summary and metadata
        summary, metadata_str = self._get_archived_data(chunk_id)
        if not summary:
            return False

        # Extract file path
        file_path = self._extract_file_path(metadata_str)
        if not file_path:
            logger.warning(f"No file_path in metadata for chunk {chunk_id}")
            return False

        # Rehydrate full text from file
        full_text = self._read_full_text(file_path)
        if not full_text:
            return False

        # Re-index and promote
        self._reindex_and_promote(
            chunk_id, full_text, file_path, query_embedding, metadata_str
        )

        # Clean up KV store
        self._cleanup_archived_keys(chunk_id)

        logger.info(f"Rekindled chunk {chunk_id} → active")
        return True

    def _get_archived_data(self, chunk_id: str) -> tuple[Optional[str], Optional[str]]:
        """Retrieve summary and metadata from KV store."""
        summary = self.kv_store.get(f"archived:{chunk_id}") or self.kv_store.get(
            f"rehydratable:{chunk_id}"
        )

        if not summary:
            logger.warning(f"Chunk {chunk_id} not found in archive")
            return None, None

        # No silent /default/path.md fabrication (E8): if metadata is genuinely
        # missing, return None so _extract_file_path fails honestly rather than
        # rehydrating from a bogus default path.
        metadata_str = self.kv_store.get(
            f"archived:{chunk_id}:metadata"
        ) or self.kv_store.get(f"rehydratable:{chunk_id}:metadata")

        return summary, metadata_str

    def _extract_file_path(self, metadata_str: Optional[str]) -> Optional[str]:
        """Extract file path from archived metadata.

        Production stores metadata as JSON (see _archive_chunks_batch); legacy
        repr strings are also parsed. Structured parse wins. On any miss we
        return None (rekindle then fails cleanly) instead of fabricating a
        /default/path.md - silently rehydrating the wrong file was the E8 bug.
        """
        metadata = self._metadata_from_string(metadata_str or "")
        if metadata.get("file_path"):
            return str(metadata["file_path"])
        if metadata:
            # Parsed to a real dict but it carries no file_path - nothing to
            # rehydrate from. Do not scan the raw string (a "file_path"
            # substring elsewhere would yield a wrong path).
            logger.warning("Archived metadata has no file_path; cannot rehydrate")
            return None

        # Parse failed entirely (empty dict). Tolerantly scan legacy non-JSON
        # strings for a file_path, but fail honestly on a miss.
        if metadata_str and "file_path" in metadata_str:
            try:
                candidate = (
                    metadata_str.split("file_path", 1)[1]
                    .split(",", 1)[0]
                    .strip(": '\"")
                )
                if candidate:
                    return candidate
            except (IndexError, AttributeError):
                pass

        logger.warning("Could not extract file_path from archived metadata")
        return None

    def _read_full_text(self, file_path: str) -> Optional[str]:
        """Read full text from file."""
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            logger.error(f"File not found: {file_path}")
            return None
        except Exception as e:
            logger.error(f"Failed to read file {file_path}: {e}")
            return None

    def _reindex_and_promote(
        self,
        chunk_id: str,
        full_text: str,
        file_path: str,
        query_embedding: List[float],
        metadata_str: Optional[str] = None,
    ):
        """Re-index chunk and promote to active."""
        now = datetime.utcnow()
        metadata = self._metadata_from_string(metadata_str or "")
        metadata.update(
            {
                "stage": "active",
                "score_multiplier": 1.0,
                "last_accessed": now.isoformat(),
                "last_accessed_ts": now.timestamp(),
                "rekindled_at": now.isoformat(),
                "rekindled_at_ts": now.timestamp(),
            }
        )

        embedding = self._embed_text(full_text)

        self.vector_indexer.index_chunks(
            chunks=[
                {
                    "id": chunk_id,
                    "text": full_text,
                    "file_path": file_path,
                    "chunk_index": 0,
                    "metadata": metadata,
                }
            ],
            embeddings=[embedding],
        )

        self.vector_indexer.collection.update(ids=[chunk_id], metadatas=[metadata])
        problem = durable_ack.update_problem(  # K5
            self.vector_indexer, [chunk_id], metadatas=[metadata]
        )
        if problem:
            raise durable_ack.Unverified(problem)

    def _cleanup_archived_keys(self, chunk_id: str):
        """Clean up KV store keys."""
        for prefix in ["archived", "rehydratable"]:
            self.kv_store.delete(f"{prefix}:{chunk_id}")
            self.kv_store.delete(f"{prefix}:{chunk_id}:metadata")

    @staticmethod
    def _metadata_from_string(metadata_str: str) -> Dict[str, Any]:
        """Parse archived metadata from JSON or legacy repr strings."""
        if not metadata_str:
            return {}
        try:
            parsed = json.loads(metadata_str)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            try:
                parsed = ast.literal_eval(metadata_str)
                return parsed if isinstance(parsed, dict) else {}
            except (ValueError, SyntaxError):
                return {}

    def _embed_text(self, text: str) -> List[float]:
        """Embed document text with the shared embedder (Document prompt).

        1A: no fallback. The old fallback stored the QUERY vector as the document's vector, and a failed
        merge embedding left the old vector under new text; both are now errors the caller sees.
        """
        if self.embedding_pipeline is None:
            raise RuntimeError("no embedder: a document cannot be (re)embedded")
        return self._embedding_to_list(
            self.embedding_pipeline.encode_single(text, prompt_name=DOCUMENT)
        )

    @staticmethod
    def _embedding_to_list(embedding: Any) -> Optional[List[float]]:
        """Normalize ndarray/list embeddings to a plain vector list."""
        if embedding is None:
            return None
        if hasattr(embedding, "tolist"):
            embedding = embedding.tolist()
        if isinstance(embedding, list) and embedding and isinstance(embedding[0], list):
            return list(embedding[0])
        return list(embedding)

    # Consolidation methods provided by ConsolidationMixin:
    # consolidate_similar, _get_active_chunks, _find_and_merge_similar,
    # _merge_chunk_pair, _calculate_similarity, _merge_chunks

    def get_stage_stats(self) -> Dict[str, Any]:
        """
        Get statistics for each lifecycle stage.

        Returns:
            {
                'active': count,
                'demoted': count,
                'archived': count,
                'rehydratable': count,
                'total': count
            }
        """
        stats = {
            "active": 0,
            "demoted": 0,
            "archived": 0,
            "rehydratable": 0,
            "total": 0,
        }

        # Count active and demoted (in vector store)
        try:
            for stage in ["active", "demoted"]:
                chunks = self.vector_indexer.collection.get(where={"stage": stage})
                stats[stage] = len(chunks.get("ids", []))
        except Exception as e:
            logger.error(f"Failed to query vector store: {e}")
            stats["error"] = f"vector store query failed: {e}"

        # Count archived and rehydratable (in KV store)
        # KVStore exposes list_keys(prefix), not keys()
        try:
            for stage in ["archived", "rehydratable"]:
                stats[stage] = len(
                    [
                        key
                        for key in self.kv_store.list_keys(f"{stage}:", strict=True)
                        if key.startswith(f"{stage}:") and ":metadata" not in key
                    ]
                )
        except Exception as e:
            logger.error(f"Failed to query KV store: {e}")
            stats["error"] = f"KV store query failed: {e}"

        stats["total"] = sum(
            [
                stats["active"],
                stats["demoted"],
                stats["archived"],
                stats["rehydratable"],
            ]
        )

        logger.info(f"Stage stats: {stats}")
        return stats

    # Helper methods

    def _summarize(self, full_text: str) -> str:
        """
        ISS-011 FIX: Improved extractive summarization with entity preservation.

        Uses TF-IDF-like scoring to select most informative sentence.
        Falls back to first sentence if analysis fails.

        Args:
            full_text: Full text to summarize

        Returns:
            One-sentence summary preserving key entities

        NASA Rule 10: 55 LOC (<=60)
        """
        # Anything already within the summary budget is kept verbatim - the
        # old bound min(200, max(50, len/5 - 1)) floored at 50 and truncated
        # short documents for a trivial storage saving (E9: irreversible loss).
        if not full_text or len(full_text) <= SUMMARY_MAX_LEN:
            return full_text

        # Split into sentences
        import re

        sentences = re.split(r"(?<=[.!?])\s+", full_text.strip())
        if not sentences:
            return self._truncate_with_entities(full_text, max_len=SUMMARY_MAX_LEN)

        max_len = SUMMARY_MAX_LEN
        if len(sentences) == 1:
            return self._truncate_with_entities(sentences[0], max_len=max_len)

        # ISS-011 FIX: Score sentences by entity density and position
        scored = []
        all_words = set(full_text.lower().split())
        for i, sent in enumerate(sentences):
            # Count capitalized words (entities) and unique terms
            words = sent.split()
            entities = sum(1 for w in words if w and w[0].isupper())
            unique = len(set(w.lower() for w in words) & all_words)
            # Position bonus: first and last sentences often important
            pos_bonus = 1.5 if i == 0 else (1.2 if i == len(sentences) - 1 else 1.0)
            score = (entities * 2 + unique) * pos_bonus / max(len(words), 1)
            scored.append((score, i, sent))

        # Select best sentence
        scored.sort(reverse=True)
        best_sentence = scored[0][2] if scored else sentences[0]

        return self._truncate_with_entities(best_sentence, max_len=max_len)

    def _truncate_with_entities(self, text: str, max_len: int = 200) -> str:
        """Truncate text while preserving complete words and entities."""
        if len(text) <= max_len:
            return text
        # Find last space before max_len to avoid cutting words
        truncate_at = text.rfind(" ", 0, max_len - 3)
        if truncate_at == -1:
            truncate_at = max_len - 3
        return text[:truncate_at] + "..."

    # _calculate_similarity and _merge_chunks are provided by ConsolidationMixin
