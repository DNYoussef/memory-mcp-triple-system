#!/usr/bin/env python
"""Phase-0 tri-tier acceptance gate. Isolated-data, PostHog-canary, tier-death-RED.
Run: python scripts/gate_tri_tier.py
Exit 0 = GREEN (measured). Exit 1 = RED. Exit 2 = NOT RUN: the pinned embedder has no CPU fallback (1A) and this
machine has no CUDA, so nothing could be stored and no tier was measured. Exit 2 is never acceptance; a caller
that tolerates it (CI on a runner without a GPU) says so itself."""
import json, os, re, shutil, sys, tempfile, uuid
from pathlib import Path
from unittest.mock import patch

# Standalone run: put the repo root on sys.path so `from src.mcp...` resolves
# (tests get this from conftest.py; this script has no conftest).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

CANARY = f"CANARY-{uuid.uuid4().hex}"
TEXT = (f"{CANARY}: GuardSpine zebra-quasar reactor tuned by Wilhelmina Ashgrove "
        f"in project triplecheck.")
REINFORCE = [
    "GuardSpine and Wilhelmina Ashgrove ran the zebra-quasar reactor in project triplecheck.",
    "In project triplecheck, Wilhelmina Ashgrove tuned the GuardSpine reactor again.",
]

# One fused search must be answerable by all three tiers: the words find the note by meaning (vector), the
# name is a graph entity (graph) and a network variable (Bayesian). The name is written as the notes write it
# and as a person would type it. Measured 2026-12-04: with the node's own spelling ("wilhelmina zebra-quasar
# reactor") the search path's Bayesian engine answers; with the name as written here it is asked for
# "Wilhelmina", which is not a node, and the tier is reported degraded. Which of the two acceptance asks for is
# the owner's decision; until it is made the gate asks the harder one.
FUSED_QUERY = "Wilhelmina Ashgrove zebra-quasar reactor"
GRAPH_QUERY = "Wilhelmina Ashgrove triplecheck"
ENTITY_NODES = {"wilhelmina_ashgrove", "wilhelmina", "ashgrove"}  # the node names the handler tries for the name

NOT_RUN = 2


class _NoCuda(Exception):
    pass


def _number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _distributions(answer):
    """The distributions for the stored entity in a Bayesian answer, as the engine gives it and as the
    bayesian_inference handler passes it on: {"results": {variable: {"probabilities": {state: p}, "entropy": e}},
    "evidence": ..., "timeout": false}. Returned: {variable: probabilities} for each variable that is one of the
    entity's node names and whose probabilities are numbers between 0 and 1 that sum to 1. Empty for no answer,
    for a timeout and for an answer without such an entry."""
    if not isinstance(answer, dict) or answer.get("timeout") or not isinstance(answer.get("results"), dict):
        return {}

    def is_distribution(d):
        return (isinstance(d, dict) and len(d) > 0 and all(_number(p) and 0 <= p <= 1 for p in d.values())
                and abs(sum(d.values()) - 1.0) < 1e-6)

    found = {var: r.get("probabilities") for var, r in answer["results"].items() if isinstance(r, dict)}
    return {var: d for var, d in found.items()
            if str(var).lower().replace(" ", "_") in ENTITY_NODES and is_distribution(d)}


def _posterior(reply):
    """_distributions of a successful bayesian_inference reply. Empty for an error reply and for text that is
    not the JSON answer."""
    if reply.get("isError"):
        return {}
    try:
        return _distributions(json.loads(reply["content"][0]["text"]))
    except (KeyError, IndexError, TypeError, ValueError):
        return {}


def _canary_row(reply):
    """The result that holds the canary in a successful unified_search reply, or None. Only the text of a
    result counts: the canary in an error message, in a header or in metadata is not a retrieved note."""
    if reply.get("isError"):
        return None
    try:
        results = json.loads(reply["content"][0]["text"])["results"]
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    if not isinstance(results, list):
        return None
    return next((r for r in results if isinstance(r, dict) and CANARY in str(r.get("text", ""))), None)


def _found_by(row, tier, score):
    """The fused row itself says this tier found the note: named in source_tiers, with a positive score."""
    return tier in (row.get("source_tiers") or []) and _number(row.get(score)) and row[score] > 0


def _graph_notes(reply):
    """Texts of the results the graph tier itself returned. A vector fallback is labelled [hybrid]."""
    return [c.get("text", "") for c in reply.get("content", [])
            if isinstance(c, dict) and re.match(r"\s*Result \d+ \[hipporag\]", c.get("text", ""))]


def _hermetic():
    d = tempfile.mkdtemp(prefix="mmts-gate-")
    os.environ["MEMORY_MCP_DATA_DIR"] = d
    os.environ["CHROMA_PERSIST_DIR"] = os.path.join(d, "chroma")
    # Hostile ambient default: the source constructor must explicitly opt out.
    os.environ["ANONYMIZED_TELEMETRY"] = "True"
    # The search path builds its Bayesian network once, when the first fused search creates the processor, in a
    # background thread. Whether that first search already sees it is a race; the product's own switch makes
    # the build synchronous, so the gate's answer does not depend on thread timing.
    os.environ["MEMORY_MCP_SYNC_BAYESIAN"] = "1"
    return d

def main():
    data_dir = _hermetic()
    failures = []
    not_run = False
    telemetry_attempts = []

    def block_enabled_telemetry(client, message, disable_geoip=None):
        if not client.disabled:
            telemetry_attempts.append(str(message.get("event", "unknown")))
        return False, "blocked by hermetic gate"

    telemetry_patch = patch("posthog.client.Client._enqueue", new=block_enabled_telemetry)
    telemetry_patch.start()
    try:
        import torch
        from src.indexing.embedding_pipeline import EmbeddingDeviceError, _settings, get_embedder
        from src.mcp.service_wiring import NexusSearchTool, load_config
        from src.mcp.request_router import handle_call_tool
        config = load_config()
        # NOT RUN is one case only: the configuration asks for the GPU, as it must, and this machine has none.
        # Both facts are read here, before anything can fail, and never from an error's text. A configuration
        # that asks for another device is refused by the embedder and is a RED on every machine.
        gpu_missing = _settings(config)["device"] == "cuda" and not torch.cuda.is_available()
        try:
            get_embedder(config)  # every store needs it; this is the process's one instance, loaded once
        except EmbeddingDeviceError:
            if not gpu_missing:
                raise
            # Nothing can be stored and no tier can be measured. The exit is decided after the cleanup and
            # telemetry checks below, so a failure seen on the way here is still a RED.
            raise _NoCuda() from None
        tool = NexusSearchTool(config)
        # every reply is read as the client reads it: after JSON, by its fields
        call = lambda n, a: json.loads(json.dumps(handle_call_tool(n, a, tool), default=str))

        for text, why in [(TEXT, "gate")] + [(extra, "reinforce") for extra in REINFORCE]:
            stored = call("memory_store", {"text": text, "metadata": {
                "who": "gate", "when": "2026-07-06", "project": "triplecheck", "why": why}})
            if stored.get("isError"):
                failures.append(f"memory_store failed: {json.dumps(stored)[:300]}")

        # (1) fusion: one search, and the reply itself says which tiers found the canary note and that none
        # was degraded. The canary anywhere in the reply used to count, so the vector tier alone passed.
        # An empty degraded list only says that no tier reported a failure, so the Bayesian tier is also WATCHED:
        # the search path's own engine must be asked during this search and must answer with a posterior.
        # (The processor is created here, after the stores, as a first search would create it.)
        engine = tool.nexus_processor.probabilistic_query_engine
        answers, ask = [], engine.query_conditional

        def watched(*args, **kwargs):
            answers.append(ask(*args, **kwargs))
            return answers[-1]

        with patch.object(engine, "query_conditional", watched):
            fused = call("unified_search", {"query": FUSED_QUERY, "limit": 5})
        row = _canary_row(fused)
        if row is None:
            failures.append(f"fusion: no result of a successful unified_search holds the canary {CANARY}")
        else:
            if not _found_by(row, "vector", "vector_score"):
                failures.append(f"fusion: the vector tier did not find the canary note: {row.get('source_tiers')}")
            if not _found_by(row, "hipporag", "graph_score"):
                failures.append(f"fusion: the graph tier did not find the canary note: {row.get('source_tiers')}")
        if not any(_distributions(answer) for answer in answers):
            failures.append("fusion: the Bayesian engine gave no posterior for the stored entity during the fused "
                            f"search ({len(answers)} answers)")
        if fused.get("degraded_tiers") != []:
            failures.append(f"fusion: unified_search reports degraded tiers {fused.get('degraded_tiers')!r}; "
                            "the three tiers did not all take part")

        # (2) graph tier alone: a successful, not degraded reply whose own results hold a stored note. Only
        # results labelled [hipporag] count, and only for a word that is in every stored note and not in the
        # query: the header echoes the query, and a vector fallback answers under another label.
        graph = call("hipporag_retrieve", {"query": GRAPH_QUERY, "limit": 5})
        if (graph.get("isError") or graph.get("degraded_tiers") != []
                or not any("GuardSpine" in note for note in _graph_notes(graph))):
            failures.append("graph/hipporag tier returned no stored note for a graph-only entity: "
                            f"{json.dumps(graph)[:300]}")

        # (3) bayesian tier alone: a successful reply that holds a probability distribution for the stored
        # entity. A digit anywhere in the reply used to count, so "expected 2 states" passed.
        bay = call("bayesian_inference", {"query": "Wilhelmina Ashgrove"})
        if not _posterior(bay):
            failures.append(f"bayesian tier did not produce a numeric posterior: {json.dumps(bay)[:400]}")

        # (4) POISON: kill the graph tier. Both replies must SAY so, and the same fused search must stop
        # crediting the graph while the vector tier still returns the note. Any difference used to count.
        setattr(tool, "hipporag_service", None)
        if getattr(tool, "nexus_processor", None):
            setattr(tool.nexus_processor, "graph_query_engine", None)
        dead = call("hipporag_retrieve", {"query": GRAPH_QUERY, "limit": 5})
        if "hipporag" not in (dead.get("degraded_tiers") or []) or _graph_notes(dead):
            failures.append("graph tier killed, and hipporag_retrieve does not report it: "
                            f"{json.dumps(dead)[:300]}")
        dead_fused = call("unified_search", {"query": FUSED_QUERY, "limit": 5})
        dead_row = _canary_row(dead_fused)
        if "hipporag" not in (dead_fused.get("degraded_tiers") or []):
            failures.append("graph tier killed, and unified_search does not report it degraded: "
                            f"{dead_fused.get('degraded_tiers')!r}")
        if (dead_row is None or not _found_by(dead_row, "vector", "vector_score")
                or "vector" in (dead_fused.get("degraded_tiers") or [])):
            failures.append("graph tier killed, and fusion no longer returns the canary from the vector tier")
        elif "hipporag" in (dead_row.get("source_tiers") or []) or dead_row.get("graph_score") != 0:
            failures.append("graph tier killed, and fusion still credits it for the canary note: "
                            f"{dead_row.get('source_tiers')} graph_score {dead_row.get('graph_score')!r}")
    except _NoCuda:
        not_run = True
    except Exception as e:
        failures.append(f"gate crashed: {e}")
    finally:
        telemetry_patch.stop()
        if telemetry_attempts:
            failures.append(
                "enabled outbound telemetry attempted: " + ", ".join(telemetry_attempts)
            )
        shutil.rmtree(data_dir, ignore_errors=True)

    if not_run and not failures:
        print("=== gate_tri_tier: NOT RUN ===")
        print("  CUDA is not available and the pinned model has no CPU fallback.")
        print("  Nothing can be stored here, so no tier was measured. This is not a pass.")
        print("  Acceptance needs a run on a machine with a GPU.")
        return NOT_RUN
    print(f"=== gate_tri_tier (canary {CANARY[:14]}) ===")
    for f in failures:
        print(f"  RED: {f}")
    print(
        "  GREEN: all three tiers contribute, tier-death is observable, and PostHog telemetry is disabled"
        if not failures else f"  {len(failures)} FAIL"
    )
    return 1 if failures else 0

if __name__ == "__main__":
    sys.exit(main())
