"""
Stage Transitions: Memory lifecycle stage transition methods.

Extracted from lifecycle_manager.py for modularity.
NASA Rule 10 Compliant: All functions <=60 LOC
"""

from typing import Dict, Optional
import json
from datetime import datetime, timedelta
from loguru import logger

from ._mutation_lock import guarded_mutation
from ..stores import durable_ack, idem_v2


# ponytail: process-local failure record (MemoryLifecycleManager._lifecycle_failed), so it resets on restart: the
# first capped pass after a restart tries the oldest rows again, and the uncapped scheduler pass still does every
# row. Persist it in KV if restarts ever keep a failing head in front of the tail.


def _check_limit(limit: Optional[int]) -> None:
    if limit is not None and limit < 0:
        raise ValueError(f"limit must be >= 0, got {limit}")


def _oldest_first(ids, metadatas, field: str, limit: Optional[int], failed=()):
    """Indices of ids in work order, at most `limit` (None: all): ids that have not failed first, oldest `field`
    first (missing or None: 0; ties by id), then the `failed` ids (given least recently failed first) in that order.
    P3 (owner 11-29; Keel F1 r1-r2): a capped pass drains a backlog oldest first, and rows that keep failing cycle
    behind fresh work instead of taking every pass's attempts."""
    rank = {cid: n for n, cid in enumerate(failed)}

    def key(i):
        if ids[i] in rank:
            return (1, rank[ids[i]], ids[i])
        return (0, (metadatas[i] or {}).get(field) or 0, ids[i])

    return sorted(range(len(ids)), key=key)[:limit]


class StageTransitionsMixin:
    """
    Mixin providing stage transition methods for MemoryLifecycleManager.

    Requires:
        - self.vector_indexer
        - self.kv_store
        - self.demote_threshold
        - self.archive_threshold
        - self.rehydrate_threshold
        - self._lifecycle_failed (P3: ordered {(stage, chunk_id): None}, least recently failed first)
    """

    def _failed_order(self, stage: str, candidates) -> list:
        """This stage's failed ids, least recently failed first. Entries whose ids are no longer candidates are
        dropped first, so the record never holds more than the current backlog."""
        live = set(candidates)
        for key in [
            k for k in self._lifecycle_failed if k[0] == stage and k[1] not in live
        ]:
            del self._lifecycle_failed[key]
        return [cid for s, cid in self._lifecycle_failed if s == stage]

    def _attempting(self, stage: str, chunk_id: str) -> None:
        """An attempt counts as failed, and moves to the back of the line, until _succeeded clears it."""
        self._lifecycle_failed.pop((stage, chunk_id), None)
        self._lifecycle_failed[(stage, chunk_id)] = None

    def _succeeded(self, stage: str, chunk_id: str) -> None:
        self._lifecycle_failed.pop((stage, chunk_id), None)

    @guarded_mutation
    def demote_stale_chunks(
        self, threshold_days: Optional[int] = None, limit: Optional[int] = None
    ) -> int:
        """
        Demote chunks not accessed in N days.

        Active -> Demoted (apply 50% score multiplier)

        Args:
            threshold_days: Days since last access (default: 7)
            limit: At most this many chunks, least recently accessed first (default: all)

        Returns:
            Number of chunks demoted
        """
        _check_limit(limit)
        threshold = threshold_days or self.demote_threshold
        cutoff = datetime.utcnow() - timedelta(days=threshold)
        cutoff_ts = cutoff.timestamp()

        # Query chunks with last_accessed_ts > threshold (float for ChromaDB $lt)
        try:
            stale_chunks = self.vector_indexer.collection.get(
                where={
                    "$and": [
                        {"stage": "active"},
                        {"last_accessed_ts": {"$lt": cutoff_ts}},
                    ]
                },
                include=["metadatas"],
            )
        except Exception as e:
            logger.error(f"Failed to query stale chunks: {e}")
            return 0

        # Update stage and apply decay
        chunk_ids = stale_chunks.get("ids", [])
        failed = self._failed_order("active", chunk_ids)
        if not chunk_ids:
            logger.info("No chunks to demote")
            return 0

        metadatas = stale_chunks.get("metadatas", []) or [{}] * len(chunk_ids)
        demoted = 0
        for idx in _oldest_first(
            chunk_ids, metadatas, "last_accessed_ts", limit, failed
        ):
            chunk_id = chunk_ids[idx]
            self._attempting("active", chunk_id)
            try:
                _now = datetime.utcnow()
                metadata = dict(metadatas[idx] or {})
                metadata.update(
                    {
                        "stage": "demoted",
                        "score_multiplier": 0.5,
                        "demoted_at": _now.isoformat(),
                        "demoted_at_ts": _now.timestamp(),
                    }
                )
                if idem_v2.is_v2(chunk_id):
                    self._v2_restage(chunk_id, "demote", "demoted", metadata)
                    self._succeeded("active", chunk_id)
                    demoted += 1
                    continue
                self.vector_indexer.collection.update(
                    ids=[chunk_id], metadatas=[metadata]
                )
                # K5: count only an update that reads back
                problem = durable_ack.update_problem(
                    self.vector_indexer, [chunk_id], metadatas=[metadata]
                )
                if problem:
                    raise RuntimeError(problem)
                self._succeeded("active", chunk_id)
                demoted += 1
            except Exception as e:
                logger.error(f"Failed to demote chunk {chunk_id}: {e}")
                self._v2_failed(chunk_id, e)

        logger.info(f"Demoted {demoted} chunks (>{threshold} days old)")
        return demoted

    @guarded_mutation
    def archive_demoted_chunks(
        self, threshold_days: Optional[int] = None, limit: Optional[int] = None
    ) -> int:
        """
        Archive chunks demoted for N days.

        Demoted -> Archived (compress to summary, store in KV)

        Args:
            threshold_days: Days since demotion (default: 30)
            limit: At most this many chunks, longest demoted first (default: all)

        Returns:
            Number of chunks archived
        """
        _check_limit(limit)
        threshold = threshold_days or self.archive_threshold
        old_chunks = self._query_old_demoted(threshold)
        if (
            old_chunks is None
        ):  # Keel F3: the query failed; prune nothing (only a successful query names candidates)
            return 0
        ids = old_chunks.get("ids") or []
        failed = self._failed_order("demoted", ids)

        if not ids:
            logger.info("No chunks to archive")
            return 0

        metadatas = old_chunks.get("metadatas") or [{}] * len(ids)
        order = _oldest_first(ids, metadatas, "demoted_at_ts", limit, failed)
        old_chunks = {
            "ids": [ids[i] for i in order],
            "documents": [old_chunks["documents"][i] for i in order],
            "metadatas": [metadatas[i] for i in order],
        }
        archived_count = self._archive_chunks_batch(old_chunks)

        logger.info(
            f"Archived {archived_count} chunks "
            f"(compressed to bounded summary, >{threshold} days demoted)"
        )
        return archived_count

    def _query_old_demoted(self, threshold_days: int) -> Optional[Dict]:
        """Query old demoted chunks: the reply (its ids may be empty), or None when the query failed."""
        cutoff = datetime.utcnow() - timedelta(days=threshold_days)
        cutoff_ts = cutoff.timestamp()

        try:
            old_chunks = self.vector_indexer.collection.get(
                where={
                    "$and": [
                        {"stage": "demoted"},
                        {"demoted_at_ts": {"$lt": cutoff_ts}},
                    ]
                },
                include=["documents", "metadatas"],
            )
            return old_chunks
        except Exception as e:
            logger.error(f"Failed to query demoted chunks: {e}")
            return None

    def _archive_chunks_batch(self, old_chunks: Dict) -> int:
        """Archive a batch of chunks."""
        archived_count = 0

        for i, chunk_id in enumerate(old_chunks["ids"]):
            self._attempting("demoted", chunk_id)
            full_text = old_chunks["documents"][i]
            metadata = old_chunks["metadatas"][i]
            now = datetime.utcnow()
            metadata = dict(metadata or {})
            metadata.update(
                {
                    "stage": "archived",
                    "archived_at": now.isoformat(),
                    "archived_at_ts": now.timestamp(),
                }
            )
            if idem_v2.is_v2(chunk_id):
                # 1C: a v2 archive keeps the FULL text (rehydration re-embeds exactly what was stored), one key
                try:
                    self._v2_transact(
                        "archive",
                        {chunk_id: None},
                        {
                            f"archived:{chunk_id}": {
                                "text": full_text,
                                "metadata": metadata,
                            }
                        },
                        self._v2_lineage(chunk_id, metadata, "archived"),
                        [metadata],
                    )
                    self._succeeded("demoted", chunk_id)
                    archived_count += 1
                except Exception as e:
                    logger.error(f"Failed to archive v2 chunk {chunk_id}: {e}")
                    self._v2_failed(chunk_id, e)
                continue

            # Compress and store
            summary = self._summarize(full_text)
            self.kv_store.set(f"archived:{chunk_id}", summary)
            self.kv_store.set(
                f"archived:{chunk_id}:metadata",
                json.dumps(metadata, sort_keys=True, default=str),
            )

            # K5: the vector row goes only after both replacement keys read back exactly
            problem = durable_ack.kv_problem(
                self.kv_store, f"archived:{chunk_id}", summary
            ) or durable_ack.kv_problem(
                self.kv_store,
                f"archived:{chunk_id}:metadata",
                json.dumps(metadata, sort_keys=True, default=str),
            )
            if problem:
                logger.error(f"Not archiving chunk {chunk_id}: {problem}")
                continue

            # Delete from vector store
            try:
                self.vector_indexer.collection.delete(ids=[chunk_id])
                problem = durable_ack.absent_problem(self.vector_indexer, [chunk_id])
                if problem:
                    raise RuntimeError(problem)
                self._succeeded("demoted", chunk_id)
                archived_count += 1
            except Exception as e:
                logger.error(f"Failed to delete chunk {chunk_id}: {e}")

        return archived_count

    @guarded_mutation
    def make_rehydratable(self, threshold_days: Optional[int] = None) -> int:
        """
        Make archived chunks rehydratable (lossy key only).

        Archived -> Rehydratable (>90 days, keep lossy key)

        Args:
            threshold_days: Days since archival (default: 90)

        Returns:
            Number of chunks made rehydratable
        """
        threshold = threshold_days or self.rehydrate_threshold

        # Query archived chunks from KV store
        archived_keys = [
            key
            for key in self.kv_store.list_keys("archived:")
            if ":metadata" not in key
        ]

        rehydratable_count = 0
        for key in archived_keys:
            chunk_id = key.replace("archived:", "")
            if idem_v2.is_v2(chunk_id):
                rehydratable_count += self._v2_make_rehydratable(chunk_id, threshold)
                continue

            # Check archival age
            metadata_str = self.kv_store.get(f"archived:{chunk_id}:metadata")
            if not metadata_str:
                continue

            metadata = self._load_archived_metadata(metadata_str)
            archived_at_ts = metadata.get("archived_at_ts")
            if archived_at_ts is None:
                continue

            cutoff = (datetime.utcnow() - timedelta(days=threshold)).timestamp()
            if float(archived_at_ts) < cutoff:
                # Mark as rehydratable in metadata
                # K5: one read of the source; a missing or unreadable summary moves nothing
                summary = self.kv_store.get(f"archived:{chunk_id}")
                if summary is None:
                    logger.error(
                        f"Not moving chunk {chunk_id} to rehydratable: archived summary unreadable"
                    )
                    continue
                self.kv_store.set(f"rehydratable:{chunk_id}", summary)
                self.kv_store.set(f"rehydratable:{chunk_id}:metadata", metadata_str)
                # K5: the archived keys go only after both replacements read back exactly
                problem = durable_ack.kv_problem(
                    self.kv_store, f"rehydratable:{chunk_id}", summary
                ) or durable_ack.kv_problem(
                    self.kv_store, f"rehydratable:{chunk_id}:metadata", metadata_str
                )
                if problem:
                    logger.error(
                        f"Not moving chunk {chunk_id} to rehydratable: {problem}"
                    )
                    continue
                self.kv_store.delete(f"archived:{chunk_id}")
                self.kv_store.delete(f"archived:{chunk_id}:metadata")
                problem = durable_ack.kv_problem(
                    self.kv_store, f"archived:{chunk_id}", None
                ) or durable_ack.kv_problem(
                    self.kv_store, f"archived:{chunk_id}:metadata", None
                )
                if problem:
                    logger.error(
                        f"Chunk {chunk_id} is rehydratable but archived keys remain: {problem}"
                    )
                    continue
                rehydratable_count += 1

        logger.info(
            f"Made {rehydratable_count} chunks rehydratable "
            f"(>{threshold} days archived)"
        )
        return rehydratable_count

    # ---------------------------------------------------------- 1C: v2 rows (journaled, with lineage)
    def _v2_restage(
        self, chunk_id: str, operation: str, state: str, metadata: Dict
    ) -> None:
        """Change a v2 row's lifecycle metadata in place (its vector and text are unchanged). A survivor's
        originals keep their 'consolidated' lineage (F4); the stage lives on the survivor row.
        """
        row = self._v2_row(chunk_id)
        metadata = {**row["metadata"], **metadata}
        self._v2_transact(
            operation,
            {
                chunk_id: {
                    "text": row["text"],
                    "metadata": metadata,
                    "embedding": row["embedding"],
                }
            },
            {},
            self._v2_lineage(chunk_id, metadata, state),
            [metadata],
        )

    def _v2_make_rehydratable(self, chunk_id: str, threshold: int) -> int:
        try:
            held = (
                self._idem.kv_json(f"archived:{chunk_id}")
                if self._idem is not None
                else None
            )
            archived_at_ts = (held or {}).get("metadata", {}).get("archived_at_ts")
            if archived_at_ts is None:
                return 0
            cutoff = (datetime.utcnow() - timedelta(days=threshold)).timestamp()
            if float(archived_at_ts) >= cutoff:
                return 0
            self._v2_transact(
                "cold",
                {},
                {f"rehydratable:{chunk_id}": held, f"archived:{chunk_id}": None},
                self._v2_lineage(chunk_id, held["metadata"], "rehydratable"),
                [held["metadata"]],
            )
            return 1
        except Exception as e:
            logger.error(f"Not moving v2 chunk {chunk_id} to rehydratable: {e}")
            self._v2_failed(chunk_id, e)
            return 0

    @guarded_mutation
    def _idem_rehydrate(self, original_id: str) -> bool:
        """Bring an archived or rehydratable v2 chunk back as an active row, embedded under the ACTIVE generation
        from the full text its KV representation holds (CONTRACT generation sidecars). Raises on failure.
        """
        if self._idem is None:
            raise RuntimeError("v2 rehydration needs a receipt directory")
        mark = self._idem.marker(original_id)
        state = mark["state"] if mark else None
        if state not in idem_v2.KV_STATES:
            raise ValueError(f"{original_id} is not archived (lineage state {state})")
        target = mark.get(
            "via", original_id
        )  # F4: an original merged into a survivor comes back as the survivor
        held = self._idem.kv_json(f"{state}:{target}")
        if held is None:
            raise ValueError(f"{original_id}: {state} representation {target} missing")
        vector = self._v2_document_vector(held["text"])
        now = datetime.utcnow()
        metadata = dict(held["metadata"])
        metadata.pop("score_multiplier", None)
        metadata.update(
            stage="active",
            last_accessed=now.isoformat(),
            last_accessed_ts=now.timestamp(),
            rehydrated_at=now.isoformat(),
            rehydrated_at_ts=now.timestamp(),
        )
        self._v2_transact(
            "rehydrate",
            {target: {"text": held["text"], "metadata": metadata, "embedding": vector}},
            {f"{state}:{target}": None},
            self._v2_lineage(target, metadata, "active"),
            [metadata],
        )
        return True

    @staticmethod
    def _load_archived_metadata(metadata_str: str) -> Dict:
        """Load archived metadata from JSON, with legacy fallback."""
        try:
            return json.loads(metadata_str)
        except (TypeError, json.JSONDecodeError):
            if metadata_str and "archived_at" in metadata_str:
                raw_value = metadata_str.split("archived_at", 1)[1].split(",", 1)[0]
                raw_value = raw_value.strip(": '\"")
                try:
                    archived_at = datetime.fromisoformat(raw_value)
                    return {
                        "archived_at": raw_value,
                        "archived_at_ts": archived_at.timestamp(),
                    }
                except ValueError:
                    # Unparseable date -> far future, NOT 0.0. With 0.0 the
                    # `archived_at_ts < cutoff` check was always true, so
                    # corrupted metadata was auto-rehydrated every sweep. Keep
                    # it archived until handled explicitly.
                    return {"archived_at": raw_value, "archived_at_ts": float("inf")}
            return {}
