"""
Request Router Module - Tool execution and routing.

Handles all MCP tool calls and routes to appropriate handlers.
Extracted from stdio_server.py as part of MEM-CLEAN-003.

NASA Rule 10 Compliant: All functions <=60 LOC
"""

import json
import time
import asyncio
import threading
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional, TYPE_CHECKING

from loguru import logger
from ..modes.mode_detector import ModeDetector
from ..nexus import metadata_filter
from ..stores import durable_ack

if TYPE_CHECKING:
    from .service_wiring import NexusSearchTool

REQUIRED_TAGS = ["who", "when", "project", "why"]
MODE_DETECTOR = ModeDetector()


# === Metadata Helpers ===


def _normalize_metadata_tags(metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize tag case (uppercase to lowercase)."""
    normalized = dict(metadata)
    for tag in REQUIRED_TAGS:
        upper = tag.upper()
        if upper in normalized and tag not in normalized:
            normalized[tag] = normalized[upper]
    return normalized


def _validate_metadata(metadata: Dict[str, Any]) -> tuple[bool, List[str]]:
    """Validate required metadata tags."""
    if metadata is None:
        return False, REQUIRED_TAGS
    missing = [tag for tag in REQUIRED_TAGS if not metadata.get(tag)]
    return len(missing) == 0, missing


def _autofill_metadata(metadata: Dict[str, Any], missing: List[str]) -> Dict[str, Any]:
    """Autofill missing metadata tags.

    1C: the same values as the HTTP transport. No date is generated into the caller's metadata (generated clocks
    never enter a note's identity), and an omitted project is left to the ingestion service, which applies the
    configured default (MEMORY_MCP_PROJECT) or "untagged"."""
    if "who" in missing:
        metadata["who"] = "unknown"
    if "why" in missing:
        metadata["why"] = "unspecified"
    return metadata


def _get_tagging_policy(config: Dict[str, Any]) -> Dict[str, bool]:
    """Get tagging policy from config."""
    tagging = config.get("tagging", {})
    return {
        "strict": bool(tagging.get("strict", False)),
        "auto_fill": bool(tagging.get("auto_fill", True)),
    }


def _enrich_metadata_with_tagging(metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Enrich metadata with WHO/WHEN/PROJECT/WHY tagging protocol."""
    import os

    now = datetime.utcnow()

    agent_name = metadata.get("agent", "unknown")
    agent_category = metadata.get("agent_category", "general")
    who = metadata.get("who", metadata.get("WHO", agent_name))
    timestamp_iso = metadata.get("when", metadata.get("WHEN", now.isoformat() + "Z"))
    timestamp_unix = int(now.timestamp())
    timestamp_readable = now.strftime("%Y-%m-%d %H:%M:%S")

    # 1C: an explicit project wins over the environment default (the old order let MEMORY_MCP_PROJECT overwrite it)
    project = metadata.get("project", metadata.get("PROJECT")) or os.environ.get(
        "MEMORY_MCP_PROJECT", "memory-mcp-triple-system"
    )
    intent = metadata.get("intent", metadata.get("why", metadata.get("WHY", "storage")))

    return {
        **metadata,
        "WHO": who,
        "WHEN": timestamp_iso,
        "PROJECT": project,
        "WHY": intent,
        "agent_name": agent_name,
        "agent_category": agent_category,
        "timestamp_iso": timestamp_iso,
        "timestamp_unix": timestamp_unix,
        "timestamp_readable": timestamp_readable,
        "project": project,
        "intent": intent,
        "_tagging_version": "1.0.0",
        "_tagging_protocol": "memory-mcp-triple-system",
    }


def _assign_confidence(metadata: Dict[str, Any]) -> float:
    """Assign confidence based on source type."""
    existing = metadata.get("confidence")
    if existing is not None:
        return float(existing)

    source_type = str(
        metadata.get("source_type") or metadata.get("source") or ""
    ).lower()
    mapping = {
        "witnessed": 0.95,
        "reported": 0.70,
        "inferred": 0.50,
        "assumed": 0.30,
    }
    return mapping.get(source_type, 0.5)


# === Tool Handlers ===


def _format_result_compact(idx: int, result: Dict[str, Any]) -> Dict[str, Any]:
    """Format a search result in compact mode (~50 tokens)."""
    text_preview = result.get("text", "")[:80].replace("\n", " ")
    score = result.get("score", 0.0)
    tier = result.get("tier", "")
    tier_tag = f" [{tier}]" if tier else ""
    file_path = result.get("file_path", "")
    return {
        "type": "text",
        "text": f"{idx}. ({score:.3f}){tier_tag} {text_preview}... | {file_path}",
    }


def _format_result_full(idx: int, result: Dict[str, Any]) -> Dict[str, Any]:
    """Format a search result in full mode (~500 tokens)."""
    tier_info = f"Tier: {result.get('tier', 'unknown')}\n" if "tier" in result else ""
    # Use .get() defaults (like _format_result_compact): the vector-search
    # fallback path can return results missing score/file_path, and direct
    # indexing made the most-used tool KeyError -> isError.
    score = result.get("score", 0.0)
    return {
        "type": "text",
        "text": (
            f"Result {idx}:\n{result.get('text', '')}\n\n"
            f"{tier_info}Score: {score:.4f}\n"
            f"File: {result.get('file_path', '')}\n"
        ),
    }


def _graph_load_error(tool: "NexusSearchTool") -> Optional[str]:
    try:
        tool.graph_service.ensure_loaded()
    except RuntimeError as exc:
        return str(exc)
    return None


def handle_vector_search(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle vector_search tool execution."""
    query = arguments.get("query", "")
    limit = arguments.get("limit", 5)
    mode = arguments.get("mode", "execution")
    detail = arguments.get("detail", "full")
    filters, offset, problem = metadata_filter.parse(arguments)
    if problem:
        return _text_result(problem, True)
    # 1D: only a call that uses a filter or an offset passes them (old calls are unchanged)
    paging = (
        {"filters": filters, "offset": offset}
        if filters or arguments.get("offset") is not None
        else {}
    )

    tool.kv_store.set("session:last_query_mode", mode)
    tool.kv_store.set("session:last_query_limit", str(limit))

    start_time = time.time()
    results, degraded = tool.execute_with_status(query, limit, mode, **paging)
    elapsed_ms = int((time.time() - start_time) * 1000)

    tool.log_event(
        "vector_search",
        {
            "query": query[:100],
            "mode": mode,
            "limit": limit,
            "results_count": len(results),
            "latency_ms": elapsed_ms,
        },
    )

    formatter = _format_result_compact if detail == "compact" else _format_result_full
    content = [formatter(idx, r) for idx, r in enumerate(results, 1)]
    if paging and not results:
        content.append(
            {"type": "text", "text": metadata_filter.empty_reason(filters, offset)}
        )
    fault = _graph_load_error(tool)
    if fault:
        content.insert(
            0, {"type": "text", "text": f"GRAPH FAULT (vector-only results): {fault}"}
        )

    return {
        "content": content,
        "isError": len(degraded) == 3,
        "degraded_tiers": degraded,
    }


def handle_memory_store(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle memory_store through the shared ingestion service."""
    text = arguments.get("text", "")
    metadata = _normalize_metadata_tags(arguments.get("metadata", {}))
    is_valid, missing = _validate_metadata(metadata)
    filled: List[str] = []

    if not is_valid:
        policy = _get_tagging_policy(tool.config)
        if policy["strict"]:
            return {
                "content": [
                    {"type": "text", "text": f"Missing required tags: {missing}"}
                ],
                "isError": True,
            }
        if policy["auto_fill"]:
            metadata = _autofill_metadata(metadata, missing)
            filled = missing
            logger.warning(f"Auto-filled missing tags: {missing}")

    if not text:
        return {
            "content": [{"type": "text", "text": "Error: Empty text provided"}],
            "isError": True,
        }

    try:
        enriched_metadata = _enrich_metadata_with_tagging(metadata)
        enriched_metadata["confidence"] = _assign_confidence(enriched_metadata)
        # 1C: identity sees only the caller's metadata; the tagging fields (generated clocks included) are row
        # fields that the first write freezes, so a repeat sends the same identity on both transports.
        generated = {k: v for k, v in enriched_metadata.items() if k not in metadata}

        ingestion = _get_ingestion_service(tool)
        result = ingestion.ingest(
            text=text, metadata=metadata, source="stdio", generated=generated
        )
        if not result.get("success"):
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"Storage failed: {result.get('error', 'unknown error')}",
                    }
                ],
                "isError": True,
            }

        # The reply keeps its "Stored memory: " start for every success, a verified repeat included: the hooks'
        # success parser (hooks/post_tool_handler.py) keys on it.
        # 1C r3: the project the store recorded, not the display default of the tagging
        tagging_info = f"Tagged: WHO={enriched_metadata['agent_name']}, PROJECT={_recorded_project(result)}"
        lifecycle_info = f"Lifecycle: {result.get('lifecycle_tier', 'hot')}"
        chunk_info = f"Chunks: {', '.join(result.get('chunk_ids', []))}"
        decision = _capture_decision(text, metadata, filled, result, tool)
        repeat = result.get("status") == "already_stored"
        repaired = (
            repeat and decision == "captured"
        )  # the note was in, its decision observation was not
        beliefs = result.get("beliefs")
        notices = ""
        if repeat:
            # "nothing changed" only when neither the capture nor the belief record did or tried anything: a
            # repair, a failed capture, a belief recorded now or a belief error is not that (Keel r7 F12)
            changed = decision or (
                beliefs and (beliefs["recorded"] or beliefs["errors"])
            )
            notices = "\nStatus: " + (
                "note already stored and verified"
                if changed
                else "already stored (verified, nothing changed)"
            )
        notices += f"\nAuto-filled: {', '.join(filled)}" if filled else ""
        if decision == "captured":
            notices += "\nDecision: captured" + (
                " (the observation was missing and is written now)" if repaired else ""
            )
        elif decision:
            notices += f"\nDecision capture {decision}; repeat this call to retry"
        # Belief lines come last, and only when beliefs were given.
        if beliefs is not None:
            notices += f"\nBeliefs: recorded {beliefs['recorded']}"
            if beliefs.get("already_recorded"):
                notices += f" ({beliefs['already_recorded']} already recorded)"
            if beliefs["errors"]:
                notices += f"\nBelief errors: {'; '.join(beliefs['errors'])[:500]}"

        response = {
            "content": [
                {
                    "type": "text",
                    "text": f"Stored memory: {text[:100]}...\n{tagging_info}\n{lifecycle_info}\n{chunk_info}{notices}",
                }
            ],
            "isError": False,
            "tags_auto_filled": missing if not is_valid else [],
        }
        if beliefs is not None:
            response["beliefs_recorded"] = beliefs["recorded"]
            response["belief_errors"] = beliefs["errors"]
        return response

    except Exception as e:
        return _text_result(f"Memory store error: {e}", True)


def _capture_decision(text, metadata, filled, result, tool) -> str:
    """A stored note tagged metadata type=decision also becomes one decision observation, with its why, which
    observation_timeline lists. main's PostToolUse hook wrote that row; the owner is the only writer now, so the
    store handler writes it. The row belongs to the note: its id is fixed by the note's first chunk id
    (content-derived) and it is inserted only if absent, so a repeat of the note, however the call is written,
    adds nothing and replaces nothing, and a repeat after a failed capture writes the missing row. The insert
    itself says whether a row was written. Only fields built here are kept, each one redacted; no caller key is
    stored. Previews are cut to 200 characters; a project label is never cut, because it is matched exactly.
    A failure never fails the store.
    Returns "" (not a decision, or the row is there), "captured", or "failed (<error type>)".
    """
    if str(metadata.get("type", "")).lower() != "decision":
        return ""
    try:
        from ..hooks.post_tool_handler import (
            _redact_structured,
            strip_private,
        )  # the hooks' secret patterns
        from ..models.observation_types import Observation, ObservationType

        def clean(value) -> str:
            return (
                strip_private(value)
                if isinstance(value, str)
                else str(_redact_structured(value))
            )

        note, store = result["chunk_ids"][0], tool.kv_store
        project = (result.get("metadata") or {}).get("project")
        projects = [
            clean(p)
            for p in (project if isinstance(project, list) else [project])
            if p is not None
        ]
        obs = Observation(
            observation_id=f"decision:{note}",
            session_id=note,
            obs_type=ObservationType.DECISION,
            tool_name="memory_store",
            content=f"decision: {clean(text)[:200]}",
            metadata={
                "projects": projects
            },  # KVStore.get_observations matches a project against this list
            project=projects[0] if projects else "",
        )
        if "why" not in filled and metadata.get("why"):
            obs.why = clean(metadata["why"])[:200]
        if not store.add_observation(
            obs.to_dict()
        ):  # this note's row is already there, and stays as it is
            return ""
        if not store.get_observations(session_id=note, obs_type="decision", limit=1):
            raise RuntimeError("the row was not found after the write")
        return "captured"
    except Exception as e:
        logger.warning(f"decision capture failed: {e}")
        return f"failed ({type(e).__name__})"


def _recorded_project(result: Dict[str, Any]) -> str:
    """The project the ingestion service recorded for this note. Contract: result is an ingest reply, whose project is
    already in the caller's form (P3, idem_v2.reply_metadata), so it is never decoded again (Keel r1 F1): one label
    verbatim, even one that looks like JSON; several comma-joined. Raw stored rows never come here.
    """
    project = (result.get("metadata") or {}).get("project")
    return ",".join(map(str, project)) if isinstance(project, list) else str(project)


def _get_ingestion_service(tool: "NexusSearchTool"):
    """Build or reuse the shared ingestion service for stdio transport."""
    existing = getattr(tool, "__dict__", {}).get("_ingestion_service")
    if existing is not None:
        return existing

    from ..services.memory_ingestion_service import MemoryIngestionService

    vector_tool = tool.vector_search_tool
    from ..indexing.embedding_pipeline import DocumentEmbedder

    service = MemoryIngestionService(
        embedder=DocumentEmbedder(lambda: vector_tool.embedder),
        indexer=vector_tool.indexer,
        graph_service=getattr(tool, "graph_service", None),
        entity_service=getattr(tool, "entity_service", None),
        classifier=getattr(tool, "hot_cold_classifier", None),
        lifecycle_manager=getattr(tool, "lifecycle_manager", None),
        event_log=getattr(tool, "event_log", None),
        chunker=getattr(vector_tool, "chunker", None),
        kv_store=getattr(tool, "kv_store", None),
        entity_fault=getattr(tool, "entity_service_error", None),
        beliefs_enabled=_belief_web_config(tool).get("ingest", True),
    )
    setattr(tool, "_ingestion_service", service)
    return service


def handle_graph_query(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle graph_query - HippoRAG multi-hop reasoning."""
    query = arguments.get("query", "")
    max_hops = arguments.get("max_hops", 3)
    limit = arguments.get("limit", 10)

    try:
        tool.graph_service.ensure_loaded()
        if tool.nexus_processor and tool.nexus_processor.graph_query_engine:
            results = tool.nexus_processor.graph_query_engine.query(
                query=query, top_k=limit, max_hops=max_hops
            )
        else:
            results, degraded = tool.execute_with_status(query, limit, "planning")
            for r in results:
                r["note"] = "Graph engine not available - using vector fallback"

        content = []
        if "degraded" in locals():
            content.append(
                {
                    "type": "text",
                    "text": "GRAPH ENGINE UNAVAILABLE (vector fallback results)",
                }
            )
        elif not results:
            content.append({"type": "text", "text": "No graph results"})
        for idx, result in enumerate(results, 1):
            note = result.get("note", "")
            note_text = f"\nNote: {note}" if note else ""
            content.append(
                {
                    "type": "text",
                    "text": f"Result {idx}:\n{result.get('text', '')[:500]}...{note_text}\n",
                }
            )

        degraded = locals().get("degraded", [])
        return {
            "content": content,
            "isError": len(degraded) == 3,
            "degraded_tiers": degraded,
        }
    except Exception as e:
        return _text_result(f"Graph query error: {e}", True)


def handle_entity_extraction(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle entity_extraction - NER from text."""
    import re

    text = arguments.get("text", "")
    entity_types = arguments.get(
        "entity_types", ["PERSON", "ORG", "GPE", "PRODUCT", "LAW", "CONCEPT"]
    )

    try:
        if tool.entity_service:
            entities = tool.entity_service.extract_entities_for_display(
                text, entity_types
            )
        else:
            entities = []
            cap_pattern = r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)\b"
            matches = re.findall(cap_pattern, text)

            for match in matches[:20]:
                if len(match.split()) > 1:
                    etype = (
                        "ORG"
                        if any(w in match for w in ["Inc", "Corp", "Ltd"])
                        else "CONCEPT"
                    )
                else:
                    etype = "PERSON" if match[0].isupper() else "CONCEPT"
                if etype in entity_types:
                    entities.append({"text": match, "type": etype, "confidence": 0.7})

        return {
            "content": [
                {
                    "type": "text",
                    "text": f"Extracted {len(entities)} entities:\n"
                    + "\n".join([f"- {e['text']} ({e['type']})" for e in entities]),
                }
            ],
            "isError": False,
        }
    except Exception as e:
        return _text_result(f"Entity extraction error: {e}", True)


def handle_hipporag_retrieve(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle hipporag_retrieve - Full HippoRAG pipeline. With bead: multi-hop task recall (1D)."""
    query = arguments.get("query", "")
    limit = arguments.get("limit", 10)
    mode = arguments.get("mode", "execution")
    if any(arguments.get(k) is not None for k in ("bead", "project", "max_hops")):
        return _task_recall(arguments, tool)

    try:
        tool.graph_service.ensure_loaded()
        entity_result = handle_entity_extraction({"text": query}, tool)
        if tool.hipporag_service:
            results = tool.hipporag_service.retrieve_multi_hop(query=query, top_k=limit)
        else:
            results, degraded = tool.execute_with_status(query, limit, mode)

        content = [
            {
                "type": "text",
                "text": f"=== HippoRAG Pipeline Results ===\nMode: {mode}\nQuery: {query}\n",
            }
        ]
        if "degraded" in locals():
            content.append(
                {
                    "type": "text",
                    "text": "HIPPORAG UNAVAILABLE (vector fallback results)",
                }
            )

        if entity_result.get(
            "isError"
        ):  # K7: say that seed extraction failed instead of dropping it
            content.append(entity_result["content"][0])
        # The seed entities retrieval actually used (not the raw NER output).
        seeds = getattr(results[0], "entities", None) if results else None
        if seeds:
            content.append({"type": "text", "text": f"Seeds: {', '.join(seeds)}\n"})

        for idx, result in enumerate(results, 1):
            if isinstance(result, dict):
                tier = result.get("tier", "hipporag")
                score = result.get("score", 0.0)
                text_content = result.get("text", "")
            else:
                tier = "hipporag"
                score = getattr(result, "score", 0.0)
                text_content = getattr(result, "text", "")
            content.append(
                {
                    "type": "text",
                    "text": f"\nResult {idx} [{tier}] (score: {score:.4f}):\n{text_content[:300]}...\n",
                }
            )

        degraded = locals().get("degraded", [])
        return {
            "content": content,
            "isError": len(degraded) == 3,
            "degraded_tiers": degraded,
        }
    except Exception as e:
        return _text_result(f"HippoRAG error: {e}", True)


def _task_recall(arguments: Dict[str, Any], tool: "NexusSearchTool") -> Dict[str, Any]:
    """hipporag_retrieve(bead=...): the task's memories found by their bead tag, then the memories that mention
    the entities those memories mention (HippoRagService.retrieve_from_task; no task or project graph nodes).
    project=None searches every project. query is not used."""
    bead, project = arguments.get("bead"), arguments.get("project")
    max_hops, limit = arguments.get("max_hops", 1), arguments.get("limit", 10)
    if bead is None:
        return _text_result(
            "invalid task recall: project and max_hops need bead (a task id)", True
        )
    fault = _graph_load_error(
        tool
    )  # K8: a faulted graph is named, not hidden behind a missing service
    if fault or getattr(tool, "hipporag_service", None) is None:
        return _text_result(
            f"Task recall unavailable: {fault or 'HippoRAG service not initialized'}",
            True,
        )
    try:
        got = tool.hipporag_service.retrieve_from_task(
            bead,
            tool.vector_search_tool.indexer,
            project=project,
            max_hops=max_hops,
            top_k=limit,
        )
    except Exception as e:
        return _text_result(f"HippoRAG error: {e}", True)
    if got["status"] == "invalid":
        return _text_result(
            "invalid task recall arguments: bead is a task id without whitespace or control characters, project "
            "one nonblank string (omit it for every project), max_hops an integer from 0 to 10, limit an integer "
            "from 1 to 100",
            True,
        )
    seeds, results = set(got["seed_ids"]), got["results"]
    scope = f"project {project}" if project is not None else "all projects"
    content = [
        {
            "type": "text",
            "text": f"=== Task recall: {bead} ({scope}, max_hops={max_hops}) ===\n",
        }
    ]
    if not seeds:
        content.append(
            {
                "type": "text",
                "text": f"No memories are tagged with task {bead} in {scope}.",
            }
        )
    elif len(results) < limit and all(r["chunk_id"] in seeds for r in results):
        content.append(
            {
                "type": "text",
                "text": (
                    "Multi-hop found no other memories: no other eligible memory mentions an entity that the task's "
                    "memories mention."
                ),
            }
        )
    if got["status"] == "degraded":
        content.append(
            {
                "type": "text",
                "text": (
                    "DEGRADED: a task memory has no graph node, so multi-hop from it was not possible; "
                    "the task's own memories are still listed."
                ),
            }
        )
    for idx, r in enumerate(results, 1):
        tier = "task" if r["chunk_id"] in seeds else "hipporag"
        content.append(
            {
                "type": "text",
                "text": f"\nResult {idx} [{tier}] (score: {r['score']:.4f}):\n{str(r['text'])[:300]}...\n",
            }
        )
    return {
        "content": content,
        "isError": False,
        "degraded_tiers": ["hipporag"] if got["status"] == "degraded" else [],
    }


def handle_detect_mode(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle detect_mode - Classify query intent."""
    query = arguments.get("query", "")
    profile, confidence = MODE_DETECTOR.detect(query)
    mode = profile.name

    return {
        "content": [
            {
                "type": "text",
                "text": f"Detected mode: {mode}\nConfidence: {confidence:.0%}\nQuery: {query[:100]}",
            }
        ],
        "isError": False,
    }


# Bound Beads CLI calls so a wedged bd (or stuck startup/cleanup) cannot hang the
# MCP handler. Slightly above BeadsBridge._run_command's own 30s subprocess timeout
# so the inner timeout normally fires first and this is the backstop.
_BEADS_SYNC_TIMEOUT = 35.0


def _run_coroutine_sync(coro, timeout: Optional[float] = None):
    """Run a coroutine from sync handlers, even if caller already owns an event loop.

    When ``timeout`` is set, the wait is bounded: the coroutine is wrapped in
    asyncio.wait_for and the worker-thread join uses the timeout as well, so a
    wedged operation raises TimeoutError instead of blocking forever (the daemon
    worker thread is then abandoned).
    """
    if timeout is not None:
        coro = asyncio.wait_for(coro, timeout)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    result = {}

    def runner():
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:
            result["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join(None if timeout is None else timeout + 5)
    if thread.is_alive():
        raise TimeoutError(f"Async operation did not complete within {timeout}s")

    if "error" in result:
        raise result["error"]
    return result.get("value")


def handle_lifecycle_status(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle lifecycle_status - Get lifecycle statistics."""
    stats = tool.lifecycle_manager.get_stage_stats()
    fault = _graph_load_error(tool)
    if fault:
        stats = {**stats, "graph": {"status": "faulted", "error": fault}}
    entity_fault = getattr(
        tool, "entity_service_error", None
    )  # K8 r3: stores are refused while it lasts
    if entity_fault:
        stats = {
            **stats,
            "entity_extraction": {"status": "faulted", "error": entity_fault},
        }
    # Belief counts (PLAN-B section 5.2), read-only. A failure here is reported
    # in the field and never breaks the lifecycle stats.
    from datetime import timezone

    from ..belief_web.holes import belief_counts

    try:
        beliefs = belief_counts(_belief_reader(tool), datetime.now(timezone.utc))
    except Exception as exc:
        logger.error(f"Belief counts failed: {exc}")
        beliefs = {"error": f"belief counts failed: {exc}"}
    return _text_result(
        json.dumps({**stats, "beliefs": beliefs}), bool(stats.get("error"))
    )


def handle_find_holes(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle find_holes - weakest beliefs in the belief web (PLAN-B 5.2), read-only."""
    from ..belief_web.belief_store import BeliefValidationError
    from ..belief_web.holes import find_holes, parse_args

    try:
        args = parse_args(arguments)
    except BeliefValidationError as e:
        return _text_result(json.dumps({"error": str(e)}), True)
    try:
        payload = find_holes(_belief_reader(tool), **args)
    except Exception as exc:
        logger.error(f"find_holes failed: {exc}")
        return _text_result(f"find_holes failed: {exc}", True)
    return _text_result(json.dumps(payload, default=str))


def handle_bayesian_inference(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle bayesian_inference - Probabilistic inference."""
    backend = _belief_web_config(tool).get("backend", "pgmpy_legacy")
    if backend == "belief_web":
        return _handle_belief_web_inference(arguments, tool)
    if backend != "pgmpy_legacy":
        return _text_result(f"Unknown belief_web.backend {backend!r}", True)

    query = arguments.get("query", "")
    evidence = arguments.get("evidence")

    try:
        tool.graph_service.ensure_loaded()
    except RuntimeError as e:
        return _text_result(str(e), True)

    if not query or not query.strip():
        return _text_result("No query provided", True)
    if not tool.nexus_processor or not tool.nexus_processor.probabilistic_query_engine:
        return _text_result("Bayesian engine unavailable", True)

    try:
        query_var = tool.nexus_processor._extract_query_entity(query)
        if not query_var or query_var.lower() == "unknown":
            return _text_result("No query entity extracted from query", True)

        # P4: build the network from the CURRENT graph (the init-time net is
        # built before anything is ingested, so stored entities are not nodes).
        # CPDs are estimated from real graph co-occurrence, not fabricated.
        # The persistent builder caches this by graph version.
        network = None
        if hasattr(tool, "_build_bayesian_network") and getattr(
            tool, "graph_service", None
        ):
            network = tool._build_bayesian_network(tool.graph_service)
        if network is None:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "Bayesian inference unavailable: not enough entity co-occurrence in stored "
                            "memory to build a network yet (store related memories first)"
                        ),
                    }
                ],
                "isError": True,
            }

        # Graph nodes are normalized (lowercase, spaces->underscores) and NER
        # often stores a multi-word entity under a single token (spaCy tags
        # "Wilhelmina Ashgrove" as just "wilhelmina"). Try, in priority order:
        # the raw form, the underscored form, then each lowercased word.
        nodes = set(network.nodes())
        candidates = [query_var, query_var.lower().replace(" ", "_")]
        # per-word fallback: skip short/stopword tokens so we don't match a
        # common node ("the", "project") when the real entity is absent.
        _stop = {
            "the",
            "and",
            "for",
            "with",
            "that",
            "this",
            "about",
            "tell",
            "what",
            "from",
        }
        candidates += [
            w.lower()
            for w in query_var.split()
            if len(w) > 3 and w.lower() not in _stop
        ]
        node_var = next((v for v in candidates if v in nodes), None)
        if node_var is None:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"Bayesian: '{query_var}' is not a node in the stored-memory network yet"
                        ),
                    }
                ],
                "isError": True,
            }

        # Evidence is a trust boundary: pgmpy raises on a key that is not a
        # network node or a value that is not one of the node's state names
        # ("true"/"false"), and that exception used to surface as a bare
        # "no result". Keep only node keys, coerce values to state names, and
        # report what was dropped so the caller can see why.
        ignored = sorted(k for k in (evidence or {}) if k not in nodes)
        evidence = {
            k: str(v).lower() for k, v in (evidence or {}).items() if k in nodes
        }
        result = tool.nexus_processor.probabilistic_query_engine.query_conditional(
            network=network, query_vars=[node_var], evidence=evidence
        )
    except Exception as exc:
        logger.error(f"Bayesian inference failed: {exc}")
        return _text_result(f"Bayesian inference failed: {exc}", True)

    if result is None:
        return _text_result(
            "No Bayesian inference available (inference returned no result)", True
        )

    if ignored:
        result = {**result, "ignored_evidence": ignored}
    return _text_result(json.dumps(result, default=str))


def _belief_web_config(tool: "NexusSearchTool") -> Dict[str, Any]:
    """The belief_web config section; absent or not a mapping means defaults."""
    config = getattr(tool, "config", None)
    section = config.get("belief_web") if isinstance(config, dict) else None
    return section if isinstance(section, dict) else {}


def _belief_reader(tool: "NexusSearchTool"):
    """A read-only BeliefStore next to the KV store (agent_kv.db), or None while
    no writer has created the belief tables yet. A read never creates them."""
    reader = getattr(tool, "__dict__", {}).get("_belief_reader")
    if reader is not None:
        return reader
    from ..belief_web.belief_store import BeliefStore

    path = getattr(getattr(tool, "kv_store", None), "db_path", None)
    if path is None:
        raise RuntimeError("no belief store (KV store path unknown)")
    reader = BeliefStore(str(path), readonly=True)
    if not reader.has_schema():
        reader.close()
        return None
    setattr(tool, "_belief_reader", reader)
    return reader


def _handle_belief_web_inference(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """bayesian_inference on the belief web (PLAN-B section 5.1), read-only."""
    from ..belief_web.inference import MATCH_THRESHOLD, infer
    from ..indexing.embedding_pipeline import DocumentEmbedder

    threshold = _belief_web_config(tool).get("match_threshold", MATCH_THRESHOLD)
    vector_tool = tool.vector_search_tool
    try:
        store = _belief_reader(tool)
        # claims are compared with claims: the DOCUMENT prompt, as memory_store linked them
        payload, is_error = infer(
            arguments, store, DocumentEmbedder(lambda: vector_tool.embedder), threshold
        )
    except Exception as exc:
        logger.error(f"Belief web inference failed: {exc}")
        return _text_result(f"Bayesian inference failed: {exc}", True)
    return _text_result(json.dumps(payload, default=str), is_error)


def handle_unified_search(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle unified_search - NexusProcessor 5-step SOP."""
    query = arguments.get("query", "")
    limit = arguments.get("limit", 5)
    mode = arguments.get("mode", "execution")
    detail = arguments.get("detail", "full")
    filters, offset, problem = metadata_filter.parse(arguments)
    if problem:
        return _text_result(problem, True)
    paging = bool(filters) or arguments.get("offset") is not None

    if _graph_load_error(tool) or not tool.nexus_processor:
        return handle_vector_search(arguments, tool)

    # 1D: a filter goes INTO the Nexus pipeline (eligible ids before any tier ranks), never around it
    only = {"filters": filters} if filters else {}
    nexus_result = tool.nexus_processor.process(
        query=query, mode=mode, top_k=50, token_budget=10000, **only
    )

    combined = nexus_result.get("core", []) + nexus_result.get("extended", [])
    limited = combined[offset : offset + limit]
    degraded = nexus_result.get("degraded_tiers", [])
    reason = (
        metadata_filter.empty_reason(filters, offset)
        if paging and not limited
        else None
    )

    if detail == "compact":
        content = []
        for idx, r in enumerate(limited, 1):
            text_preview = str(r.get("text", ""))[:80].replace("\n", " ")
            score = r.get("score", 0.0)
            tier = r.get("tier", "")
            tier_tag = f" [{tier}]" if tier else ""
            content.append(
                {
                    "type": "text",
                    "text": f"{idx}. ({score:.3f}){tier_tag} {text_preview}...",
                }
            )
        if reason:
            content.append({"type": "text", "text": reason})
        stats = nexus_result.get("pipeline_stats", {})
        content.append(
            {
                "type": "text",
                "text": f"--- {len(limited)} results | mode={mode} | {stats.get('total_ms', '?')}ms",
            }
        )
        return {
            "content": content,
            "isError": len(degraded) == 3,
            "degraded_tiers": degraded,
        }

    body = {
        "results": limited,
        "pipeline_stats": nexus_result.get("pipeline_stats"),
        "mode": mode,
    }
    if paging:
        body.update(
            filter=filters or {},
            offset=offset,
            filter_matched=nexus_result.get("filter_matched"),
        )
        if reason:
            body["reason"] = reason
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(body),
            }
        ],
        "isError": len(degraded) == 3,
        "degraded_tiers": degraded,
    }


def handle_obsidian_sync(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle obsidian_sync - Sync Obsidian vault to memory (C3.2)."""
    file_extensions = arguments.get("file_extensions", [".md"])

    try:
        if not tool.obsidian_client:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": "Obsidian vault not configured. Set vault_path in config.",
                    }
                ],
                "isError": True,
            }

        result = tool.obsidian_client.sync_vault(file_extensions)

        tool.log_event(
            "chunk_added",
            {
                "source": "obsidian_sync",
                "files_synced": result["files_synced"],
                "total_chunks": result["total_chunks"],
                "duration_ms": result["duration_ms"],
            },
        )

        success_text = f"Synced {result['files_synced']} files ({result['total_chunks']} chunks) in {result['duration_ms']}ms"
        if result["errors"]:
            success_text += "\nErrors:\n" + "\n".join(
                f"- {e}" for e in result["errors"][:5]
            )
            more = len(result["errors"]) - 5
            if more > 0:
                success_text += f"\n- and {more} more failed file(s)"
            # K5: the chunk partition covers EVERY file of this sync and is never truncated
            success_text += "\n" + result.get("partition", "").strip()

        return {
            "content": [{"type": "text", "text": success_text}],
            "isError": not result["success"],
        }
    except Exception as e:
        return _text_result(f"Obsidian sync error: {e}", True)


def handle_beads_ready_tasks(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle beads_ready_tasks - Get unblocked tasks ready for work."""
    limit = arguments.get("limit", 10)
    brief = arguments.get("brief", True)

    try:
        tasks = _run_coroutine_sync(
            tool.beads_bridge.get_ready_tasks(limit=limit, brief=brief),
            timeout=_BEADS_SYNC_TIMEOUT,
        )

        if not tasks:
            return _text_result("No ready tasks found")

        task_lines = []
        for task in tasks:
            priority_icon = f"P{task.priority}"
            task_lines.append(
                f"[{task.id}] {priority_icon} {task.title} ({task.status})"
            )

        return {
            "content": [
                {
                    "type": "text",
                    "text": f"Ready tasks ({len(tasks)}):\n" + "\n".join(task_lines),
                }
            ],
            "isError": False,
        }
    except Exception as e:
        return _text_result(f"Beads error: {e}", True)


def handle_beads_task_detail(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle beads_task_detail - Get full task details."""
    task_id = arguments.get("task_id", "")

    if not task_id:
        return _text_result("Error: task_id is required", True)

    try:
        task = _run_coroutine_sync(
            tool.beads_bridge.get_task_detail(task_id),
            timeout=_BEADS_SYNC_TIMEOUT,
        )

        if task.status == "unknown":
            return _text_result(f"Task {task_id} not found", True)

        deps_text = (
            ", ".join([d.id for d in task.dependencies])
            if task.dependencies
            else "None"
        )
        labels_text = ", ".join(task.labels) if task.labels else "None"
        comments_text = (
            "\n".join([f"  - {c.author}: {c.body[:100]}" for c in task.comments[:3]])
            if task.comments
            else "  None"
        )

        detail = f"""Task: {task.id}
Title: {task.title}
Status: {task.status}
Priority: {task.priority}
Type: {task.issue_type}
Assignee: {task.assignee or 'Unassigned'}
Labels: {labels_text}
Dependencies: {deps_text}
Description: {task.description or 'No description'}
Comments:
{comments_text}"""

        return _text_result(detail)
    except Exception as e:
        return _text_result(f"Beads error: {e}", True)


def handle_beads_query_tasks(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle beads_query_tasks - Query tasks with filters."""
    status = arguments.get("status")
    priority = arguments.get("priority")
    assignee = arguments.get("assignee")
    limit = arguments.get("limit", 20)
    # 1D: label/parent are passed only when given, so the unchanged call passes no new keyword
    extra = {
        k: arguments[k] for k in ("label", "parent") if arguments.get(k) is not None
    }

    try:
        tasks = _run_coroutine_sync(
            tool.beads_bridge.query_tasks(
                status=status,
                priority=priority,
                assignee=assignee,
                limit=limit,
                brief=True,
                **extra,
            ),
            timeout=_BEADS_SYNC_TIMEOUT,
        )

        if not tasks:
            filter_info = []
            if status:
                filter_info.append(f"status={status}")
            if priority:
                filter_info.append(f"priority={priority}")
            if assignee:
                filter_info.append(f"assignee={assignee}")
            filter_info += [f"{k}={v}" for k, v in extra.items()]
            filter_str = ", ".join(filter_info) if filter_info else "no filters"
            return _text_result(f"No tasks found ({filter_str})")

        task_lines = []
        for task in tasks:
            priority_icon = f"P{task.priority}"
            assignee_str = f" @{task.assignee}" if task.assignee else ""
            task_lines.append(
                f"[{task.id}] {priority_icon} {task.title} ({task.status}){assignee_str}"
            )

        return {
            "content": [
                {
                    "type": "text",
                    "text": f"Query results ({len(tasks)} tasks):\n"
                    + "\n".join(task_lines),
                }
            ],
            "isError": False,
        }
    except Exception as e:
        return _text_result(f"Beads error: {e}", True)


def handle_observation_timeline(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle observation_timeline - query auto-captured observations."""
    project = arguments.get("project")
    obs_type = arguments.get("obs_type")
    session_id = arguments.get("session_id")
    hours_back = arguments.get("hours_back", 24)
    limit = arguments.get("limit", 30)
    detail = arguments.get("detail", "compact")

    # Observations are stored with UTC timestamps (datetime.utcnow), so the
    # cutoff must be UTC too - datetime.now() (local) skewed it by the host's
    # UTC offset and fetched the wrong window.
    after = (datetime.utcnow() - timedelta(hours=hours_back)).isoformat()

    try:
        observations = tool.kv_store.get_observations(
            session_id=session_id,
            project=project,
            obs_type=obs_type,
            after=after,
            limit=limit,
        )

        if not observations:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": "No observations found for the given filters.",
                    }
                ],
                "isError": False,
            }

        content = []
        if detail == "compact":
            for obs in observations:
                ts = obs.get("created_at", "")[:16]
                tool_name = obs.get("tool_name", "")
                otype = obs.get("obs_type", "")
                snippet = obs.get("content", "")[:60].replace("\n", " ")
                content.append(
                    {"type": "text", "text": f"[{ts}] {otype}/{tool_name}: {snippet}"}
                )
        else:
            for obs in observations:
                ts = obs.get("created_at", "")
                content.append(
                    {
                        "type": "text",
                        "text": (
                            f"--- {obs.get('observation_id', '')[:8]} ---\n"
                            f"Time: {ts}\n"
                            f"Type: {obs.get('obs_type', '')}\n"
                            f"Tool: {obs.get('tool_name', '')}\n"
                            f"Project: {obs.get('project', '')}\n"
                            f"Content: {obs.get('content', '')[:400]}\n"
                            f"Entities: {', '.join(obs.get('entities', []))}\n"
                        ),
                    }
                )

        header = {
            "type": "text",
            "text": f"Timeline: {len(observations)} observations (last {hours_back}h)",
        }
        return {"content": [header] + content, "isError": False}
    except Exception as e:
        return {
            "content": [{"type": "text", "text": f"Timeline error: {e}"}],
            "isError": True,
        }


# === KV tools (B4) ===


def _text_result(text: str, is_error: bool = False) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


# kv_get's answer for a key that is not stored. Never a stored value's reply:
# kv_set refuses it and kv_get reports a stored copy of it as an error.
KV_NOT_FOUND = "KEY NOT FOUND: no value is stored under this key"


def handle_kv_get(arguments: Dict[str, Any], tool: "NexusSearchTool") -> Dict[str, Any]:
    """Handle kv_get. Three answers that cannot be mistaken for each other:
    the stored value (may be empty), KV_NOT_FOUND, or an error for a failed read."""
    key = arguments.get("key", "")
    if not key:
        return _text_result("kv_get requires a non-empty 'key'", True)
    try:
        found, value = tool.kv_store.lookup(key)
    except (
        Exception
    ) as e:  # a failed read is an error, never "not found" and never empty
        logger.error(f"kv_get read failed for key '{key}': {e}")
        # the database's own message, ASCII-escaped and bounded: it is a diagnostic, not data
        detail = str(e).encode("ascii", "backslashreplace").decode()[:200]
        return _text_result(
            f"kv_get READ FAILED ({type(e).__name__}: {detail}). The key may or may not exist.",
            True,
        )
    if not found:
        return _text_result(KV_NOT_FOUND, False)
    if not isinstance(
        value, str
    ):  # NULL in an old schema, or a BLOB: not a value this tool can return
        return _text_result(
            f"kv_get READ FAILED: the stored value is not text ({type(value).__name__}).",
            True,
        )
    if value == KV_NOT_FOUND:
        return _text_result(
            "kv_get READ FAILED: the stored value equals the reserved not-found text.",
            True,
        )
    return _text_result(value, False)


def handle_kv_set(arguments: Dict[str, Any], tool: "NexusSearchTool") -> Dict[str, Any]:
    """Handle kv_set - write a value to the KV store."""
    key = arguments.get("key", "")
    if not key:
        return _text_result("kv_set requires a non-empty 'key'", True)
    value = arguments.get("value", "")
    if value == KV_NOT_FOUND:
        return _text_result(
            "kv_set refuses the reserved not-found text as a value", True
        )
    ok = tool.kv_store.set(key, value, ttl=arguments.get("ttl"))
    problem = durable_ack.kv_problem(tool.kv_store, key, value) if ok else None  # K5
    if problem:
        return _text_result(problem, True)
    return _text_result("ok" if ok else "failed", not ok)


def handle_kv_delete(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle kv_delete - remove a key from the KV store."""
    key = arguments.get("key", "")
    if not key:
        return _text_result("kv_delete requires a non-empty 'key'", True)
    deleted = tool.kv_store.delete(key)
    problem = durable_ack.kv_problem(
        tool.kv_store, key, None
    )  # K5: the key must be gone
    if problem:
        return _text_result(problem, True)
    return _text_result("deleted" if deleted else "not found", False)


def handle_context_retrieve(
    arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Handle context_retrieve - surface relevant stored memory to inject for a query.

    This is the server side of proactive context injection: given the current
    query/work, return the relevant memory the client should inject into context.
    (The richer ProactiveContextInjector adds trigger automation + ontology on top
    of this same retrieval.)
    """
    query = arguments.get("query", "")
    if not query:
        return _text_result("context_retrieve requires a non-empty 'query'", True)
    limit = arguments.get("limit", 5)
    mode = arguments.get("mode", "planning")
    try:
        results, degraded = tool.execute_with_status(query, limit, mode)
    except Exception as exc:
        return _text_result(f"context_retrieve failed: {exc}", True)

    lines = ["Relevant context to inject:"]
    for r in results:
        text = r.get("text", "") if isinstance(r, dict) else getattr(r, "text", "")
        score = r.get("score", 0.0) if isinstance(r, dict) else getattr(r, "score", 0.0)
        lines.append(f"[{score:.2f}] {text[:300]}")
    response = _text_result(
        "\n".join(lines) if results else "No relevant context found", len(degraded) == 3
    )
    fault = _graph_load_error(tool)
    if fault:
        response["content"][0]["text"] = (
            f"GRAPH FAULT (vector-only results): {fault}\n"
            + response["content"][0]["text"]
        )
    response["degraded_tiers"] = degraded
    return response


# === Main Router ===


def handle_call_tool(
    tool_name: str, arguments: Dict[str, Any], tool: "NexusSearchTool"
) -> Dict[str, Any]:
    """Execute a tool and return results."""
    handlers = {
        "vector_search": handle_vector_search,
        "unified_search": handle_unified_search,
        "memory_store": handle_memory_store,
        "graph_query": handle_graph_query,
        "bayesian_inference": handle_bayesian_inference,
        "entity_extraction": handle_entity_extraction,
        "hipporag_retrieve": handle_hipporag_retrieve,
        "detect_mode": handle_detect_mode,
        "lifecycle_status": handle_lifecycle_status,
        "find_holes": handle_find_holes,
        "obsidian_sync": handle_obsidian_sync,
        "beads_ready_tasks": handle_beads_ready_tasks,
        "beads_task_detail": handle_beads_task_detail,
        "beads_query_tasks": handle_beads_query_tasks,
        "observation_timeline": handle_observation_timeline,
        "kv_get": handle_kv_get,
        "kv_set": handle_kv_set,
        "kv_delete": handle_kv_delete,
        "context_retrieve": handle_context_retrieve,
    }

    started = time.time()
    try:
        handler = handlers.get(tool_name)
        if handler:
            result = handler(arguments, tool)
        else:
            result = {
                "content": [{"type": "text", "text": f"Unknown tool: {tool_name}"}],
                "isError": True,
            }
    except Exception as e:
        logger.error(f"Tool execution failed: {e}")
        result = _text_result(f"Error: {str(e)}", True)

    try:
        query = arguments.get("query", arguments.get("text", ""))
        mode = arguments.get("mode", "execution")
        trace = tool.create_query_trace(query, mode)
        trace.retrieval_ms = int((time.time() - started) * 1000)
        trace.total_latency_ms = trace.retrieval_ms
        trace.stores_queried = ["vector", "graph", "bayesian"]
        trace.routing_logic = tool_name
        trace.output = "\n".join(
            str(item.get("text", "")) for item in result.get("content", [])
        )
        if result.get("isError"):
            trace.error = trace.output or "tool error"
            trace.error_type = "system_error"
        from ..stores.durable_ack import resolve_data_root

        trace.log(
            db_path=str(
                resolve_data_root(tool.config.get("storage")) / "query_traces.db"
            )
        )
    except Exception as exc:
        logger.warning(f"query-trace log failed: {exc}")
    return result
