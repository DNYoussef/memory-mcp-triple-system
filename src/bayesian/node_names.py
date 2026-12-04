"""Which network node a name means. One rule, used by both Bayesian engines."""
from typing import Iterable, Optional


def node_for(name: str, nodes: Iterable[str]) -> Optional[str]:
    """The node a name refers to, or None when it names none.

    Graph nodes are normalized (lower case, spaces to underscores). Tried in order: the name as given, then its
    normalized form. A word of the name is never tried alone: "New York" must not be answered with a node "york".
    """
    known = set(nodes)
    return next((c for c in (name, name.lower().replace(" ", "_")) if c in known), None)
