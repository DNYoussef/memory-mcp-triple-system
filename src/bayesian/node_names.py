"""Which network node a name means. One rule, used by both Bayesian engines and by the bayesian_inference handler."""
from typing import Iterable, Optional

# These words are never tried alone, so a missing entity does not match a common node.
_STOP = {"the", "and", "for", "with", "that", "this", "about", "tell", "what", "from"}


def node_for(name: str, nodes: Iterable[str]) -> Optional[str]:
    """The node a name refers to, or None when it names none.

    Graph nodes are normalized (lower case, spaces to underscores), and NER often stores a multi-word entity under
    one token ("Wilhelmina Ashgrove" as "wilhelmina"). Tried in order: the name as given, its normalized form,
    then each of its words longer than three letters."""
    known = set(nodes)
    candidates = [name, name.lower().replace(" ", "_")]
    candidates += [
        w.lower() for w in name.split() if len(w) > 3 and w.lower() not in _STOP
    ]
    return next((c for c in candidates if c in known), None)
