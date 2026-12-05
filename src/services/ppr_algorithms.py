"""
PPR Algorithms: Personalized PageRank and fallback algorithms.

Extracted from graph_query_engine.py for modularity.
NASA Rule 10 Compliant: All functions <=60 LOC
"""

from typing import List, Dict, Sequence
import networkx as nx
from loguru import logger


class PPRAlgorithmsMixin:
    """
    Mixin providing PPR algorithm methods for GraphQueryEngine.

    Requires:
        - self.graph: NetworkX graph instance
    """

    def _ppr_fallback(
        self, query_nodes: List[str], personalization: Dict[str, float], alpha: float
    ) -> Dict[str, float]:
        """
        Fallback PPR with relaxed tolerance, then degree centrality.

        Args:
            query_nodes: Original query nodes
            personalization: Personalization vector
            alpha: Damping factor

        Returns:
            Dict mapping node_id -> score
        """
        # Try with higher tolerance (1e-4 instead of 1e-6)
        try:
            ppr_scores = nx.pagerank(
                self.graph,
                alpha=alpha,
                personalization=personalization,
                max_iter=200,  # More iterations
                tol=1e-4,  # Relaxed tolerance
            )
            logger.info(
                f"PPR converged with relaxed tolerance: {len(ppr_scores)} scores"
            )
            return ppr_scores
        except nx.PowerIterationFailedConvergence:
            logger.warning("PPR still failed, using degree centrality fallback")
            return self._degree_centrality_fallback(query_nodes)

    def _execute_pagerank(
        self, personalization: Dict[str, float], alpha: float, max_iter: int, tol: float
    ) -> Dict[str, float]:
        """
        Execute NetworkX pagerank with provided personalization.

        P4-2: Uses LRU cache keyed on frozen personalization + params.
        Cache is invalidated when graph structure changes (node/edge count).

        Args:
            personalization: Personalization vector
            alpha: Damping factor
            max_iter: Maximum iterations
            tol: Convergence tolerance

        Returns:
            Dict mapping node_id -> score
        """
        cache_key = (
            frozenset(personalization.items()),
            alpha,
            max_iter,
            tol,
            self._graph_structure_signature(),
        )
        cache = getattr(self, "_ppr_cache", None)
        if cache is None:
            cache = {}
            setattr(self, "_ppr_cache", cache)

        if cache_key not in cache:
            if len(cache) >= 64:
                cache.pop(next(iter(cache)))
            cache[cache_key] = self._calculate_pagerank(cache_key)
        return cache[cache_key]

    def _graph_structure_signature(self) -> tuple:
        """Hash-equivalent structural signature for cache invalidation."""
        nodes = tuple(sorted(str(node) for node in self.graph.nodes))
        edges = tuple(
            sorted(
                (
                    str(source),
                    str(target),
                    tuple(
                        sorted((str(key), repr(value)) for key, value in data.items())
                    ),
                )
                for source, target, data in self.graph.edges(data=True)
            )
        )
        return nodes, edges

    def _calculate_pagerank(self, cache_key: tuple) -> Dict[str, float]:
        """Calculate PPR for a cache key. cache_key includes graph structure."""
        personalization_items, alpha, max_iter, tol, _signature = cache_key
        return nx.pagerank(
            self.graph,
            alpha=alpha,
            personalization=dict(personalization_items),
            max_iter=max_iter,
            tol=tol,
        )

    def _degree_centrality_fallback(self, query_nodes: List[str]) -> Dict[str, float]:
        """
        Fallback to degree centrality when PPR fails.

        Provides reasonable ranking based on node connectivity.

        Args:
            query_nodes: Query nodes to boost

        Returns:
            Dict mapping node_id -> centrality score
        """
        try:
            # Use degree centrality as fallback
            centrality = nx.degree_centrality(self.graph)

            # Boost query nodes
            for node in query_nodes:
                if node in centrality:
                    centrality[node] *= 2.0

            # Normalize
            total = sum(centrality.values())
            if total > 0:
                centrality = {k: v / total for k, v in centrality.items()}

            logger.info(
                f"Using degree centrality fallback: {len(centrality)} scores "
                "(PPR convergence failed)"
            )
            return centrality

        except Exception as e:
            logger.error(f"Degree centrality fallback failed: {e}")
            raise

    def _validate_nodes(self, nodes: List[str]) -> List[str]:
        """
        Validate that nodes exist in graph.

        Args:
            nodes: List of node IDs

        Returns:
            List of valid node IDs (exist in graph)
        """
        valid_nodes = []

        for node in nodes:
            if self.graph.has_node(node):
                valid_nodes.append(node)
            else:
                logger.debug(f"Node not in graph: {node}")

        logger.debug(f"Validated {len(valid_nodes)}/{len(nodes)} nodes")
        return valid_nodes

    def _create_personalization_vector(
        self,
        nodes: List[str],
        fill: Sequence[str] = (),
        keyword: Sequence[str] = (),
    ) -> Dict[str, float]:
        """
        Create personalization vector weighting each query node by 1/degree.

        A rare seed is more specific than a hub, so it gets more of the restart mass.
        A keyword seed (a token match used because NER named nothing) weighs
        1 + 1/degree: nothing says the rare word is the one that was meant, so any two
        distinct keyword seeds together weigh more than any one. Rarity still counts:
        it orders equal numbers of seeds, and two rare seeds can outweigh three common
        ones. Seeds of equal degree still tie. The whole query phrase can be a seed
        beside its words.
        A fill seed (a phrase match added to top up the seeds the query named) only
        refines them: however rare it is, its restart weight is at most half that of
        the weakest named seed. Both rules bound restart mass, not the final ranking:
        entity links can pass a seed's mass on to other entities of its chunks.

        Args:
            nodes: List of node IDs
            fill: The nodes among them that are fill seeds
            keyword: The nodes among them that are keyword seeds

        Returns:
            Dict mapping node_id -> weight (sum = 1.0)
        """
        if not nodes:
            return {}

        weights = {node: 1.0 / max(1, self.graph.degree(node)) for node in nodes}
        # a keyword seed: one for the match, on top of its 1/degree
        weights = {n: w + 1.0 if n in keyword else w for n, w in weights.items()}
        named = [w for node, w in weights.items() if node not in fill]
        if named:
            # ponytail: fixed one-half cap; make it a setting when a measured query
            # needs another share
            cap = min(named) / 2
            weights = {
                node: min(w, cap) if node in fill else w for node, w in weights.items()
            }
        total = sum(weights.values())
        personalization = {node: w / total for node, w in weights.items()}

        logger.debug(f"Created personalization vector: {len(nodes)} nodes")
        return personalization
