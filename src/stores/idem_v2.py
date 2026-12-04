"""1C: durable receipts of the idempotent memory store (laneC oracle-v2 CONTRACT.md).

Every file lives under the data root, the parent of the Chroma folder (durable_ack.data_root):
  ingestion-v2/<note>.plan.json          immutable, model-free plan; written before any store effect
  ingestion-v2/<note>.complete.json      {version, key, plan_sha256}; written only after a full verification
  lifecycle-v2/<chunk>.json              lineage marker {version, original_id, state, current_ids}
  lifecycle-v2/pending.json              redo journal of the one lifecycle transaction in flight
  generations/<gen>/<sha256>.f32         raw little-endian float32 vector, named by the digest of its bytes
  generations/<gen>/<note>-<sha256>.json sidecar: generation header plus one entry per original chunk
  generations/<gen>/rollback.json        the manifest that a migration away from <gen> replaced
  active-generation.json                 the one publication point: generation, collection, spec, sidecars, hashes
(<note>, <chunk>: the hex digest after 'mi2:' / 'mc2:'.) Nothing here is deleted by cleanup, lifecycle or
migration: receipts are kept forever (owner decision, CONTRACT OPEN 3).

Judging stored state raises Uncertain naming the first authority that could not be verified. Callers hold the
lifecycle mutation lock around every call that reads or writes these files.
"""
import hashlib
import json
import math
import os
import re
import struct
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import durable_ack
from ..indexing.vector_indexer import chroma_read

VERSION = 2
STATES = ("active", "demoted", "archived", "rehydratable", "consolidated")
KV_STATES = ("archived", "rehydratable")
SPEC_FIELDS = (
    "model_id",
    "revision",
    "dimension",
    "dtype",
    "normalization",
    "truncation",
    "prompt_name",
)
REL_TOL, ABS_TOL = 1e-6, 1e-7
DEFAULT_COLLECTION = "memory_chunks"
# Row metadata the lifecycle owns. Every other key of a v2 row must equal its frozen plan metadata.
LIFECYCLE_KEYS = frozenset(
    {
        "stage",
        "score_multiplier",
        "last_accessed",
        "last_accessed_ts",
        "access_count",
        "demoted_at",
        "demoted_at_ts",
        "archived_at",
        "archived_at_ts",
        "rehydrated_at",
        "rehydrated_at_ts",
    }
)
_GENERATION = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")
# A migrated generation's collection. Not cosine: Chroma 1.3's cosine space renormalizes vectors on write, so a
# read-back differs from the sidecar by an ulp (measured: 168 of 768 components; l2 and ip are exact).
# A spec that declares unit-length vectors gets inner product, and the declaration is ENFORCED on every write
# (conform): for unit vectors ip distance 1 - a.b equals cosine distance, so ranking and the 1 - d/2 score mapping
# are unchanged. "model" is the pinned model's own Normalize layer (embedding_pipeline.DocumentEmbedder.spec).
# Any other declaration ("none", "undeclared") gets l2, a true metric for vectors of any length.
UNIT_LENGTH = frozenset({"model", "unit", "l2"})
UNIT_TOL = 1e-4  # float32 unit vectors are within ~1e-7 of length 1


def generation_hnsw(spec: Dict[str, Any]) -> Dict[str, Any]:
    space = "ip" if spec.get("normalization") in UNIT_LENGTH else "l2"
    return {
        "hnsw:space": space,
        "hnsw:construction_ef": 100,
        "hnsw:search_ef": 100,
        "hnsw:M": 16,
    }


def conform(spec: Dict[str, Any], vectors: Sequence[Sequence[float]]) -> None:
    """ValueError when a spec that declares unit-length vectors is given a vector that is not unit length."""
    if spec.get("normalization") not in UNIT_LENGTH:
        return
    for v in vectors:
        length = math.sqrt(math.fsum(x * x for x in v))
        if abs(length - 1.0) > UNIT_TOL:
            raise ValueError(
                f"embedder {spec.get('model_id')} declares unit-length vectors "
                f"({spec.get('normalization')}); one has length {length:.6f}"
            )


REPLACE_RETRY_S = 2.0
# Row metadata only the store writes: note binding and a consolidation survivor's membership (1C r3).
INTERNAL_KEYS = frozenset({"v2_note_key", "v2_chunk_id", "v2_members"})


def _current_ids(cid: str, state: Any, ids: List[str]) -> Optional[List[str]]:
    """The only current_ids a marker in this state may hold (1C r3): none in KV, itself while active or demoted,
    exactly one survivor when consolidated."""
    if state in KV_STATES:
        return []
    if state in ("active", "demoted"):
        return [cid]
    return ids if len(ids) == 1 and is_v2(ids[0]) else None


class Uncertain(RuntimeError):
    """A stored authority could not be verified; str() names it."""


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def sha256(value: Any) -> str:
    return hashlib.sha256(
        value if isinstance(value, bytes) else value.encode("utf-8")
    ).hexdigest()


def utcnow() -> datetime:
    """The clock of generated stamps (stored_at, last_accessed_ts). They are frozen into the plan once."""
    return datetime.utcnow()


def write_atomic(path: Path, data: bytes) -> None:
    """Temp file, fsync, replace: a reader sees the old bytes or the new bytes, never a torn file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        deadline = time.monotonic() + REPLACE_RETRY_S
        while (
            True
        ):  # Windows: a reader holding the target open makes replace fail briefly (as in 1B)
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if os.name != "nt" or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    finally:
        tmp.unlink(missing_ok=True)


# ------------------------------------------------------------------ identity


def _label(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)
    )


def valid_bead(value: Any) -> bool:
    """A Beads id as the contract states it: a nonempty string without whitespace or control characters."""
    return (
        isinstance(value, str)
        and bool(value)
        and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
    )


def caller_metadata(metadata: Any, default_project: Optional[str]) -> Dict[str, Any]:
    """The caller's metadata as identity sees it. ValueError for input that must not be stored.

    Keys are case-folded (differently cased keys with different values are refused); values are kept exactly.
    who defaults to "unknown"; an omitted project to the configured default, else "untagged".
    """
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be an object")
    m: Dict[str, Any] = {}
    for key, value in metadata.items():
        if not isinstance(key, str):
            raise ValueError("metadata keys must be strings")
        low = key.lower()
        if (
            low in INTERNAL_KEYS
        ):  # 1C r3 (Keel F4): row fields the store owns; a caller never sets them
            raise ValueError(f"metadata key {low!r} is reserved for the store")
        if low in m and m[low] != value:
            raise ValueError(f"conflicting metadata keys for {low!r}")
        m[low] = value
    m.setdefault("who", "unknown")
    if "project" not in m:
        m["project"] = default_project if _label(default_project) else "untagged"
    projects = m["project"] if isinstance(m["project"], list) else [m["project"]]
    if not projects or not all(_label(p) for p in projects):
        raise ValueError(
            "project must be a nonblank string or a list of them, without control characters"
        )
    m["project"] = sorted(set(projects))
    if not isinstance(m["who"], str) or not m["who"].strip():
        raise ValueError("who must be a nonblank string")
    if "when" in m and not isinstance(m["when"], str):
        raise ValueError("when must be a string")
    if "bead" in m and not valid_bead(m["bead"]):
        raise ValueError(
            "bead must be a task id without whitespace or control characters"
        )
    canonical(m)  # ValueError for values that have no exact JSON form
    return m


def project_labels(stored: Any) -> List[Any]:
    """A stored row's project labels: the decoded JSON array of a v2 row, else the legacy scalar label itself.
    Membership is exact equality with one of these labels, never substring matching."""
    if isinstance(stored, str):
        try:
            decoded = json.loads(stored)
        except ValueError:
            decoded = None
        return decoded if isinstance(decoded, list) else [stored]
    return stored if isinstance(stored, list) else [stored]


def reply_metadata(meta: Any) -> Any:
    """A stored row's metadata as a caller sees it (owner 11-29, "String if one label"): a v2 row's project, stored
    as a canonical JSON array, is returned as its one label, or as the sorted list of several. Any other row,
    a legacy scalar row included, is returned as it is. A copy: the stored row is never changed.
    """
    if (
        not isinstance(meta, dict)
        or not INTERNAL_KEYS & meta.keys()
        or not isinstance(meta.get("project"), str)
    ):
        return meta
    try:
        labels = json.loads(meta["project"])
    except ValueError:
        return meta
    if (
        not isinstance(labels, list)
        or not labels
        or not all(isinstance(p, str) for p in labels)
    ):
        return meta
    return dict(meta, project=labels[0] if len(labels) == 1 else labels)


def identity(text: str, caller: Dict[str, Any]) -> list:
    return [
        VERSION,
        sha256(text),
        caller["project"],
        caller["who"],
        caller.get("when"),
        caller.get("bead"),
    ]


def note_key(ident: list) -> str:
    return "mi2:" + sha256(canonical(ident))


def chunk_ids(ident: list, parts: Sequence[str]) -> List[str]:
    return [
        "mc2:" + sha256(canonical(ident + [i, len(parts), part]))
        for i, part in enumerate(parts)
    ]


# ------------------------------------------------------------------ vectors


def vector_problem(values: Sequence[float]) -> Optional[str]:
    """Why a vector cannot be a stored embedding, or None. All-zero vectors are refused (Opus r3 N2)."""
    if not values:
        return "empty vector"
    if not all(math.isfinite(x) for x in values):
        return "non-finite vector component"
    if not any(values):
        return "all-zero vector"
    return None


def float32(values: Sequence[float]) -> List[float]:
    try:
        return list(
            struct.unpack(f"<{len(values)}f", struct.pack(f"<{len(values)}f", *values))
        )
    except (OverflowError, struct.error) as e:
        raise ValueError(f"vector is not representable as float32: {e}") from None


def as_vectors(raw: Any, count: int) -> List[List[float]]:
    """An embedder's output as float32-exact lists. ValueError for a missing, ragged or unusable vector."""
    rows = raw.tolist() if hasattr(raw, "tolist") else list(raw)
    vectors = [
        float32([float(x) for x in (r.tolist() if hasattr(r, "tolist") else r)])
        for r in rows
    ]
    if len(vectors) != count or len({len(v) for v in vectors}) > 1:
        raise ValueError(
            f"embedder returned {len(vectors)} vectors of widths {sorted({len(v) for v in vectors})} "
            f"for {count} texts"
        )
    for v in vectors:
        problem = vector_problem(v)
        if problem:
            raise ValueError(f"embedder returned an unusable vector: {problem}")
    return vectors


def same_vector(a: Sequence[float], b: Sequence[float]) -> bool:
    return len(a) == len(b) and all(
        math.isclose(x, y, rel_tol=REL_TOL, abs_tol=ABS_TOL) for x, y in zip(a, b)
    )


def embedder_spec(embedder: Any, width: int) -> Dict[str, Any]:
    """The generation header for an embedder's vectors. An embedder that declares no spec is recorded as
    "undeclared" (only its width is known); a declared spec must describe the vectors it returned.
    """
    declared = getattr(embedder, "spec", None)
    if not isinstance(declared, dict):
        return {
            "model_id": "undeclared",
            "revision": "undeclared",
            "dimension": width,
            "dtype": "float32-le",
            "normalization": "undeclared",
            "truncation": "undeclared",
            "prompt_name": "undeclared",
        }
    spec = {k: declared.get(k) for k in SPEC_FIELDS}
    dim = spec["dimension"]
    if (
        spec["dtype"] != "float32-le"
        or not isinstance(dim, int)
        or isinstance(dim, bool)
        or dim != width
        or not all(isinstance(spec[k], str) for k in SPEC_FIELDS if k != "dimension")
    ):
        raise ValueError(
            f"embedder spec {spec} does not describe its {width}-wide float32 vectors"
        )
    return spec


def collection_for(generation: str) -> str:
    return (
        DEFAULT_COLLECTION
        if generation == "g1"
        else f"{DEFAULT_COLLECTION}_{generation}"
    )


def is_v2(chunk_id: Any) -> bool:
    """A row written by the idempotent store (its id is a planned chunk id)."""
    return isinstance(chunk_id, str) and chunk_id.startswith("mc2:")


def marker(cid: str, state: str, current: List[str]) -> Dict[str, Any]:
    return {
        "version": VERSION,
        "original_id": cid,
        "state": state,
        "current_ids": list(current),
    }


class IdemStore:
    """The receipt files of one data root, plus the authority reads and the lifecycle redo journal."""

    def __init__(self, indexer: Any, kv_store: Any = None) -> None:
        root = durable_ack.data_root(
            indexer
        )  # ValueError when the environment names another data directory
        if root is None:
            raise ValueError("durable receipts need a vector store in a real directory")
        self.indexer, self.kv, self.data = indexer, kv_store, root
        self.manifest_path = root / "active-generation.json"
        self.journal_path = root / "lifecycle-v2" / "pending.json"

    @classmethod
    def for_indexer(cls, indexer: Any, kv_store: Any = None) -> Optional["IdemStore"]:
        """None for a test double without a real directory."""
        return (
            cls(indexer, kv_store)
            if durable_ack.data_root(indexer) is not None
            else None
        )

    # ---------------------------------------------------------- paths and small files
    def plan_path(self, key: str) -> Path:
        return self.data / "ingestion-v2" / f"{key[4:]}.plan.json"

    def complete_path(self, key: str) -> Path:
        return self.data / "ingestion-v2" / f"{key[4:]}.complete.json"

    def marker_path(self, cid: str) -> Path:
        return self.data / "lifecycle-v2" / f"{cid[4:]}.json"

    def _inside(self, rel: Any, folder: str) -> Path:
        path = (self.data / str(rel)).resolve()
        if not isinstance(rel, str) or not path.is_relative_to(
            (self.data / folder).resolve()
        ):
            raise Uncertain(f"receipt path {rel!r} escapes {folder}/")
        return path

    def _read_json(self, path: Path, what: str) -> Tuple[Any, bytes]:
        try:
            raw = path.read_bytes()
            return json.loads(raw), raw
        except (OSError, ValueError) as e:
            raise Uncertain(f"{what} unreadable: {e}") from None

    def plan(
        self, key: str, ident: list
    ) -> Tuple[Optional[Dict[str, Any]], Optional[bytes]]:
        """(plan, its exact bytes), or (None, None) when this identity has never been planned."""
        path = self.plan_path(key)
        if not path.exists():
            return None, None
        plan, raw = self._read_json(path, "plan receipt")
        chunks = plan.get("chunks") if isinstance(plan, dict) else None
        if (
            not isinstance(chunks, list)
            or not chunks
            or plan.get("version") != VERSION
            or plan.get("key") != key
            or plan.get("identity") != ident
            or plan.get("event_id") != "ie2:" + key[4:]
            or not isinstance(plan.get("caller"), dict)
            or not all(
                isinstance(c, dict) and {"id", "text", "metadata", "graph"} <= set(c)
                for c in chunks
            )
        ):
            raise Uncertain("plan receipt does not match this identity")
        return plan, raw

    def completed(self, key: str, plan_bytes: bytes) -> bool:
        path = self.complete_path(key)
        if not path.exists():
            return False
        value, _ = self._read_json(path, "completion receipt")
        if value != {"version": VERSION, "key": key, "plan_sha256": sha256(plan_bytes)}:
            raise Uncertain("completion receipt is not bound to the plan")
        return True

    def marker(self, cid: str) -> Optional[Dict[str, Any]]:
        path = self.marker_path(cid)
        if not path.exists():
            return None
        value, _ = self._read_json(path, f"lineage marker of {cid}")
        if (
            not isinstance(value, dict)
            or value.get("version") != VERSION
            or value.get("original_id") != cid
            or value.get("state") not in STATES
            or not isinstance(value.get("current_ids"), list)
            or not all(isinstance(i, str) for i in value["current_ids"])
            or (
                "via" in value
                and (value["state"] not in KV_STATES or not is_v2(value["via"]))
            )
            or value["current_ids"]
            != _current_ids(cid, value["state"], value["current_ids"])
        ):
            raise Uncertain(f"lineage marker of {cid} is malformed")
        return value

    @staticmethod
    def held_key(cid: str, mark: Dict[str, Any]) -> str:
        """The KV key of an archived/rehydratable original: its own, or its consolidation survivor's ('via')."""
        return f"{mark['state']}:{mark.get('via', cid)}"

    def plan_lists(self, key: str, cid: str) -> bool:
        """True when note key's plan receipt exists and plans chunk cid (the authority for v2 membership)."""
        path = (
            self.plan_path(key)
            if isinstance(key, str) and key.startswith("mi2:")
            else None
        )
        if path is None or not path.exists():
            return False
        plan, _ = self._read_json(path, "plan receipt")
        return (
            isinstance(plan, dict)
            and plan.get("key") == key
            and any(
                isinstance(c, dict) and c.get("id") == cid
                for c in plan.get("chunks") or []
            )
        )

    def kv_json(self, key: str) -> Optional[Dict[str, Any]]:
        """A v2 KV representation, None when absent. A failed read raises (never reads as absent)."""
        found, value = self.kv.lookup(key)
        if not found:
            return None
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            raise Uncertain(f"KV representation {key} is not JSON") from None
        if not isinstance(parsed, dict) or not isinstance(parsed.get("text"), str):
            raise Uncertain(f"KV representation {key} has no text")
        return parsed

    # ---------------------------------------------------------- generation manifest
    def manifest(self) -> Optional[Dict[str, Any]]:
        if not self.manifest_path.exists():
            return None
        m, _ = self._read_json(self.manifest_path, "active-generation.json")
        if (
            not isinstance(m, dict)
            or not _GENERATION.match(str(m.get("generation")))
            or not isinstance(m.get("spec"), dict)
            or not isinstance(m.get("sidecars"), dict)
            or not isinstance(m.get("hashes"), dict)
            or not isinstance(m.get("collection"), str)
        ):
            raise Uncertain("active-generation.json is malformed")
        return m

    def bind(self) -> Optional[Dict[str, Any]]:
        """Select the active generation's collection on the shared indexer. The manifest is the only selector."""
        m = self.manifest()
        if m is not None and self.indexer.collection.name != m["collection"]:
            self.indexer.use_collection(m["collection"])
        return m

    def new_manifest(self, spec: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "generation": "g1",
            "collection": self.indexer.collection.name,
            "spec": spec,
            "sidecars": {},
            "hashes": {},
        }

    def publish(self, m: Dict[str, Any]) -> None:
        """Record the generation and model on the selected collection, then replace the manifest atomically."""
        col = self.indexer.collection
        if col.name != m["collection"]:
            raise Uncertain(
                f"collection {col.name} is selected, the manifest names {m['collection']}"
            )
        meta = dict(col.metadata or {})
        record = {
            "generation": m["generation"],
            "embedding_model": m["spec"]["model_id"],
            "embedding_revision": m["spec"]["revision"],
            "embedding_dim": m["spec"]["dimension"],
        }
        other = {
            k: meta[k]
            for k in record
            if k != "generation" and meta.get(k) not in (None, record[k])
        }
        if (
            other
        ):  # 1A: never write vectors into a collection recorded for another model
            raise Uncertain(
                f"collection {col.name} is recorded for {other}, not for {m['spec']['model_id']}"
            )
        if any(meta.get(k) != v for k, v in record.items()):
            keep = {
                k: v for k, v in meta.items() if not k.startswith("hnsw:")
            }  # Chroma refuses hnsw:* in modify
            col.modify(metadata={**keep, **record})
        write_atomic(self.manifest_path, canonical(m).encode("ascii"))

    # ---------------------------------------------------------- sidecars
    def write_sidecar(
        self, m: Dict[str, Any], key: str, plan_sha: str, entries: List[Dict[str, Any]]
    ) -> None:
        """Write one note's sidecar for generation m (and its raw vectors); bind it into m (not yet published)."""
        gen, out = m["generation"], []
        for e in entries:
            vector = e.get("vector")
            rel = None
            if vector is not None:
                raw = struct.pack(f"<{len(vector)}f", *vector)
                rel = f"generations/{gen}/{sha256(raw)}.f32"
                path = self.data / rel
                if not path.exists() or path.read_bytes() != raw:
                    write_atomic(path, raw)
                m["hashes"][rel] = sha256(raw)
            out.append(
                {
                    "original_id": e["original_id"],
                    "current_id": e["current_id"],
                    "text_sha256": e["text_sha256"],
                    "state": e["state"],
                    "vector": rel,
                }
            )
        payload = canonical(
            dict(m["spec"], generation=gen, plan_sha256=plan_sha, entries=out)
        ).encode("ascii")
        rel = f"generations/{gen}/{key[4:]}-{sha256(payload)}.json"
        write_atomic(self.data / rel, payload)
        old = m["sidecars"].get(key)
        if old and old != rel:
            m["hashes"].pop(
                old, None
            )  # the old file stays on disk; it is just no longer bound
        m["sidecars"][key] = rel
        m["hashes"][rel] = sha256(payload)

    def sidecar(
        self, m: Dict[str, Any], key: str, plan_bytes: bytes
    ) -> Dict[str, Dict[str, Any]]:
        """{original id: entry, with 'values' = its float32 vector or None}, verified against the manifest."""
        if (self.indexer.collection.metadata or {}).get("generation") != m[
            "generation"
        ]:
            raise Uncertain(
                "the selected collection does not record the active generation"
            )
        rel = m["sidecars"].get(key)
        if rel is None:
            raise Uncertain("no sidecar for this note in the active generation")
        try:
            raw = self._inside(rel, "generations").read_bytes()
        except OSError as e:
            raise Uncertain(f"sidecar unreadable: {e}") from None
        if sha256(raw) != m["hashes"].get(rel):
            raise Uncertain("sidecar digest differs from the active manifest")
        try:
            s = json.loads(raw)
        except ValueError:
            raise Uncertain("sidecar is not JSON") from None
        if s.get("generation") != m["generation"] or s.get("plan_sha256") != sha256(
            plan_bytes
        ):
            raise Uncertain("sidecar is bound to another generation or plan")
        if (
            any(canonical(s.get(k)) != canonical(m["spec"].get(k)) for k in SPEC_FIELDS)
            or s.get("dtype") != "float32-le"
        ):
            raise Uncertain(
                "sidecar model configuration differs from the active generation"
            )
        dim, entries = s["dimension"], {}
        for e in s.get("entries", []):
            values = None
            if e.get("vector") is not None:
                try:
                    vraw = self._inside(e["vector"], "generations").read_bytes()
                except OSError as err:
                    raise Uncertain(f"sidecar vector unreadable: {err}") from None
                if sha256(vraw) != m["hashes"].get(e["vector"]) or len(vraw) != dim * 4:
                    raise Uncertain("sidecar vector differs from its manifest binding")
                values = list(struct.unpack(f"<{dim}f", vraw))
                problem = vector_problem(values)
                if problem:
                    raise Uncertain(
                        f"sidecar vector of {e.get('original_id')} is unusable: {problem}"
                    )
            entries[e.get("original_id")] = dict(e, values=values)
        return entries

    # ---------------------------------------------------------- vector rows (two authorities)
    def rows(
        self, ids: Sequence[str], note_key: Optional[str] = None, vectors: bool = True
    ) -> Dict[str, Dict[str, Any]]:
        """The present rows among ids, plus every row carrying note_key, read from BOTH authorities: Chroma's
        API (document, metadata, embedding) and its SQL metadata segment (durable_ack.read_rows). They must agree.
        vectors=False reads no embedding ("embedding" is None): Chroma flake lane, a read that does not need one.
        """
        got: Dict[str, Dict[str, Any]] = {}
        include = (
            ["documents", "metadatas", "embeddings"]
            if vectors
            else ["documents", "metadatas"]
        )
        batches = []
        if ids:
            batches.append(
                chroma_read(
                    self.indexer, lambda c: c.get(ids=list(ids), include=include)
                )
            )
        if note_key:
            batches.append(
                chroma_read(
                    self.indexer,
                    lambda c: c.get(where={"v2_note_key": note_key}, include=include),
                )
            )
        for b in batches:
            embs = b.get("embeddings") if vectors else None
            embs = [None] * len(b["ids"]) if embs is None else embs
            for cid, text, meta, vec in zip(
                b["ids"], b["documents"], b["metadatas"], embs
            ):
                got[cid] = {
                    "text": text,
                    "metadata": dict(meta or {}),
                    "embedding": None if vec is None else [float(x) for x in vec],
                }
        sql, stale = durable_ack.read_rows(
            Path(self.indexer.persist_directory) / "chroma.sqlite3",
            self.indexer.collection_name,
            sorted(set(ids) | set(got)),
        )
        if stale:
            raise Uncertain(f"vector SQL authority is stale: {stale}")
        if set(sql) != set(got):
            raise Uncertain(
                "vector API and SQL metadata segment disagree on which rows exist"
            )
        for cid, row in got.items():
            if durable_ack.digest(sql[cid]) != durable_ack.digest(
                dict(row["metadata"], **{"chroma:document": row["text"]})
            ):
                raise Uncertain(
                    f"vector API and SQL metadata segment disagree on row {cid}"
                )
        return got

    def all_rows(self) -> Dict[str, Dict[str, Any]]:
        """Every row's text and metadata, no embeddings: the migration re-embeds every row and never reads an old
        vector (Chroma flake lane)."""
        # ponytail: one full read; page it if collections outgrow RAM.
        return self.rows(self.indexer.collection.get(include=[])["ids"], vectors=False)

    # ---------------------------------------------------------- sidecar refresh
    def _entries(
        self,
        plan: Dict[str, Any],
        markers: Dict[str, Optional[Dict[str, Any]]],
        rows: Dict[str, Dict[str, Any]],
        old: Dict[str, Dict[str, Any]],
        vectors: Optional[Dict[str, List[float]]],
    ) -> List[Dict[str, Any]]:
        out = []
        for c in plan["chunks"]:
            cid, mark = c["id"], markers.get(c["id"])
            state = mark["state"] if mark else "active"
            current = (mark["current_ids"] or [cid])[0] if mark else cid
            if state in KV_STATES:
                held = self.kv_json(self.held_key(cid, mark))
                text = held["text"] if held else c["text"]
                out.append(
                    dict(
                        original_id=cid,
                        current_id=cid,
                        text_sha256=sha256(text),
                        state=state,
                        vector=None,
                    )
                )
            elif current in rows:
                row = rows[current]
                vector = vectors[current] if vectors is not None else row["embedding"]
                out.append(
                    dict(
                        original_id=cid,
                        current_id=current,
                        text_sha256=sha256(row["text"]),
                        state=state,
                        vector=vector,
                    )
                )
            elif (
                vectors is None and cid in old
            ):  # same generation: a planned, unwritten chunk keeps its frozen vector
                e = old[cid]
                out.append(
                    dict(
                        original_id=cid,
                        current_id=e["current_id"],
                        text_sha256=e["text_sha256"],
                        state=e["state"],
                        vector=e["values"],
                    )
                )
            else:
                out.append(
                    dict(
                        original_id=cid,
                        current_id=cid,
                        text_sha256=sha256(c["text"]),
                        state="unmaterialized",
                        vector=None,
                    )
                )
        return out

    def refresh(
        self,
        m: Dict[str, Any],
        keys: Sequence[str],
        vectors: Optional[Dict[str, List[float]]] = None,
    ) -> None:
        """Rewrite the sidecars of these notes in generation m from the current stores (m is changed, not published).
        vectors: a migration's new vectors by row id; None keeps the stored row vectors.
        """
        for key in keys:
            path = self.plan_path(key)
            if not path.exists():
                continue  # a row naming a note whose plan was never written (e.g. a foreign duplicate)
            plan, raw = self._read_json(path, "plan receipt")
            ids = [c["id"] for c in plan["chunks"]]
            markers = {cid: self.marker(cid) for cid in ids}
            current = {
                (mk["current_ids"] or [cid])[0] if mk else cid
                for cid, mk in markers.items()
            }
            rows = self.rows(sorted(current))
            old = {}
            if vectors is None and key in m["sidecars"]:
                try:
                    old = self.sidecar(m, key, raw)
                except Uncertain:
                    old = {}
            self.write_sidecar(
                m, key, sha256(raw), self._entries(plan, markers, rows, old, vectors)
            )

    def plan_keys(self) -> List[str]:
        return sorted(
            "mi2:" + p.name[: -len(".plan.json")]
            for p in (self.data / "ingestion-v2").glob("*.plan.json")
        )

    # ---------------------------------------------------------- lifecycle redo journal
    def transact(self, tx: Dict[str, Any], checkpoint: Callable[[str], None]) -> None:
        """Apply one lifecycle transaction through the durable redo journal.

        tx: {operation, rows: {id: {text, metadata, embedding} | None}, kv: {key: value | None},
             markers: {original id: marker}, notes: [note keys whose sidecars change]}.
        The journal is written first; re-applying it is idempotent, so a restart finishes it (recover). It is
        bound to the generation and collection it was written for, and is replayed only into those.
        """
        self.recover(checkpoint)
        m = self.manifest()
        tx = dict(
            tx,
            generation=m["generation"] if m else None,
            collection=self.indexer.collection.name,
        )
        write_atomic(self.journal_path, canonical(tx).encode("ascii"))
        checkpoint(tx["operation"] + ":journal")
        self._apply(tx, checkpoint)

    def recover(self, checkpoint: Callable[[str], None]) -> bool:
        """Finish a transaction a killed process left in the journal. True when one was finished. Raises
        Uncertain (the journal stays) when it cannot be read or belongs to another generation or collection:
        callers must then refuse to operate, never continue around it."""
        if not self.journal_path.exists():
            return False
        tx, _ = self._read_json(self.journal_path, "lifecycle journal")
        m = self.manifest()
        active = m["generation"] if m else None
        if (
            not isinstance(tx, dict)
            or tx.get("generation") != active
            or tx.get("collection") != self.indexer.collection.name
        ):
            raise Uncertain(
                f"lifecycle journal of generation {tx.get('generation') if isinstance(tx, dict) else None} "
                f"cannot be replayed into the active generation {active}; it is kept, nothing is done"
            )
        self._apply(tx, checkpoint)
        return True

    def _apply(self, tx: Dict[str, Any], checkpoint: Callable[[str], None]) -> None:
        op = tx["operation"]
        for cid, row in tx[
            "rows"
        ].items():  # the indexer's handle at each write: a reset in this section reopened it
            if row is None:
                self.indexer.collection.delete(ids=[cid])
                problem = durable_ack.absent_problem(self.indexer, [cid])
            else:
                self.indexer.collection.upsert(
                    ids=[cid],
                    documents=[row["text"]],
                    metadatas=[row["metadata"]],
                    embeddings=[row["embedding"]],
                )
                problem = durable_ack.rows_problem(
                    self.indexer, [cid], [row["text"]], [row["metadata"]]
                )[0]
            if problem:
                raise Uncertain(problem)
        checkpoint(op + ":vector")
        for key, value in tx["kv"].items():
            if value is None:
                self.kv.delete(key)
            else:
                self.kv.set(key, value)
            problem = durable_ack.kv_problem(self.kv, key, value)
            if problem:
                raise Uncertain(problem)
        checkpoint(op + ":kv")
        for cid, mark in tx["markers"].items():
            write_atomic(self.marker_path(cid), canonical(mark).encode("ascii"))
        checkpoint(op + ":lineage")
        m = self.manifest()
        if m is not None and tx.get("notes"):
            self.refresh(m, tx["notes"])
            self.publish(m)
        checkpoint(op + ":sidecar")
        self.journal_path.unlink()

    # ---------------------------------------------------------- generation migration
    def migrate(
        self,
        generation: str,
        embedder: Any,
        checkpoint: Callable[[str], None],
        adopt: Callable[[Any], None],
        batch: int = 64,
    ) -> Dict[str, Any]:
        """Re-embed every row into the generation's own collection, bind new sidecars, then publish atomically.

        Order (CONTRACT generation sidecars): collection built -> sidecars written -> manifest replaced. A killed
        migration leaves the old manifest active (staging files may remain); running it again resumes it.
        """
        if not _GENERATION.match(str(generation)):
            raise ValueError(
                f"generation {generation!r} must be 1-32 letters, digits, '_' or '-'"
            )
        old = self.bind()
        if old is None:
            old = self.legacy_manifest()
        if (
            self.journal_path.exists()
        ):  # its vectors belong to the old generation (callers settle it first)
            raise Uncertain(
                "a lifecycle transaction is pending in the journal; settle it before migrating"
            )
        rows, name = self.all_rows(), collection_for(generation)
        texts, ids = [rows[i]["text"] for i in sorted(rows)], sorted(rows)
        vectors: Dict[str, List[float]] = {}
        spec = None
        for start in range(0, len(ids), batch):
            part = as_vectors(
                embedder.encode(texts[start : start + batch]),
                len(ids[start : start + batch]),
            )
            vectors.update(zip(ids[start : start + batch], part))
        width = (
            len(next(iter(vectors.values())))
            if vectors
            else int(getattr(embedder, "spec", {}).get("dimension", 0))
        )
        spec = embedder_spec(embedder, width)
        conform(spec, vectors.values())
        if old["generation"] == generation and old["spec"] != spec:
            raise Uncertain(
                f"generation {generation} is already published with another configuration"
            )
        previous = self.indexer.collection_name
        self.indexer.use_collection(
            name, metadata=dict(generation_hnsw(spec), generation=generation)
        )
        target = (
            self.indexer.collection
        )  # no read runs while it is used: no reset can stop its backend
        self.indexer.use_collection(previous)  # stay on the old one until publication
        for cid in ids:
            target.upsert(
                ids=[cid],
                documents=[rows[cid]["text"]],
                metadatas=[rows[cid]["metadata"]],
                embeddings=[vectors[cid]],
            )
        checkpoint("migration:collection")
        new = {
            "generation": generation,
            "collection": name,
            "spec": spec,
            "sidecars": {},
            "hashes": {},
        }
        keys = self.plan_keys()
        self._migrated_sidecars(new, keys, rows, vectors)
        checkpoint("migration:sidecars")
        if old["generation"] != generation:
            write_atomic(
                self.data / "generations" / old["generation"] / "rollback.json",
                canonical(old).encode("ascii"),
            )
        # by name, not the target handle: a read in this thread since the upserts may have reset the connection
        self.indexer.use_collection(name)
        self.publish(new)
        adopt(embedder)
        checkpoint("migration:published")
        return {
            "success": True,
            "generation": generation,
            "collection": name,
            "rows": len(ids),
            "notes": len(keys),
        }

    def legacy_manifest(self) -> Dict[str, Any]:
        """The source generation of a store no v2 write has published (the pre-1C worker's live store, Phase 2):
        its one collection is g1, recorded as "undeclared" with the width of its stored vectors. It is never
        published; a migration away from it keeps it as g1's rollback record. Rolling back means running the old
        runtime, which reads that collection and ignores the manifest."""
        col = self.indexer.collection
        if col.name != DEFAULT_COLLECTION:
            raise Uncertain(
                f"no published generation, and the selected collection {col.name} is not the legacy "
                f"{DEFAULT_COLLECTION}"
            )
        # P2 r2 (Assayer L3): any v2 file (plan, completion receipt, lineage marker, journal) means a damaged v2
        # store, never a legacy one
        if any(
            p.is_file()
            for d in ("ingestion-v2", "lifecycle-v2")
            for p in (self.data / d).rglob("*")
        ):
            raise Uncertain(
                "plan receipts or lifecycle files exist but no generation is published; not treating "
                "the store as legacy"
            )
        # Chroma flake lane: the width is Chroma's own record, not a vector read (an embeddings read can fail with
        # "Nothing found on disk" on chromadb 1.3.0); an empty legacy collection has width 0, as before
        try:
            width = durable_ack.collection_dimension(
                Path(self.indexer.persist_directory) / "chroma.sqlite3", col.name
            )
        except ValueError as e:
            raise Uncertain(f"legacy collection {col.name}: {e}") from None
        if width is None:
            if col.count():
                raise Uncertain(
                    f"legacy collection {col.name} has rows but no recorded vector width"
                )
            width = 0
        return {
            "generation": "g1",
            "collection": col.name,
            "spec": embedder_spec(None, width),
            "sidecars": {},
            "hashes": {},
        }

    def _migrated_sidecars(
        self,
        m: Dict[str, Any],
        keys: Sequence[str],
        rows: Dict[str, Dict[str, Any]],
        vectors: Dict[str, List[float]],
    ) -> None:
        for key in keys:
            plan, raw = self._read_json(self.plan_path(key), "plan receipt")
            markers = {c["id"]: self.marker(c["id"]) for c in plan["chunks"]}
            self.write_sidecar(
                m, key, sha256(raw), self._entries(plan, markers, rows, {}, vectors)
            )
