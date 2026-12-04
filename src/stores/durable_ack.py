"""K5: a write is acknowledged only after a FRESH read of its authority shows exactly what was written.

Stdlib only and import-free of the rest of the package on purpose: the worker imports it, and the owner
front loads this same file by path, so both sides judge durability with one implementation.

Every check opens its own read-only connection (or re-reads the file), so it cannot be satisfied by a
process cache or by a storage call that returned success without writing. A failed check carries MARK.
Nothing is retried here. Functions that judge or classify never raise: an authority that cannot be read,
or has an unexpected shape, is "not verified", not an exception.

Outcome record: the front creates one record per dispatched memory_store / obsidian_sync, bound to that
operation. The worker only ADDS facts it has verified (planned chunk ids, then a digest of each chunk's
vector row and graph effects as read back from authority). The front removes the record after it has
consumed the reply. If the worker dies first, the front re-checks those facts against settled storage.
"""
import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

MARK = "DURABILITY UNVERIFIED"
RECORD_FILE = ".memory-inflight.json"
UNRESOLVED_PREFIX = ".memory-unresolved-"
UNEVALUATED = " The outcome record could not be evaluated; treat every chunk of this call as unknown."


class Unverified(RuntimeError):
    """An acknowledged write could not be confirmed from its authority. str() starts with MARK.
    verified / unknown: for a batch add, which ids did and did not read back exactly."""

    def __init__(
        self, message: str, verified: Sequence[str] = (), unknown: Sequence[str] = ()
    ):
        super().__init__(message)
        self.verified, self.unknown = list(verified), list(unknown)


def _ro(path) -> Any:
    return closing(
        sqlite3.connect(
            Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=10
        )
    )


def _real_path(value) -> Optional[Path]:
    # Test doubles carry Mock attributes; only a real store has a real path to read back from.
    return Path(value) if isinstance(value, (str, Path)) else None


def digest(value: Any) -> str:
    """Type-exact: JSON keeps true, 1 and 1.0 apart, which Python's == does not."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- KV
def kv_problem(kv_store, key: str, expected: Optional[Any]) -> Optional[str]:
    """None when the KV authority holds `expected` for key (None = key must be absent)."""
    db = _real_path(getattr(kv_store, "db_path", None))
    if db is None:
        return None
    if isinstance(expected, (dict, list)):
        expected = json.dumps(expected)  # same serialization as KVStore.set
    try:
        with _ro(db) as c:
            row = c.execute("SELECT value FROM kv_store WHERE key=?", (key,)).fetchone()
    except sqlite3.Error as e:
        return f"{MARK}: could not read back key {key!r}: {e}"
    found = row[0] if row else None
    if found == expected:
        return None
    want = "absent" if expected is None else "the written value"
    return f"{MARK}: key {key!r} is not {want} in the store after the call"


# ---------------------------------------------------------------- vector rows
def collection_dimension(chroma_db, collection: str) -> Optional[int]:
    """The vector width Chroma recorded for a collection at its first write (None before any write). ValueError when
    it cannot be read or is not a positive integer (Assayer chroma r1 #4): a width is never guessed.
    """
    try:
        with _ro(chroma_db) as c:
            row = c.execute(
                "SELECT dimension FROM collections WHERE name=?", (collection,)
            ).fetchone()
    except sqlite3.Error as e:
        raise ValueError(
            f"cannot read the recorded vector width of {collection!r}: {e}"
        ) from None
    if row is None or row[0] is None:
        return None
    width = row[0]
    if not isinstance(width, int) or isinstance(width, bool) or width <= 0:
        raise ValueError(
            f"recorded vector width {width!r} of {collection!r} is not a positive integer"
        )
    return width


def read_rows(
    chroma_db, collection: str, ids: Sequence[str]
) -> Tuple[Dict[str, Dict[str, Any]], Optional[str]]:
    """({chunk id: {metadata key: typed value, 'chroma:document': text}}, watermark problem or None).
    One snapshot. Each value keeps the type of the column it is stored in (str, int, float, bool).
    A row counts only once the metadata segment has applied the whole queue."""
    ids = [str(i) for i in ids]
    rows: Dict[str, Dict[str, Any]] = {}
    with _ro(chroma_db) as c:
        c.execute("BEGIN")
        seg = c.execute(
            "SELECT s.id, s.collection FROM segments s JOIN collections c ON c.id=s.collection "
            "WHERE c.name=? AND s.scope='METADATA'",
            (collection,),
        ).fetchone()
        if seg is None:
            return rows, f"collection {collection!r} has no metadata segment"
        if ids:
            query = (
                "SELECT e.embedding_id, m.key, m.string_value, m.int_value, m.float_value, m.bool_value "
                "FROM embeddings e JOIN embedding_metadata m ON m.id=e.id "
                "WHERE e.segment_id=? AND e.embedding_id IN (%s)"
                % ",".join("?" * len(ids))
            )
            for eid, key, text, integer, real, boolean in c.execute(
                query, [seg[0], *ids]
            ):
                value: Any = None
                if text is not None:
                    value = str(text)
                elif integer is not None:
                    value = int(integer)
                elif real is not None:
                    value = float(real)
                elif boolean is not None:
                    value = bool(boolean)
                rows.setdefault(eid, {})[key] = value
        mark = c.execute(
            "SELECT seq_id FROM max_seq_id WHERE segment_id=?", (seg[0],)
        ).fetchone()
        queue_max = c.execute(
            "SELECT max(seq_id) FROM embeddings_queue WHERE topic LIKE ?",
            (f"%{seg[1]}",),
        ).fetchone()[0]
    mark = mark[0] if mark else None
    stale = queue_max is not None and mark != queue_max
    return rows, (
        f"metadata watermark {mark} is behind the write queue {queue_max}"
        if stale
        else None
    )


def _indexer_rows(
    indexer, ids: Sequence[str]
) -> Tuple[Dict[str, Dict[str, Any]], Optional[str]]:
    return read_rows(
        Path(indexer.persist_directory) / "chroma.sqlite3", indexer.collection_name, ids
    )


def rows_problem(
    indexer,
    ids: Sequence[str],
    documents: Sequence[str],
    metadatas: Sequence[Dict[str, Any]],
) -> Tuple[Optional[str], Dict[str, str]]:
    """(problem or None, {chunk id: digest of the row as read back}) for the ids that read back EXACTLY:
    same document, same metadata keys, same values and same value types."""
    if _real_path(getattr(indexer, "persist_directory", None)) is None:
        return None, {}
    try:
        rows, stale = _indexer_rows(indexer, ids)
    except Exception as e:
        return f"{MARK}: could not read back the vector store: {e}", {}
    if stale:
        return f"{MARK}: {stale}", {}
    problem, exact = None, {}
    for cid, document, metadata in zip(ids, documents, metadatas):
        found = rows.get(str(cid))
        if found is not None and digest(found) == digest(
            dict(metadata, **{"chroma:document": document})
        ):
            exact[str(cid)] = digest(found)
        elif problem is None and found is None:
            problem = (
                f"{MARK}: chunk {cid} is missing from the vector store after the call"
            )
        elif problem is None:
            what = (
                "document" if found.get("chroma:document") != document else "metadata"
            )
            problem = f"{MARK}: chunk {cid} was stored with a different {what} than was written"
    return problem, exact


def present_rows(indexer, ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """{id: typed row} for the ids that already have a row. Empty when nothing can be read."""
    if _real_path(getattr(indexer, "persist_directory", None)) is None:
        return {}
    try:
        rows, stale = _indexer_rows(indexer, ids)
    except Exception:
        return {}
    return {} if stale else rows


def refreshed_rows(
    indexer,
    ids: Sequence[str],
    documents: Sequence[str],
    metadatas: Sequence[Dict[str, Any]],
) -> Dict[str, str]:
    """{id: digest of its row} for the rows that, in ONE fresh read, hold exactly the given document and
    every given metadata key (type-exact). Keys the row had before and the caller did not send may remain.
    """
    if _real_path(getattr(indexer, "persist_directory", None)) is None:
        return {}
    try:
        rows, stale = _indexer_rows(indexer, ids)
    except Exception:
        return {}
    good: Dict[str, str] = {}
    for cid, document, metadata in zip(ids, documents, metadatas):
        found = rows.get(str(cid))
        if stale or found is None or found.get("chroma:document") != document:
            continue
        if all(
            key in found and digest(found[key]) == digest(value)
            for key, value in metadata.items()
            if value is not None
        ):
            good[str(cid)] = digest(found)
    return good


def update_problem(
    indexer,
    ids: Sequence[str],
    documents: Optional[Sequence[str]] = None,
    metadatas: Optional[Sequence[Dict[str, Any]]] = None,
) -> Optional[str]:
    """None when every id's row now holds the updated document and every updated metadata key, type-exact."""
    if _real_path(getattr(indexer, "persist_directory", None)) is None:
        return None
    try:
        rows, stale = _indexer_rows(indexer, ids)
    except Exception as e:
        return f"{MARK}: could not read back the vector store: {e}"
    if stale:
        return f"{MARK}: {stale}"
    for n, cid in enumerate(ids):
        found = rows.get(str(cid))
        if found is None:
            return (
                f"{MARK}: chunk {cid} is missing from the vector store after the update"
            )
        if documents is not None and found.get("chroma:document") != documents[n]:
            return f"{MARK}: chunk {cid} does not hold the updated document"
        for key, value in (metadatas[n] if metadatas is not None else {}).items():
            if value is None:
                continue
            if key not in found or digest(found[key]) != digest(value):
                return f"{MARK}: chunk {cid} does not hold the updated metadata key {key!r}"
    return None


def absent_problem(indexer, ids: Sequence[str]) -> Optional[str]:
    """None when none of the ids has a row any more."""
    if _real_path(getattr(indexer, "persist_directory", None)) is None:
        return None
    try:
        rows, stale = _indexer_rows(indexer, ids)
    except Exception as e:
        return f"{MARK}: could not read back the vector store: {e}"
    if stale:
        return f"{MARK}: {stale}"
    left = [str(i) for i in ids if str(i) in rows]
    return (
        f"{MARK}: chunk(s) still present after the delete: {', '.join(left)}"
        if left
        else None
    )


# ---------------------------------------------------------------- graph effects
def graph_effects(graph_file, chunk_ids: Sequence[str]) -> Dict[str, Any]:
    """{chunk id: {'node': node entry, 'edges': sorted out-edges}} from a fresh parse of graph.json.
    Raises ValueError when the file is not a node-link graph."""
    with open(graph_file, encoding="utf-8") as f:
        data = json.load(f)
    links = data.get("links", data.get("edges")) if isinstance(data, dict) else None
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("nodes"), list)
        or not isinstance(links, list)
        or not all(isinstance(x, dict) for x in data["nodes"])
        or not all(isinstance(x, dict) for x in links)
    ):
        raise ValueError("graph.json is not a node-link graph")
    wanted = {str(i) for i in chunk_ids}
    nodes = {n.get("id"): n for n in data["nodes"] if n.get("id") in wanted}
    edges: Dict[str, List[Any]] = {}
    for link in links:
        if link.get("source") in wanted:
            edges.setdefault(link["source"], []).append(link)
    return {
        i: {"node": nodes[i], "edges": sorted(edges.get(i, []), key=digest)}
        for i in nodes
    }


def graph_problem(graph_service, chunk_id: str) -> Tuple[Optional[str], Optional[str]]:
    """(problem or None, digest of the chunk's node and out-edges as read back from graph.json).
    The file must hold exactly what the in-memory graph holds for this chunk."""
    data_dir = _real_path(getattr(graph_service, "data_dir", None))
    if data_dir is None:
        return None, None
    try:
        graph = graph_service.get_graph()
        want = {
            "node": dict(graph.nodes[chunk_id], id=chunk_id),
            "edges": [
                dict(attrs, source=chunk_id, target=target)
                for _, target, attrs in graph.out_edges(chunk_id, data=True)
            ],
        }
        want = json.loads(json.dumps(want))  # as the file would hold it
        want["edges"].sort(key=digest)
        found = graph_effects(data_dir / "graph.json", [chunk_id]).get(chunk_id)
    except (
        Exception
    ) as e:  # unreadable or malformed authority is "not verified", never a crash
        return f"{MARK}: could not read back graph.json for chunk {chunk_id}: {e}", None
    if found is None:
        return (
            f"{MARK}: chunk {chunk_id} is missing from graph.json after the call",
            None,
        )
    if digest(found) != digest(want):
        what = (
            "node" if digest(found["node"]) != digest(want["node"]) else "mention edges"
        )
        return (
            f"{MARK}: chunk {chunk_id} has a different {what} in graph.json than was written",
            None,
        )
    return None, digest(found)


# ---------------------------------------------------------------- outcome record
def record_path(data_dir) -> Path:
    return Path(data_dir) / RECORD_FILE


def _storage_pair(
    root: Optional[str], chroma: Optional[str], names: Tuple[str, str]
) -> Tuple[str, str]:
    if root and chroma and Path(chroma).resolve() != (Path(root) / "chroma").resolve():
        raise ValueError(
            f"{names[1]}={chroma} is not {names[0]}/chroma ({names[0]}={root}); set one data directory"
        )
    if root:
        return root, chroma or os.path.join(root, "chroma")
    parent = os.path.dirname(str(chroma).rstrip("/\\"))
    return parent or str(Path(chroma).resolve().parent), str(
        chroma
    )  # 1C r3: a bare relative folder too


def resolve_storage(
    storage: Optional[Dict[str, Any]] = None,
    default: Tuple[str, str] = ("/data", "/data/chroma"),
) -> Tuple[str, str]:
    """(data root, Chroma folder): THE locations (1C, CONTRACT data-dir rule). Graph, KV, events, the v2 receipts
    and this outcome record live in the root; the root is always the Chroma folder's parent.

    The environment decides when it names anything: MEMORY_MCP_DATA_DIR names the root, a legacy
    CHROMA_PERSIST_DIR alone names the Chroma folder. Otherwise the config pair decides (storage.data_dir,
    storage.vector_db.persist_directory), else the Railway default. Within each layer both values must agree:
    ValueError, before any store is constructed. (The environment overriding the config is the documented
    precedence, config/memory-mcp.yaml; it is not treated as a conflict.)"""
    data, chroma = os.getenv("MEMORY_MCP_DATA_DIR"), os.getenv("CHROMA_PERSIST_DIR")
    if data or chroma:
        return _storage_pair(
            data, chroma, ("MEMORY_MCP_DATA_DIR", "CHROMA_PERSIST_DIR")
        )
    storage = storage if isinstance(storage, dict) else {}
    vector = (
        storage.get("vector_db") if isinstance(storage.get("vector_db"), dict) else {}
    )
    root, chroma = storage.get("data_dir"), vector.get("persist_directory")
    if root or chroma:
        return _storage_pair(
            root, chroma, ("storage.data_dir", "storage.vector_db.persist_directory")
        )
    return default


def resolve_data_root(storage: Optional[Dict[str, Any]] = None) -> Path:
    """THE data directory: resolve_storage(storage)[0]."""
    return Path(resolve_storage(storage)[0])


def check_vector_path(persist_directory: str) -> None:
    """An explicitly given Chroma folder must be the one the environment names (when it names one)."""
    if not (os.getenv("MEMORY_MCP_DATA_DIR") or os.getenv("CHROMA_PERSIST_DIR")):
        return
    chroma = resolve_storage()[1]
    if Path(persist_directory).resolve() != Path(chroma).resolve():
        raise ValueError(
            f"vector store {persist_directory} is not the configured {chroma} "
            f"(MEMORY_MCP_DATA_DIR / CHROMA_PERSIST_DIR); set one data directory"
        )


def data_root(indexer) -> Optional[Path]:
    """The data directory of an injected vector store: the parent of its Chroma folder. None for a test double.
    An environment that names another data directory is a conflict: ValueError, before anything is written.
    """
    persist = _real_path(getattr(indexer, "persist_directory", None))
    if persist is None:
        return None
    check_vector_path(str(persist))
    return persist.parent


def _data_dir(indexer) -> Optional[Path]:
    return data_root(indexer)


def record_load(data_dir) -> Dict[str, Any]:
    try:
        with open(record_path(data_dir), encoding="utf-8") as f:
            value = json.load(f)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _chunks(record: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The record's well-formed chunk entries. Raises ValueError when the plan itself is malformed."""
    chunks = record.get("chunks", [])
    if not isinstance(chunks, list) or not all(
        isinstance(c, dict) and isinstance(c.get("id"), str) for c in chunks
    ):
        raise ValueError("the outcome record's chunk plan is malformed")
    return chunks


def _record_write(data_dir, record: Dict[str, Any]) -> None:
    path = record_path(data_dir)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(record, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def set_aside(data_dir) -> Optional[Path]:
    """Move an existing record out of the way as unresolved evidence. Raises OSError if it cannot."""
    path = record_path(data_dir)
    if not path.exists():
        return None
    op = (
        "".join(
            ch
            for ch in str(record_load(data_dir).get("op") or "unknown")
            if ch.isalnum()
        )[:32]
        or "unknown"
    )
    target = path.with_name(f"{UNRESOLVED_PREFIX}{op}-{int(time.time() * 1000)}.json")
    os.replace(path, target)
    return target


def unresolved_count(data_dir) -> int:
    try:
        return sum(
            1 for name in os.listdir(data_dir) if name.startswith(UNRESOLVED_PREFIX)
        )
    except OSError:
        return -1


def record_begin(data_dir, op: str, generation: int) -> None:
    """Front, before dispatch: one record for this operation. Raises OSError; then the call must not start."""
    set_aside(data_dir)
    _record_write(data_dir, {"op": op, "generation": generation, "chunks": []})


def record_end(data_dir) -> None:
    """Front, after it has consumed the reply."""
    record_path(data_dir).unlink(missing_ok=True)


def record_plan(
    indexer, chunk_ids: Sequence[str], graph_expected: bool, append: bool = False
) -> None:
    """Worker, before the first write: the chunk ids this call will create (append: one more batch of it)."""
    data_dir = _data_dir(indexer)
    if data_dir is None:
        return
    record = record_load(data_dir)
    record.setdefault("op", None)
    # which authority this worker writes to; the front rejects a record that names another one
    record["chroma_db"] = str(
        (Path(indexer.persist_directory) / "chroma.sqlite3").resolve()
    )
    record["graph_expected"] = bool(graph_expected)
    try:
        kept = _chunks(record) if append else []
    except ValueError:
        kept = []
    known = {c["id"] for c in kept}
    record["chunks"] = kept + [
        {"id": str(i), "vector": None, "graph": None}
        for i in chunk_ids
        if str(i) not in known
    ]
    _record_write(data_dir, record)


def record_fact(indexer, chunk_id: str, kind: str, value: Optional[str]) -> None:
    """Worker, after a verified read-back: kind is 'vector' or 'graph', value its digest."""
    data_dir = _data_dir(indexer)
    if data_dir is None or not isinstance(value, str):
        return
    record = record_load(data_dir)
    try:
        for chunk in _chunks(record):
            if chunk["id"] == str(chunk_id):
                chunk[kind] = value
    except ValueError:
        return  # a malformed record stays as it is; classification will refuse it
    _record_write(data_dir, record)


def unverified_chunks(indexer) -> List[str]:
    """Worker, before acknowledging a memory_store: planned ids that still lack a verified fact."""
    data_dir = _data_dir(indexer)
    if data_dir is None:
        return []
    record = record_load(data_dir)
    try:
        return [
            c["id"]
            for c in _chunks(record)
            if not isinstance(c.get("vector"), str)
            or (record.get("graph_expected") and not isinstance(c.get("graph"), str))
        ]
    except ValueError:
        return ["<unreadable outcome record>"]


def foreign_authority(record: Dict[str, Any], chroma_db) -> bool:
    """True when the record says its writes went to a different vector store than `chroma_db`."""
    named = record.get("chroma_db")
    try:
        return bool(named) and Path(str(named)).resolve() != Path(chroma_db).resolve()
    except (OSError, ValueError):
        return True


def classify(
    record: Dict[str, Any], chroma_db, collection: str, graph_file
) -> Tuple[List[str], List[str], List[str]]:
    """(committed, vector_only, unknown) chunk ids: each verified fact is re-read from authority now.
    Never raises: unreadable authority leaves a chunk unverified, and a malformed plan yields no ids at all
    (outcome() reports that case as UNEVALUATED instead of an empty partition)."""
    try:
        chunks = _chunks(record)
    except Exception:
        return [], [], []
    ids = [c["id"] for c in chunks]
    if foreign_authority(
        record, chroma_db
    ):  # facts verified against some other store prove nothing here
        return [], [], ids
    try:
        rows, stale = read_rows(chroma_db, collection, ids)
    except Exception:
        rows, stale = {}, "unreadable"
    try:
        effects = graph_effects(graph_file, ids)
    except Exception:
        effects = {}
    committed, vector_only, unknown = [], [], []
    for chunk in chunks:
        cid = chunk["id"]
        vector_ok = (
            not stale
            and isinstance(chunk.get("vector"), str)
            and cid in rows
            and digest(rows[cid]) == chunk["vector"]
        )
        graph_ok = (not record.get("graph_expected")) or (
            isinstance(chunk.get("graph"), str)
            and cid in effects
            and digest(effects[cid]) == chunk["graph"]
        )
        (
            committed
            if vector_ok and graph_ok
            else vector_only
            if vector_ok
            else unknown
        ).append(cid)
    return committed, vector_only, unknown


def outcome_text(
    committed: Sequence[str], vector_only: Sequence[str], unknown: Sequence[str]
) -> str:
    def show(ids):
        return ", ".join(ids) or "none"

    return (
        f" COMMITTED CHUNKS: {show(committed)}. VECTOR-ONLY CHUNKS: {show(vector_only)}."
        f" UNKNOWN CHUNKS: {show(unknown)}."
    )


def outcome(record: Dict[str, Any], chroma_db, collection: str, graph_file) -> str:
    """The partition text for a record, or UNEVALUATED. Never raises."""
    try:
        _chunks(record)  # a plan that cannot be read cannot be partitioned
        return outcome_text(*classify(record, chroma_db, collection, graph_file))
    except Exception:
        return UNEVALUATED


def worker_outcome(indexer, graph_service) -> str:
    """Worker, on a failed write while still alive: the partition of this call's planned chunks.
    Empty when nothing was planned. Never raises."""
    try:
        data_dir = _data_dir(indexer)
    except ValueError:
        return UNEVALUATED
    if data_dir is None:
        return ""
    record = record_load(data_dir)
    if record.get("chunks") == [] or "chunks" not in record:
        return ""
    graph_dir = _real_path(getattr(graph_service, "data_dir", None)) or data_dir
    return outcome(
        record,
        Path(indexer.persist_directory) / "chroma.sqlite3",
        indexer.collection_name,
        graph_dir / "graph.json",
    )
