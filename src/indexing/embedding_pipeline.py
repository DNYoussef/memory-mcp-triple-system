"""
Embedding pipeline: ONE pinned model per worker process (laneC plan step 1A).

The pin is part of the release, not a setting: google/embeddinggemma-2 at one commit, float32, on CUDA, loaded
from the local Hugging Face cache only (no network). Config may restate the pin; any other model id, revision or
device is refused with a named error. Every consumer gets the same instance from get_embedder().

Batch size 1 by default: a vector then depends only on its text and prompt, so every path returns the
identical vector (measured: the same text inside a padded batch drifts by up to 8.9e-8).

Prompts (from the model's config_sentence_transformers.json): QUERY for search queries, DOCUMENT for anything
stored or compared as a document. Every encode names its prompt.

Provenance: every vector this pipeline returns is remembered (digest of its float32 bytes -> prompt). The vector
store refuses to write a vector this process did not produce, one made with another prompt, one of another width,
or onto a collection recorded for another model (see check_vectors, record).
"""

import hashlib
import os
import sys
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

import numpy as np
from loguru import logger

PIN_MODEL = "google/embeddinggemma-2"
PIN_REVISION = "f9972ac22e696a105c482202646979e33e4b5a1e"
QUERY = "SearchQuery"
DOCUMENT = "Document"
PROMPTS = (QUERY, DOCUMENT)
# Similarity lines calibrated for THIS model (laneC/work/p1a/calib_1a.py -> calib-1a.json): the gemma value at
# the quantile where the MiniLM line sat on fixed pairs from the judged backup corpus. Old MiniLM value after "was".
CONSOLIDATION_THRESHOLD = (
    0.973  # was 0.95; distinct-pair merge rate 6.9e-6 kept, planted near-dups 299/300
)
DEDUP_THRESHOLD = 0.973  # was 0.95; same pairs and rule as consolidation
CHUNK_BOUNDARY_THRESHOLD = (
    0.807  # was 0.5; adjacent-sentence boundary rate 0.950 kept (3000 pairs)
)
ENTITY_LINK_THRESHOLD = (
    0.929  # was 0.85; entity-name pair link rate 1.6e-4 kept (1500 names)
)

# ponytail: bounded provenance ledger; a caller that encodes more than this before writing gets a refusal
ISSUED_CAP = 65536

# The worker never contacts the Hugging Face Hub: models load from the local cache only. local_files_only
# alone is not enough (huggingface_hub 2.x also fetches an agent registry unless offline), so offline mode
# is forced here, before huggingface_hub reads its constants, and flipped if it was imported already.
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
if "huggingface_hub.constants" in sys.modules:
    sys.modules["huggingface_hub.constants"].HF_HUB_OFFLINE = True


class EmbeddingContractError(RuntimeError):
    """Base of every refusal raised by the pinned-embedder contract."""


class EmbedderAlreadyLoadedError(EmbeddingContractError):
    """A second model instance was requested in a process that already holds one."""


class EmbeddingModelMismatchError(EmbeddingContractError):
    """Model id, revision or mode differs from the pin, or the pinned model is not in the local cache."""


class EmbeddingDeviceError(EmbeddingContractError):
    """The model would not run in float32 on CUDA (no CPU fallback)."""


class EmbeddingDimensionError(EmbeddingContractError):
    """A vector's width differs from the loaded model's dimension, or it is not finite."""


class EmbeddingProvenanceError(EmbeddingContractError):
    """A vector was not produced by the pinned model in this process, or with another prompt."""


class CollectionModelMismatchError(EmbeddingContractError):
    """A collection is recorded for another model, or holds vectors with no record."""


class WeightLoadLockTimeoutError(RuntimeError):
    """Another process held the machine-wide weight-load lock for longer than the wait allows."""


# One model weight load at a time on this machine, across every worker process: two loads at once failed
# with a HOST memory allocation error (laneC PHASE0-RESULTS run 1). An OS lock on one byte of a file; the OS
# drops it when the holder closes the file, also when the holder's process dies.
def _machine_lock_path() -> str:
    """One lock file per machine, whatever TEMP a process has. Windows: the common application data folder
    (%ProgramData%), read from the shell API rather than the environment. Elsewhere: /tmp, not TMPDIR.
    ponytail: one user per machine; a second account cannot open a lock file the first one created.
    """
    if os.name == "nt":
        import ctypes

        buf = ctypes.create_unicode_buffer(260)
        if (
            ctypes.windll.shell32.SHGetFolderPathW(None, 0x23, None, 0, buf) != 0
        ):  # CSIDL_COMMON_APPDATA
            raise OSError(
                "cannot resolve the common application data folder for the weight-load lock"
            )
        return os.path.join(buf.value, "memory-mcp", "weight-load.lock")
    return "/tmp/memory-mcp-weight-load.lock"


WEIGHT_LOCK_PATH = _machine_lock_path()
WEIGHT_LOCK_TIMEOUT_S = 900.0


def _try_lock(f) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(f) -> None:
    if os.name == "nt":
        import msvcrt

        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


@contextmanager
def weight_load_lock():
    """Hold the machine-wide weight-load lock; wait for it up to WEIGHT_LOCK_TIMEOUT_S, then refuse."""
    os.makedirs(os.path.dirname(WEIGHT_LOCK_PATH), exist_ok=True)
    with open(WEIGHT_LOCK_PATH, "a+b") as f:
        deadline = time.monotonic() + WEIGHT_LOCK_TIMEOUT_S
        waited = False
        while not _try_lock(f):
            if time.monotonic() >= deadline:
                raise WeightLoadLockTimeoutError(
                    f"another process held {WEIGHT_LOCK_PATH} for {WEIGHT_LOCK_TIMEOUT_S:.0f} s; no weights loaded"
                )
            if not waited:
                logger.info(
                    f"Waiting for the weight-load lock {WEIGHT_LOCK_PATH} (another process is loading)"
                )
                waited = True
            time.sleep(0.25)
        try:
            yield
        finally:
            _unlock(f)


def _digest(vector) -> bytes:
    return hashlib.sha1(
        np.ascontiguousarray(vector, dtype=np.float32).tobytes()
    ).digest()


class EmbeddingPipeline:
    """The pinned sentence-transformers model. Construct it through get_embedder()."""

    _claimed = False
    _claim_lock = threading.Lock()

    def __init__(
        self,
        model_name: str = PIN_MODEL,
        revision: str = PIN_REVISION,
        device: str = "cuda",
        batch_size: int = 1,
        max_seq_length: int = 2048,
        cache_folder: Optional[str] = None,
    ):
        if os.environ.get("EMBEDDING_MODE", "local") != "local":
            raise EmbeddingModelMismatchError(
                "EMBEDDING_MODE must be 'local': the worker runs one pinned local model, no API embedder"
            )
        if model_name != PIN_MODEL or revision != PIN_REVISION:
            raise EmbeddingModelMismatchError(
                f"embedding model {model_name}@{revision} is not the pin {PIN_MODEL}@{PIN_REVISION}"
            )
        if device != "cuda":
            raise EmbeddingDeviceError(
                f"embedding device {device!r} refused: the pinned model runs on cuda only"
            )
        if not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError("batch_size must be a positive integer")
        if not isinstance(max_seq_length, int) or max_seq_length <= 0:
            raise ValueError("max_seq_length must be a positive integer")
        with EmbeddingPipeline._claim_lock:
            if EmbeddingPipeline._claimed:
                raise EmbedderAlreadyLoadedError(
                    "this process already holds the embedding model; use get_embedder()"
                )
            EmbeddingPipeline._claimed = True
        try:
            with weight_load_lock():
                self._load(model_name, revision, cache_folder)
        except BaseException:
            EmbeddingPipeline._claimed = False
            raise
        # The tokenizer has no length limit; cap it so one long text cannot exhaust GPU memory.
        self.model.max_seq_length = max_seq_length
        self.model_name = model_name
        self.revision = revision
        self.batch_size = batch_size
        self.max_seq_length = max_seq_length
        self._issued: "OrderedDict[bytes, str]" = OrderedDict()
        self._issued_lock = threading.Lock()
        logger.info(
            f"Embedding model {model_name}@{revision[:12]} on cuda float32, dim={self.embedding_dim}"
        )

    def _load(
        self, model_name: str, revision: str, cache_folder: Optional[str]
    ) -> None:
        import torch
        from sentence_transformers import SentenceTransformer

        if not torch.cuda.is_available():
            raise EmbeddingDeviceError(
                "CUDA is not available; the pinned model has no CPU fallback"
            )
        try:
            self.model = SentenceTransformer(
                model_name,
                revision=revision,
                device="cuda",
                local_files_only=True,
                cache_folder=cache_folder,
                model_kwargs={"torch_dtype": torch.float32},
            )
        except OSError as e:
            raise EmbeddingModelMismatchError(
                f"pinned model {model_name}@{revision} could not be loaded from the local cache: {e}"
            ) from e
        param = next(self.model.parameters())
        if param.device.type != "cuda" or param.dtype != torch.float32:
            raise EmbeddingDeviceError(
                f"model loaded on {param.device} as {param.dtype}, need cuda float32"
            )
        missing = [p for p in PROMPTS if p not in (self.model.prompts or {})]
        if missing:
            raise EmbeddingModelMismatchError(f"model has no prompt(s) {missing}")
        self.embedding_dim = int(self.model.get_sentence_embedding_dimension())

    def record(self) -> Dict[str, Any]:
        """What a collection built by this model must carry in its metadata."""
        return {
            "embedding_model": self.model_name,
            "embedding_revision": self.revision,
            "embedding_dim": self.embedding_dim,
        }

    def encode(self, texts: List[str], *, prompt_name: str) -> np.ndarray:
        """Embed texts with the named prompt; float32, one row per text (the model's own Normalize layer
        makes them unit length; normalizing again would move the vector by about 3e-8).
        """
        if prompt_name not in PROMPTS:
            raise ValueError(
                f"prompt_name must be one of {PROMPTS}, got {prompt_name!r}"
            )
        if len(texts) == 0:
            raise ValueError("Cannot encode empty list")
        if not all(isinstance(t, str) and len(t) > 0 for t in texts):
            raise ValueError("Texts cannot be empty")
        vectors = self.model.encode(
            list(texts),
            prompt_name=prompt_name,
            batch_size=self.batch_size,
            convert_to_numpy=True,
            show_progress_bar=False,
        ).astype(np.float32)
        if (
            vectors.shape != (len(texts), self.embedding_dim)
            or not np.isfinite(vectors).all()
        ):
            raise EmbeddingDimensionError(
                f"model returned {vectors.shape} or non-finite values"
            )
        with self._issued_lock:
            for v in vectors:
                key = _digest(v)
                self._issued[key] = prompt_name
                self._issued.move_to_end(key)
            while len(self._issued) > ISSUED_CAP:
                self._issued.popitem(last=False)
        return vectors

    def encode_batch(self, texts: List[str], *, prompt_name: str) -> np.ndarray:
        """Batch alias for encode."""
        return self.encode(texts, prompt_name=prompt_name)

    def encode_single(self, text: str, *, prompt_name: str) -> np.ndarray:
        """Embed one text; the same call as encode([text])."""
        if not isinstance(text, str) or len(text) == 0:
            raise ValueError("Text cannot be empty")
        return self.encode([text], prompt_name=prompt_name)[0]

    def issued_prompt(self, vector) -> Optional[str]:
        with self._issued_lock:
            return self._issued.get(_digest(vector))


_shared: Optional[EmbeddingPipeline] = None
_shared_lock = threading.Lock()


def _settings(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    emb = (config or {}).get("embeddings", {}) or {}
    return {
        "model_name": emb.get("model", PIN_MODEL),
        "revision": emb.get("revision", PIN_REVISION),
        "device": emb.get("device", "cuda"),
        "batch_size": emb.get("batch_size", 1),
        "max_seq_length": emb.get("max_seq_length", 2048),
        "cache_folder": os.environ.get("MEMORY_MCP_HF_CACHE") or emb.get("cache_dir"),
    }


def get_embedder(config: Optional[Dict[str, Any]] = None) -> EmbeddingPipeline:
    """The process's one embedding model, loaded on first use. A config that disagrees with it is refused."""
    global _shared
    want = _settings(config)
    with _shared_lock:
        if _shared is None:
            _shared = EmbeddingPipeline(**want)
            return _shared
    if config is not None:
        have = {
            "model_name": _shared.model_name,
            "revision": _shared.revision,
            "device": "cuda",
            "batch_size": _shared.batch_size,
            "max_seq_length": _shared.max_seq_length,
        }
        diff = {k: (want[k], v) for k, v in have.items() if want[k] != v}
        if diff:
            raise EmbeddingModelMismatchError(
                f"config disagrees with the loaded embedder: {diff}"
            )
    return _shared


class DocumentEmbedder:
    """1C: the pinned model as the idempotent store's document embedder (oracle-v2 CONTRACT, generation sidecars).

    encode(texts) returns DOCUMENT vectors, and spec names the configuration a generation sidecar records. The
    provider is called on first use, so wiring it does not load the model. Only the DOCUMENT prompt is served.
    """

    def __init__(self, provider) -> None:
        self._provider = provider

    @property
    def spec(self) -> Dict[str, Any]:
        pipe = self._provider()
        return {
            "model_id": pipe.model_name,
            "revision": pipe.revision,
            "dimension": int(pipe.embedding_dim),
            "dtype": "float32-le",
            "normalization": "model",  # the model's own Normalize layer; nothing is added here
            "truncation": f"max_seq_length={pipe.max_seq_length}",
            "prompt_name": DOCUMENT,
        }

    @property
    def model_name(self) -> str:
        """The pinned model's id: belief claim vectors are tagged with it (vec_model) and matched only within it."""
        return self._provider().model_name

    def encode(self, texts: List[str], prompt_name: str = DOCUMENT) -> np.ndarray:
        if prompt_name != DOCUMENT:
            raise EmbeddingProvenanceError(
                f"the document embedder serves only the {DOCUMENT} prompt"
            )
        return self._provider().encode(list(texts), prompt_name=DOCUMENT)

    def encode_single(self, text: str, prompt_name: str = DOCUMENT) -> np.ndarray:
        return self.encode([text], prompt_name=prompt_name)[0]


def loaded_embedder() -> Optional[EmbeddingPipeline]:
    """The shared embedder if it is loaded, without loading it."""
    return _shared


def check_vectors(vectors, prompt_name: str) -> EmbeddingPipeline:
    """Refuse any vector the pinned model did not produce in this process with prompt_name."""
    pipe = _shared
    if pipe is None:
        raise EmbeddingProvenanceError(
            "no pinned embedder is loaded in this process; the vector has no provenance"
        )
    for v in vectors:
        a = np.asarray(v, dtype=np.float32)
        if a.ndim != 1 or a.shape[0] != pipe.embedding_dim:
            raise EmbeddingDimensionError(
                f"vector of shape {a.shape}; the model's dimension is {pipe.embedding_dim}"
            )
        made_with = pipe.issued_prompt(a)
        if made_with is None:
            raise EmbeddingProvenanceError(
                f"vector was not produced by {pipe.model_name}@{pipe.revision[:12]} in this process"
            )
        if made_with != prompt_name:
            raise EmbeddingProvenanceError(
                f"vector was made with prompt {made_with}, this write needs {prompt_name}"
            )
    return pipe
