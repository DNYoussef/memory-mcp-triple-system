"""1D: metadata filters on search (project, bead, who, when), judged against the vector authority.

A filter is {key: exact string} over the row metadata 1C stores; keys AND together. project matches by exact
membership of the row's decoded project set (idem_v2.project_labels), never by substring. The eligible chunk ids are
computed once per query, BEFORE any tier ranks or cuts, and every Nexus tier ranks only those ids.
"""

from typing import Any, Dict, List, Optional, Tuple

from ..stores.idem_v2 import project_labels, valid_bead

KEYS = ("project", "bead", "who", "when")
MAX_OFFSET = 1000
MAX_LIMIT = 100  # a paged vector-only fallback ranks one fixed pool of MAX_OFFSET + MAX_LIMIT rows


def _label(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)
    )


def parse(
    arguments: Dict[str, Any]
) -> Tuple[Optional[Dict[str, str]], int, Optional[str]]:
    """(filters or None, offset, problem). A None argument counts as absent, so old explicit-None calls are
    unchanged. limit is checked only on calls that use a filter or an offset (old calls keep their behaviour).
    """
    filters = {k: arguments[k] for k in KEYS if arguments.get(k) is not None}
    for key, value in filters.items():
        if not (valid_bead(value) if key == "bead" else _label(value)):
            return (
                None,
                0,
                (
                    f"invalid {key} filter {value!r}: one nonblank string without control characters"
                    + (" or whitespace" if key == "bead" else "")
                ),
            )
    paged = arguments.get("offset") is not None
    offset = arguments["offset"] if paged else 0
    if (
        not isinstance(offset, int)
        or isinstance(offset, bool)
        or not 0 <= offset <= MAX_OFFSET
    ):
        return None, 0, f"invalid offset {offset!r}: an integer from 0 to {MAX_OFFSET}"
    if filters or paged:
        limit = arguments.get("limit", 5)
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= MAX_LIMIT
        ):
            return None, 0, f"invalid limit {limit!r}: an integer from 1 to {MAX_LIMIT}"
    return filters or None, offset, None


def matches(meta: Dict[str, Any], filters: Dict[str, str]) -> bool:
    for key, value in filters.items():
        if key == "project":
            if value not in project_labels(meta.get("project")):
                return False
        elif meta.get(key) != value:
            return False
    return True


def eligible_ids(indexer: Any, filters: Dict[str, str]) -> List[str]:
    """Sorted ids of the rows the filter admits. No collection: nothing can be shown eligible."""
    collection = getattr(indexer, "collection", None)
    if collection is None:
        return []
    # ponytail: one metadata scan per filtered query; push bead/who/when into a Chroma where clause if stores grow
    got = collection.get(include=["metadatas"])
    return sorted(
        cid
        for cid, meta in zip(got["ids"], got["metadatas"])
        if matches(meta or {}, filters)
    )


def empty_reason(filters: Optional[Dict[str, str]], offset: int) -> str:
    if offset:
        return f"No results at offset {offset}."
    if not filters:
        return "No results for this query."
    shown = ", ".join(f"{k}={v}" for k, v in filters.items())
    return f"No memories match the filter ({shown}) for this query."
