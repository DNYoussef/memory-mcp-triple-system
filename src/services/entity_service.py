"""
EntityService - spaCy-based Named Entity Recognition.

Extracts entities from text and integrates with GraphService.
Provides entity extraction, filtering, and graph integration.

NASA Rule 10 Compliant: All functions ≤60 LOC
"""

from pathlib import Path
from typing import List, Dict, Any, Optional, Set
import json
import re
from loguru import logger
from difflib import SequenceMatcher
import networkx as nx

from .graph_service import GraphService

_MODEL_CACHE: Dict[str, Any] = {}
_PATTERNS_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "entity_patterns.jsonl"
)


def _add_display_ruler(nlp, path: Path = _PATTERNS_PATH) -> None:
    """Install domain patterns as a DISABLED entity_ruler.

    nlp(text) skips disabled components, so ingestion and query seeding keep the
    plain model; only EntityService.extract_entities_for_display applies the ruler.
    A missing, empty or malformed pattern file means no ruler.
    """
    if "entity_ruler" in nlp.component_names:
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        patterns = [json.loads(line) for line in lines if line.strip()]
        if not patterns:
            raise ValueError("no patterns")
        ruler = nlp.add_pipe(
            "entity_ruler",
            last=True,
            config={"overwrite_ents": True, "phrase_matcher_attr": "LOWER"},
        )
        ruler.add_patterns(patterns)
        nlp.disable_pipe("entity_ruler")
    except Exception as e:
        if "entity_ruler" in nlp.component_names:
            nlp.remove_pipe("entity_ruler")
        logger.warning(f"No display entity ruler from {path}: {e}")


def load_spacy_model(model_name: str = "en_core_web_sm"):
    """Load spaCy model with auto-download and caching. Lazy imports spacy."""
    if model_name in _MODEL_CACHE:
        return _MODEL_CACHE[model_name]

    try:
        import spacy
        from spacy.cli import download as spacy_download
    except ImportError:
        logger.warning("spaCy not installed - entity extraction disabled")
        return None

    try:
        nlp = spacy.load(model_name)
    except OSError:
        logger.info("Downloading spaCy model: %s", model_name)
        spacy_download(model_name)
        nlp = spacy.load(model_name)

    if nlp is not None:
        _add_display_ruler(nlp)
    _MODEL_CACHE[model_name] = nlp
    return nlp


class EntityService:
    """
    Service for extracting named entities using spaCy.

    Provides NER capabilities and integration with GraphService.
    """

    # Entity types we care about (from spaCy)
    ENTITY_TYPES = {
        "PERSON",  # People, including fictional
        "ORG",  # Organizations
        "GPE",  # Geopolitical entities (countries, cities, states)
        "DATE",  # Absolute or relative dates/periods
        "TIME",  # Times smaller than a day
        "MONEY",  # Monetary values
        "PRODUCT",  # Objects, vehicles, foods, etc.
        "EVENT",  # Named hurricanes, battles, wars, sports events
        "LAW",  # Named documents made into laws
        "NORP",  # Nationalities, religious/political groups
        "FAC",  # Buildings, airports, highways, bridges
        "LOC",  # Non-GPE locations, mountain ranges, bodies of water
    }

    def __init__(self, model_name: str = "en_core_web_sm"):
        """
        Initialize EntityService with spaCy model.

        Args:
            model_name: spaCy model name (default: en_core_web_sm)
        """
        self.nlp = load_spacy_model(model_name)
        logger.info(f"Loaded spaCy model: {model_name}")

    def extract_entities(self, text: str, strict: bool = False) -> List[Dict[str, Any]]:
        """
        Extract all entities from text.

        Args:
            text: Input text to analyze

        Returns:
            List of entity dictionaries
        """
        if not text or not text.strip():
            return []

        if self.nlp is None:
            return self._regex_extract_entities(text)

        try:
            doc = self.nlp(text)

            entities = []
            for ent in doc.ents:
                entities.append(
                    {
                        "text": ent.text,
                        "type": ent.label_,
                        "start": ent.start_char,
                        "end": ent.end_char,
                    }
                )

            logger.debug(f"Extracted {len(entities)} entities from text")
            return entities

        except Exception as e:
            logger.error(f"Failed to extract entities: {e}")
            if strict:  # K7: a query path must see the fault, not "no entities"
                raise
            return []

    # Compiled regex patterns for fallback NER
    _DATE_RE = re.compile(
        r"\b(?:January|February|March|April|May|June|July|August|"
        r"September|October|November|December)\s+\d{1,2}(?:,?\s+\d{4})?\b"
    )
    _MULTI_PROPER_RE = re.compile(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)\b")
    _SINGLE_PROPER_RE = re.compile(r"(?<=[a-z]\s)([A-Z][a-z]{2,})\b")
    _ACRONYM_RE = re.compile(r"\b([A-Z]{2,})\b")

    def _regex_extract_entities(self, text: str) -> List[Dict[str, Any]]:
        """Regex fallback for entity extraction when spaCy is unavailable."""
        entities: List[Dict[str, Any]] = []

        # DATE patterns (month day, year)
        for m in self._DATE_RE.finditer(text):
            entities.append(
                {
                    "text": m.group(),
                    "type": "DATE",
                    "start": m.start(),
                    "end": m.end(),
                }
            )

        # Multi-word proper nouns → PERSON heuristic
        for m in self._MULTI_PROPER_RE.finditer(text):
            if not self._overlaps_existing(entities, m.start(), m.end()):
                entities.append(
                    {
                        "text": m.group(),
                        "type": "PERSON",
                        "start": m.start(),
                        "end": m.end(),
                    }
                )

        # Single capitalized words mid-sentence → ORG heuristic
        for m in self._SINGLE_PROPER_RE.finditer(text):
            s, e = m.start(1), m.end(1)
            if not self._overlaps_existing(entities, s, e):
                entities.append(
                    {
                        "text": m.group(1),
                        "type": "ORG",
                        "start": s,
                        "end": e,
                    }
                )

        # All-caps acronyms (USA, NASA, IBM) → ORG heuristic
        for m in self._ACRONYM_RE.finditer(text):
            s, e = m.start(1), m.end(1)
            if not self._overlaps_existing(entities, s, e):
                entities.append(
                    {
                        "text": m.group(1),
                        "type": "ORG",
                        "start": s,
                        "end": e,
                    }
                )

        return sorted(entities, key=lambda ent: ent["start"])

    @staticmethod
    def _overlaps_existing(entities: List[Dict], start: int, end: int) -> bool:
        """Check if span overlaps any existing entity."""
        return any(
            e["start"] <= start < e["end"] or e["start"] < end <= e["end"]
            for e in entities
        )

    def extract_entities_by_type(
        self, text: str, entity_types: List[str], strict: bool = False
    ) -> List[Dict[str, Any]]:
        """
        Extract entities filtered by type.

        Args:
            text: Input text to analyze
            entity_types: List of entity types to extract

        Returns:
            List of filtered entity dictionaries
        """
        all_entities = self.extract_entities(text, strict=strict)

        # Filter by requested types
        filtered = [ent for ent in all_entities if ent["type"] in entity_types]

        logger.debug(f"Filtered to {len(filtered)} entities of types {entity_types}")
        return filtered

    def extract_entities_for_display(
        self, text: str, entity_types: List[str]
    ) -> List[Dict[str, Any]]:
        """Entities for the entity_extraction tool: plain NER plus the domain ruler."""
        if self.nlp is None:
            return self.extract_entities_by_type(text, entity_types)
        doc = self.nlp(text)
        if "entity_ruler" in self.nlp.component_names:
            doc = self.nlp.get_pipe("entity_ruler")(doc)
        return [
            {
                "text": ent.text,
                "type": ent.label_,
                "start": ent.start_char,
                "end": ent.end_char,
            }
            for ent in doc.ents
            if ent.label_ in entity_types
        ]

    def add_entities_to_graph(
        self, chunk_id: str, text: str, graph_service: GraphService
    ) -> Dict[str, Any]:
        """
        Extract entities and add to graph.

        Args:
            chunk_id: Chunk identifier
            text: Text to extract entities from
            graph_service: GraphService instance

        Returns:
            Dictionary with stats (entities added, relationships created)
        """
        try:
            entities = self.extract_entities(text)

            entities_added = self._create_entity_nodes(entities, graph_service)
            relationships_created = self._create_mention_relationships(
                chunk_id, entities, graph_service
            )

            logger.info(
                f"Added {entities_added} entities and "
                f"{relationships_created} relationships for chunk {chunk_id}"
            )

            return {
                "entities_added": entities_added,
                "relationships_created": relationships_created,
                "entity_types": list(set(e["type"] for e in entities)),
            }

        except Exception as e:
            logger.error(f"Failed to add entities to graph: {e}")
            return {"entities_added": 0, "relationships_created": 0, "entity_types": []}

    def _create_entity_nodes(
        self, entities: List[Dict[str, Any]], graph_service: GraphService
    ) -> int:
        """
        Create entity nodes in graph.

        Args:
            entities: List of entity dictionaries
            graph_service: GraphService instance

        Returns:
            Number of entities added
        """
        entities_added = 0

        for ent in entities:
            entity_id = self._normalize_entity_text(ent["text"])

            success = graph_service.add_entity_node(
                entity_id,
                ent["type"],
                {"text": ent["text"], "start": ent["start"], "end": ent["end"]},
            )

            if success:
                entities_added += 1

        return entities_added

    def _create_mention_relationships(
        self, chunk_id: str, entities: List[Dict[str, Any]], graph_service: GraphService
    ) -> int:
        """
        Create mention relationships between chunk and entities.

        Args:
            chunk_id: Chunk identifier
            entities: List of entity dictionaries
            graph_service: GraphService instance

        Returns:
            Number of relationships created
        """
        relationships_created = 0

        for ent in entities:
            entity_id = self._normalize_entity_text(ent["text"])

            # FIX: Correct parameter order (source, relationship_type, target, metadata)
            success = graph_service.add_relationship(
                chunk_id,
                GraphService.EDGE_MENTIONS,
                entity_id,
                {
                    "entity_type": ent["type"],
                    "position": ent["start"],
                    "confidence": 0.8,  # Explicit confidence for Bayesian filtering
                },
            )

            if success:
                relationships_created += 1

        return relationships_created

    def get_entity_stats(self, text: str) -> Dict[str, int]:
        """
        Get entity counts by type.

        Args:
            text: Input text to analyze

        Returns:
            Dictionary of entity type counts
        """
        entities = self.extract_entities(text)

        # Count by type
        stats: Dict[str, int] = {}
        for ent in entities:
            entity_type = ent["type"]
            stats[entity_type] = stats.get(entity_type, 0) + 1

        return stats

    def deduplicate_entities(
        self, entities: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """
        Remove duplicate entities (same text and type).

        Args:
            entities: List of entity dictionaries

        Returns:
            Deduplicated list
        """
        seen = set()
        deduplicated = []

        for ent in entities:
            key = (self._normalize_entity_text(ent["text"]), ent["type"])

            if key not in seen:
                seen.add(key)
                deduplicated.append(ent)

        logger.debug(f"Deduplicated {len(entities)} entities to {len(deduplicated)}")
        return deduplicated

    def batch_extract_entities(self, texts: List[str]) -> List[List[Dict[str, Any]]]:
        """
        Extract entities from multiple texts (batch processing).

        Args:
            texts: List of text strings

        Returns:
            List of entity lists (one per input text)
        """
        if not texts:
            return []

        if self.nlp is None:
            return [self._regex_extract_entities(t) for t in texts]

        try:
            docs = list(self.nlp.pipe(texts))

            results = []
            for doc in docs:
                entities = []
                for ent in doc.ents:
                    entities.append(
                        {
                            "text": ent.text,
                            "type": ent.label_,
                            "start": ent.start_char,
                            "end": ent.end_char,
                        }
                    )
                results.append(entities)

            logger.debug(f"Batch extracted entities from {len(texts)} texts")
            return results

        except Exception as e:
            logger.error(f"Failed batch extraction: {e}")
            return [[] for _ in texts]

    def _normalize_entity_text(self, text: str) -> str:
        """
        Normalize entity text for ID generation.

        Args:
            text: Entity text

        Returns:
            Normalized text (lowercase, no spaces)
        """
        return text.lower().replace(" ", "_").replace(".", "")


# A v2 note's chunk node (idem_v2.chunk_ids). Its receipt names the nodes its edges point at; a repeat of the note
# verifies they still exist, so those entities are never merged away (they may absorb others).
V2_CHUNK_PREFIX = "mc2:"
# Numbers must match (David, 2026-11-24): two names whose ordered digit runs differ are different dates, amounts or
# counts however alike they read, so they are never merged.
_DIGIT_RUNS = re.compile(r"\d+")


def _norm(name: str) -> str:
    return name.lower().replace("_", " ").strip()


class EntityConsolidator:
    """
    Merge near-duplicate entity nodes of the knowledge graph.

    Two entity nodes (type "entity") of the same entity_type are duplicates when their normalized ids are at least
    similarity_threshold alike (difflib.SequenceMatcher ratio) and their ordered digit runs are equal. Chunk, note
    and concept nodes are never merged, nor entities of different entity_types. Deterministic: ids are visited in
    sorted order and ties break by id.
    """

    def __init__(self, similarity_threshold: float = 0.85):
        self.similarity_threshold = similarity_threshold
        logger.info(
            f"EntityConsolidator initialized with threshold={similarity_threshold}"
        )

    @staticmethod
    def receipt_targets(graph: nx.DiGraph) -> Set[str]:
        """Entities a v2 note's receipt points at: the successors of its chunk nodes."""
        return {
            t
            for n in graph
            if isinstance(n, str) and n.startswith(V2_CHUNK_PREFIX)
            for t in graph.successors(n)
        }

    def find_duplicate_entities(
        self, graph: nx.DiGraph, pinned: Optional[Set[str]] = None
    ) -> List[Set[str]]:
        """
        Groups (2+ ids each) of duplicate entities. Greedy, per entity_type in sorted id order: each unclaimed entity
        claims every later unclaimed one within the threshold. A group holds at most one pinned entity
        (receipt_targets), so no two of them are ever merged.
        """
        if pinned is None:
            pinned = self.receipt_targets(graph)
        blocks: Dict[Any, List[str]] = {}
        for node, attrs in graph.nodes(data=True):
            if attrs.get("type") == GraphService.NODE_TYPE_ENTITY and isinstance(
                node, str
            ):
                blocks.setdefault(attrs.get("entity_type"), []).append(node)
        groups: List[Set[str]] = []
        for kind in sorted(
            blocks, key=lambda k: (type(k).__name__, str(k))
        ):  # None and "None" stay apart
            groups.extend(self._groups_of(sorted(blocks[kind]), pinned))
        logger.info(f"Found {len(groups)} duplicate entity groups")
        return groups

    def _groups_of(self, ids: List[str], pinned: Set[str]) -> List[Set[str]]:
        """The same groups as _calculate_similarity(seed, other) >= threshold for every pair (seed first: ratio()
        is not symmetric), faster: one matcher per seed with seq1 = seed, and the two cheap upper bounds of ratio()
        on that same matcher (lengths, then character counts) before the full ratio, so a pair is skipped only when
        it cannot reach the threshold."""
        t = self.similarity_threshold
        names = [_norm(i) for i in ids]
        numbers = [_DIGIT_RUNS.findall(i) for i in ids]
        claimed = [False] * len(ids)
        matcher = SequenceMatcher(None)
        groups: List[Set[str]] = []
        for i, seed in enumerate(ids):
            if claimed[i]:
                continue
            claimed[i] = True
            group, has_pin = {seed}, seed in pinned
            matcher.set_seq1(names[i])
            for j in range(i + 1, len(ids)):
                if (
                    claimed[j]
                    or numbers[j] != numbers[i]
                    or (has_pin and ids[j] in pinned)
                ):
                    continue
                matcher.set_seq2(names[j])
                if (
                    matcher.real_quick_ratio() >= t
                    and matcher.quick_ratio() >= t
                    and matcher.ratio() >= t
                ):
                    group.add(ids[j])
                    claimed[j] = True
                    has_pin = has_pin or ids[j] in pinned
            if len(group) > 1:
                groups.append(group)
        return groups

    def merge_entities(
        self,
        graph: nx.DiGraph,
        entity_group: Set[str],
        canonical_name: Optional[str] = None,
    ) -> str:
        """
        Fold entity_group into one canonical node and return its id. Every edge between a member and a node outside
        the group is re-pointed to the canonical (where the canonical already has that edge, its data is kept);
        edges inside the group would become self-loops and are dropped. The canonical's attributes win, missing
        keys come from the other members in id order, chunk_ids are unioned, and merged_from lists the absorbed ids.
        """
        members = sorted(entity_group)
        if len(members) < 2:
            logger.warning("Entity group too small for merging, skipping")
            return members[0] if members else ""
        canon = canonical_name or self._select_canonical_entity(graph, entity_group)
        graph.nodes[canon].update(self._merge_attributes(graph, entity_group, canon))
        for m in members:
            if m == canon:
                continue
            for u in sorted(graph.predecessors(m), key=str):
                if u not in entity_group and not graph.has_edge(u, canon):
                    graph.add_edge(u, canon, **graph.edges[u, m])
            for v in sorted(graph.successors(m), key=str):
                if v not in entity_group and not graph.has_edge(canon, v):
                    graph.add_edge(canon, v, **graph.edges[m, v])
            graph.remove_node(m)
        logger.debug(f"Merged {len(members)} entities into '{canon}'")
        return canon

    def consolidate_all(self, graph: nx.DiGraph) -> Dict[str, Any]:
        """
        Find and merge every duplicate group (a pinned member is the group's canonical).

        Returns groups_found, entities_merged, canonical_entities and consolidation_rate (merged / nodes before).
        Refuses (RuntimeError, before any change) a multi-edge graph: re-pointing keyed parallel edges is not built.
        """
        if graph.is_multigraph():
            raise RuntimeError(
                "Refused: the graph is a multi-edge graph (MultiDiGraph); entity consolidation only "
                "handles graphs with one edge per node pair, so no entity was merged"
            )
        nodes_before = graph.number_of_nodes()
        pinned = self.receipt_targets(graph)
        groups = self.find_duplicate_entities(graph, pinned)
        canonical = [
            self.merge_entities(graph, g, min(g & pinned, default=None)) for g in groups
        ]
        merged = sum(len(g) - 1 for g in groups)
        rate = merged / nodes_before if nodes_before else 0.0
        logger.info(
            f"Consolidation complete: {len(groups)} groups, {merged} entities merged, rate={rate:.2%}"
        )
        return {
            "groups_found": len(groups),
            "entities_merged": merged,
            "canonical_entities": canonical,
            "consolidation_rate": rate,
        }

    def _calculate_similarity(self, entity1: str, entity2: str) -> float:
        """SequenceMatcher ratio of the normalized names (lowercase, underscores as spaces)."""
        return SequenceMatcher(None, _norm(entity1), _norm(entity2)).ratio()

    def _select_canonical_entity(
        self, graph: nx.DiGraph, entity_group: Set[str]
    ) -> str:
        """The member with the most edges; ties go to the smallest id."""
        return max(
            sorted(entity_group), key=lambda e: graph.degree(e) if e in graph else 0
        )

    def _merge_attributes(
        self, graph: nx.DiGraph, entity_group: Set[str], canonical: str
    ) -> Dict[str, Any]:
        """The canonical's attributes, then each missing key's first non-None value among the others in id order;
        chunk_ids unioned and sorted; merged_from = every id the canonical now stands for.
        """
        order = [canonical] + sorted(
            m for m in entity_group if m != canonical and m in graph
        )
        merged: Dict[str, Any] = {}
        chunk_ids: Set[str] = set()
        merged_from: Set[str] = set(order[1:])
        for m in order:
            attrs = graph.nodes[m]
            if isinstance(attrs.get("chunk_ids"), list):
                chunk_ids.update(attrs["chunk_ids"])
            merged_from.update(attrs.get("merged_from") or [])
            for key, value in attrs.items():
                if key not in merged and value is not None:
                    merged[key] = value
        if chunk_ids:
            merged["chunk_ids"] = sorted(chunk_ids)
        merged_from.discard(
            canonical
        )  # it may once have been absorbed into a member it now absorbs
        merged["merged_from"] = sorted(merged_from)
        return merged
