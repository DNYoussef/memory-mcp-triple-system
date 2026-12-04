"""
Vector Indexer for ChromaDB
Indexes text chunks with embeddings into ChromaDB embedded vector database.

NASA Rule 10 Compliant: All functions <=60 LOC
"""

from typing import List, Dict, Any, Optional, Tuple, Callable, TypeVar
import functools
import gc
import json
import uuid
import time
import threading
import weakref
from pathlib import Path
from loguru import logger

from ..stores import durable_ack
from . import embedding_pipeline
from .embedding_pipeline import (
    DOCUMENT,
    QUERY,
    CollectionModelMismatchError,
    EmbeddingContractError,
    EmbeddingProvenanceError,
)
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception,
    before_sleep_log,
)


def resolve_persist_dir(
    persist_directory: Optional[str] = None,
    default: Optional[str] = None,
    storage: Optional[Dict[str, Any]] = None,
) -> str:
    """Resolve the ChromaDB persist directory: the Chroma folder of the ONE data root (durable_ack.resolve_storage).

    environment (MEMORY_MCP_DATA_DIR/chroma or CHROMA_PERSIST_DIR) > config storage pair > default > /data/chroma

    The /data/chroma fallback (Railway volume) is preserved when nothing is set. 1C: inconsistent inputs are
    refused (ValueError), and an explicit persist_directory must be the folder the environment names, so Chroma,
    graph, KV, events, receipts and the outcome record can never land under two roots.
    """
    if persist_directory:
        durable_ack.check_vector_path(persist_directory)
        return persist_directory
    if storage is None and default:
        storage = {"vector_db": {"persist_directory": default}}
    return durable_ack.resolve_storage(storage)[1]


# ChromaDB is optional -- vector tier degrades gracefully when unavailable
try:
    import chromadb
    import chromadb.errors
    from chromadb.config import Settings
    from chromadb.api import ServerAPI
    from chromadb.api.client import SharedSystemClient
    from chromadb.api.models.Collection import Collection

    from chromadb.api.types import EmbeddingFunction

    CHROMADB_AVAILABLE = True
    _CHROMA_NOT_FOUND = chromadb.errors.NotFoundError
    _CHROMA_INTERNAL = chromadb.errors.InternalError

    class RefuseImplicitEmbedding(EmbeddingFunction):
        """1A: Chroma never embeds text itself. Its default function is ONNX MiniLM (384 dimensions), a second
        model outside the pin; a document-only add, update, upsert or query_texts call would reach it.
        """

        def __init__(self) -> None:
            pass

        def __call__(self, input):
            raise EmbeddingProvenanceError(
                "Chroma was asked to embed text itself; every vector must come from the pinned embedder"
            )

except ImportError:
    CHROMADB_AVAILABLE = False
    _CHROMA_NOT_FOUND = Exception  # never matched when chromadb absent
    _CHROMA_INTERNAL = ()  # never matched when chromadb absent
    chromadb = None  # type: ignore[assignment]


# Chroma flake lane (David 2026-11-22 18:45 and 19:00: reset connection; after a second failure the call is
# Uncertain and the next call reads on a fresh connection, no restart). chromadb 1.3.0 intermittently raises this
# InternalError on a read of stored vectors; the files on disk are complete, and the error stays for the life of the
# backend that raised it, while a NEW backend on the same folder reads the data (laneC PHASE2-REPORT, "Chroma flake
# lane"). So: discard the backend, reopen, retry the READ once; if that fails too, release that backend as well and
# raise a marked error. "Error finding id" (a by-id read after a full embeddings scan) behaves the same: sticky on the
# backend, cleared by one reset (laneC work/chroma-findid evidence.log, FI: 10/200 fresh processes, 10/10 cleared).
READER_MARK = "CHROMA-READER-BROKEN"
AFTER_RESET = "chroma_after_reset"  # set on an error a read raised after its reset: db_retry never replays it
# Each entry: every part must be in the InternalError's text.
_READER_ERRORS = (
    ("Error creating hnsw segment reader", "Nothing found on disk"),
    ("Error finding id",),
)
_LOCK_ERROR = (
    "database is locked",
    "database table is locked",
)  # SQLite's busy/locked errors, as db_retry expects
T = TypeVar("T")


class _Folder:
    """One Chroma folder in this process: its write lock and the indexers open on it."""

    def __init__(self) -> None:
        self.lock = threading.RLock()  # the write boundary (write_lock)
        self.indexers: "weakref.WeakSet[VectorIndexer]" = weakref.WeakSet()


_FOLDERS: Dict[str, _Folder] = {}  # Chroma system identifier -> folder
# Guards _FOLDERS and every backend switch (a reset, an indexer opening). Lock order: a folder's write lock first,
# then this one; nothing waits for a write lock while holding it.
_FOLDER_LOCK = threading.RLock()


def _folder(ident: str) -> _Folder:
    with _FOLDER_LOCK:
        return _FOLDERS.setdefault(ident, _Folder())


def _live_backend(ident: str) -> Any:
    """The backend (Chroma's ServerAPI, a collection's _client) the folder's clients now share; None when there is none."""
    system = SharedSystemClient._identifier_to_system.get(ident)
    return None if system is None else system.instance(ServerAPI)


def write_lock(indexer: Any) -> "threading.RLock":
    """The write boundary of indexer's Chroma folder: one re-entrant lock per folder, held by every mutation path
    (ingestion, lifecycle, migration, the indexer's own writes) and by every connection reset. So a reset waits for a
    writer in another thread and never stops a backend under a write, while a writer's own read may reset (it
    re-enters). Anything else (a test double, no Chroma) gets a lock of its own."""
    client = (
        getattr(indexer, "client", None) if isinstance(indexer, VectorIndexer) else None
    )
    return _folder(client._identifier).lock if client is not None else threading.RLock()


class ChromaReaderBroken(RuntimeError):
    """Chroma's reader error survived a fresh connection. The message starts with READER_MARK, so the caller's
    Uncertain reply carries it. Both failed backends are released; the next read opens a fresh one.
    """


def is_reader_error(e: BaseException) -> bool:
    """Exactly chromadb's InternalError for one of _READER_ERRORS ("Error creating hnsw segment reader: Nothing found
    on disk", "Error finding id"); nothing else."""
    return isinstance(e, _CHROMA_INTERNAL) and any(
        all(p in str(e) for p in parts) for parts in _READER_ERRORS
    )


def chroma_read(indexer: Any, fn: Callable[[Any], T]) -> T:
    """fn(collection), a read, through VectorIndexer.read when indexer is one (a test double is read directly)."""
    if isinstance(indexer, VectorIndexer):
        return indexer.read(fn)
    return fn(indexer.collection)


def reopen_if_stale(indexer: Any) -> None:
    """VectorIndexer.reopen_if_stale when indexer is one (a test double has no backend to reopen)."""
    if isinstance(indexer, VectorIndexer):
        indexer.reopen_if_stale()


def _writes(method):
    """Run an indexer write inside its folder's write boundary (write_lock): no reset stops the backend under it."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with write_lock(self):
            return method(self, *args, **kwargs)

    return wrapper


def is_lock_error(e: BaseException) -> bool:
    """SQLite's "database is locked" (or "database table is locked"), raised directly or through Chroma."""
    return any(part in str(e) for part in _LOCK_ERROR)


# Retry decorator for database operations that may encounter locks
def db_retry(func):
    """Decorator to retry database operations on lock errors, and on nothing else."""
    return retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.1, max=2),
        # Chroma reset r3 (Keel R2-F1): only the lock errors this was written for; VectorIndexer.read is the one
        # retry authority for every other read failure. K5: an unverified write is reported, never replayed;
        # 1A: a contract refusal is final; Keel r1 F3: a read that already went through a reset is never replayed.
        retry=retry_if_exception(
            lambda e: is_lock_error(e)
            and not isinstance(
                e, (durable_ack.Unverified, EmbeddingContractError, ChromaReaderBroken)
            )
            and not getattr(e, AFTER_RESET, False)
        ),
        before_sleep=before_sleep_log(logger, "WARNING"),
        reraise=True,
    )(func)


def cosine_distance_scale(collection) -> float:
    """Factor that turns a collection's reported distance into cosine distance (1 - cosine), 1C r3.

    cosine and ip spaces report 1 - a.b, which is cosine distance for the unit vectors ip is used for. Chroma's l2
    space reports SQUARED euclidean distance: 2 - 2 cos for unit vectors, so half of it is cosine distance (for
    vectors of other lengths it is a monotone stand-in). Every score mapping downstream stays a cosine mapping.
    """
    config = getattr(collection, "configuration", None)
    hnsw = config.get("hnsw") if isinstance(config, dict) else None
    if isinstance(hnsw, dict) and hnsw.get("space"):
        space = hnsw["space"]
    elif isinstance(getattr(collection, "metadata", None), dict):
        space = collection.metadata.get(
            "hnsw:space", "l2"
        )  # Chroma's default space is l2
    else:
        return 1.0  # not a Chroma collection (a test double): its distances are taken as given
    return 0.5 if space == "l2" else 1.0


class VectorIndexer:
    """Manages vector indexing in ChromaDB (embedded)."""

    _instances: Dict[Tuple[str, str], "VectorIndexer"] = {}
    _instance_lock = threading.Lock()

    @classmethod
    def get_instance(
        cls,
        persist_directory: Optional[str] = None,
        collection_name: str = "memory_chunks",
    ) -> "VectorIndexer":
        """Return a shared VectorIndexer instance for given configuration."""
        persist_directory = resolve_persist_dir(persist_directory)
        key = (persist_directory, collection_name)
        if key not in cls._instances:
            with cls._instance_lock:
                if key not in cls._instances:
                    cls._instances[key] = cls(
                        persist_directory=persist_directory,
                        collection_name=collection_name,
                    )
        return cls._instances[key]

    def __init__(
        self,
        persist_directory: Optional[str] = None,
        collection_name: str = "memory_chunks",
    ):
        """
        Initialize vector indexer with ChromaDB.

        Args:
            persist_directory: Directory to persist ChromaDB data. When None,
                resolved from CHROMA_PERSIST_DIR / MEMORY_MCP_DATA_DIR / default.
            collection_name: Collection name
        """
        persist_directory = resolve_persist_dir(persist_directory)
        assert isinstance(persist_directory, str), "persist_directory must be string"
        assert isinstance(collection_name, str), "collection_name must be string"

        self.persist_directory = persist_directory
        self.collection_name = collection_name

        if not CHROMADB_AVAILABLE:
            logger.warning("ChromaDB not available -- vector tier disabled")
            self.client = None
            self.collection = None
            return

        # No reset can switch the folder's backend while this indexer opens client and collection (Assayer r1 #2);
        # it joins the folder (and so every later reset) only once its collection is bound.
        with _FOLDER_LOCK:
            self.client = chromadb.PersistentClient(
                path=persist_directory,
                settings=Settings(anonymized_telemetry=False),
            )
            self.create_collection()
            if collection_name == "memory_chunks":
                self._bind_active_generation()
            _folder(self.client._identifier).indexers.add(self)

        # The legacy *_ts backfill no longer runs here. It read every row of the
        # collection on every start, so one stuck collection blocked every tool
        # (2026-11-15 outage). Run it on purpose instead:
        #   python -m src.indexing.backfill_ts [collection ...]

        logger.info(f"Initialized ChromaDB at {persist_directory}")

    def create_collection(self, vector_size: Optional[int] = None) -> None:
        """
        Create collection if it doesn't exist.

        Args:
            vector_size: ignored (kept for callers). 1A: the dimension is read from the loaded model and
                recorded on the collection at its first write (see _check_record).
        """
        if self.client is None:
            return

        try:
            self.collection = self.client.get_collection(self.collection_name)
            logger.info(f"Collection '{self.collection_name}' already exists")
        except (ValueError, KeyError, _CHROMA_NOT_FOUND):
            # ChromaDB >=1.x raises NotFoundError; older versions raise ValueError/KeyError
            self.collection = self.client.create_collection(
                name=self.collection_name,
                metadata={
                    "hnsw:space": "cosine",  # Cosine similarity
                    "hnsw:construction_ef": 100,  # Build-time accuracy
                    "hnsw:search_ef": 100,  # Query-time accuracy
                    "hnsw:M": 16,  # Max connections per node
                },
            )
            logger.info(f"Created collection '{self.collection_name}'")
        # 1A: replace the collection's embedding function on the open handle. Passing one to get_collection
        # conflicts with the default recorded on existing collections, and embedding_function=None does not
        # help: chromadb 1.3.0 then falls back to that recorded default (laneC/work/p1a/probes).
        self.collection._embedding_function = RefuseImplicitEmbedding()

    def _bind_active_generation(self) -> None:
        """1C r3: a standalone indexer (a search tool, the Obsidian client) reads the active generation's
        collection, as the stores do. The manifest (idem_v2, active-generation.json in the data root) is the only
        selector; an unreadable one raises rather than leaving this indexer on another generation.
        """
        path = Path(self.persist_directory).parent / "active-generation.json"
        if not path.exists():
            return
        try:
            name = json.loads(path.read_bytes())["collection"]
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise ValueError(
                f"{path} is unreadable; not choosing a collection: {e}"
            ) from None
        if not isinstance(name, str):
            raise ValueError(f"{path} names no collection")
        if name != self.collection_name:
            self.use_collection(name)

    def read(self, fn: Callable[[Any], T]) -> T:
        """Run fn(collection), which must only READ. On exactly Chroma's reader error: reset this folder's connection
        and run fn once more; if that fails with the reader error again, reset once more (the failed backend is
        released, the next call starts on a fresh one) and raise ChromaReaderBroken (READER_MARK). Any
        other error passes unchanged and nothing is retried, unless a reset by another thread stopped the backend under
        this read (then it is read once more on the live one). Every error raised once a reset has begun carries
        AFTER_RESET, so db_retry never replays this read. Callers that mutate hold write_lock around it; a reset waits
        for writers in other threads. An indexer a failed reopen left on a stopped backend is reopened first, so the
        read retry is never spent on that backend (Keel r2 F2)."""
        if self.client is None:
            return fn(self.collection)
        self.reopen_if_stale()
        col = self.collection
        try:
            return fn(col)
        except Exception as e:
            if not (is_reader_error(e) or self._replaced(col)):
                raise
            logger.warning(
                f"Chroma read on {self.collection_name} failed on a broken or replaced backend; resetting "
                f"the connection once: {e}"
            )
        try:
            self.reset_connection(failed=col._client)
            col = self.collection
            return fn(col)
        except Exception as e:
            if not is_reader_error(e):
                setattr(
                    e, AFTER_RESET, True
                )  # Keel r1 F3: read() is the one retry authority for this read
                raise
            error = e
        try:  # David 2026-11-22 19:00: no restart; the next call reads on a fresh backend, never on this one
            self.reset_connection(failed=col._client)
        except (
            Exception
        ) as e:  # this call is Uncertain anyway; the next read reopens a stale indexer itself
            logger.error(
                f"Chroma backend could not be reopened after a failed read: {e}"
            )
        raise ChromaReaderBroken(
            f"{READER_MARK}: Chroma's reader failed again on a fresh connection; that backend "
            f"is released and the next call opens another ({error})"
        ) from error

    def reopen_if_stale(self) -> None:
        """A reset whose reopen failed (read() after a second reader error) left this indexer on a stopped backend:
        reopen it, under the same locks as a reset, before anything uses it again. When it still cannot be reopened,
        raise ChromaReaderBroken (READER_MARK): the call is Uncertain and nothing is read or written; the next call
        tries again."""
        if self.client is None or not self._replaced(self.collection):
            return
        try:
            self.reset_connection(
                failed=self.collection._client
            )  # the folder moved past it: nothing is stopped
        except Exception as e:
            if self._replaced(self.collection):
                raise ChromaReaderBroken(
                    f"{READER_MARK}: Chroma could not be reopened after an earlier failed read; "
                    f"nothing was read, the next call tries again ({e})"
                ) from e
            logger.error(f"Chroma reopen of another indexer on this folder failed: {e}")

    def _replaced(self, col: Any) -> bool:
        """col is a Chroma collection whose backend is no longer the folder's live one (a reset stopped it)."""
        return isinstance(col, Collection) and col._client is not _live_backend(
            self.client._identifier
        )

    def reset_connection(self, failed: Any = None) -> None:
        """Discard this folder's Chroma backend and reopen client and collection for EVERY indexer on the folder, each
        on the collection it is bound to. Runs under the folder's write lock (write_lock): it waits for a writer in
        another thread and re-enters for a writer's own read, so a backend is never stopped under a write.
        failed: the backend (a collection's _client) a read failed on. When the folder has already moved past it
        (another reader reset first), nothing is stopped; indexers still on a stopped backend are reopened.
        """
        ident = self.client._identifier
        folder = _folder(ident)
        with folder.lock, _FOLDER_LOCK:
            live = _live_backend(ident)
            if live is not None and (failed is None or failed is live):
                SharedSystemClient._identifier_to_system.pop(ident).stop()
                live = None
                gc.collect()  # the old backend's files close only when its Rust handle is collected (Windows)
            errors = []
            for ix in list(folder.indexers):
                if ix.client._server is not _live_backend(ident):
                    try:
                        ix._open()
                    except (
                        Exception
                    ) as e:  # the others are still reopened; this one stays stale and is retried
                        errors.append(e)
            if errors:
                raise errors[0]

    def _open(self) -> None:
        """Reopen this indexer on its folder's live backend (a new one when there is none), on the collection it is
        bound to. Client and collection change together or not at all."""
        client = chromadb.PersistentClient(
            path=self.persist_directory, settings=Settings(anonymized_telemetry=False)
        )
        collection = client.get_collection(self.collection_name)
        collection._embedding_function = RefuseImplicitEmbedding()
        self.client, self.collection = client, collection

    def use_collection(
        self, name: str, metadata: Optional[Dict[str, Any]] = None
    ) -> None:
        """1C: point this indexer at another collection (a generation's), with the same refusal of implicit
        embedding as create_collection. metadata given: create the collection when it does not exist.
        """
        if self.client is None:
            raise RuntimeError("ChromaDB is not available")
        try:
            collection = self.client.get_collection(name)
        except (ValueError, KeyError, _CHROMA_NOT_FOUND):
            if metadata is None:
                raise
            collection = self.client.create_collection(name=name, metadata=metadata)
        collection._embedding_function = RefuseImplicitEmbedding()
        self.collection, self.collection_name = collection, name

    @_writes
    def _backfill_legacy_metadata(self) -> int:
        """Backfill created_at_ts and last_accessed_ts on legacy chunks.

        Older chunks were indexed before the _ts enrichment code existed.
        Without numeric _ts fields, lifecycle queries ($lt on floats) fail
        with ChromaDB type errors. Idempotent. Not run at startup; see
        src/indexing/backfill_ts.py. Returns the number of rows repaired, or -1
        if the pass failed.
        """
        if self.collection is None:
            return 0

        try:
            # Get all chunks (ChromaDB returns all if no filter)
            result = self.collection.get(include=["metadatas"])
            ids = result.get("ids", [])
            metadatas = result.get("metadatas", [])
            if not ids:
                return 0

            from datetime import datetime

            now_ts = datetime.utcnow().timestamp()
            now_iso = datetime.utcnow().isoformat()
            repaired = 0

            for i, (chunk_id, meta) in enumerate(zip(ids, metadatas)):
                if meta is None:
                    meta = {}
                needs_update = False
                updated_meta = meta.copy()

                if "last_accessed_ts" not in updated_meta:
                    # Use last_accessed ISO string if available, else now
                    if (
                        "last_accessed" in updated_meta
                        and updated_meta["last_accessed"]
                    ):
                        try:
                            updated_meta["last_accessed_ts"] = datetime.fromisoformat(
                                str(updated_meta["last_accessed"])
                            ).timestamp()
                        except (ValueError, TypeError):
                            updated_meta["last_accessed_ts"] = now_ts
                    else:
                        updated_meta["last_accessed_ts"] = now_ts
                        updated_meta["last_accessed"] = now_iso
                    needs_update = True

                if "created_at_ts" not in updated_meta:
                    if "created_at" in updated_meta and updated_meta["created_at"]:
                        try:
                            updated_meta["created_at_ts"] = datetime.fromisoformat(
                                str(updated_meta["created_at"])
                            ).timestamp()
                        except (ValueError, TypeError):
                            updated_meta["created_at_ts"] = now_ts
                    else:
                        updated_meta["created_at_ts"] = now_ts
                        updated_meta["created_at"] = now_iso
                    needs_update = True

                if "stage" not in updated_meta:
                    updated_meta["stage"] = "active"
                    needs_update = True

                if needs_update:
                    self.collection.update(
                        ids=[chunk_id],
                        metadatas=[updated_meta],
                    )
                    repaired += 1

            if repaired > 0:
                logger.info(
                    f"Backfilled _ts metadata on {repaired}/{len(ids)} legacy chunks"
                )
            else:
                logger.info(
                    f"All {len(ids)} chunks have _ts metadata (no backfill needed)"
                )
            return repaired
        except Exception as e:
            logger.error(f"Legacy metadata backfill failed: {e}")
            return -1

    def _check_record(self, pipe, write: bool) -> None:
        """1A: the collection must be recorded for the loaded model (id, revision, dimension).

        An unrecorded EMPTY collection is stamped at its first write. An unrecorded collection that already
        holds vectors came from an unknown model (the legacy MiniLM store) and is refused, as is a collection
        recorded for any other model: re-embed into a new collection instead.
        """
        want = pipe.record()
        meta = dict(self.collection.metadata or {})
        have = {k: meta.get(k) for k in want}
        if have == want:
            return
        if any(v is not None for v in have.values()):
            raise CollectionModelMismatchError(
                f"collection '{self.collection_name}' is recorded for {have}; the loaded model is {want}"
            )
        count = self.collection.count()
        if count:
            raise CollectionModelMismatchError(
                f"collection '{self.collection_name}' holds {count} vectors with no embedding record "
                f"(unknown model); re-embed it into a new collection before use"
            )
        if write:
            # Chroma refuses hnsw:* keys in modify(); the distance settings live in its configuration.
            keep = {k: v for k, v in meta.items() if not k.startswith("hnsw:")}
            self.collection.modify(metadata={**keep, **want})

    def check_write(self, embeddings) -> None:
        """1A: refuse document vectors not produced here by the pinned model, or a mismatched collection."""
        pipe = embedding_pipeline.check_vectors(embeddings, DOCUMENT)
        self._check_record(pipe, write=True)

    # 1C r2: an explicit, per-indexer replacement for the pinned-model query checks, installed only by a caller
    # that injected its own embedder (MemoryIngestionService with a non-pinned embedder: fixtures, offline tools).
    # verifier(query_embedding, collection) raises EmbeddingContractError to refuse. None: the 1A checks below.
    query_verifier = None

    def check_query(self, query_embedding) -> None:
        """1A: refuse a query vector not produced here by the pinned model, or a mismatched collection.
        With no pinned model loaded that is a refusal too, unless a trusted query_verifier was installed.
        """
        if self.query_verifier is not None:
            self.query_verifier(query_embedding, self.collection)
            return
        pipe = embedding_pipeline.check_vectors([query_embedding], QUERY)
        self._check_record(pipe, write=False)

    @_writes
    def _verified_add(self, ids, embeddings, documents, metadatas) -> Dict[str, str]:
        """K5: add, then confirm from a fresh read that exactly these rows are in the store.
        Returns {id: digest of the row as read back}; raises durable_ack.Unverified otherwise.
        """
        self.check_write(embeddings)
        before = durable_ack.present_rows(self, ids)
        self.collection.add(
            ids=ids, embeddings=embeddings, documents=documents, metadatas=metadatas
        )
        problem, digests = durable_ack.rows_problem(self, ids, documents, metadatas)
        # A re-sync: add leaves an existing id alone. If that row already held this document, bring its
        # metadata up to date and verify the update; a row with another document stays unverified.
        same = [
            n
            for n, cid in enumerate(ids)
            if str(cid) not in digests
            and before.get(str(cid), {}).get("chroma:document") == documents[n]
        ]
        if problem and same:
            sids, smeta = [ids[n] for n in same], [metadatas[n] for n in same]
            self.collection.update(ids=sids, metadatas=smeta)
            # the document is checked again AFTER the update, in the same read that yields the digest
            digests.update(
                durable_ack.refreshed_rows(
                    self, sids, [documents[n] for n in same], smeta
                )
            )
            if len(digests) == len(ids):
                problem = None
        if problem:
            raise durable_ack.Unverified(
                problem,
                verified=list(digests),
                unknown=[str(i) for i in ids if str(i) not in digests],
            )
        return digests

    @db_retry
    def index_chunks(
        self, chunks: List[Dict[str, Any]], embeddings: List[List[float]]
    ) -> Optional[Dict[str, str]]:
        """
        Index chunks with embeddings. Retries on database lock.

        Args:
            chunks: List of chunk dictionaries
            embeddings: List of embedding vectors
        """
        assert len(chunks) == len(embeddings), "Mismatched lengths"
        assert len(chunks) > 0, "Empty chunks list"

        if self.collection is None:
            # K5: a write without its vector authority is refused, never skipped and acknowledged
            raise durable_ack.Unverified(
                f"{durable_ack.MARK}: the vector store is unavailable; nothing was written",
                unknown=[str(chunk.get("id") or "") for chunk in chunks],
            )

        # Prepare data for ChromaDB batch add. Prefer caller-provided IDs so
        # vector, graph, lifecycle, and event-log tiers can address one row.
        ids = [str(chunk.get("id") or uuid.uuid4()) for chunk in chunks]
        documents = [chunk["text"] for chunk in chunks]
        metadatas = [self._prepare_chunk_metadata(chunk) for chunk in chunks]

        # Add to ChromaDB collection with performance tracking
        start = time.perf_counter()
        digests = self._verified_add(
            ids=ids, embeddings=embeddings, documents=documents, metadatas=metadatas
        )
        elapsed_ms = (time.perf_counter() - start) * 1000

        logger.info(f"Indexed {len(chunks)} chunks in {elapsed_ms:.2f}ms")
        return digests

    @staticmethod
    def sanitize_metadata(metadata: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Return Chroma-safe scalar metadata."""
        sanitized: Dict[str, Any] = {}
        for key, value in (metadata or {}).items():
            if value is None:
                continue
            if isinstance(value, (str, int, float, bool)):
                sanitized[str(key)] = value
            else:
                sanitized[str(key)] = json.dumps(value, sort_keys=True, default=str)
        return sanitized

    @classmethod
    def _prepare_chunk_metadata(cls, chunk: Dict[str, Any]) -> Dict[str, Any]:
        """Merge required chunk fields with sanitized caller metadata."""
        metadata = {
            "file_path": chunk.get("file_path", ""),
            "chunk_index": chunk.get("chunk_index", 0),
            **chunk.get("metadata", {}),
        }
        return cls.sanitize_metadata(metadata)

    @db_retry
    def add_document(
        self,
        doc_id: str,
        text: str,
        embedding: List[float],
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        Add a single document with a known ID.

        Args:
            doc_id: Document identifier
            text: Document text
            embedding: Embedding vector
            metadata: Optional metadata

        Returns:
            True if added, False otherwise
        """
        if not doc_id or not text:
            raise ValueError("doc_id and text are required")
        if not embedding:
            raise ValueError("embedding cannot be empty")

        if self.collection is None:
            logger.warning("ChromaDB unavailable -- skipping add_document")
            return False

        # Ensure timestamp fields for lifecycle queries
        from datetime import datetime

        now = datetime.utcnow()
        enriched_metadata = self.sanitize_metadata(metadata)
        if "last_accessed_ts" not in enriched_metadata:
            enriched_metadata["last_accessed_ts"] = now.timestamp()
            enriched_metadata["last_accessed"] = now.isoformat()
        if "created_at_ts" not in enriched_metadata:
            enriched_metadata["created_at_ts"] = now.timestamp()
            enriched_metadata["created_at"] = now.isoformat()
        if "stage" not in enriched_metadata:
            enriched_metadata["stage"] = "active"

        try:
            self._verified_add(
                ids=[doc_id],
                documents=[text],
                embeddings=[embedding],
                metadatas=[enriched_metadata],
            )
            return True
        except EmbeddingContractError:
            raise  # 1A: a contract refusal reaches the caller; other failures still return False
        except Exception as e:
            logger.error(f"Failed to add document {doc_id}: {e}")
            return False

    @db_retry
    def add_fact(
        self,
        doc_id: str,
        text: str,
        embedding: List[float],
        source: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        VEC-005: Add a fact document with truth layer metadata.

        Adds is_fact=True, source, and promoted_at timestamp for
        truth layer content that has been verified/promoted.

        Args:
            doc_id: Document identifier
            text: Document text
            embedding: Embedding vector
            source: Source of the fact (e.g., 'obsidian', 'promotion', 'manual')
            metadata: Optional additional metadata

        Returns:
            True if added, False otherwise

        NASA Rule 10: 25 LOC (<=60)
        """
        from datetime import datetime

        if not doc_id or not text:
            raise ValueError("doc_id and text are required")
        if not embedding:
            raise ValueError("embedding cannot be empty")

        if self.collection is None:
            logger.warning("ChromaDB unavailable -- skipping add_fact")
            return False

        # VEC-005: Build truth layer metadata
        fact_metadata = self.sanitize_metadata(
            {
                "is_fact": True,
                "source": source,
                "promoted_at": datetime.utcnow().isoformat(),
                **(metadata or {}),
            }
        )

        try:
            self._verified_add(
                ids=[doc_id],
                documents=[text],
                embeddings=[embedding],
                metadatas=[fact_metadata],
            )
            logger.debug(f"Added fact {doc_id} from source={source}")
            return True
        except EmbeddingContractError:
            raise  # 1A: a contract refusal reaches the caller; other failures still return False
        except Exception as e:
            logger.error(f"Failed to add fact {doc_id}: {e}")
            return False

    @db_retry
    def add_documents(self, docs: List[Dict[str, Any]]) -> bool:
        """
        Add multiple documents with explicit IDs.

        Args:
            docs: List of dicts with id, text, embedding, metadata

        Returns:
            True if added, False otherwise
        """
        if not docs:
            return True

        if self.collection is None:
            logger.warning("ChromaDB unavailable -- skipping add_documents")
            return False

        ids = []
        documents = []
        embeddings = []
        metadatas = []

        from datetime import datetime

        now = datetime.utcnow()

        for doc in docs:
            doc_id = doc.get("id")
            text = doc.get("text")
            embedding = doc.get("embedding")
            if not doc_id or not text or not embedding:
                raise ValueError("Each doc requires id, text, and embedding")
            ids.append(str(doc_id))
            documents.append(text)
            embeddings.append(embedding)

            # Ensure timestamp fields for lifecycle queries
            meta = self.sanitize_metadata(doc.get("metadata", {}))
            if "last_accessed_ts" not in meta:
                meta["last_accessed_ts"] = now.timestamp()
                meta["last_accessed"] = now.isoformat()
            if "created_at_ts" not in meta:
                meta["created_at_ts"] = now.timestamp()
                meta["created_at"] = now.isoformat()
            if "stage" not in meta:
                meta["stage"] = "active"
            metadatas.append(meta)

        try:
            self._verified_add(
                ids=ids, documents=documents, embeddings=embeddings, metadatas=metadatas
            )
            return True
        except EmbeddingContractError:
            raise  # 1A: a contract refusal reaches the caller; other failures still return False
        except Exception as e:
            logger.error(f"Failed to add documents: {e}")
            return False

    @db_retry
    @_writes
    def delete_chunks(self, ids: List[str]) -> bool:
        """
        Delete chunks by IDs from the collection. Retries on database lock.

        Args:
            ids: List of chunk IDs to delete

        Returns:
            True if deletion successful, False otherwise
        """
        if self.collection is None:
            logger.warning("ChromaDB unavailable -- skipping delete_chunks")
            return False

        try:
            if not ids:
                logger.warning("Empty IDs list provided for deletion")
                return True  # No-op is successful

            self.collection.delete(ids=ids)
            problem = durable_ack.absent_problem(self, ids)  # K5
            if problem:
                logger.error(problem)
                return False
            logger.info(f"Deleted {len(ids)} chunks from ChromaDB")
            return True

        except Exception as e:
            logger.error(f"Failed to delete chunks: {e}")
            return False

    @db_retry
    @_writes
    def update_chunks(
        self,
        ids: List[str],
        embeddings: Optional[List[List[float]]] = None,
        metadatas: Optional[List[Dict[str, Any]]] = None,
        documents: Optional[List[str]] = None,
    ) -> bool:
        """
        Update existing chunks. Retries on database lock.

        Args:
            ids: List of chunk IDs to update
            embeddings: Optional new embeddings
            metadatas: Optional new metadata
            documents: Optional new document texts

        Returns:
            True if update successful, False otherwise
        """
        if self.collection is None:
            logger.warning("ChromaDB unavailable -- skipping update_chunks")
            return False
        if documents is not None and embeddings is None and ids:
            # 1A: new text gets its vector from the pinned embedder, never from Chroma or the old vector
            pipe = embedding_pipeline.loaded_embedder()
            if pipe is None:
                raise EmbeddingProvenanceError(
                    "document update needs the pinned embedder; none is loaded"
                )
            embeddings = pipe.encode(list(documents), prompt_name=DOCUMENT).tolist()
        if embeddings is not None and ids:
            self.check_write(
                embeddings
            )  # 1A: raised to the caller, never swallowed below

        try:
            if not ids:
                logger.warning("Empty IDs list provided for update")
                return True  # No-op is successful

            # Build update parameters
            update_params = {"ids": ids}
            if embeddings is not None:
                update_params["embeddings"] = embeddings
            if metadatas is not None:
                update_params["metadatas"] = [
                    self.sanitize_metadata(metadata) for metadata in metadatas
                ]
            if documents is not None:
                update_params["documents"] = documents

            self.collection.update(**update_params)
            problem = durable_ack.update_problem(  # K5
                self,
                ids,
                documents=update_params.get("documents"),
                metadatas=update_params.get("metadatas"),
            )
            if problem:
                logger.error(problem)
                return False
            logger.info(f"Updated {len(ids)} chunks in ChromaDB")
            return True

        except Exception as e:
            logger.error(f"Failed to update chunks: {e}")
            return False

    @db_retry
    def search_similar(
        self,
        query_embedding: List[float],
        top_k: int = 5,
        where: Optional[Dict[str, Any]] = None,
        ids: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Search for similar chunks. Retries on database lock.

        Args:
            query_embedding: Query vector
            top_k: Number of results to return
            where: Optional metadata filter (ChromaDB where clause)
            ids: Optional: rank only these chunk ids (1D filters); an empty list ranks nothing

        Returns:
            List of result dictionaries with 'id', 'document', 'metadata', 'distance'
        """
        assert top_k > 0, "top_k must be positive"
        assert len(query_embedding) > 0, "query_embedding cannot be empty"

        if self.collection is None or (ids is not None and not ids):
            return []
        self.check_query(query_embedding)

        # Query ChromaDB with optional metadata filtering
        query_params = {"query_embeddings": [query_embedding], "n_results": top_k}
        if where is not None:
            query_params["where"] = where
        if ids is not None:
            query_params["ids"] = list(ids)

        results = self.read(lambda col: col.query(**query_params))
        scale = cosine_distance_scale(self.collection)

        # Format results (distance: cosine distance whatever the collection's space, 1C r3)
        formatted_results = []
        for i in range(len(results["ids"][0])):
            formatted_results.append(
                {
                    "id": results["ids"][0][i],
                    "document": results["documents"][0][i],
                    "metadata": results["metadatas"][0][i],
                    "distance": results["distances"][0][i] * scale,
                }
            )

        return formatted_results

    def search(  # no db_retry here: search_similar's own covers it (stacked, a lock error ran nine times)
        self,
        query_embedding: List[float],
        top_k: int = 5,
        where: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Search for similar documents and return normalized scores.

        Args:
            query_embedding: Query embedding vector
            top_k: Number of results
            where: Optional metadata filter

        Returns:
            List of result dicts with id, text, metadata, score
        """
        results = self.search_similar(query_embedding, top_k=top_k, where=where)
        formatted = []
        for result in results:
            distance = result.get("distance", 0.0) or 0.0
            similarity = max(0.0, min(1.0, 1.0 - (distance / 2.0)))
            formatted.append(
                {
                    "id": result.get("id"),
                    "text": result.get("document", ""),
                    "metadata": result.get("metadata", {}),
                    "score": similarity,
                }
            )
        return formatted
