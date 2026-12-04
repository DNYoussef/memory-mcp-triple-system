"""Which network node a name means. One rule, used by both Bayesian engines."""
from typing import Any, Iterable, Optional


def node_for(name: Any, nodes: Iterable[str]) -> Optional[str]:
    """The node a name refers to, or None when it names none (or is not text).

    Tried in order: the name as given, then the id the graph gives an entity of that name (lower case, spaces to
    underscores, periods dropped: EntityService._normalize_entity_text). A word of the name is never tried alone:
    "New York" must not be answered with a node "york"."""
    if not isinstance(name, str):
        return None
    known = set(nodes)
    as_id = name.lower().replace(" ", "_").replace(".", "")
    return next((c for c in (name, as_id) if c in known), None)
