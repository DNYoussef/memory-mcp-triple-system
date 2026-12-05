"""
HippoRagService - Graph-based retrieval using Personalized PageRank.

Implements HippoRAG (NeurIPS'24) for multi-hop reasoning and context-aware
retrieval. Uses knowledge graph + PPR instead of flat vector similarity.

NASA Rule 10 Compliant: All functions ≤60 LOC
"""

from dataclasses import dataclass
from typing import List, Dict, Any, Optional, Sequence, Tuple
from loguru import logger

from .graph_service import GraphService
from .entity_service import EntityService

MAX_TASK_HOPS = 10  # task recall bounds (1D): the worker is single threaded, so a request must stay small
MAX_TASK_RESULTS = 100


@dataclass
class QueryEntity:
    """Query entity with graph node mapping."""

    text: str
    type: str
    node_id: Optional[str]
    confidence: float


@dataclass
class RetrievalResult:
    """HippoRAG retrieval result."""

    chunk_id: str
    text: str
    score: float
    rank: int
    entities: List[str]
    metadata: Dict[str, Any]


class HippoRagService:
    """
    HippoRAG retrieval service using graph-based multi-hop reasoning.

    Based on NeurIPS'24 paper: Hippocampal Indexing for RAG.
    Uses Personalized PageRank on knowledge graph for context-aware retrieval.
    """

    def __init__(self, graph_service: GraphService, entity_service: EntityService):
        """
        Initialize HippoRAG service with dependencies.

        Args:
            graph_service: GraphService instance for graph operations
            entity_service: EntityService instance for entity extraction

        Raises:
            ValueError: If dependencies are None or invalid
        """
        if graph_service is None:
            raise ValueError("graph_service cannot be None")

        if entity_service is None:
            raise ValueError("entity_service cannot be None")

        self.graph_service = graph_service
        self.entity_service = entity_service

        # Initialize graph query engine (Day 2)
        from .graph_query_engine import GraphQueryEngine

        self.graph_query_engine = GraphQueryEngine(graph_service)

        logger.info("HippoRagService initialized")

    def retrieve(
        self, query: str, top_k: int = 5, alpha: float = 0.85
    ) -> List[RetrievalResult]:
        """
        Retrieve top-K chunks using HippoRAG (graph-based retrieval).

        Args:
            query: User query text
            top_k: Number of results to return
            alpha: PPR damping factor (default: 0.85)

        Returns:
            List of RetrievalResult objects sorted by relevance
        """
        logger.info(f"HippoRAG retrieve: '{query}' (top_k={top_k})")

        try:
            with self.graph_query_engine.one_graph():  # one graph from seed matching to formatting
                # Step 1+2: Extract entities (NER) and match to graph nodes.
                query_entities = self._extract_query_entities(query)
                query_nodes = self._match_entities_to_nodes(query_entities)

                # Fallback for short/keyword queries (e.g. "Tesla") where spaCy NER
                # extracts nothing from the lack of sentence context: match the
                # normalized query phrase and tokens directly against graph nodes.
                # Here these seeds keep 1/degree weights; retrieve_multi_hop, the
                # deployed path, weighs them 1 + 1/degree (keyword seeds).
                if not query_nodes:
                    query_nodes = self._match_query_tokens_to_nodes(query)

                if not query_nodes:
                    logger.warning(f"No query entities found in graph for: {query}")
                    return []

                # Step 3: Run PPR and rank chunks
                ranked_chunks = self._run_ppr_and_rank(query_nodes, alpha, top_k)
                if not ranked_chunks:
                    logger.warning("No chunks ranked")
                    return []

                # Step 4: Format results
                results = self._format_retrieval_results(ranked_chunks, query_nodes)

                logger.info(f"Retrieved {len(results)} chunks for query")
                return results

        except Exception as e:
            logger.error(f"Retrieve failed: {e}")
            return []

    def _run_ppr_and_rank(
        self, query_nodes: List[str], alpha: float, top_k: int
    ) -> List[Tuple[str, float]]:
        """
        Run Personalized PageRank and rank chunks.

        Args:
            query_nodes: List of query node IDs
            alpha: PPR damping factor
            top_k: Number of results to return

        Returns:
            List of (chunk_id, score) tuples
        """
        # Run PPR
        ppr_scores = self.graph_query_engine.personalized_pagerank(
            query_nodes=query_nodes, alpha=alpha
        )

        if not ppr_scores:
            logger.warning("PPR returned no scores")
            return []

        # Rank chunks
        ranked_chunks = self.graph_query_engine.rank_chunks_by_ppr(
            ppr_scores=ppr_scores, top_k=top_k
        )

        return ranked_chunks

    def _format_retrieval_results(
        self, ranked_chunks: List[Tuple[str, float]], query_nodes: List[str]
    ) -> List[RetrievalResult]:
        """
        Format ranked chunks as RetrievalResult objects.

        Args:
            ranked_chunks: List of (chunk_id, score) tuples
            query_nodes: List of query entity IDs

        Returns:
            List of RetrievalResult objects
        """
        results: List[RetrievalResult] = []

        for rank, (chunk_id, score) in enumerate(ranked_chunks, 1):
            # Get chunk metadata (from the request's pinned graph)
            node_data = self.graph_query_engine.graph.nodes[chunk_id]
            chunk_text = node_data.get("metadata", {}).get("text", "")

            result = RetrievalResult(
                chunk_id=chunk_id,
                text=chunk_text,
                score=float(score),
                rank=rank,
                entities=query_nodes,
                metadata=node_data.get("metadata", {}),
            )
            results.append(result)

        return results

    def _extract_query_entities(self, query: str) -> List[str]:
        """
        Extract entities from query using EntityService.

        Args:
            query: Query text

        Returns:
            List of normalized entity IDs
        """
        if not query or not query.strip():
            logger.debug("Empty query provided")
            return []

        try:
            # Extract entities using spaCy NER
            entities = self.entity_service.extract_entities(query, strict=True)

            # Normalize entity texts to IDs
            entity_ids = [self._normalize_entity_text(ent["text"]) for ent in entities]

            logger.debug(f"Extracted {len(entity_ids)} entities from query")
            return entity_ids

        except Exception as e:
            logger.error(f"Failed to extract query entities: {e}")
            raise

    def _match_entities_to_nodes(self, entities: List[str]) -> List[str]:
        """
        Match extracted entities to graph nodes.

        Args:
            entities: List of normalized entity IDs

        Returns:
            List of matched node IDs
        """
        matched_nodes = []

        for entity_id in entities:
            # Check for exact match in graph (the request's pinned graph)
            if entity_id in self.graph_query_engine.graph:
                matched_nodes.append(entity_id)
                logger.debug(f"Exact match found: {entity_id}")
            else:
                logger.debug(f"No match for entity: {entity_id}")

        logger.debug(f"Matched {len(matched_nodes)} entities to graph nodes")
        return matched_nodes

    def _normalize_entity_text(self, text: str) -> str:
        """
        Normalize entity text for ID generation.

        Args:
            text: Entity text

        Returns:
            Normalized text (lowercase, no spaces)
        """
        return text.lower().replace(" ", "_").replace(".", "")

    def _match_query_tokens_to_nodes(self, query: str) -> List[str]:
        """
        Fallback seed selection when NER extracts no entities.

        Matches the normalized whole-query phrase first (catches multi-word
        entities like "United States" -> "united_states") and then individual
        tokens, against existing graph entity nodes.

        Args:
            query: User query text

        Returns:
            List of matched node IDs (empty if none match)
        """
        if not query or not query.strip():
            return []

        candidates: List[str] = []
        seen = set()
        for raw in [query.strip()] + query.split():
            norm = self._normalize_entity_text(raw)
            if norm and norm not in seen:
                seen.add(norm)
                candidates.append(norm)

        return self._match_entities_to_nodes(candidates)

    def retrieve_from_task(
        self,
        bead: Any,
        indexer: Any,
        project: Any = None,
        max_hops: int = 1,
        top_k: int = 20,
    ) -> Dict[str, Any]:
        """Memories of one task (oracle-v2 CONTRACT, task recall), read-only.

        Seeds: every row whose metadata bead is exactly `bead` (the vector store is the seed authority; no Beads
        call). From the seeds' entities, follow entity->entity relations up to max_hops, collect the memories
        that mention any reached entity, keep the eligible ones (exact project membership; project=None means
        every project), THEN cut to top_k. Text and tags come from the vector store, never from the graph.
        status: ok, degraded (a seed has no graph node; direct memories are still returned) or invalid.
        """
        from ..stores.idem_v2 import project_labels, reply_metadata, valid_bead

        def bad_project(value: Any) -> bool:
            return value is not None and (
                not isinstance(value, str)
                or not value.strip()
                or any(ord(c) < 32 or ord(c) == 127 for c in value)
            )

        def count(value: Any, low: int, high: int) -> bool:
            return (
                isinstance(value, int)
                and not isinstance(value, bool)
                and low <= value <= high
            )

        if (
            not valid_bead(bead)
            or bad_project(project)
            or not count(max_hops, 0, MAX_TASK_HOPS)
            or not count(top_k, 1, MAX_TASK_RESULTS)
        ):
            return {"status": "invalid", "results": [], "seed_ids": []}

        def eligible(meta: Dict[str, Any]) -> bool:
            return project is None or project in project_labels(meta.get("project"))

        include = ["documents", "metadatas"]
        got = indexer.collection.get(where={"bead": bead}, include=include)
        rows = {
            cid: (text, meta or {})
            for cid, text, meta in zip(got["ids"], got["documents"], got["metadatas"])
            if eligible(meta or {})
        }
        seeds = sorted(rows)
        graph = self.graph_service.get_graph()
        degraded = any(cid not in graph for cid in seeds)

        def entities_of(nodes) -> set:
            return {
                t
                for n in nodes
                if n in graph
                for t in graph.successors(n)
                if graph.nodes[t].get("type") == "entity"
            }

        hop = {e: 0 for e in entities_of(seeds)}
        frontier = set(hop)
        for distance in range(1, max_hops + 1):
            frontier = {e for e in entities_of(frontier) if e not in hop}
            if not frontier:
                break
            hop.update({e: distance for e in frontier})
        reached: Dict[str, int] = {}
        for entity, distance in hop.items():
            for cid in graph.predecessors(entity):
                if graph.nodes[cid].get("type") == "chunk" and cid not in rows:
                    reached[cid] = min(distance, reached.get(cid, distance))
        if reached:
            more = indexer.collection.get(ids=sorted(reached), include=include)
            for cid, text, meta in zip(
                more["ids"], more["documents"], more["metadatas"]
            ):
                if eligible(meta or {}):
                    rows[cid] = (text, meta or {})
        # seeds score 1; a memory found through an entity d edges away from a seed's entity scores 1/(d + 2)
        scored = sorted(
            ((1.0 if cid in seeds else 1.0 / (reached[cid] + 2), cid) for cid in rows),
            key=lambda item: (-item[0], item[1]),
        )
        # P3: eligible() decided on the stored labels above; the reply shows the caller's project form
        results = [
            {
                "chunk_id": cid,
                "text": rows[cid][0],
                "score": score,
                "metadata": reply_metadata(rows[cid][1]),
            }
            for score, cid in scored[:top_k]
        ]
        return {
            "status": "degraded" if degraded else "ok",
            "results": results,
            "seed_ids": seeds,
        }

    def retrieve_multi_hop(
        self, query: str, max_hops: int = 3, top_k: int = 5
    ) -> List[RetrievalResult]:
        """
        Retrieve by PPR from the query's seed entities.

        Args:
            query: User query text
            max_hops: Unused; PPR already spreads over the graph from the seeds
            top_k: Number of results

        Returns:
            List of RetrievalResult dicts
        """
        logger.info(
            f"Multi-hop retrieve: '{query}' " f"(max_hops={max_hops}, top_k={top_k})"
        )

        try:
            with self.graph_query_engine.one_graph():  # one graph from seed matching to formatting
                # Seeds go straight to PPR (successor-only BFS from an entity sink
                # reached nothing but the seed itself).
                fill: List[str] = []  # the seeds the query did not name
                keyword: List[str] = []  # token matches, when NER named nothing
                query_nodes = self._get_query_nodes(query, fill, keyword)
                if not query_nodes:
                    return []

                results = self._ppr_rank_and_format(query_nodes, top_k, fill, keyword)

                logger.info(
                    f"Multi-hop retrieve found {len(results)} chunks "
                    f"using {len(query_nodes)} entities"
                )
                return results

        except Exception as e:
            logger.error(f"Multi-hop retrieve failed: {e}")
            raise

    def _get_query_nodes(
        self,
        query: str,
        fill: Optional[List[str]] = None,
        keyword: Optional[List[str]] = None,
    ) -> List[str]:
        """
        Extract entities from query and match to graph nodes.

        Args:
            query: User query text
            fill: If given, the fill seeds added below are also appended to it
            keyword: If given, the token-fallback seeds are also appended to it

        Returns:
            List of matched node IDs: the seeds the query named, then the fill seeds
        """
        query_entities = self._extract_query_entities(query)
        query_nodes = self._match_entities_to_nodes(query_entities)

        # Same keyword fallback as retrieve() for short queries where NER finds
        # nothing (the deployed seed path; oracle gate F queries a node id).
        if not query_nodes:
            query_nodes = self._match_query_tokens_to_nodes(query)
            if keyword is not None:
                keyword.extend(query_nodes)

        # Still < 2 nodes: fill up to 2 seeds with phrase matches (rarest
        # first) whose names are not already chosen. The cap keeps a pile of rare
        # phrase names from drowning the NER seed, and PPR holds each fill seed to
        # at most half a named seed's weight (_create_personalization_vector).
        if len(query_nodes) < 2:
            engine = self.graph_query_engine
            chosen = {engine._entity_name(n) for n in query_nodes}
            extra = [
                n
                for n in engine._extract_query_entities(query)
                if n not in query_nodes and engine._entity_name(n) not in chosen
            ]
            extra = extra[: 2 - len(query_nodes)]
            if fill is not None:
                fill.extend(extra)
            query_nodes = query_nodes + extra

        if not query_nodes:
            logger.warning(f"No query entities found in graph: {query}")
            return []

        return query_nodes

    def _ppr_rank_and_format(
        self,
        expanded_entities: List[str],
        top_k: int,
        fill: Sequence[str] = (),
        keyword: Sequence[str] = (),
    ) -> List[RetrievalResult]:
        """
        Run PPR, rank chunks, and format results.

        Args:
            expanded_entities: Expanded entity nodes
            top_k: Number of results
            fill: The entity nodes that are fill seeds (their weight is capped)
            keyword: The entity nodes that are keyword seeds (1 + 1/degree)

        Returns:
            List of RetrievalResult objects
        """
        # Run PPR on expanded entity set
        ppr_scores = self.graph_query_engine.personalized_pagerank(
            query_nodes=expanded_entities, alpha=0.85, fill=fill, keyword=keyword
        )

        if not ppr_scores:
            logger.warning("PPR returned no scores")
            return []

        # Rank chunks
        ranked_chunks = self.graph_query_engine.rank_chunks_by_ppr(
            ppr_scores=ppr_scores, top_k=top_k
        )

        if not ranked_chunks:
            logger.warning("No chunks ranked")
            return []

        # Format results
        return self._format_retrieval_results(ranked_chunks, expanded_entities)
