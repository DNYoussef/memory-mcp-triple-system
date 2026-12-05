"""
GraphQueryEngine - Personalized PageRank and multi-hop graph queries.

Implements HippoRAG's graph-based retrieval algorithms using NetworkX.
Provides PPR execution, score aggregation, and multi-hop path finding.

NASA Rule 10 Compliant: All functions <=60 LOC

Refactored: Extracted PPR algorithms into separate module.
See: ppr_algorithms.py
"""

from typing import List, Dict, Tuple, Optional, Any, Sequence
from collections import deque
import contextlib
import functools
import threading
import re
from dataclasses import dataclass, field
import networkx as nx
from loguru import logger

from .graph_service import GraphService
from .ppr_algorithms import PPRAlgorithmsMixin

# Entity names that never seed a query by phrase match (besides names < 3 chars and
# pure digits): they appear in almost every question.
_PHRASE_STOPWORDS = frozenset(
    "the and for with that this what are from about into have was were how why who"
    " when where which there their".split()
)


def _normalize_phrase(text: str) -> str:
    """Lowercase; punctuation runs become single spaces ("United-States'" -> "united states")."""
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _one_graph(method):
    """Run a public query against one graph: the service's graph when the outermost query began. Every helper and
    PPR (its cache signature included) reads that same object through self.graph, so a consolidation swap during
    the query cannot mix generations; the next query reads the then live graph. Nested public calls reuse it.
    """

    @functools.wraps(method)
    def run(self, *args, **kwargs):
        with self.one_graph():
            return method(self, *args, **kwargs)

    return run


class _Pin(threading.local):
    graph: Optional[nx.DiGraph] = None


@dataclass
class BFSContext:
    """
    Context object for BFS traversal state.

    ISS-007 FIX: Reduces _explore_neighbors from 10 parameters to 6 (NASA compliant).
    Consolidates mutable BFS state into single parameter object.
    """

    queue: deque = field(default_factory=deque)
    visited: set = field(default_factory=set)
    distances: Dict[str, int] = field(default_factory=dict)
    paths: Dict[str, List[str]] = field(default_factory=dict)
    entities: set = field(default_factory=set)


class GraphQueryEngine(PPRAlgorithmsMixin):
    """
    Graph query engine for HippoRAG retrieval.

    Provides Personalized PageRank, multi-hop search, and entity neighborhood
    extraction for context-aware retrieval.
    """

    def __init__(self, graph_service: GraphService):
        """
        Initialize GraphQueryEngine with graph service.

        Args:
            graph_service: GraphService instance for graph access

        Raises:
            ValueError: If graph_service is None
        """
        if graph_service is None:
            raise ValueError("graph_service cannot be None")

        self.graph_service = graph_service
        graph_service.get_graph()  # K8: refuses a graph that failed to load
        self._graph: Optional[nx.DiGraph] = None
        self._pin = _Pin()  # per thread: the graph of the query this thread is running

        logger.info("GraphQueryEngine initialized")

    @property
    def graph(self) -> nx.DiGraph:
        """Inside a query, the graph that query began with (_one_graph); between queries, the service's live graph
        (consolidate_entities swaps in a new object, so a reference captured at init would go stale). A graph
        assigned here (tests) is used instead."""
        if self._graph is not None:
            return self._graph
        pinned = self._pin.graph
        return pinned if pinned is not None else self.graph_service.graph

    @graph.setter
    def graph(self, graph: nx.DiGraph) -> None:
        self._graph = graph

    @contextlib.contextmanager
    def one_graph(self):
        """Pin, for this thread, the service's live graph across everything inside the block (a compound request of
        several queries); yields it. Inside an outer pin it reuses that graph; the outermost block releases it.
        """
        if self._pin.graph is not None:
            yield self._pin.graph
            return
        self._pin.graph = self.graph_service.graph
        try:
            yield self._pin.graph
        finally:
            self._pin.graph = None

    @_one_graph
    def personalized_pagerank(
        self,
        query_nodes: List[str],
        alpha: float = 0.85,
        max_iter: int = 100,
        tol: float = 1e-6,
        fill: Sequence[str] = (),
        keyword: Sequence[str] = (),
    ) -> Dict[str, float]:
        """
        Run Personalized PageRank from query nodes with fallback.

        Args:
            query_nodes: List of entity node IDs to start from
            fill: The query nodes that are fill seeds (their weight is capped)
            keyword: The query nodes that are keyword seeds (1 + 1/degree)
            alpha: Damping factor (0.85 = 85% follow edges, 15% teleport)
            max_iter: Maximum iterations for convergence
            tol: Convergence tolerance

        Returns:
            Dict mapping node_id -> PPR score (sum = 1.0)
        """
        personalization: Dict[str, float] = {}
        try:
            # Validate nodes exist in graph
            valid_nodes = self._validate_nodes(query_nodes)
            if not valid_nodes:
                logger.warning("No valid query nodes found")
                return {}

            # Create personalization vector (1/degree; keyword seeds 1 more; fill capped)
            personalization = self._create_personalization_vector(
                valid_nodes, fill, keyword
            )

            # Run NetworkX PageRank
            ppr_scores = self._execute_pagerank(
                personalization=personalization, alpha=alpha, max_iter=max_iter, tol=tol
            )

            logger.info(f"PPR converged with {len(ppr_scores)} scores")
            return ppr_scores

        except nx.PowerIterationFailedConvergence as e:
            logger.warning(f"PPR failed to converge: {e}, trying fallback")
            return self._ppr_fallback(query_nodes, personalization, alpha)
        except Exception as e:
            logger.error(f"PPR execution failed: {e}")
            raise

    # ISS-005 FIX: PPR helper methods extracted to PPRAlgorithmsMixin:
    # - _ppr_fallback, _degree_centrality_fallback, _validate_nodes, _create_personalization_vector
    # This reduces graph_query_engine.py from ~573 LOC to ~460 LOC (20% reduction)

    @_one_graph
    def rank_chunks_by_ppr(
        self,
        ppr_scores: Dict[str, float],
        top_k: int = 10,
        eligible: Optional[set] = None,
    ) -> List[Tuple[str, float]]:
        """
        Rank chunks by aggregated PPR scores.

        For each chunk, sum PPR scores of entities mentioned in the chunk.

        Args:
            ppr_scores: Dict of node_id -> PPR score
            top_k: Number of top results to return
            eligible: Optional (1D filters): rank only these chunk ids, before the top_k cut

        Returns:
            List of (chunk_id, score) tuples, sorted by score descending
        """
        if not ppr_scores:
            logger.warning("Empty PPR scores provided")
            return []

        chunk_scores = {}

        # Get all chunk nodes
        for node_id in self.graph.nodes():
            node_data = self.graph.nodes[node_id]

            # Only process chunk nodes
            if node_data.get("type") != "chunk" or (
                eligible is not None and node_id not in eligible
            ):
                continue

            # Get entities mentioned in chunk
            mentioned_entities = self._get_mentioned_entities(node_id)

            # Sum PPR scores for mentioned entities
            chunk_score = sum(
                ppr_scores.get(entity, 0.0) for entity in mentioned_entities
            )

            if chunk_score > 0.0:
                chunk_scores[node_id] = chunk_score

        # Sort by score descending (stable: exact ties keep graph insertion order)
        ranked_chunks = sorted(chunk_scores.items(), key=lambda x: x[1], reverse=True)

        logger.info(f"Ranked {len(ranked_chunks)} chunks by PPR scores")
        # Reported score = primary / (1 + 1e-3 * (rank - 1)): positive and strictly
        # decreasing, so exact ties still read in returned order. Order is unchanged.
        return [
            (chunk_id, score / (1.0 + 1e-3 * i))
            for i, (chunk_id, score) in enumerate(ranked_chunks[:top_k])
        ]

    def _get_mentioned_entities(self, chunk_id: str) -> List[str]:
        """
        Get entities mentioned in chunk.

        Follows 'mentions' edges from chunk to entity nodes.

        Args:
            chunk_id: Chunk node ID

        Returns:
            List of entity node IDs
        """
        mentioned = []

        # Get outgoing edges from chunk
        for successor in self.graph.successors(chunk_id):
            edge_data = self.graph.get_edge_data(chunk_id, successor)

            # Check if edge type is 'mentions'
            if edge_data and edge_data.get("type") == "mentions":
                mentioned.append(successor)

        return mentioned

    @_one_graph
    def get_entity_neighbors(
        self, entity_id: str, edge_type: Optional[str] = None
    ) -> List[str]:
        """
        Get neighboring entities connected to entity.

        Args:
            entity_id: Entity node ID
            edge_type: Optional edge type filter (e.g., 'similar_to')

        Returns:
            List of neighbor entity IDs
        """
        if not self.graph.has_node(entity_id):
            logger.warning(f"Entity not in graph: {entity_id}")
            return []

        neighbors = []

        # Get all successors
        for successor in self.graph.successors(entity_id):
            edge_data = self.graph.get_edge_data(entity_id, successor)

            # Filter by edge type if specified
            if edge_type is None or edge_data.get("type") == edge_type:
                neighbors.append(successor)

        logger.debug(f"Found {len(neighbors)} neighbors for {entity_id}")
        return neighbors

    @_one_graph
    def multi_hop_search(
        self,
        start_nodes: List[str],
        max_hops: int = 3,
        edge_types: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Find entities reachable within max_hops using BFS.

        Args:
            start_nodes: Starting entity node IDs
            max_hops: Maximum hops to traverse (default 3)
            edge_types: Filter by edge types (None = all types)

        Returns:
            Dict with:
                - 'entities': List of reachable entity IDs
                - 'paths': Dict mapping entity -> shortest path
                - 'distances': Dict mapping entity -> hop distance
        """
        try:
            # ISS-007 FIX: Initialize BFS with context object
            ctx = self._init_bfs(start_nodes)

            # BFS traversal
            while ctx.queue:
                current, distance, path = ctx.queue.popleft()

                # Stop if max hops reached
                if distance >= max_hops:
                    continue

                # Explore neighbors (now 6 params instead of 10 - NASA compliant)
                self._explore_neighbors(current, distance, path, edge_types, ctx)

            logger.info(
                f"Multi-hop search found {len(ctx.entities)} entities "
                f"within {max_hops} hops"
            )

            return {
                "entities": list(ctx.entities),
                "paths": ctx.paths,
                "distances": ctx.distances,
            }

        except Exception as e:
            logger.error(f"Multi-hop search failed: {e}")
            raise

    def _init_bfs(self, start_nodes: List[str]) -> BFSContext:
        """
        Initialize BFS data structures.

        ISS-007 FIX: Returns BFSContext instead of tuple for better encapsulation.

        Args:
            start_nodes: Starting nodes for BFS

        Returns:
            BFSContext with initialized queue, visited, distances, paths, entities
        """
        ctx = BFSContext()
        ctx.entities = set(start_nodes)

        for node in start_nodes:
            if self.graph.has_node(node):
                ctx.queue.append((node, 0, [node]))
                ctx.visited.add(node)
                ctx.distances[node] = 0
                ctx.paths[node] = [node]
            else:
                logger.debug(f"Start node not in graph: {node}")

        return ctx

    def _explore_neighbors(
        self,
        current: str,
        distance: int,
        path: List[str],
        edge_types: Optional[List[str]],
        ctx: BFSContext,
    ) -> None:
        """
        Explore neighbors during BFS traversal.

        ISS-007 FIX: Reduced from 10 parameters to 6 (NASA compliant).
        BFS state now encapsulated in BFSContext.

        Args:
            current: Current node
            distance: Current distance from start
            path: Current path
            edge_types: Edge type filter
            ctx: BFS context containing queue, visited, distances, paths, entities
        """
        for neighbor in self.graph.successors(current):
            # Filter by edge type if specified
            if edge_types:
                edge_data = self.graph.get_edge_data(current, neighbor)
                if edge_data.get("type") not in edge_types:
                    continue

            # Skip if already visited
            if neighbor in ctx.visited:
                continue

            ctx.visited.add(neighbor)
            new_distance = distance + 1
            new_path = path + [neighbor]

            ctx.distances[neighbor] = new_distance
            ctx.paths[neighbor] = new_path

            # Add entity nodes to results
            node_data = self.graph.nodes[neighbor]
            if node_data.get("type") == "entity":
                ctx.entities.add(neighbor)

            ctx.queue.append((neighbor, new_distance, new_path))

    @_one_graph
    def expand_with_synonyms(
        self, entity_nodes: List[str], max_synonyms: int = 5
    ) -> List[str]:
        """
        Expand entity list with synonyms from graph.

        Traverses SIMILAR_TO edges to find semantically similar entities.

        Args:
            entity_nodes: List of entity node IDs
            max_synonyms: Max synonyms per entity

        Returns:
            Expanded list including original nodes + synonyms
        """
        try:
            expanded = set(entity_nodes)

            for entity in entity_nodes:
                if not self.graph.has_node(entity):
                    logger.debug(f"Entity not in graph: {entity}")
                    continue

                # Find SIMILAR_TO edges
                synonym_count = 0
                for neighbor in self.graph.successors(entity):
                    edge_data = self.graph.get_edge_data(entity, neighbor)
                    if edge_data.get("type") == "similar_to":
                        expanded.add(neighbor)
                        synonym_count += 1

                        if synonym_count >= max_synonyms:
                            break

            logger.debug(
                f"Expanded {len(entity_nodes)} entities to "
                f"{len(expanded)} with synonyms"
            )

            return list(expanded)

        except Exception as e:
            logger.error(f"Synonym expansion failed: {e}")
            return entity_nodes

    @_one_graph
    def get_entity_neighborhood(
        self, entity_id: str, hops: int = 1, include_chunks: bool = True
    ) -> Dict[str, List[str]]:
        """
        Get N-hop neighborhood of entity.

        Args:
            entity_id: Entity node ID
            hops: Number of hops (default 1)
            include_chunks: Include connected chunk nodes

        Returns:
            Dict with 'entities' and optionally 'chunks' lists
        """
        try:
            if not self.graph.has_node(entity_id):
                logger.warning(f"Entity not in graph: {entity_id}")
                return {"entities": [], "chunks": []}

            # Use multi_hop_search to find neighborhood
            result = self.multi_hop_search(start_nodes=[entity_id], max_hops=hops)

            entities = result["entities"]

            # Get connected chunks if requested
            chunks = []
            if include_chunks:
                chunks = self._get_connected_chunks(entities)

            logger.debug(
                f"Found {len(entities)} entities and "
                f"{len(chunks)} chunks in {hops}-hop neighborhood"
            )

            return {"entities": entities, "chunks": chunks}

        except Exception as e:
            logger.error(f"Get entity neighborhood failed: {e}")
            return {"entities": [], "chunks": []}

    def _get_connected_chunks(self, entity_nodes: List[str]) -> List[str]:
        """
        Get chunks connected to entity nodes.

        Args:
            entity_nodes: List of entity node IDs

        Returns:
            List of chunk node IDs
        """
        chunks = set()

        for entity in entity_nodes:
            if not self.graph.has_node(entity):
                continue

            # Find chunks that mention this entity (incoming edges)
            for predecessor in self.graph.predecessors(entity):
                node_data = self.graph.nodes[predecessor]
                edge_data = self.graph.get_edge_data(predecessor, entity)

                # Check if it's a chunk mentioning the entity
                if (
                    node_data.get("type") == "chunk"
                    and edge_data.get("type") == "mentions"
                ):
                    chunks.add(predecessor)

        return list(chunks)

    @_one_graph
    def retrieve_multi_hop(
        self,
        query: str,
        max_hops: int = 3,
        top_k: int = 5,
        eligible: Optional[set] = None,
    ) -> List[Dict[str, Any]]:
        """
        Graph retrieval: phrase-matched seeds, PPR, and chunk ranking.

        This is the main interface expected by TierQueryMixin._query_hipporag_tier().
        Wraps lower-level methods to provide unified retrieval.

        Args:
            query: User query text
            max_hops: Unused; PPR already spreads over the graph from the seeds
            top_k: Number of top results to return (default 5)

        Returns:
            List of dicts with chunk_id, text, ppr_score, metadata
        """
        try:
            # 1. Seed entities whose names appear in the query
            query_entities = self._extract_query_entities(query)
            if not query_entities:
                logger.debug("No query entities extracted, returning empty")
                return []

            # 2. Seeds go straight to PPR. Successor-only BFS from an entity (a sink
            # under chunk -> entity edges) reached nothing but the seed itself.
            ppr_scores = self.personalized_pagerank(
                query_nodes=query_entities, alpha=0.85
            )

            if not ppr_scores:
                logger.debug("No PPR scores computed, returning empty")
                return []

            # 4. Rank chunks by aggregated PPR scores
            ranked_chunks = self.rank_chunks_by_ppr(
                ppr_scores, top_k=top_k, eligible=eligible
            )

            # 4. Format results with text and metadata
            results = []
            for chunk_id, score in ranked_chunks:
                results.append(
                    {
                        "chunk_id": chunk_id,
                        "text": self._get_chunk_text(chunk_id),
                        "ppr_score": score,
                        "score": score,
                        "metadata": self._get_chunk_metadata(chunk_id),
                    }
                )

            logger.info(f"retrieve_multi_hop returned {len(results)} results")
            return results

        except Exception as e:
            logger.error(f"retrieve_multi_hop failed: {e}")
            raise

    @_one_graph
    def query(
        self, query: str, max_hops: int = 3, top_k: int = 10
    ) -> List[Dict[str, Any]]:
        """
        Execute graph query using multi-hop retrieval.

        Args:
            query: Query text
            max_hops: Maximum hops
            top_k: Number of results

        Returns:
            List of results with chunk metadata
        """
        return self.retrieve_multi_hop(query=query, max_hops=max_hops, top_k=top_k)

    def _entity_name(self, node_id: str) -> str:
        """Normalized name: node text, then metadata text, metadata name, node id."""
        node_data = self.graph.nodes[node_id]
        metadata = node_data.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        name = (
            node_data.get("text")
            or metadata.get("text")
            or metadata.get("name")
            or node_id.replace("_", " ")
        )
        return _normalize_phrase(name)

    def _extract_query_entities(self, query: str) -> List[str]:
        """
        Entity nodes whose whole name appears in the query as a phrase.

        Names under 3 chars, stopwords and pure digits never match. Nodes sharing
        one name collapse to one: the node whose id is the canonical id (name with
        spaces as '_'), else the lowest degree, then the lowest id.

        Args:
            query: User query text

        Returns:
            Matching entity node IDs, rarest (lowest degree) first
        """
        padded = f" {_normalize_phrase(query)} "
        best: Dict[str, Tuple[bool, int, str]] = {}
        for node_id, node_data in self.graph.nodes(data=True):
            if node_data.get("type") != "entity":
                continue
            name = self._entity_name(node_id)
            if (
                len(name) < 3
                or name in _PHRASE_STOPWORDS
                or name.isdigit()
                or f" {name} " not in padded
            ):
                continue
            key = (
                node_id != name.replace(" ", "_"),
                self.graph.degree(node_id),
                node_id,
            )
            if name not in best or key < best[name]:
                best[name] = key

        matching_entities = [
            node_id for _, _, node_id in sorted(best.values(), key=lambda k: k[1:])
        ]
        logger.debug(f"Extracted {len(matching_entities)} entities from query")
        return matching_entities

    def _get_chunk_text(self, chunk_id: str) -> str:
        """
        Get text content of a chunk node.

        Args:
            chunk_id: Chunk node ID

        Returns:
            Chunk text content or empty string
        """
        if not self.graph.has_node(chunk_id):
            return ""

        node_data = self.graph.nodes[chunk_id]
        # Ingestion stores the chunk body under metadata["text"] -- the live
        # source (167/197 chunks) and the field HippoRagService reads. Check it
        # first; fall back to top-level text/content for legacy nodes. First
        # non-empty body wins (an empty string is treated as "no body").
        metadata = node_data.get("metadata")
        if isinstance(metadata, dict):
            text = metadata.get("text") or metadata.get("content")
            if text:
                return text
        return node_data.get("text") or node_data.get("content") or ""

    def _get_chunk_metadata(self, chunk_id: str) -> Dict[str, Any]:
        """
        Get metadata of a chunk node.

        Args:
            chunk_id: Chunk node ID

        Returns:
            Dict of chunk metadata
        """
        if not self.graph.has_node(chunk_id):
            return {}

        node_data = self.graph.nodes[chunk_id]

        # Extract metadata fields (exclude text content)
        metadata = {}
        for key, value in node_data.items():
            if key not in ("text", "content"):
                metadata[key] = value

        return metadata
