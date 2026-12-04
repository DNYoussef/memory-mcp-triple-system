"""
Vector Search Tool Implementation
Implements vector similarity search using semantic chunking and embeddings.

NASA Rule 10 Compliant: All functions ≤60 LOC
"""

from typing import List, Dict, Any, Optional
from loguru import logger

from ...chunking.semantic_chunker import SemanticChunker
from ...indexing.embedding_pipeline import QUERY, EmbeddingPipeline, get_embedder
from ...indexing.vector_indexer import (
    VectorIndexer,
    chroma_read,
    cosine_distance_scale,
    resolve_persist_dir,
)
from ...nexus.metadata_filter import MAX_LIMIT, MAX_OFFSET
from ...stores.idem_v2 import reply_metadata


def _require_config_section(config: Dict[str, Any], section: str) -> None:
    """Validate required config without relying on assert statements."""
    if not isinstance(config, dict) or section not in config:
        raise ValueError(f"Missing {section} config")


def _validate_search_request(query: str, limit: int) -> None:
    """Validate vector-search request under normal and optimized Python."""
    if not isinstance(query, str) or len(query) == 0:
        raise ValueError("Query cannot be empty")
    if not isinstance(limit, int):
        raise ValueError("Limit must be an integer")
    if limit <= 0:
        raise ValueError("Limit must be positive")
    if limit > 100:
        raise ValueError("Limit too large (max 100)")


class VectorSearchTool:
    """Vector search tool for MCP server."""

    def __init__(self, config: Dict[str, Any]):
        """
        Initialize vector search tool.

        Args:
            config: System configuration dictionary
        """
        _require_config_section(config, "embeddings")
        _require_config_section(config, "storage")

        self.config = config

        # Initialize components (lazy loading for offline mode)
        self._chunker = None
        self._embedder = None
        self._indexer = None

        logger.info("VectorSearchTool initialized")

    @property
    def chunker(self) -> SemanticChunker:
        """Lazy load semantic chunker."""
        if self._chunker is None:
            chunking_config = self.config.get("chunking", {})
            self._chunker = SemanticChunker(
                min_chunk_size=chunking_config.get("min_chunk_size", 128),
                max_chunk_size=chunking_config.get("max_chunk_size", 512),
                overlap=chunking_config.get("overlap", 50),
                embedding_pipeline=self.embedder,
            )
        return self._chunker

    @property
    def embedder(self) -> EmbeddingPipeline:
        """The process's shared pinned embedder; the config must restate the pin (no name stripping)."""
        if self._embedder is None:
            self._embedder = get_embedder(self.config)
        return self._embedder

    @property
    def indexer(self) -> VectorIndexer:
        """Lazy load vector indexer."""
        if self._indexer is None:
            vector_config = self.config["storage"]["vector_db"]
            # Single resolver so stdio and HTTP open the same store, under the
            # same root as graph, KV and events (service_wiring._get_data_dir).
            persist_directory = resolve_persist_dir(storage=self.config["storage"])
            self._indexer = VectorIndexer.get_instance(
                persist_directory=persist_directory,
                collection_name=vector_config.get("collection_name", "memory_chunks"),
            )
        return self._indexer

    def check_services(self) -> Dict[str, str]:
        """
        Check availability of dependent services.

        Returns:
            Dictionary of service statuses
        """
        services = {"chromadb": "unknown", "embeddings": "unknown"}

        # Check ChromaDB
        try:
            self.indexer.client.heartbeat()
            services["chromadb"] = "available"
        except Exception as e:
            logger.warning(f"ChromaDB unavailable: {e}")
            services["chromadb"] = "unavailable"

        # Check embeddings
        try:
            # Test with probe text
            _ = self.embedder.encode_single("test", prompt_name=QUERY)
            services["embeddings"] = "available"
        except Exception as e:
            logger.warning(f"Embeddings unavailable: {e}")
            services["embeddings"] = "unavailable"

        return services

    def execute(
        self,
        query: str,
        limit: int = 5,
        ids: Optional[List[str]] = None,
        offset: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        Execute vector search.

        Args:
            query: Search query text
            limit: Number of results
            ids: Optional (1D filters): rank only these chunk ids; an empty list ranks nothing
            offset: Optional (1D paging): skip this many ranked results. A paged call ranks one fixed pool
                (MAX_OFFSET + MAX_LIMIT rows, or every eligible id if fewer) and slices it, so the pages of
                one query are disjoint slices of one ranking even on an approximate index. None: the old call.

        Returns:
            List of search results with scores
        """
        _validate_search_request(query, limit)

        logger.info(f"Vector search: '{query}' (limit={limit})")
        if ids is not None and not ids:
            return []

        # Generate query embedding
        query_embedding = self.embedder.encode_single(query, prompt_name=QUERY)

        # Search ChromaDB (1A: the collection must be recorded for this model)
        self.indexer.check_query(query_embedding)
        only = {} if ids is None else {"ids": list(ids)}
        pool = limit if offset is None else MAX_OFFSET + MAX_LIMIT
        wanted = pool if ids is None else min(pool, len(ids))
        search_results = chroma_read(
            self.indexer,
            lambda c: c.query(
                query_embeddings=[query_embedding.tolist()], n_results=wanted, **only
            ),
        )

        # Format results (ChromaDB returns dict with lists)
        results = []
        if search_results["ids"] and len(search_results["ids"][0]) > 0:
            for i in range(len(search_results["ids"][0])):
                metadata = search_results["metadatas"][0][i]
                # cosine distance (1 - cosine) whatever the collection's space (1C r3: a migrated generation may be l2)
                distance = search_results["distances"][0][i] * cosine_distance_scale(
                    self.indexer.collection
                )
                similarity = max(0.0, min(1.0, 1.0 - distance))

                results.append(
                    {
                        "text": search_results["documents"][0][i],
                        "file_path": metadata.get("file_path", ""),
                        "chunk_index": metadata.get("chunk_index", 0),
                        "score": similarity,
                        "metadata": reply_metadata(
                            {  # P3: the caller's project form, not the stored array
                                k: v
                                for k, v in metadata.items()
                                if k not in ["file_path", "chunk_index"]
                            }
                        ),
                    }
                )

        logger.info(f"Found {len(results)} results")
        start = offset or 0
        return results[start : start + limit]
