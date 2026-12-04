"""
Tool Registry Module - MCP tool definitions and schemas.

Contains all tool schemas for the Memory MCP system.
Extracted from stdio_server.py as part of MEM-CLEAN-003.

NASA Rule 10 Compliant: All functions <=60 LOC
"""

from typing import Dict, Any, List

REGISTRY_VERSION = "1.0.0"


def get_tool_definitions() -> List[Dict[str, Any]]:
    """Return list of available MCP tools with their schemas."""
    return [
        _vector_search_tool(),
        _unified_search_tool(),
        _memory_store_tool(),
        _graph_query_tool(),
        _bayesian_inference_tool(),
        _entity_extraction_tool(),
        _hipporag_retrieve_tool(),
        _detect_mode_tool(),
        _lifecycle_status_tool(),
        _find_holes_tool(),
        _obsidian_sync_tool(),
        _beads_ready_tasks_tool(),
        _beads_task_detail_tool(),
        _beads_query_tasks_tool(),
        _observation_timeline_tool(),
        _kv_get_tool(),
        _kv_set_tool(),
        _kv_delete_tool(),
        _context_retrieve_tool(),
    ]


def _nullable(kind: str, description: str, **extra: Any) -> Dict[str, Any]:
    """1D: an optional argument the handler treats as absent when it is null. The front validates arguments
    against this schema before the handler runs, so null must be allowed here (anyOf, never a list-valued type).
    """
    return {
        "anyOf": [{"type": kind}, {"type": "null"}],
        "description": description,
        **extra,
    }


def _search_filter_properties() -> Dict[str, Any]:
    """1D: optional metadata filters, applied before Nexus ranks anything (exact values, AND together)."""
    exact = "exact value; filters AND together and are applied before ranking; null = absent"
    return {
        "project": _nullable(
            "string",
            f"Optional: only memories that belong to this project ({exact}; "
            "a note with several projects matches each of them)",
        ),
        "bead": _nullable(
            "string", f"Optional: only memories tagged with this task id ({exact})"
        ),
        "who": _nullable(
            "string", f"Optional: only memories whose who tag is this ({exact})"
        ),
        "when": _nullable(
            "string",
            f"Optional: only memories whose caller-supplied when tag is this ({exact})",
        ),
        "offset": _nullable(
            "integer",
            "Optional: skip this many ranked results (pagination, 0 to 1000; "
            "null = absent)",
            default=0,
        ),
    }


def _vector_search_tool() -> Dict[str, Any]:
    """Vector search tool definition."""
    return {
        "name": "vector_search",
        "version": REGISTRY_VERSION,
        "description": "Search memory vault using semantic similarity with mode-aware context adaptation",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query text"},
                "limit": {
                    "type": "integer",
                    "description": "Number of results",
                    "default": 5,
                },
                "mode": {
                    "type": "string",
                    "description": "Query mode: execution, planning, or brainstorming",
                    "enum": ["execution", "planning", "brainstorming"],
                    "default": "execution",
                },
                "detail": {
                    "type": "string",
                    "description": "Detail level: compact (~50 tok/result) or full (~500 tok/result)",
                    "enum": ["compact", "full"],
                    "default": "full",
                },
                **_search_filter_properties(),
            },
            "required": ["query"],
        },
    }


def _unified_search_tool() -> Dict[str, Any]:
    """Unified Nexus search tool definition."""
    return {
        "name": "unified_search",
        "version": REGISTRY_VERSION,
        "description": "Full Nexus 5-step search (RECALL, FILTER, DEDUPE, RANK, COMPRESS)",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query text"},
                "limit": {
                    "type": "integer",
                    "description": "Number of results",
                    "default": 5,
                },
                "mode": {
                    "type": "string",
                    "description": "Query mode: execution, planning, or brainstorming",
                    "enum": ["execution", "planning", "brainstorming"],
                    "default": "execution",
                },
                "detail": {
                    "type": "string",
                    "description": "Detail level: compact (~50 tok/result) or full (~500 tok/result)",
                    "enum": ["compact", "full"],
                    "default": "full",
                },
                **_search_filter_properties(),
            },
            "required": ["query"],
        },
    }


def _memory_store_tool() -> Dict[str, Any]:
    """Memory store tool definition."""
    return {
        "name": "memory_store",
        "version": REGISTRY_VERSION,
        "description": "Store information in memory vault with automatic layer assignment",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Content to store"},
                "metadata": {
                    "type": "object",
                    "description": "Optional metadata. Missing who/when/project/why are auto-filled and reported.",
                    "properties": {
                        # untyped: the owner replaces who with the token's agent after validation
                        "who": {"description": "Agent or person storing this"},
                        "when": {
                            "type": "string",
                            "description": "ISO timestamp the fact refers to",
                        },
                        "project": {
                            "anyOf": [
                                {"type": "string"},
                                {"type": "array", "items": {"type": "string"}},
                            ],
                            "description": "Project this memory belongs to, or a list of projects",
                        },
                        "why": {
                            "description": "Why this is stored (the reason or decision rationale)"
                        },
                        "beliefs": {
                            "type": "array",
                            "description": (
                                "Optional claims this memory bears on. Each is recorded as "
                                "evidence in the belief web; the reply says 'Beliefs: recorded N' "
                                "and lists rejected entries."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "key": {
                                        "type": "string",
                                        "description": "Stable claim key, e.g. nick.price_sheet.sent",
                                    },
                                    "claim": {
                                        "type": "string",
                                        "description": "Positive form of the claim; required for a new key",
                                    },
                                    "value": {
                                        "type": "boolean",
                                        "description": "true supports the claim, false denies it",
                                    },
                                    "source_type": {
                                        "type": "string",
                                        "enum": [
                                            "witnessed",
                                            "reported",
                                            "inferred",
                                            "assumed",
                                        ],
                                    },
                                    "observed_at": {
                                        "type": "string",
                                        "description": "ISO time the fact was observed (default: now)",
                                    },
                                    "kind": {
                                        "type": "string",
                                        "enum": ["state", "plan", "fact"],
                                    },
                                    "quote": {
                                        "type": "string",
                                        "description": "Text that locates the claim in a long memory",
                                    },
                                    "source_ref": {
                                        "type": "string",
                                        "description": "External event id, e.g. gmail:sent:<msgid> or git:<sha>",
                                    },
                                    "reliability": {"type": "number"},
                                    "half_life_days": {"type": "number"},
                                    "supports": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                    },
                                    "excludes": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                    },
                                    "depends_on": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                    },
                                },
                                "required": ["key", "value", "source_type"],
                            },
                        },
                        "because": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Belief keys every belief in this memory depends on",
                        },
                    },
                },
            },
            "required": ["text"],
        },
    }


def _graph_query_tool() -> Dict[str, Any]:
    """Graph query tool definition."""
    return {
        "name": "graph_query",
        "version": REGISTRY_VERSION,
        "description": "Query knowledge graph using HippoRAG multi-hop reasoning",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Query text for graph search",
                },
                "max_hops": {
                    "type": "integer",
                    "description": "Maximum hops",
                    "default": 3,
                },
                "limit": {
                    "type": "integer",
                    "description": "Number of results",
                    "default": 10,
                },
            },
            "required": ["query"],
        },
    }


def _bayesian_inference_tool() -> Dict[str, Any]:
    """Bayesian inference tool definition."""
    return {
        "name": "bayesian_inference",
        "version": REGISTRY_VERSION,
        "description": "Run probabilistic inference on memory graph",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Query text"},
                "evidence": {"type": "object", "description": "Evidence mapping"},
                "unknown_evidence": {
                    "type": "string",
                    "enum": ["refuse", "drop"],
                    "description": (
                        "belief_web backend: refuse (default) errors on an evidence key "
                        "that is not a known belief or a value that is not true/false; "
                        "drop skips them and lists them in ignored_evidence"
                    ),
                },
                "top_k": {
                    "type": "integer",
                    "description": "belief_web backend: beliefs to answer (1-20)",
                    "default": 3,
                },
                "now": {
                    "type": "string",
                    "description": "belief_web backend: ISO time to evaluate at (tests and replay)",
                },
            },
            "required": ["query"],
        },
    }


def _entity_extraction_tool() -> Dict[str, Any]:
    """Entity extraction tool definition."""
    return {
        "name": "entity_extraction",
        "version": REGISTRY_VERSION,
        "description": "Extract named entities from text using NER",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "Text to extract entities from",
                },
                "entity_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Entity types to extract (e.g., PERSON, ORG, CONCEPT)",
                    "default": ["PERSON", "ORG", "GPE", "PRODUCT", "LAW", "CONCEPT"],
                },
            },
            "required": ["text"],
        },
    }


def _hipporag_retrieve_tool() -> Dict[str, Any]:
    """HippoRAG retrieve tool definition."""
    return {
        "name": "hipporag_retrieve",
        "version": REGISTRY_VERSION,
        "description": (
            "Full HippoRAG pipeline: entity extraction + graph query + ranking. With bead: task recall, the memories "
            "tagged with that task plus the memories that mention the same entities (query is then not used)"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Query text"},
                "bead": _nullable(
                    "string",
                    "Optional: a task id; switches to task recall (null = absent)",
                ),
                "project": _nullable(
                    "string",
                    "Optional, with bead: only memories of this project (omit or null for every project)",
                ),
                "max_hops": {
                    "type": "integer",
                    "description": "Optional, with bead: entity-to-entity hops to follow (0 to 10)",
                    "default": 1,
                },
                "limit": {
                    "type": "integer",
                    "description": "Number of results",
                    "default": 10,
                },
                "mode": {
                    "type": "string",
                    "enum": ["execution", "planning", "brainstorming"],
                    "default": "execution",
                },
            },
            "required": ["query"],
        },
    }


def _detect_mode_tool() -> Dict[str, Any]:
    """Detect mode tool definition."""
    return {
        "name": "detect_mode",
        "version": REGISTRY_VERSION,
        "description": "Detect query mode (execution/planning/brainstorming) from text",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Query to analyze for mode"}
            },
            "required": ["query"],
        },
    }


def _lifecycle_status_tool() -> Dict[str, Any]:
    """Lifecycle status tool definition."""
    return {
        "name": "lifecycle_status",
        "version": REGISTRY_VERSION,
        "description": "Get memory lifecycle statistics",
        "inputSchema": {"type": "object", "properties": {}},
    }


def _find_holes_tool() -> Dict[str, Any]:
    """find_holes tool definition (PLAN-B section 5.2)."""
    return {
        "name": "find_holes",
        "version": REGISTRY_VERSION,
        "description": (
            "Read-only: list the weakest beliefs in the belief web (contradicted, "
            "outdated_memory, contradicted_pair, stale, unsupported, weak_load_bearing), "
            "ranked by how much rests on them and how uncertain they are"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Only beliefs recorded under this project",
                },
                "kinds": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": [
                            "contradicted",
                            "outdated_memory",
                            "contradicted_pair",
                            "stale",
                            "unsupported",
                            "weak_load_bearing",
                        ],
                    },
                    "description": "Hole kinds to list (default all)",
                },
                "min_load": {
                    "type": "integer",
                    "description": "Dependents needed for weak_load_bearing",
                    "default": 2,
                },
                "limit": {
                    "type": "integer",
                    "description": "Holes to list (1-200)",
                    "default": 20,
                },
                "now": {
                    "type": "string",
                    "description": "ISO time to evaluate at (tests and replay)",
                },
            },
        },
    }


def _obsidian_sync_tool() -> Dict[str, Any]:
    """Obsidian sync tool definition."""
    return {
        "name": "obsidian_sync",
        "version": REGISTRY_VERSION,
        "description": "Sync Obsidian vault to memory system (C3.2)",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_extensions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "File extensions to sync (default: ['.md'])",
                    "default": [".md"],
                }
            },
            "required": [],
        },
    }


def _beads_ready_tasks_tool() -> Dict[str, Any]:
    """Beads ready tasks tool definition."""
    return {
        "name": "beads_ready_tasks",
        "version": REGISTRY_VERSION,
        "description": "Get unblocked Beads tasks ready for work",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Max tasks to return",
                    "default": 10,
                },
                "brief": {
                    "type": "boolean",
                    "description": "Return brief info only",
                    "default": True,
                },
            },
            "required": [],
        },
    }


def _beads_task_detail_tool() -> Dict[str, Any]:
    """Beads task detail tool definition."""
    return {
        "name": "beads_task_detail",
        "version": REGISTRY_VERSION,
        "description": "Get full details of a Beads task including dependencies and comments",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "The task ID to retrieve"}
            },
            "required": ["task_id"],
        },
    }


def _beads_query_tasks_tool() -> Dict[str, Any]:
    """Beads query tasks tool definition."""
    return {
        "name": "beads_query_tasks",
        "version": REGISTRY_VERSION,
        "description": "Query Beads tasks with filters (status, priority, assignee, label, parent)",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "description": "Filter by status (open, in_progress, done)",
                },
                "priority": {
                    "type": "integer",
                    "description": "Filter by priority (1-5)",
                },
                "assignee": {"type": "string", "description": "Filter by assignee"},
                "label": {
                    "anyOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                        {"type": "null"},
                    ],
                    "description": "Optional: filter by label; a list means the task must have ALL of them (null = absent)",
                },
                "parent": _nullable(
                    "string",
                    "Optional: only children of this parent task id (null = absent)",
                ),
                "limit": {
                    "type": "integer",
                    "description": "Max tasks to return",
                    "default": 20,
                },
            },
            "required": [],
        },
    }


def _observation_timeline_tool() -> Dict[str, Any]:
    """Observation timeline tool definition."""
    return {
        "name": "observation_timeline",
        "version": REGISTRY_VERSION,
        "description": "Query auto-captured observations by time range, project, type, or session",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Filter by project name"},
                "obs_type": {
                    "type": "string",
                    "description": "Filter by type: tool_use, code_change, error, decision, discovery, conversation. decision comes from a successful memory_store with metadata type=decision; conversation is not captured.",
                    "enum": [
                        "tool_use",
                        "code_change",
                        "error",
                        "decision",
                        "discovery",
                        "conversation",
                    ],
                },
                "session_id": {
                    "type": "string",
                    "description": "Filter by session UUID",
                },
                "hours_back": {
                    "type": "integer",
                    "description": "Hours to look back from now (default: 24)",
                    "default": 24,
                },
                "limit": {
                    "type": "integer",
                    "description": "Max observations to return (default: 30)",
                    "default": 30,
                },
                "detail": {
                    "type": "string",
                    "description": "Detail level: compact or full",
                    "enum": ["compact", "full"],
                    "default": "compact",
                },
            },
            "required": [],
        },
    }


def _kv_get_tool() -> Dict[str, Any]:
    """KV get tool definition (B4)."""
    return {
        "name": "kv_get",
        "version": REGISTRY_VERSION,
        "description": (
            "Read a value from the key-value store by key. A stored value comes back as "
            "text (an empty stored value is empty text). A key that is not stored answers "
            "'KEY NOT FOUND: no value is stored under this key'. A read that fails is an error."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string", "description": "Key to read"}},
            "required": ["key"],
        },
    }


def _kv_set_tool() -> Dict[str, Any]:
    """KV set tool definition (B4)."""
    return {
        "name": "kv_set",
        "version": REGISTRY_VERSION,
        "description": "Write a value to the key-value store (optional ttl seconds)",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Key to write"},
                "value": {"type": "string", "description": "Value to store"},
                "ttl": {
                    "type": "integer",
                    "description": "Optional time-to-live in seconds",
                },
            },
            "required": ["key", "value"],
        },
    }


def _kv_delete_tool() -> Dict[str, Any]:
    """KV delete tool definition (B4)."""
    return {
        "name": "kv_delete",
        "version": REGISTRY_VERSION,
        "description": "Delete a key from the key-value store",
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string", "description": "Key to delete"}},
            "required": ["key"],
        },
    }


def _context_retrieve_tool() -> Dict[str, Any]:
    """Context-retrieve tool definition (P5 - server side of context injection)."""
    return {
        "name": "context_retrieve",
        "version": REGISTRY_VERSION,
        "description": "Surface relevant stored memory to inject as context for a query",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Current query/work to find context for",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max context items (default 5)",
                    "default": 5,
                },
                "mode": {
                    "type": "string",
                    "enum": ["execution", "planning", "brainstorming"],
                    "default": "planning",
                },
            },
            "required": ["query"],
        },
    }


# Backwards compatibility alias
def handle_list_tools() -> List[Dict[str, Any]]:
    """Backwards compatibility wrapper for get_tool_definitions."""
    return get_tool_definitions()
