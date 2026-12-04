"""
Shared Memory Ingestion Service.

Single write path for both HTTP and stdio transports.
Non-negotiable rule: HTTP and stdio MUST NOT have separate ingestion logic.

1C: idempotent (laneC oracle-v2 CONTRACT.md). A note's identity is its exact text, its project set, its author, the
caller's date and its task id; generated clocks and the transport never enter it. The first write freezes a
model-free plan (chunks, row metadata, graph effects) and the chunks' vectors in a generation sidecar, then writes
vector rows, graph and one logical event in plan order, re-verifies every authority and completes the receipt.
  - identical repeat: every authority is re-verified and nothing changes (status already_stored);
  - same identity, other non-key metadata: status conflict, nothing written;
  - an authority that cannot be verified: status uncertain, no store written;
  - a plan without its completion (a crash): proven-missing effects are repaired from the frozen plan and
    sidecar, without chunking, embedding or entity extraction again.
Receipt files and their checks: src/stores/idem_v2.py.

Beliefs (PLAN-B section 4.1): metadata `beliefs`/`because` are recorded in the belief web after the note is stored or
verified. They are part of the caller metadata, so a repeat with other beliefs is a conflict like any other metadata
change. Their recorded_at is the plan's frozen stored_at and every belief write is an upsert, so recording them again
adds no row; a note whose chunks already carry live assertions is not written again at all.
"""

import json
import os
import sqlite3
import time
from array import array
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from ..indexing.embedding_pipeline import (
    CollectionModelMismatchError,
    DocumentEmbedder,
    EmbeddingDimensionError,
)
from ..indexing.vector_indexer import (
    VectorIndexer,
    chroma_read,
    reopen_if_stale,
    write_lock,
)
from ..stores import durable_ack, idem_v2
from ..stores.idem_v2 import KV_STATES, LIFECYCLE_KEYS, Uncertain
from src.belief_web.belief_store import (
    BeliefStore,
    BeliefValidationError,
    locate_chunks,
)
from src.belief_web.solver import EDGE_TYPES, EdgeConflict

# Row metadata the store sets itself; a generated (transport) field never overrides these.
_RESERVED = frozenset(
    {
        "project",
        "file_path",
        "stored_at",
        "source",
        "lifecycle_tier",
        "decay_score",
        "stage",
        "last_accessed",
        "last_accessed_ts",
        "access_count",
        "parent_text_length",
        "chunk_index",
        "total_chunks",
        "v2_note_key",
        "v2_chunk_id",
    }
)

BELIEF_FIELDS = {
    "key",
    "claim",
    "value",
    "source_type",
    "observed_at",
    "kind",
    "quote",
    "source_ref",
    "reliability",
    "half_life_days",
    *EDGE_TYPES,
}
EDGE_WEIGHT = 0.5  # memory_store edges carry no weight of their own
ERROR_CAP = 500  # chars per belief error, the stdio line cap (section 4.2)
# Payload bounds, shared by memory_store and the backfill import. The plan sets
# none; these sit far above any real memory (B-PR5 owner ruling on #11).
MAX_BELIEFS = 50  # entries per memory
MAX_LINKS = 20  # edge targets per entry, `because` included
MAX_KEY = 200  # chars in a key, an edge target or a field name
MAX_TEXT = 2000  # chars in any other text field (claim, quote, source_ref...)
ERROR_BUDGET = 2000  # chars across all belief errors of one call


def belief_limits(entries: Any, because: Any) -> str:
    """The first size or count limit a belief payload breaks, else ''.

    Pure and cheap, so every write path runs it before any embedding or
    database work. Type errors are left to the validator.
    """
    if not isinstance(entries, list) or not isinstance(because, list):
        return ""
    if len(entries) > MAX_BELIEFS:
        return f"{len(entries)} entries exceed the limit of {MAX_BELIEFS}"
    if len(because) > MAX_LINKS:
        return f"because: {len(because)} links exceed the limit of {MAX_LINKS}"
    if any(isinstance(k, str) and len(k) > MAX_KEY for k in because):
        return f"because: key longer than {MAX_KEY} chars"
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        lists = [entry[t] for t in EDGE_TYPES if isinstance(entry.get(t), list)]
        links = len(because) + sum(map(len, lists))
        if links > MAX_LINKS:
            return f"beliefs[{i}]: {links} links exceed the limit of {MAX_LINKS}"
        for name, value in entry.items():
            if isinstance(name, str) and len(name) > MAX_KEY:
                return f"beliefs[{i}]: field name longer than {MAX_KEY} chars"
            short = name in ("key", *EDGE_TYPES)
            for v in value if isinstance(value, list) else [value]:
                if isinstance(v, str) and len(v) > (MAX_KEY if short else MAX_TEXT):
                    return (
                        f"beliefs[{i}]: {name} longer than "
                        f"{MAX_KEY if short else MAX_TEXT} chars"
                    )
    return ""


def cap_errors(errors: List[str], budget: int = ERROR_BUDGET) -> List[str]:
    """Keep whole errors while they fit `budget` chars, then say how many were
    cut. Each kept error leaves room for the notice the rest would need, so
    the list, notice included, never passes the budget."""
    out: List[str] = []
    used = 0
    for i, e in enumerate(errors):
        rest = len(errors) - i - 1
        reserve = len(_omitted(rest)) if rest else 0
        if used + len(e) + reserve > budget:
            out.append(_omitted(len(errors) - i))
            break
        out.append(e)
        used += len(e)
    return out


def _omitted(n: int) -> str:
    return f"... {n} more errors not shown"


class MemoryIngestionService:
    """Orchestrates the idempotent memory ingestion pipeline."""

    # Minimum text length (in chars) to attempt semantic chunking.
    # Below this, store as single chunk (no point splitting a sentence).
    MIN_CHUNKING_LENGTH = 300
    # P3 (owner 11-29, "Cap cleanup per store"): chunks of demote and of archive work one store does, oldest first;
    # a backlog drains over later stores and no reply waits on all of it (run 2 row 13: 371 demotes, >120 s)
    LIFECYCLE_BATCH = 25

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
        entity_fault: Optional[str] = None,
        store_without_graph: bool = False,
        beliefs_enabled=True,
    ):
        # K8 r3 (David, 2026-11-24, Q6): without an entity extractor and a graph a new store is refused, naming
        # entity_fault (why the extractor failed to start). Only an explicit store_without_graph=True (a test or
        # offline fixture, never the production wiring) stores notes without graph links.
        self._entity_fault = entity_fault
        self._store_without_graph = store_without_graph
        self._embedder = embedder
        self._indexer = indexer
        self._graph_service = graph_service
        self._entity_service = entity_service
        self._classifier = classifier
        self._lifecycle_manager = lifecycle_manager
        self._event_log = event_log
        self._chunker = chunker
        self._kv_store = kv_store
        # Opened on first use next to the KV store (agent_kv.db), so a store
        # without beliefs never creates the belief tables.
        self._belief_store = None
        self._beliefs_enabled = beliefs_enabled
        self._own_lock = write_lock(
            indexer
        )  # the Chroma folder's write boundary (no lifecycle manager given)
        if hasattr(indexer, "check_query"):
            # 1C r2/r3 (Keel F3): with the pinned model (DocumentEmbedder) the 1A provenance checks apply, and a
            # verifier an earlier service left on a reused indexer is cleared. A caller that injected its own
            # embedder (a fixture or an offline tool) gets this per-indexer verifier instead: it binds a query to
            # the active generation's full spec and the collection's model record, but it cannot prove where the
            # vector came from (no ledger exists for an injected embedder). Without either, queries are refused.
            indexer.query_verifier = (
                None
                if isinstance(embedder, DocumentEmbedder)
                else self._verify_injected_query
            )
        try:
            with self._mutation_lock():
                self._load_persisted_graph()
                store = idem_v2.IdemStore.for_indexer(indexer, kv_store)
                if store is not None:
                    store.bind()  # the active generation's collection, chosen by the manifest only
        except Exception as e:  # every ingest re-checks and reports it
            logger.error(f"Ingestion receipts not ready: {e}")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def ingest(
        self,
        text: str,
        metadata: Dict[str, Any],
        source: str = "http_api",
        generated: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Store one note, idempotently. Called by both HTTP and stdio transports.

        generated: transport-made row fields (tagging timestamps); they are not caller metadata, never enter the
        identity, and are frozen into the plan by the first write only.
        """
        # K5: the outcome record is shared by every call on this data root, so it is reset, written and read only
        # inside the mutation lock (1C r3, Assayer MED-3): another call can never wipe it mid-write.
        with self._mutation_lock():
            try:
                # the outcome record belongs to the owner front; this call only adds what it has verified
                durable_ack.record_plan(self._indexer, [], False)
                self._idem_checkpoint("locked")
                result = self._ingest(text, metadata, source, generated or {})
            except Exception as e:
                result = {
                    "success": False,
                    "status": "uncertain",
                    "error": f"Memory store error: {e}",
                }
            if not result.get("success"):
                # a failure after the first write must still say what is in the stores
                error = str(result.get("error", "unknown error"))
                outcome = durable_ack.worker_outcome(self._indexer, self._graph_service)
                if (
                    outcome and durable_ack.MARK not in error
                ):  # writes were planned: nothing is confirmed whole
                    error = f"{durable_ack.MARK}: {error}"
                result["error"] = f"{error}.{outcome}"
        if result.get("success") and result.get("status") == "stored":
            self._run_lifecycle_maintenance()
        return result

    def _verify_injected_query(self, vector, collection) -> None:
        """The query checks for an injected embedder (1C r3, Keel F3). The query vector must be finite, nonzero,
        as wide as the active generation's vectors and unit length when that spec declares it; the embedder must be
        the active generation's (full spec); the collection must be the active generation's and recorded for exactly
        that model, revision and width (unrecorded: only while empty, as in 1A). Before any v2 write there is no
        manifest and nothing records the vectors (frozen gate F queries such a store): then an unrecorded collection
        is accepted when the query is as wide as its stored vectors. Refusals are 1A errors.
        """
        values = [
            float(x) for x in (vector.tolist() if hasattr(vector, "tolist") else vector)
        ]
        problem = idem_v2.vector_problem(values)
        if problem:
            raise EmbeddingDimensionError(f"query vector refused: {problem}")
        store = idem_v2.IdemStore.for_indexer(self._indexer, self._kv_store)
        try:
            manifest = store.manifest() if store is not None else None
        except Uncertain as e:
            raise CollectionModelMismatchError(f"query refused: {e}") from None
        if manifest and collection.name != manifest["collection"]:
            raise CollectionModelMismatchError(
                f"collection '{collection.name}' is not the active generation's "
                f"{manifest['collection']}"
            )
        spec = (
            manifest["spec"]
            if manifest
            else idem_v2.embedder_spec(self._embedder, len(values))
        )
        if manifest and idem_v2.canonical(
            idem_v2.embedder_spec(self._embedder, spec["dimension"])
        ) != idem_v2.canonical(spec):
            raise CollectionModelMismatchError(
                f"this service's embedder is not the active generation's "
                f"{spec['model_id']}@{spec['revision']}"
            )
        if len(values) != spec["dimension"]:
            raise EmbeddingDimensionError(
                f"query vector has {len(values)} components; the store's vectors "
                f"{spec['dimension']}"
            )
        try:
            idem_v2.conform(spec, [values])
        except ValueError as e:
            raise EmbeddingDimensionError(f"query vector refused: {e}") from None
        want = {
            "embedding_model": spec["model_id"],
            "embedding_revision": spec["revision"],
            "embedding_dim": spec["dimension"],
        }
        meta = collection.metadata or {}
        have = {k: meta.get(k) for k in want}
        if have == want:
            return
        if any(v is not None for v in have.values()) or (
            manifest and collection.count()
        ):
            raise CollectionModelMismatchError(
                f"collection '{collection.name}' is recorded for {have}; "
                f"this service's embedder is {want}"
            )
        if (
            not manifest
        ):  # no v2 store yet: the stored vectors' width is the only record there is
            sample = chroma_read(
                self._indexer, lambda c: c.get(limit=1, include=["embeddings"])
            ).get("embeddings")
            if sample is not None and len(sample) and len(sample[0]) != len(values):
                raise EmbeddingDimensionError(
                    f"query vector has {len(values)} components; the stored vectors "
                    f"{len(sample[0])}"
                )

    def _idem_checkpoint(self, step: str, chunk_id: Optional[str] = None) -> None:
        """Post-durability boundary hook (CONTRACT crash hook), called inside the mutation lock. No-op here."""

    def _idem_migrate(self, generation: str, embedder) -> Dict[str, Any]:
        """Re-embed every row with embedder into generation's collection and publish it atomically (CONTRACT
        generation sidecars). Plans and completion receipts are not touched. The embedder then serves new writes
        and rehydration."""

        def adopt(new) -> None:
            self._embedder = new
            if self._lifecycle_manager is not None:
                self._lifecycle_manager.embedding_pipeline = new

        with self._mutation_lock():
            store = self._store()
            store.bind()
            self._settle_journal(
                store
            )  # pending lifecycle work finishes in ITS generation, before the switch
            return store.migrate(
                generation, embedder, lambda step: self._idem_checkpoint(step), adopt
            )

    def _settle_journal(self, store) -> bool:
        """Finish lifecycle work an earlier call or process left in the redo journal, through the lifecycle
        manager's checkpoint hook. Raises Uncertain when it cannot be finished: the caller then refuses.
        """
        reopen_if_stale(
            self._indexer
        )  # Keel r2 F2: the journal's writes never go to a stopped backend
        hook = getattr(self._lifecycle_manager, "_idem_checkpoint_now", None)
        return store.recover(hook if callable(hook) else (lambda step: None))

    # ------------------------------------------------------------------
    # The idempotent write
    # ------------------------------------------------------------------

    def _ingest(
        self,
        text: str,
        metadata: Dict[str, Any],
        source: str,
        generated: Dict[str, Any],
    ) -> Dict[str, Any]:
        t0 = time.monotonic()
        if not isinstance(text, str) or not text.strip():
            return {
                "success": False,
                "status": "invalid",
                "error": "Empty text - nothing to ingest",
            }
        try:
            caller = idem_v2.caller_metadata(metadata, os.getenv("MEMORY_MCP_PROJECT"))
        except ValueError as e:
            return {
                "success": False,
                "status": "invalid",
                "error": f"Invalid metadata: {e}",
            }
        # Belief payload bounds, before any embedding or database work (an over-limit payload still stores the note)
        limit_error = belief_limits(
            caller.get("beliefs", []), caller.get("because", [])
        )
        try:
            store = self._store()
            manifest = store.bind()
            if self._settle_journal(
                store
            ):  # F6: never verify or write around unfinished lifecycle work
                manifest = store.manifest()
            ident = idem_v2.identity(text, caller)
            key = idem_v2.note_key(ident)
            plan, plan_bytes = store.plan(key, ident)
            if plan is None:
                if store.complete_path(key).exists():
                    raise Uncertain("completion receipt present without its plan")
                (
                    existing,
                    _,
                ) = (
                    self._disk_graph()
                )  # K8 r3 (Assayer LOW 1): both checks before chunking or embedding
                refused = self._refusal()
                if refused:
                    return refused
                plan, plan_bytes = self._freeze_plan(
                    store,
                    manifest,
                    text,
                    caller,
                    ident,
                    key,
                    source,
                    generated,
                    existing,
                )
                manifest = store.manifest()
            elif durable_ack.digest(plan["caller"]) != durable_ack.digest(caller):
                return {
                    "success": False,
                    "status": "conflict",
                    "error": "this note is already stored with other metadata; nothing was written",
                }
            complete = store.completed(key, plan_bytes)
            ids = [c["id"] for c in plan["chunks"]]
            durable_ack.record_plan(self._indexer, ids, self._graph_enabled())
            self._idem_checkpoint("plan")
            found = self._verify(store, manifest, plan, plan_bytes, complete)
            if complete:
                self._record_facts(found)
            else:
                refused = (
                    self._refusal()
                )  # an incomplete plan is not repaired without its graph effects either
                if refused:
                    return refused
                self._repair(store, plan, plan_bytes, found)
        except (
            Exception
        ) as e:  # BaseException (a crash, a kill) is never caught: no compensating writes
            return {
                "success": False,
                "status": "uncertain",
                "error": f"{durable_ack.MARK}: {e}",
            }
        first = plan["chunks"][0]["metadata"]
        # 6. Beliefs, once the note is stored or verified. Absent keys add nothing to the reply.
        beliefs = None
        if "beliefs" in caller or "because" in caller:
            # ponytail: a belief row holds one project; a note with several labels files its beliefs under the first
            beliefs = self._record_beliefs(
                dict(caller, project=caller["project"][0]),
                [c["text"] for c in plan["chunks"]],
                ids,
                first["stored_at"],
                limit_error,
            )
        reply = {
            "success": True,
            "status": "already_stored" if complete else "stored",
            "chunk_id": ids[0],
            "chunk_ids": ids,
            "chunks_stored": len(ids),
            "stored_at": first.get("stored_at"),
            "text_length": len(text),
            "metadata": idem_v2.reply_metadata(
                first
            ),  # P3: the caller's project form; the row keeps the array
            "lifecycle_tier": first.get("lifecycle_tier", "hot"),
            "entities": self._entity_stats(plan),
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        }
        if complete:
            reply["resolutions"] = found["resolutions"]
        if beliefs is not None:
            reply["beliefs"] = beliefs
        return reply

    @staticmethod
    def _entity_stats(plan: Dict[str, Any]) -> Dict[str, Any]:
        """The reply's entity counts (the pre-1C shape), from the frozen plan: the same for a first write and a
        verified repeat. Per chunk: its entity targets and its edges, summed; entity types in first-seen order.
        """
        stats: Dict[str, Any] = {
            "entities_added": 0,
            "relationships_created": 0,
            "entity_types": [],
        }
        for chunk in plan["chunks"]:
            entities = [
                n
                for n in chunk["graph"]["nodes"]
                if n["id"] != chunk["id"] and n.get("type") == "entity"
            ]
            stats["entities_added"] += len(entities)
            stats["relationships_created"] += len(chunk["graph"]["edges"])
            for node in entities:
                if (
                    node.get("entity_type")
                    and node["entity_type"] not in stats["entity_types"]
                ):
                    stats["entity_types"].append(node["entity_type"])
        return stats

    def _store(self) -> idem_v2.IdemStore:
        store = idem_v2.IdemStore.for_indexer(self._indexer, self._kv_store)
        if store is None:
            raise RuntimeError(
                "the idempotent store needs a vector store in a real directory"
            )
        return store

    def _mutation_lock(self):
        """The lifecycle manager's lock: ingestion and lifecycle mutations share one serialization boundary, the Chroma
        folder's write lock (vector_indexer.write_lock), which connection resets wait for.
        """
        lock = getattr(self._lifecycle_manager, "_mutation_lock", None)
        return lock if lock is not None else self._own_lock

    def _graph_enabled(self) -> bool:
        return bool(self._entity_service and self._graph_service)

    def _refusal(self) -> Optional[Dict[str, Any]]:
        """The reply refusing a write that would store a note without its graph links; None when it may proceed."""
        if self._graph_enabled() or self._store_without_graph:
            return None
        why = (
            f"Entity extraction failed to start ({self._entity_fault or 'no entity extractor'})"
            if not self._entity_service
            else "No graph service"
        )
        return {
            "success": False,
            "status": "refused",
            "error": f"{why}; a note is never stored without its graph links, so nothing was written. Restart "
            f"the server once the fault is fixed",
        }

    def _load_persisted_graph(self) -> None:
        """Graph effects are never applied to a graph that was not loaded: saving it would replace graph.json."""
        data_dir = getattr(self._graph_service, "data_dir", None)
        if (
            isinstance(data_dir, (str, Path))
            and (Path(data_dir) / "graph.json").exists()
        ):
            if self._graph_service.graph.number_of_nodes() == 0:
                self._graph_service.load_graph()

    # ------------------------------------------------------------------
    # Planning (first write only)
    # ------------------------------------------------------------------

    def _freeze_plan(
        self, store, manifest, text, caller, ident, key, source, generated, existing
    ) -> Tuple[Dict[str, Any], bytes]:
        """Chunk, embed and extract once; write the sidecar, publish it, then write the immutable plan. existing: the
        persisted graph's nodes, read (and its load fault refused) before any of that.
        """
        parts = self._chunk_text(text, caller)
        ids = idem_v2.chunk_ids(ident, parts)
        vectors = idem_v2.as_vectors(self._embedder.encode(parts), len(parts))
        spec = idem_v2.embedder_spec(self._embedder, len(vectors[0]))
        idem_v2.conform(spec, vectors)
        if manifest is None:
            manifest = store.new_manifest(spec)
        elif idem_v2.canonical(manifest["spec"]) != idem_v2.canonical(spec):
            raise Uncertain(
                f"the embedder ({spec['model_id']}) is not the active generation's "
                f"({manifest['spec']['model_id']}); nothing was written"
            )
        base = self._row_metadata(text, caller, source, generated)
        graphs = self._plan_graph(store, ids, parts, base, existing)
        chunks = [
            {
                "id": cid,
                "text": part,
                "graph": graph,
                "metadata": dict(
                    base,
                    chunk_index=i,
                    total_chunks=len(parts),
                    v2_note_key=key,
                    v2_chunk_id=cid,
                ),
            }
            for i, (cid, part, graph) in enumerate(zip(ids, parts, graphs))
        ]
        plan = {
            "version": idem_v2.VERSION,
            "key": key,
            "identity": ident,
            "caller": caller,
            "chunks": chunks,
            "event_id": "ie2:" + key[4:],
        }
        plan_bytes = idem_v2.canonical(plan).encode("ascii")
        entries = [
            dict(
                original_id=cid,
                current_id=cid,
                text_sha256=idem_v2.sha256(part),
                state="active",
                vector=v,
            )
            for cid, part, v in zip(ids, parts, vectors)
        ]
        # Sidecar and manifest first: a crash before the plan leaves only an unbound sidecar, and the next call
        # plans afresh. The plan is the last file of planning and the first thing every later call reads.
        store.write_sidecar(manifest, key, idem_v2.sha256(plan_bytes), entries)
        store.publish(manifest)
        idem_v2.write_atomic(store.plan_path(key), plan_bytes)
        return json.loads(plan_bytes), plan_bytes

    def _row_metadata(
        self, text: str, caller: Dict[str, Any], source: str, generated: Dict[str, Any]
    ) -> Dict[str, Any]:
        now = idem_v2.utcnow()
        iso = now.isoformat()
        classification = self._classify(text, caller)
        row = {
            k: v for k, v in generated.items() if k not in caller and k not in _RESERVED
        }
        row.update(caller)
        row.update(
            project=idem_v2.canonical(
                caller["project"]
            ),  # exact set membership, never substring matching
            file_path=caller.get("file_path", "/memory/stored.md"),
            stored_at=iso,
            source=source,
            lifecycle_tier=classification.get("tier", "hot"),
            decay_score=classification.get("decay_score", 1.0),
            stage=classification.get("lifecycle_stage", "active"),
            last_accessed=iso,
            # Numeric ts the demote query filters on ({"last_accessed_ts": {"$lt": cutoff}}) (A2).
            last_accessed_ts=now.timestamp(),
            access_count=0,
            parent_text_length=len(text),
        )
        return VectorIndexer.sanitize_metadata(row)

    def _plan_graph(
        self,
        store,
        ids: List[str],
        parts: List[str],
        base: Dict[str, Any],
        existing: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """Each chunk's graph effects, extracted into a scratch graph that is never saved. Target attributes are
        read after the whole note, so applying the chunks in order ends in exactly the planned graph.
        """
        if (
            not self._graph_enabled()
        ):  # only with store_without_graph: _refusal stopped every other caller
            return [{"nodes": [], "edges": []} for _ in ids]
        from .graph_service import GraphService

        scratch = GraphService(str(store.data))
        for cid, part in zip(ids, parts):
            scratch.add_chunk_node(
                cid,
                {
                    "text": part[:500],
                    "file_path": base["file_path"],
                    "timestamp": base["stored_at"],
                },
            )
            self._entity_service.add_entities_to_graph(cid, part, scratch)
        g, out = scratch.graph, []
        # P2: a target the persisted graph already holds keeps its attributes there (_apply_graph never overwrites a
        # shared target), so the receipt freezes those, not this note's extraction (another entity_type, offsets)
        for cid in ids:
            targets = sorted(g.successors(cid))
            for (
                t
            ) in (
                targets
            ):  # P2 r2 (Assayer M1): never freeze a damaged persisted target as the receipt
                if t in existing and (
                    t in ids
                    or existing[t].get("type") != "entity"
                    or g.nodes[t].get("type") != "entity"
                    or not isinstance(existing[t].get("entity_type"), str)
                    or not existing[t]["entity_type"]
                ):
                    raise Uncertain(
                        f"persisted graph target {t} is not a valid entity; nothing was written"
                    )
            nodes = [dict(g.nodes[cid], id=cid)] + [
                dict(existing.get(t, g.nodes[t]), id=t) for t in targets
            ]
            edges = [dict(g.edges[cid, t], source=cid, target=t) for t in targets]
            out.append(json.loads(idem_v2.canonical({"nodes": nodes, "edges": edges})))
        return out

    # ------------------------------------------------------------------
    # Verification (every call) and repair (incomplete plans only)
    # ------------------------------------------------------------------

    def _verify(
        self, store, manifest, plan, plan_bytes, complete: bool
    ) -> Dict[str, Any]:
        """Check every authority against the receipt; Uncertain names the first one that does not match."""
        if manifest is None:
            raise Uncertain("no active generation manifest")
        entries = store.sidecar(manifest, plan["key"], plan_bytes)
        ids = [c["id"] for c in plan["chunks"]]
        if set(entries) != set(ids):
            raise Uncertain("sidecar does not cover the planned chunks")
        marks = {cid: store.marker(cid) for cid in ids}
        if complete and any(mk is None for mk in marks.values()):
            raise Uncertain("lifecycle lineage missing for a completed note")
        currents = {
            cid: ((mk["current_ids"] or [None])[0] if mk else cid)
            for cid, mk in marks.items()
        }
        # 1C r3 (Assayer HIGH-2): the originals themselves and every survivor an archived original names ('via')
        # are read too, so a row that the lineage says is gone can never read as absent
        holders = {mk["via"] for mk in marks.values() if mk and "via" in mk}
        rows = store.rows(
            sorted({c for c in currents.values() if c} | set(ids) | holders),
            note_key=plan["key"],
        )
        nodes, edges = self._disk_graph()
        found: Dict[str, Any] = {"chunks": [], "resolutions": []}
        for c in plan["chunks"]:
            cid, mk, entry = c["id"], marks[c["id"]], entries[c["id"]]
            state, current = (mk["state"] if mk else "active"), currents[cid]
            row = rows.get(current) if current else None
            if state in KV_STATES:
                held = store.kv_json(store.held_key(cid, mk))
                if (
                    cid in rows
                    or mk.get("via", cid) in rows
                    or held is None
                    or entry["values"] is not None
                    or entry["state"] != state
                    or idem_v2.sha256(held["text"]) != entry["text_sha256"]
                ):
                    raise Uncertain(
                        f"{state} representation of {cid} differs from its lineage"
                    )
                resolved: List[str] = []
            else:
                if current != cid and cid in rows:
                    raise Uncertain(f"merged-away original {cid} is still a stored row")
                self._check_row(cid, c, entry, state, current, row, complete)
                if state != "consolidated":
                    self._check_graph(cid, c, nodes, edges, complete, row is not None)
                resolved = [current]
            found["chunks"].append(
                {
                    "chunk": c,
                    "state": state,
                    "marker": mk,
                    "row": row,
                    "current": current,
                    "values": entry["values"],
                    "node": cid in nodes,
                }
            )
            found["resolutions"].append(
                {"original_id": cid, "state": state, "current_ids": resolved}
            )
        planned = set(ids)
        if any(
            rid not in planned
            and r["metadata"].get("v2_note_key") == plan["key"]
            and r["metadata"].get("v2_chunk_id") in planned
            for rid, r in rows.items()
        ):
            raise Uncertain(
                "duplicate physical identity: another row carries a planned chunk id"
            )
        events = self._matching_events(plan["event_id"], ids)
        want = (
            plan["event_id"],
            "chunk_added",
            {"chunk_ids": ids, "v2_note_key": plan["key"]},
        )
        if events is not None and (
            len(events) > 1
            or any(e != want for e in events)
            or (complete and not events)
        ):
            raise Uncertain("logical ingestion event differs from its plan")
        return found

    @staticmethod
    def _check_row(cid, chunk, entry, state, current, row, complete) -> None:
        if entry["state"] == "unmaterialized":
            raise Uncertain(
                f"incomplete generation-1 plan: chunk {cid} never materialized"
                if row is None
                else f"sidecar has no vector for stored chunk {cid}"
            )
        if entry["state"] != state or entry["current_id"] != current:
            raise Uncertain(f"sidecar binding of {cid} differs from its lineage")
        if row is None:
            if complete or state != "active":
                raise Uncertain(f"stored row of {cid} is missing")
            return
        if idem_v2.sha256(row["text"]) != entry["text_sha256"]:
            raise Uncertain(f"document of {cid} differs from its receipt")
        problem = idem_v2.vector_problem(
            row["embedding"]
        )  # carried requirement: zero or non-finite is refused
        if problem:
            raise Uncertain(f"stored vector of {cid} is unusable: {problem}")
        if not idem_v2.same_vector(row["embedding"], entry["values"]):
            raise Uncertain(
                f"embedding of {cid} differs from the active generation's sidecar"
            )
        if state == "consolidated":
            return  # a survivor holds merged text and merged metadata
        planned = chunk["metadata"]
        allowed = {state, planned.get("stage")} if state == "active" else {state}
        if (
            durable_ack.digest(
                {k: v for k, v in row["metadata"].items() if k not in LIFECYCLE_KEYS}
            )
            != durable_ack.digest(
                {k: v for k, v in planned.items() if k not in LIFECYCLE_KEYS}
            )
            or row["metadata"].get("stage") not in allowed
        ):
            raise Uncertain(f"metadata of {cid} differs from its receipt")

    @staticmethod
    def _check_graph(cid, chunk, nodes, edges, complete: bool, has_row: bool) -> None:
        planned = chunk["graph"]
        if not planned["nodes"]:
            return
        node = nodes.get(cid)
        if node is None:
            if complete:
                raise Uncertain(f"graph node of {cid} is missing")
            return
        if not has_row:
            raise Uncertain(f"graph holds {cid} without its vector row")
        want = {
            n["id"]: {k: v for k, v in n.items() if k != "id"} for n in planned["nodes"]
        }
        if durable_ack.digest(node) != durable_ack.digest(want[cid]):
            raise Uncertain(f"graph node of {cid} differs from its receipt")
        for nid, attrs in want.items():
            got = nodes.get(nid)
            # shared targets: existence and type only; other notes may change their attributes
            if nid != cid and (
                got is None
                or got.get("type") != attrs.get("type")
                or got.get("entity_type") != attrs.get("entity_type")
            ):
                raise Uncertain(f"graph target {nid} of {cid} differs from its receipt")
        want_edges = {
            (e["source"], e["target"]): {
                k: v for k, v in e.items() if k not in ("source", "target")
            }
            for e in planned["edges"]
        }
        got_edges = {k: v for k, v in edges.items() if k[0] == cid}
        if set(got_edges) != set(want_edges) or any(
            durable_ack.digest(got_edges[k]) != durable_ack.digest(v)
            for k, v in want_edges.items()
        ):
            raise Uncertain(f"graph edges of {cid} differ from its receipt")

    def _disk_graph(self) -> Tuple[Dict[str, Any], Dict[Tuple[str, str], Any]]:
        """graph.json as persisted (the authority), not the in-memory graph. K8: a graph that failed to load (any
        shape: unparseable, rejected by NetworkX, or removed after the fault) is refused, entity extractor or not.
        """
        data_dir = getattr(self._graph_service, "data_dir", None)
        if not isinstance(data_dir, (str, Path)):
            return {}, {}
        try:
            self._graph_service.ensure_loaded()
        except RuntimeError as e:
            raise Uncertain(f"graph.json unreadable: {e}") from None
        path = Path(data_dir) / "graph.json"
        if not path.exists():
            return {}, {}
        try:
            data = json.loads(path.read_bytes())
            nodes = {
                n["id"]: {k: v for k, v in n.items() if k != "id"}
                for n in data["nodes"]
            }
            edges = {
                (e["source"], e["target"]): {
                    k: v for k, v in e.items() if k not in ("source", "target")
                }
                for e in data.get("links", data.get("edges", []))
            }
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise Uncertain(f"graph.json unreadable: {e}") from None
        return nodes, edges

    def _matching_events(
        self, event_id: str, ids: List[str]
    ) -> Optional[List[Tuple[str, str, Any]]]:
        """(event id, type, parsed data) of the event under the planned id and of every chunk_added event whose
        data.chunk_ids overlaps these chunks; None without an event log. Unparseable data under the planned id is
        kept (as None) so that it cannot read as absent."""
        db = getattr(self._event_log, "db_path", None)
        if not isinstance(db, (str, Path)):
            return None
        clause = " OR ".join("data LIKE ?" for _ in ids)
        with closing(
            sqlite3.connect(
                Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=10
            )
        ) as con:
            found = con.execute(
                f"SELECT event_id, event_type, data FROM event_log WHERE event_id=? OR "
                f"(event_type='chunk_added' AND ({clause}))",
                [event_id] + [f"%{cid}%" for cid in ids],
            ).fetchall()
        matching = []
        for eid, etype, data in found:
            try:
                parsed = json.loads(data)
                listed = parsed.get("chunk_ids") or []
            except (ValueError, AttributeError, TypeError):
                parsed, listed = None, []
            if eid == event_id or set(listed) & set(ids):
                matching.append((eid, etype, parsed))
        return sorted(matching, key=lambda e: e[0])

    def _repair(self, store, plan, plan_bytes, found) -> None:
        """Write the proven-missing effects of an incomplete plan, in plan order, from the frozen plan and sidecar."""
        for info in found["chunks"]:
            chunk, state, row = info["chunk"], info["state"], info["row"]
            cid = chunk["id"]
            written = state == "active" and row is None
            if (
                written
            ):  # the indexer's handle at each write: a reset in this section reopened it (round 2, F1)
                self._indexer.collection.add(
                    ids=[cid],
                    documents=[chunk["text"]],
                    metadatas=[chunk["metadata"]],
                    embeddings=[info["values"]],
                )
            self._idem_checkpoint("vector_write", cid)
            if info["current"] == cid and (written or row is not None):
                document, meta = (
                    (chunk["text"], chunk["metadata"])
                    if written
                    else (row["text"], row["metadata"])
                )
                problem, facts = durable_ack.rows_problem(
                    self._indexer, [cid], [document], [meta]
                )
                if problem:
                    raise Uncertain(problem)
                durable_ack.record_fact(self._indexer, cid, "vector", facts.get(cid))
            self._idem_checkpoint("vector_fact", cid)
            if (
                self._graph_enabled()
                and state in ("active", "demoted")
                and not info["node"]
            ):
                self._apply_graph(chunk)
            self._idem_checkpoint("graph_save", cid)
            if self._graph_enabled() and chunk["graph"]["nodes"]:
                problem, fact = durable_ack.graph_problem(self._graph_service, cid)
                if problem:
                    raise Uncertain(problem)
                durable_ack.record_fact(self._indexer, cid, "graph", fact)
            if info["marker"] is None:
                idem_v2.write_atomic(
                    store.marker_path(cid),
                    idem_v2.canonical(idem_v2.marker(cid, "active", [cid])).encode(
                        "ascii"
                    ),
                )
            self._idem_checkpoint("graph_fact", cid)
        if self._event_log is not None:
            from ..stores.event_log import EventType

            ids = [c["id"] for c in plan["chunks"]]
            self._event_log.log_event_once(
                plan["event_id"],
                EventType.CHUNK_ADDED,
                {"chunk_ids": ids, "v2_note_key": plan["key"]},
                datetime.utcnow(),
            )
        self._idem_checkpoint("event")
        self._verify(store, store.manifest(), plan, plan_bytes, True)
        idem_v2.write_atomic(
            store.complete_path(plan["key"]),
            idem_v2.canonical(
                {
                    "version": idem_v2.VERSION,
                    "key": plan["key"],
                    "plan_sha256": idem_v2.sha256(plan_bytes),
                }
            ).encode("ascii"),
        )
        self._idem_checkpoint("complete")

    def _apply_graph(self, chunk: Dict[str, Any]) -> None:
        """Apply one chunk's planned graph effects and save. 1C r4: when the save fails (False or an exception) the
        in-memory graph is put back exactly as it was, so no reader and no later save sees unsaved effects; the
        note stays incomplete and its repair applies them again."""
        graph = self._graph_service.get_graph()
        undo: List[
            Tuple[str, Any, Optional[Dict[str, Any]]]
        ] = []  # (node|edge, key, attributes before | None: new)
        for node in chunk["graph"]["nodes"]:
            nid = node["id"]
            if nid != chunk["id"] and graph.has_node(nid):
                continue  # 1C r3: a shared target keeps what other notes gave it (verification checks its type only)
            undo.append(
                ("node", nid, dict(graph.nodes[nid]) if graph.has_node(nid) else None)
            )
            graph.add_node(nid, **{k: v for k, v in node.items() if k != "id"})
        for edge in chunk["graph"]["edges"]:
            key = (edge["source"], edge["target"])
            undo.append(
                ("edge", key, dict(graph.edges[key]) if graph.has_edge(*key) else None)
            )
            graph.add_edge(
                *key, **{k: v for k, v in edge.items() if k not in ("source", "target")}
            )
        try:
            saved, why = (
                self._graph_service.save_graph(force=True),
                "save returned False",
            )
        except Exception as e:
            saved, why = False, str(e)
        if saved:
            return
        for kind, key, before in reversed(
            undo
        ):  # edges first, then the nodes they hang on
            if before is not None:
                attrs = graph.nodes[key] if kind == "node" else graph.edges[key]
                attrs.clear()
                attrs.update(before)
            elif kind == "node":
                graph.remove_node(key)
            else:
                graph.remove_edge(*key)
        raise Uncertain(
            f"graph save failed for {chunk['id']} ({why}); its unsaved effects were taken back"
        )

    def _record_facts(self, found: Dict[str, Any]) -> None:
        """K5 facts for a verified repeat: what reads back now. Nothing is written to any store."""
        for info in found["chunks"]:
            cid, row = info["chunk"]["id"], info["row"]
            if row is None or info["current"] != cid:
                continue
            problem, facts = durable_ack.rows_problem(
                self._indexer, [cid], [row["text"]], [row["metadata"]]
            )
            if problem:
                raise Uncertain(problem)
            durable_ack.record_fact(self._indexer, cid, "vector", facts.get(cid))
            if self._graph_enabled() and info["node"]:
                problem, fact = durable_ack.graph_problem(self._graph_service, cid)
                if not problem:
                    durable_ack.record_fact(self._indexer, cid, "graph", fact)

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
            parts = [c["text"] for c in chunks or [] if c.get("text")]
            return parts or [text]
        except Exception as e:
            logger.warning(f"Semantic chunking failed, using single chunk: {e}")
            return [text]

    def _classify(self, text: str, metadata: Dict[str, Any]) -> Dict[str, Any]:
        """Hot/cold classification. Graceful fallback."""
        if not self._classifier:
            return {"tier": "hot", "decay_score": 1.0, "lifecycle_stage": "active"}
        try:
            return self._classifier.classify(text, metadata)
        except Exception as e:
            logger.warning(f"Hot/cold classification failed: {e}")
            return {"tier": "hot", "decay_score": 1.0, "lifecycle_stage": "active"}

    # ------------------------------------------------------------------
    # Beliefs (PLAN-B section 4.1)
    # ------------------------------------------------------------------

    def _record_beliefs(
        self,
        metadata: Dict[str, Any],
        chunks: List[str],
        chunk_ids: List[str],
        recorded_at: str,
        limit_error: str = "",
    ) -> Dict[str, Any]:
        """Record metadata `beliefs`/`because` under origin live (section 2.6).

        A bad entry is rejected on its own (its savepoint rolls back) and
        reported. The valid entries share ONE transaction, so any other write
        failure leaves zero belief rows from this call. The memory itself is
        already stored either way. A payload over the limits writes nothing.
        Each entry that is written in full leaves a receipt (the note's first
        chunk id and the entry's position) in the same savepoint. A repeat or
        a repair of the note skips the entries with a receipt (counted in
        already_recorded) and tries the rest again, so a rejected entry is
        reported again, or recorded once it has become valid.
        Errors are sanitized with strip_private, then capped one by one and
        in total.
        """
        from src.hooks.post_tool_handler import strip_private

        errors: List[str] = []
        recorded = already = 0
        entries = metadata.get("beliefs", [])
        because = metadata.get("because", [])
        try:
            if not self._beliefs_enabled:
                raise BeliefValidationError(
                    "belief ingestion is disabled (belief_web.ingest)"
                )
            if not isinstance(entries, list) or not isinstance(because, list):
                raise BeliefValidationError("beliefs and because must be lists")
            if because and not entries:
                raise BeliefValidationError("because needs at least one belief")
            if limit_error:
                raise BeliefValidationError(limit_error)
            store = self._beliefs()
            done = store.receipts(chunk_ids[0])
            todo = [(i, e) for i, e in enumerate(entries) if i not in done]
            already = len(entries) - len(todo)
            links = {i: self._link(entry) for i, entry in todo}  # outside the lock
            with store.batch():
                for i, entry in todo:
                    key = entry.get("key") if isinstance(entry, dict) else None
                    label = key if isinstance(key, str) else f"beliefs[{i}]"
                    try:
                        with store.batch():
                            note = self._write_belief(
                                store,
                                entry,
                                because,
                                metadata,
                                chunks,
                                chunk_ids,
                                recorded_at,
                                links[i],
                            )
                            store.add_receipt(chunk_ids[0], i)
                        recorded += 1
                        if note:
                            errors.append(f"{label}: {note}")
                    except (BeliefValidationError, EdgeConflict) as e:
                        errors.append(f"{label}: {e}")
        except BeliefValidationError as e:
            errors.append(f"beliefs: {e}")
        except Exception as e:
            logger.warning(f"Belief write failed: {e}")
            recorded = 0
            errors.append(f"beliefs: not recorded ({e}); no belief rows kept")
        out = {
            "recorded": recorded,
            "errors": cap_errors([strip_private(e)[:ERROR_CAP] for e in errors]),
        }
        if already:
            out["already_recorded"] = already
        return out

    @staticmethod
    def _write_belief(
        store,
        entry,
        because,
        metadata,
        chunks,
        chunk_ids,
        recorded_at,
        link,
        origin="live",
    ) -> str:
        """One entry: an assertion row per chunk (the mention, located by the
        quote rule), then its edges. Returns a non-fatal note, else ''.
        The backfill import writes through here too, under its own origin."""
        if not isinstance(entry, dict):
            raise BeliefValidationError("entry must be an object")
        unknown = sorted(set(entry) - BELIEF_FIELDS)
        if unknown:
            raise BeliefValidationError(f"unknown fields {unknown}")
        key, claim, quote = entry.get("key"), entry.get("claim"), entry.get("quote")
        if not isinstance(key, str) or not isinstance(entry.get("value"), bool):
            raise BeliefValidationError("key must be text and value true or false")
        if quote is not None and not isinstance(quote, str):
            raise BeliefValidationError("quote must be text")
        if claim is None and not store.exists(key):
            raise BeliefValidationError("a new key needs a claim")
        located = locate_chunks(chunks, quote)
        for chunk_id, loc in zip(chunk_ids, located):
            store.add_assertion(
                origin,
                key,
                polarity=1 if entry["value"] else -1,
                source_type=entry.get("source_type"),
                observed_at=entry.get("observed_at", recorded_at),  # omitted only
                recorded_at=recorded_at,
                chunk_id=chunk_id,
                source_ref=entry.get("source_ref"),
                who=metadata.get("who"),
                reliability=entry.get("reliability"),
                located=loc,
                kind=entry.get("kind"),
                claim=claim,
                half_life_days=entry.get("half_life_days"),
            )
        for edge_type in EDGE_TYPES:
            targets = entry.get(edge_type, [])
            if not isinstance(targets, list):
                raise BeliefValidationError(f"{edge_type} must be a list of keys")
            if edge_type == "depends_on":
                targets = targets + because
            for target in targets:
                store.add_edge(origin, key, target, edge_type, EDGE_WEIGHT)
        if claim is not None:
            store.link(origin, key, claim, metadata.get("project"), *link)
        if quote and len(chunks) > 1 and not any(located):
            return "quote not found"
        return ""

    def _link(self, entry: Any) -> tuple:
        """(entities, claim_vec, vec_model) for an entry's claim. Linking is
        enrichment: a failure leaves NULLs and never rejects the belief."""
        claim = entry.get("claim") if isinstance(entry, dict) else None
        if not isinstance(claim, str) or not claim.strip():
            return (None, None, None)
        entities = vec = model = None
        try:
            if self._entity_service:
                found = self._entity_service.extract_entities(claim)
                entities = json.dumps(sorted({e["text"] for e in found}))
        except Exception as e:
            logger.warning(f"Belief entity linking failed: {e}")
        try:
            vec = array(
                "f", idem_v2.as_vectors(self._embedder.encode([claim]), 1)[0]
            ).tobytes()
            model = getattr(self._embedder, "model_name", None)
            model = model if isinstance(model, str) else None
        except Exception as e:
            logger.warning(f"Belief claim embedding failed: {e}")
        return (entities, vec, model)

    def _beliefs(self) -> BeliefStore:
        if self._belief_store is None:
            path = getattr(self._kv_store, "db_path", None)
            if path is None:
                raise RuntimeError("no belief store (KV store path unknown)")
            self._belief_store = BeliefStore(str(path))
        return self._belief_store

    def _run_lifecycle_maintenance(self) -> None:
        """Demote stale + archive demoted, LIFECYCLE_BATCH of each per store. Non-critical."""
        if not self._lifecycle_manager:
            return
        try:
            if self._kv_store and self._kv_store.set_if_absent(
                "lifecycle:cleanup:claim", "1", ttl=86400
            ):
                self._lifecycle_manager.cleanup_expired()
            self._lifecycle_manager.demote_stale_chunks(limit=self.LIFECYCLE_BATCH)
            self._lifecycle_manager.archive_demoted_chunks(limit=self.LIFECYCLE_BATCH)
        except Exception as e:
            logger.warning(f"Lifecycle maintenance failed: {e}")
