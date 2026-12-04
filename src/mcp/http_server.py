"""
HTTP API Wrapper for Memory MCP Triple System

Provides HTTP endpoints that wrap the stdio MCP tools for external integration.
Used by Terminal Manager and other HTTP clients.

Endpoints:
- GET /health - Health check
- POST /tools/vector_search - Semantic search
- POST /tools/memory_store - Store content
- POST /tools/detect_mode - Mode detection
- POST /tools/graph_query - Graph queries
- POST /tools/obsidian_sync - Obsidian sync

NASA Rule 10 Compliant: All functions <=60 LOC
"""

import asyncio
import os
import secrets
import sys
import threading
from typing import Dict, Any, Optional, Tuple, List
from datetime import datetime

# Add src to path
sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

# F4: force UTF-8 stdout/stderr before heavy imports (cp1252 pipe crash).
from src.mcp import _utf8_io  # noqa: F401,E402  (import runs ensure_utf8_io())

from fastapi import Depends, FastAPI, Header, HTTPException, Security  # noqa: E402
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402
import uvicorn  # noqa: E402
from loguru import logger  # noqa: E402

# Import Memory MCP components
from src.indexing.vector_indexer import (  # noqa: E402
    VectorIndexer,
    chroma_read,
    write_lock,
)
from src.stores.durable_ack import resolve_storage  # noqa: E402
from src.indexing.embedding_pipeline import (  # noqa: E402
    DocumentEmbedder,
    EmbeddingPipeline,
)
from src.indexing.embedding_pipeline import (  # noqa: E402
    get_embedder as _shared_embedder,
)
from src.modes.mode_detector import ModeDetector  # noqa: E402
from src.routing.query_router import QueryRouter  # noqa: E402
from src.routing.unified_router import UnifiedRetrievalRouter  # noqa: E402
from src.nexus.processor import NexusProcessor  # noqa: E402
from src.services.graph_service import GraphService  # noqa: E402
from src.services.graph_query_engine import GraphQueryEngine  # noqa: E402
from src.bayesian import (  # noqa: E402
    BAYESIAN_AVAILABLE,
    BAYESIAN_BACKEND,
    NetworkBuilder,
    ProbabilisticQueryEngine,
)
from src.stores.event_log import EventLog, EventType  # noqa: E402
from src.stores.kv_store import KVStore, DEFAULT_DB_NAME  # noqa: E402
from src.memory.lifecycle_manager import MemoryLifecycleManager  # noqa: E402
from src.memory.lifecycle_scheduler import LifecycleScheduler  # noqa: E402

# Lazy imports to avoid startup crashes if dependencies are missing
# These are imported inside get_*() functions instead
# from src.services.memory_ingestion_service import MemoryIngestionService
# from src.services.entity_service import EntityService
# from src.lifecycle.hotcold_classifier import HotColdClassifier
# from src.chunking.semantic_chunker import SemanticChunker
from src.integrations.beads_bridge import (  # noqa: E402
    BeadsBridge,
    resolve_beads_binary,
)
from src.universal_components import (  # noqa: E402
    init_connascence_bridge,
    init_memory_client,
    init_tagger,
    init_telemetry_bridge,
)

# P0-2 FIX: Lazy init (no import-time side effects)
_tagger = None
_memory_client = None
_telemetry_bridge = None
_connascence_bridge = None
MCP_API_KEY = os.getenv("MCP_API_KEY") or os.getenv("MEMORY_MCP_API_KEY", "")
# Railway sets these in every deployment (RAILWAY_ENVIRONMENT is legacy).
# Presence alone counts, so a deployed service can never run tools unauthenticated.
_RAILWAY_MARKERS = (
    "RAILWAY_ENVIRONMENT_NAME",
    "RAILWAY_ENVIRONMENT_ID",
    "RAILWAY_ENVIRONMENT",
)
ON_RAILWAY = any(name in os.environ for name in _RAILWAY_MARKERS)
_UNAUTH_OVERRIDE_REQUESTED = os.getenv(
    "MEMORY_MCP_ALLOW_UNAUTHENTICATED_TOOLS", ""
).strip().lower() in {"1", "true", "yes", "on"}
ALLOW_UNAUTHENTICATED_TOOLS = _UNAUTH_OVERRIDE_REQUESTED and not ON_RAILWAY
if _UNAUTH_OVERRIDE_REQUESTED and ON_RAILWAY:
    logger.warning(
        "MEMORY_MCP_ALLOW_UNAUTHENTICATED_TOOLS ignored on Railway; "
        "tool routes require MCP_API_KEY"
    )
_tool_bearer = HTTPBearer(auto_error=False)


def _get_tagger():
    global _tagger
    if _tagger is None:
        _tagger = init_tagger()
    return _tagger


def _get_memory_client():
    global _memory_client
    if _memory_client is None:
        _memory_client = init_memory_client()
    return _memory_client


def _get_telemetry_bridge():
    global _telemetry_bridge
    if _telemetry_bridge is None:
        _telemetry_bridge = init_telemetry_bridge()
    return _telemetry_bridge


def _get_connascence_bridge():
    global _connascence_bridge
    if _connascence_bridge is None:
        _connascence_bridge = init_connascence_bridge()
    return _connascence_bridge


def _extract_tool_api_key(
    credentials: Optional[HTTPAuthorizationCredentials],
    x_mcp_api_key: Optional[str],
) -> str:
    """Extract API key from bearer auth or X-MCP-API-Key."""
    if x_mcp_api_key:
        return x_mcp_api_key.strip()
    if credentials and credentials.credentials:
        return credentials.credentials.strip()
    return ""


def _is_authorized_tool_request(provided_key: str) -> bool:
    """Health stays public; tool routes require a configured key."""
    if not MCP_API_KEY:
        return ALLOW_UNAUTHENTICATED_TOOLS
    return bool(provided_key) and secrets.compare_digest(provided_key, MCP_API_KEY)


async def require_tool_api_key(
    credentials: Optional[HTTPAuthorizationCredentials] = Security(_tool_bearer),
    x_mcp_api_key: Optional[str] = Header(default=None, alias="X-MCP-API-Key"),
) -> None:
    """Require auth for tool routes when MCP_API_KEY is configured."""
    provided_key = _extract_tool_api_key(credentials, x_mcp_api_key)
    if _is_authorized_tool_request(provided_key):
        return
    raise HTTPException(
        status_code=401,
        detail="Unauthorized. Provide Authorization: Bearer <token> or X-MCP-API-Key.",
    )


app = FastAPI(
    title="Memory MCP HTTP API",
    description="HTTP wrapper for Memory MCP Triple System stdio server",
    version="1.5.0",
)

# CORS for Terminal Manager frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://localhost:3001",
        "http://localhost:3002",
        "http://localhost:8000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Initialize services lazily
_indexer: Optional[VectorIndexer] = None
_mode_detector: Optional[ModeDetector] = None
_router: Optional[QueryRouter] = None
_graph_service: Optional[GraphService] = None
_graph_query_engine: Optional[GraphQueryEngine] = None
_nexus_processor: Optional[NexusProcessor] = None
_event_log: Optional[EventLog] = None
_kv_store: Optional[KVStore] = None
_lifecycle_manager: Optional[MemoryLifecycleManager] = None
_lifecycle_scheduler: Optional[LifecycleScheduler] = None
_unified_router: Optional[UnifiedRetrievalRouter] = None
_beads_bridge: Optional[BeadsBridge] = None
_entity_service: Optional[Any] = None  # EntityService (lazy import)
_entity_service_error: Optional[
    str
] = None  # K8 r4: why EntityService failed; stores refused until restart
_classifier: Optional[Any] = None  # HotColdClassifier (lazy import)
_ingestion_service: Optional[Any] = None  # MemoryIngestionService (lazy import)

_indexer_lock = threading.Lock()
_mode_detector_lock = threading.Lock()
_router_lock = threading.Lock()
_graph_service_lock = threading.Lock()
_graph_query_engine_lock = threading.Lock()
_nexus_lock = threading.Lock()
_event_log_lock = threading.Lock()
_kv_store_lock = threading.Lock()
_lifecycle_manager_lock = threading.Lock()
_unified_router_lock = threading.Lock()
_beads_bridge_lock = threading.Lock()
_entity_service_lock = threading.Lock()
_classifier_lock = threading.Lock()
_ingestion_lock = threading.Lock()


def get_entity_service():
    """Lazy initialize EntityService (spaCy NER). K8 r4: a failure is kept, not retried, until restart."""
    global _entity_service, _entity_service_error
    if _entity_service is None and _entity_service_error is None:
        with _entity_service_lock:
            if _entity_service is None and _entity_service_error is None:
                try:
                    from src.services.entity_service import EntityService

                    _entity_service = EntityService()
                    logger.info("EntityService initialized (spaCy NER)")
                except Exception as e:
                    _entity_service_error = f"{type(e).__name__}: {e}"
                    logger.error(
                        f"EntityService init failed (stores refused until restart): {_entity_service_error}"
                    )
    return _entity_service


def get_classifier():
    """Lazy initialize HotColdClassifier (thread-safe)."""
    global _classifier
    if _classifier is None:
        with _classifier_lock:
            if _classifier is None:
                try:
                    from src.lifecycle.hotcold_classifier import HotColdClassifier

                    _classifier = HotColdClassifier()
                except Exception as e:
                    logger.warning(f"HotColdClassifier init failed: {e}")
    return _classifier


def get_ingestion_service():
    """Lazy initialize the shared ingestion pipeline."""
    global _ingestion_service
    if _ingestion_service is None:
        with _ingestion_lock:
            if _ingestion_service is None:
                # Initialize semantic chunker
                config = load_config()
                chunking_cfg = config.get("chunking", {})
                try:
                    from src.chunking.semantic_chunker import SemanticChunker

                    chunker = SemanticChunker(
                        min_chunk_size=chunking_cfg.get("min_chunk_size", 128),
                        max_chunk_size=chunking_cfg.get("max_chunk_size", 512),
                        overlap=chunking_cfg.get("overlap", 50),
                        embedding_pipeline=get_embedder(),
                    )
                except Exception as e:
                    logger.warning(f"SemanticChunker init failed: {e}")
                    chunker = None

                from src.services.memory_ingestion_service import MemoryIngestionService

                entity_service = (
                    get_entity_service()
                )  # before reading _entity_service_error
                _ingestion_service = MemoryIngestionService(
                    embedder=DocumentEmbedder(get_embedder),
                    indexer=get_indexer(),
                    graph_service=get_graph_service(),
                    entity_service=entity_service,
                    entity_fault=_entity_service_error,
                    classifier=get_classifier(),
                    lifecycle_manager=get_lifecycle_manager(),
                    event_log=get_event_log(),
                    chunker=chunker,
                    kv_store=get_kv_store(),
                    beliefs_enabled=config.get("belief_web", {}).get("ingest", True),
                )
                logger.info("MemoryIngestionService initialized")
    return _ingestion_service


def _verify_volume_writable(path: str) -> None:
    """Fail fast if the persistent volume is not writable."""
    parent = os.path.dirname(path) or path
    if not os.path.isdir(parent):
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError as exc:
            raise RuntimeError(
                f"ChromaDB persist directory {path} is not writable: {exc}. "
                f"Ensure RAILWAY_VOLUME_MOUNT_PATH=/data is configured and "
                f"CHROMA_PERSIST_DIR points to a path under the mounted volume."
            ) from exc
    test_file = os.path.join(parent, ".volume_check")
    try:
        with open(test_file, "w") as f:
            f.write("ok")
        os.remove(test_file)
    except OSError as exc:
        raise RuntimeError(
            f"ChromaDB persist directory {parent} exists but is not writable: {exc}. "
            f"Check volume permissions."
        ) from exc


def get_indexer() -> VectorIndexer:
    """Lazy initialize VectorIndexer."""
    global _indexer
    if _indexer is None:
        with _indexer_lock:
            if _indexer is None:
                # Durable storage: ChromaDB MUST persist on the Railway volume.
                # Default /data/chroma matches config/memory-mcp.yaml:18.
                # /app/chroma_data was a broken workaround that made every
                # redeploy amnesia. Do not revert to container-local.
                # 1C: the Chroma folder of the ONE data root that graph, KV and
                # events use too (_storage_paths), durable default when nothing is set.
                persist_dir = _storage_paths(load_config())[1]
                _verify_volume_writable(persist_dir)
                _indexer = VectorIndexer.get_instance(persist_directory=persist_dir)
    return _indexer


def get_embedder() -> EmbeddingPipeline:
    """The process's shared pinned embedder (the same instance the stdio stack uses)."""
    return _shared_embedder(load_config())


def get_mode_detector() -> ModeDetector:
    """Lazy initialize ModeDetector."""
    global _mode_detector
    if _mode_detector is None:
        with _mode_detector_lock:
            if _mode_detector is None:
                _mode_detector = ModeDetector()
    return _mode_detector


def get_router() -> QueryRouter:
    """Lazy initialize QueryRouter."""
    global _router
    if _router is None:
        with _router_lock:
            if _router is None:
                _router = QueryRouter()
    return _router


def load_config() -> Dict[str, Any]:
    """Load configuration from YAML file."""
    # Use service_wiring's load_config — stdio_server has broken protocol_handler import
    from src.mcp.service_wiring import load_config as _wiring_load_config

    return _wiring_load_config()


def _storage_paths(config: Dict[str, Any]) -> tuple:
    """(data root, Chroma folder) of every HTTP store, from ONE resolution (durable_ack.resolve_storage):
    environment first, then the config pair, then the Railway volume; inconsistent inputs raise ValueError.
    """
    return resolve_storage(
        (config or {}).get("storage"), default=("/data", "/data/chroma")
    )


def _get_data_dir(config: Dict[str, Any]) -> str:
    """The data root: graph.json, events.db and the KV store sit beside the Chroma folder."""
    return _storage_paths(config)[0]


def get_graph_service() -> GraphService:
    """Lazy initialize GraphService with persistence."""
    global _graph_service
    if _graph_service is None:
        with _graph_service_lock:
            if _graph_service is None:
                config = load_config()
                data_dir = _get_data_dir(config)
                _graph_service = GraphService(data_dir=data_dir)
                graph_path = os.path.join(data_dir, "graph.json")
                if os.path.exists(graph_path):
                    _graph_service.load_graph(graph_path)
    _graph_service.ensure_loaded()
    return _graph_service


def get_graph_query_engine() -> GraphQueryEngine:
    """Lazy initialize GraphQueryEngine."""
    get_graph_service().ensure_loaded()
    global _graph_query_engine
    if _graph_query_engine is None:
        with _graph_query_engine_lock:
            if _graph_query_engine is None:
                _graph_query_engine = GraphQueryEngine(get_graph_service())
    return _graph_query_engine


def get_event_log() -> EventLog:
    """Lazy initialize EventLog."""
    global _event_log
    if _event_log is None:
        with _event_log_lock:
            if _event_log is None:
                config = load_config()
                data_dir = _get_data_dir(config)
                _event_log = EventLog(db_path=os.path.join(data_dir, "events.db"))
    return _event_log


def get_kv_store() -> KVStore:
    """Lazy initialize KVStore."""
    global _kv_store
    if _kv_store is None:
        with _kv_store_lock:
            if _kv_store is None:
                config = load_config()
                data_dir = _get_data_dir(config)
                _kv_store = KVStore(db_path=os.path.join(data_dir, DEFAULT_DB_NAME))
    return _kv_store


def get_lifecycle_manager() -> MemoryLifecycleManager:
    """Lazy initialize MemoryLifecycleManager."""
    global _lifecycle_manager
    if _lifecycle_manager is None:
        with _lifecycle_manager_lock:
            if _lifecycle_manager is None:
                _lifecycle_manager = MemoryLifecycleManager(
                    vector_indexer=get_indexer(),
                    kv_store=get_kv_store(),
                    embedding_pipeline=DocumentEmbedder(get_embedder),
                )
    return _lifecycle_manager


def _build_bayesian_network(graph: Any) -> Any:
    """The HTTP Bayesian network for graph (NetworkBuilder), or None when the build fails (logged)."""
    try:
        from src.bayesian import BAYESIAN_BACKEND

        max_n = 50 if BAYESIAN_BACKEND == "lightweight" else 1000
        return NetworkBuilder(max_nodes=max_n).build_network(graph)
    except (ValueError, RuntimeError, TimeoutError) as exc:
        logger.warning("Bayesian network build failed: %s", exc)
        return None


def _refresh_bayesian_network(graph: Any) -> bool:
    """After consolidation: rebuild the network of the running processor from graph, so it no longer names absorbed
    entities. True only when a new network was set; otherwise (no processor or Bayesian layer yet, or the build
    failed) the old network stays and the caller reports False. Never raises: the merge is already saved.
    """
    engine = getattr(_nexus_processor, "probabilistic_query_engine", None)
    if engine is None or NetworkBuilder is None:
        return False
    try:
        network = _build_bayesian_network(graph)
    except Exception as exc:
        logger.warning("Bayesian network rebuild after consolidation failed: %s", exc)
        return False
    if network is None:
        return False
    engine.set_network(network)
    return True


def get_nexus_processor() -> NexusProcessor:
    """Lazy initialize NexusProcessor with all tiers. The processor is published under the graph write lock, which
    consolidate_entities holds from merge to network refresh: consolidation either finds the processor and refreshes
    its network, or finds none, and then the publish below sees the replaced graph and rebuilds the network from it.
    Lock order: _nexus_lock, then the graph write lock (consolidation never takes _nexus_lock).
    """
    global _nexus_processor
    if _nexus_processor is None:
        with _nexus_lock:
            if _nexus_processor is None:
                graph_service = get_graph_service()
                graph_query_engine = get_graph_query_engine()

                probabilistic_engine = None
                graph = (
                    graph_service.graph
                )  # built from outside the write lock; checked again at publication
                if NetworkBuilder is not None and ProbabilisticQueryEngine is not None:
                    bayesian_network = _build_bayesian_network(graph)
                    probabilistic_engine = ProbabilisticQueryEngine(
                        timeout_seconds=1.0, network=bayesian_network
                    )
                else:
                    logger.info(
                        "Bayesian layer unavailable (torch/pgmpy not installed)"
                    )

                processor = NexusProcessor(
                    vector_indexer=get_indexer(),
                    graph_query_engine=graph_query_engine,
                    probabilistic_query_engine=probabilistic_engine,
                    embedding_pipeline=get_embedder(),
                )
                with graph_service.write_lock:
                    if (
                        probabilistic_engine is not None
                        and graph_service.graph is not graph
                    ):
                        probabilistic_engine.set_network(
                            _build_bayesian_network(graph_service.graph)
                        )
                    _nexus_processor = processor
    return _nexus_processor


def get_beads_bridge() -> BeadsBridge:
    """Lazy initialize BeadsBridge for Beads CLI integration."""
    global _beads_bridge
    if _beads_bridge is None:
        with _beads_bridge_lock:
            if _beads_bridge is None:
                # Beads binary from env (MEMORY_MCP_BEADS_CLI, then BEADS_BINARY)
                beads_binary = resolve_beads_binary()
                _beads_bridge = BeadsBridge(beads_binary=beads_binary, cache_ttl=60)
    return _beads_bridge


def get_unified_router() -> UnifiedRetrievalRouter:
    """Lazy initialize UnifiedRetrievalRouter with Beads + Memory."""
    global _unified_router
    if _unified_router is None:
        with _unified_router_lock:
            if _unified_router is None:
                _unified_router = UnifiedRetrievalRouter(
                    beads_bridge=get_beads_bridge(),
                    memory_service=get_nexus_processor(),
                )
    return _unified_router


# Request/Response Models
class VectorSearchRequest(BaseModel):
    query: str = Field(..., description="Search query")
    limit: int = Field(10, description="Max results")
    mode: Optional[str] = Field(
        None, description="Query mode (execution/planning/brainstorming)"
    )


class MemoryStoreRequest(BaseModel):
    text: str = Field(..., description="Content to store")
    metadata: Dict[str, Any] = Field(default_factory=dict, description="Metadata tags")


class DetectModeRequest(BaseModel):
    query: str = Field(..., description="Query to analyze")


class GraphQueryRequest(BaseModel):
    query: str = Field(..., description="Graph query")
    max_hops: int = Field(2, description="Max traversal hops")
    limit: int = Field(10, description="Max results")


class ObsidianSyncRequest(BaseModel):
    vault_path: str = Field(..., description="Path to Obsidian vault")


class SearchRequest(BaseModel):
    query: str = Field(..., description="Search query")
    limit: int = Field(10, description="Max results")
    mode: Optional[str] = Field(
        None, description="Query mode (execution/planning/brainstorming)"
    )


class UnifiedRetrievalRequest(BaseModel):
    """Request for unified retrieval combining Beads and Memory MCP."""

    query: str = Field(..., description="Search query")
    mode: Optional[str] = Field(
        None,
        description="Mode: execution (80% beads), planning (50/50), brainstorming (80% memory)",
    )
    token_budget: int = Field(10000, description="Total token budget for results")


REQUIRED_TAGS = ["who", "when", "project", "why"]


def _normalize_metadata(metadata: Dict[str, Any]) -> Dict[str, Any]:
    # 1C r3: an uppercase alias is folded only when it agrees. A conflicting one is kept, so the ingestion service
    # refuses it (CONTRACT identity: conflicting differently cased keys are invalid), as it does on stdio.
    normalized = dict(metadata)
    for tag in REQUIRED_TAGS:
        upper = tag.upper()
        if upper in normalized:
            if tag not in normalized:
                normalized[tag] = normalized[upper]
            if normalized[tag] == normalized[upper]:
                normalized.pop(upper)
    return normalized


def _validate_metadata(metadata: Dict[str, Any]) -> Tuple[bool, List[str]]:
    if metadata is None:
        return False, REQUIRED_TAGS
    missing = [tag for tag in REQUIRED_TAGS if not metadata.get(tag)]
    return len(missing) == 0, missing


def _autofill_metadata(metadata: Dict[str, Any], missing: List[str]) -> Dict[str, Any]:
    # 1C: the same values as stdio; no generated date enters the caller's metadata, and an omitted project is
    # left to the ingestion service (configured default, else "untagged").
    if "who" in missing:
        metadata["who"] = "unknown"
    if "why" in missing:
        metadata["why"] = "unspecified"
    return metadata


def _get_tagging_policy(config: Dict[str, Any]) -> Dict[str, bool]:
    tagging = config.get("tagging", {})
    return {
        "strict": bool(tagging.get("strict", False)),
        "auto_fill": bool(tagging.get("auto_fill", True)),
    }


async def _run_nexus_query(query: str, mode: str, limit: int) -> Dict[str, Any]:
    nexus = get_nexus_processor()
    return await asyncio.to_thread(nexus.process, query, mode, 50, 10000)


# Endpoints
@app.get("/health")
async def health_check() -> Dict[str, Any]:
    """Health check endpoint."""
    return {
        "status": "healthy",
        "service": "memory-mcp-http",
        "version": "1.5.0",
        "bayesian_backend": BAYESIAN_BACKEND if BAYESIAN_AVAILABLE else "unavailable",
        "timestamp": datetime.utcnow().isoformat(),
        "components": {
            "vector_indexer": "available",
            "embedding_pipeline": "available",
            "mode_detector": "available",
            "graph_service": "available",
            "entity_service": "available" if get_entity_service() else "unavailable",
            "hot_cold_classifier": "available",
            "ingestion_pipeline": "available",
            "bayesian": f"available ({BAYESIAN_BACKEND})"
            if BAYESIAN_AVAILABLE
            else "unavailable",
        },
    }


@app.get("/tools/stats", dependencies=[Depends(require_tool_api_key)])
async def system_stats() -> Dict[str, Any]:
    """System statistics: vector count, graph nodes/edges, lifecycle stages."""
    stats: Dict[str, Any] = {"timestamp": datetime.utcnow().isoformat()}
    try:
        indexer = get_indexer()
        collection = indexer.collection
        stats["vectors"] = {"count": collection.count() if collection else 0}
    except Exception as e:
        stats["vectors"] = {"error": str(e)}
    try:
        gs = get_graph_service()
        stats["graph"] = {
            "nodes": gs.get_node_count()
            if hasattr(gs, "get_node_count")
            else len(gs.graph.nodes),
            "edges": gs.get_edge_count()
            if hasattr(gs, "get_edge_count")
            else len(gs.graph.edges),
        }
    except Exception as e:
        stats["graph"] = {"error": str(e)}
    try:
        lm = get_lifecycle_manager()
        stats["lifecycle"] = (
            lm.get_stage_stats() if hasattr(lm, "get_stage_stats") else {}
        )
    except Exception as e:
        stats["lifecycle"] = {"error": str(e)}
    try:
        el = get_event_log()
        stats["events"] = {"total": el.count() if hasattr(el, "count") else "unknown"}
    except Exception:
        stats["events"] = {"total": "unknown"}
    stats["bayesian_available"] = BAYESIAN_AVAILABLE
    return stats


@app.get("/tools/lifecycle_status", dependencies=[Depends(require_tool_api_key)])
async def lifecycle_status() -> Dict[str, Any]:
    """Get lifecycle stage statistics."""
    try:
        manager = get_lifecycle_manager()
        stage_stats = (
            manager.get_stage_stats() if hasattr(manager, "get_stage_stats") else {}
        )
        result = {"stats": stage_stats}
        get_entity_service()  # lazy, as /health does: the fault is known before the first store
        if (
            _entity_service_error
        ):  # K8 r4: as stdio lifecycle_status; stores are refused while it lasts
            result["entity_extraction"] = {
                "status": "faulted",
                "error": _entity_service_error,
            }
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/tools/raptor_cluster", dependencies=[Depends(require_tool_api_key)])
async def raptor_cluster() -> Dict[str, Any]:
    """Run RAPTOR hierarchical clustering on all active chunks."""
    try:
        from src.clustering.raptor_clusterer import RAPTORClusterer

        indexer = get_indexer()
        # Assayer r2: off the event loop, as the routes below; a reader-error reset may wait for a writer
        all_data = await asyncio.to_thread(
            chroma_read,
            indexer,
            lambda c: c.get(include=["documents", "embeddings", "metadatas"]),
        )
        if not all_data.get("documents"):
            return {"status": "no_chunks", "clusters": 0}

        chunks = [
            {"text": doc, "metadata": meta}
            for doc, meta in zip(
                all_data["documents"],
                all_data["metadatas"] or [{}] * len(all_data["documents"]),
            )
        ]
        embeddings = all_data.get("embeddings", [])

        clusterer = RAPTORClusterer()
        result = await asyncio.to_thread(clusterer.cluster_chunks, chunks, embeddings)

        return {
            "status": "success",
            "num_clusters": result.get("num_clusters", 0),
            "quality_score": result.get("quality_score", 0.0),
        }
    except Exception as e:
        logger.error(f"RAPTOR clustering failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/tools/consolidate", dependencies=[Depends(require_tool_api_key)])
async def consolidate_memories() -> Dict[str, Any]:
    """Consolidate similar memories (merge above the calibrated CONSOLIDATION_THRESHOLD)."""
    try:
        manager = get_lifecycle_manager()
        if hasattr(manager, "consolidate_similar"):
            count = await asyncio.to_thread(manager.consolidate_similar)
            return {"consolidated_count": count}
        return {"consolidated_count": 0, "note": "consolidation not available"}
    except Exception as e:
        logger.error(f"Consolidation failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/tools/consolidate_entities", dependencies=[Depends(require_tool_api_key)])
async def consolidate_entities() -> Dict[str, Any]:
    """Merge duplicate entity nodes of the knowledge graph and save it, under the data folder's write lock (the one
    ingestion and lifecycle hold). The reply says what was saved; a graph that failed to load is refused (503) and a
    failed save is an error (500, the merges taken back), never a 200. After a saved merge the HTTP Bayesian network
    is rebuilt from the merged graph (bayesian_network_refreshed says whether it was).
    """
    from src.services.entity_service import EntityConsolidator

    def run() -> Dict[str, Any]:
        with write_lock(get_indexer()):
            try:
                graph_service = (
                    get_graph_service()
                )  # K8: raises while graph.json failed to load
            except RuntimeError as e:
                raise HTTPException(
                    status_code=503, detail=f"Refused: {e}; no entity was merged"
                ) from None
            with graph_service.write_lock:  # the network is built from the graph just published
                result = graph_service.consolidate_entities(
                    EntityConsolidator(similarity_threshold=0.85)
                )
                result["bayesian_network_refreshed"] = result[
                    "saved"
                ] and _refresh_bayesian_network(graph_service.graph)
            return result

    try:
        return await asyncio.to_thread(run)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Entity consolidation failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.on_event("startup")
async def startup_event() -> None:
    global _lifecycle_scheduler

    # Ensure persistence directories exist with correct permissions
    # Railway volume mount at /data may not have subdirectories
    root, chroma = _storage_paths(load_config())
    for path in (chroma, os.path.join(root, "graph")):
        os.makedirs(path, exist_ok=True)
        logger.info(f"Ensured directory exists: {path}")

    lifecycle_manager = get_lifecycle_manager()
    _lifecycle_scheduler = LifecycleScheduler(lifecycle_manager)
    await _lifecycle_scheduler.start()

    logger.info("Memory MCP HTTP server started with lifecycle scheduler")


@app.on_event("shutdown")
async def shutdown_event() -> None:
    global _lifecycle_scheduler

    if _lifecycle_scheduler:
        await _lifecycle_scheduler.stop()

    logger.info("Memory MCP HTTP server shutdown complete")


@app.post("/tools/vector_search", dependencies=[Depends(require_tool_api_key)])
async def vector_search(request: VectorSearchRequest) -> Dict[str, Any]:
    """Semantic vector search (NexusProcessor pipeline)."""
    try:
        mode_detector = get_mode_detector()
        mode = request.mode
        if not mode:
            profile, _ = mode_detector.detect(request.query)
            mode = profile.name

        kv_store = get_kv_store()
        kv_store.set("session:last_query_mode", mode)
        kv_store.set("session:last_query_limit", str(request.limit))

        nexus_result = await _run_nexus_query(request.query, mode, request.limit)
        results = (nexus_result.get("core", []) + nexus_result.get("extended", []))[
            : request.limit
        ]
        degraded = nexus_result.get("degraded_tiers", [])
        if len(degraded) == 3:
            raise HTTPException(
                status_code=503, detail="All retrieval tiers unavailable"
            )

        event_log = get_event_log()
        event_log.log_event(
            EventType.QUERY_EXECUTED,
            {
                "query": request.query,
                "mode": mode,
                "limit": request.limit,
                "results_count": len(results),
            },
        )

        return {
            "content": [{"type": "text", "text": r.get("text", "")} for r in results],
            "mode": mode,
            "count": len(results),
            "query": request.query,
            "processor": "nexus_5step",
            "degraded_tiers": degraded,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Vector search failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/tools/memory_store", dependencies=[Depends(require_tool_api_key)])
async def memory_store(request: MemoryStoreRequest) -> Dict[str, Any]:
    """Store content with full pipeline: embed → classify → index → graph → lifecycle."""
    try:
        # Validate/normalize metadata (tagging policy)
        metadata = _normalize_metadata(request.metadata)
        is_valid, missing = _validate_metadata(metadata)
        if not is_valid:
            policy = _get_tagging_policy(load_config())
            if policy["strict"]:
                raise HTTPException(
                    status_code=400, detail=f"Missing required tags: {missing}"
                )
            if policy["auto_fill"]:
                metadata = _autofill_metadata(metadata, missing)
                logger.warning("Auto-filled missing tags: %s", missing)

        # Use shared ingestion service (same pipeline as stdio transport)
        ingestion = get_ingestion_service()
        result = await asyncio.to_thread(
            ingestion.ingest,
            text=request.text,
            metadata=metadata,
            source="http_api",
        )

        # Add auto-fill info to response
        result["tags_auto_filled"] = missing if not is_valid else []
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Memory store failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/tools/detect_mode", dependencies=[Depends(require_tool_api_key)])
async def detect_mode(request: DetectModeRequest) -> Dict[str, Any]:
    """Detect query mode."""
    try:
        detector = get_mode_detector()
        profile, confidence = detector.detect(request.query)

        return {
            "mode": profile.name,
            "confidence": confidence,
            "token_budget": profile.token_budget,
            "core_size": profile.core_size,
            "extended_size": profile.extended_size,
        }
    except Exception as e:
        logger.error(f"Mode detection failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/tools/graph_query", dependencies=[Depends(require_tool_api_key)])
async def graph_query(request: GraphQueryRequest) -> Dict[str, Any]:
    """Graph-based query (HippoRAG multi-hop)."""
    try:
        graph_engine = get_graph_query_engine()

        return {
            "results": graph_engine.query(
                query=request.query, max_hops=request.max_hops, top_k=request.limit
            ),
            "query": request.query,
            "max_hops": request.max_hops,
            "implementation": "graph_native",
        }
    except Exception as e:
        logger.error(f"Graph query failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/tools/search", dependencies=[Depends(require_tool_api_key)])
async def search(request: SearchRequest) -> Dict[str, Any]:
    """Unified search via NexusProcessor 5-step SOP."""
    try:
        mode_detector = get_mode_detector()
        mode = request.mode
        if not mode:
            profile, _ = mode_detector.detect(request.query)
            mode = profile.name

        kv_store = get_kv_store()
        kv_store.set("session:last_query_mode", mode)
        kv_store.set("session:last_query_limit", str(request.limit))

        nexus_result = await _run_nexus_query(request.query, mode, request.limit)
        results = (nexus_result.get("core", []) + nexus_result.get("extended", []))[
            : request.limit
        ]
        degraded = nexus_result.get("degraded_tiers", [])
        if len(degraded) == 3:
            raise HTTPException(
                status_code=503, detail="All retrieval tiers unavailable"
            )

        event_log = get_event_log()
        event_log.log_event(
            EventType.QUERY_EXECUTED,
            {
                "query": request.query,
                "mode": mode,
                "limit": request.limit,
                "results_count": len(results),
                "timestamp": datetime.utcnow().isoformat(),
            },
        )

        return {
            "results": results,
            "processor": "nexus_5step",
            "mode": mode,
            "degraded_tiers": degraded,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Unified search failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/tools/obsidian_sync", dependencies=[Depends(require_tool_api_key)])
async def obsidian_sync(request: ObsidianSyncRequest) -> Dict[str, Any]:
    """Sync Obsidian vault to memory."""
    try:
        from src.mcp.obsidian_client import ObsidianMCPClient

        if not os.path.exists(request.vault_path):
            raise HTTPException(
                status_code=400, detail=f"Vault not found: {request.vault_path}"
            )

        client = ObsidianMCPClient(
            vault_path=request.vault_path, embedder=get_embedder()
        )
        result = client.sync_vault()

        return {
            "success": result.get("success", False),
            "files_synced": result.get("files_synced", 0),
            "total_chunks": result.get("total_chunks", 0),
            "duration_ms": result.get("duration_ms", 0),
            "errors": result.get("errors", []),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Obsidian sync failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/tools/unified_retrieve", dependencies=[Depends(require_tool_api_key)])
async def unified_retrieve(request: UnifiedRetrievalRequest) -> Dict[str, Any]:
    """Unified retrieval combining Beads (procedural) and Memory MCP (semantic).

    Mode weights:
    - execution: 80% beads, 20% memory (task-focused)
    - planning: 50% beads, 50% memory (balanced)
    - brainstorming: 20% beads, 80% memory (creative)

    This is the PRODUCTION endpoint for Life OS Dashboard integration.
    PROJ-002: Memory MCP Production PageRank - wiring complete.
    """
    try:
        mode_detector = get_mode_detector()
        mode = request.mode
        if not mode:
            profile, _ = mode_detector.detect(request.query)
            mode = profile.name

        # Get unified router (Beads + Memory)
        router = get_unified_router()

        # Execute unified retrieval
        result = await router.retrieve(
            query=request.query, mode=mode, token_budget=request.token_budget
        )
        degraded = result.get("degraded_tiers", [])
        if len(degraded) == 3:
            raise HTTPException(
                status_code=503, detail="All retrieval tiers unavailable"
            )

        # Log the unified retrieval
        event_log = get_event_log()
        event_log.log_event(
            EventType.QUERY_EXECUTED,
            {
                "query": request.query,
                "mode": mode,
                "token_budget": request.token_budget,
                "beads_count": len(result.get("beads", [])),
                "memory_count": len(result.get("memory", {}).get("core", [])),
                "processor": "unified_router",
                "timestamp": datetime.utcnow().isoformat(),
            },
        )

        # Transform beads tasks to serializable format
        beads_tasks = []
        for task in result.get("beads", []):
            beads_tasks.append(
                {
                    "id": task.id,
                    "title": task.title,
                    "description": task.description,
                    "status": task.status,
                    "priority": task.priority,
                    "type": "procedural_task",
                }
            )

        return {
            "mode": result.get("mode"),
            "token_budget": result.get("token_budget"),
            "beads_budget": result.get("beads_budget"),
            "memory_budget": result.get("memory_budget"),
            "beads": beads_tasks,
            "beads_error": result.get("beads_error"),
            "degraded_tiers": degraded,
            "memory": result.get("memory", {}),
            "processor": "unified_retrieval_router",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Unified retrieval failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


def main():
    """Run HTTP server."""
    host = _get_http_bind_host()
    # Railway injects PORT, fall back to MEMORY_MCP_HTTP_PORT or 8080
    port = int(os.getenv("PORT", os.getenv("MEMORY_MCP_HTTP_PORT", "8080")))

    logger.info(f"Starting Memory MCP HTTP server on {host}:{port}")
    uvicorn.run(app, host=host, port=port)


def _get_http_bind_host() -> str:
    """Resolve HTTP bind host. Default local runs to loopback only."""
    return os.getenv("MEMORY_MCP_HTTP_HOST", "127.0.0.1")


if __name__ == "__main__":
    main()
