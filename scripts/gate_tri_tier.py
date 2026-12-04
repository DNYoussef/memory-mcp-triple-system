#!/usr/bin/env python
"""Phase-0 tri-tier acceptance gate. Isolated-data, PostHog-canary, tier-death-RED.
Run: python scripts/gate_tri_tier.py
Exit 0 = GREEN (measured). Exit 1 = RED. Exit 2 = NOT RUN: the pinned embedder has no CPU fallback (1A) and this
machine has no CUDA, so nothing could be stored and no tier was measured. Exit 2 is never acceptance; a caller
that tolerates it (CI on a runner without a GPU) says so itself."""
import json, os, shutil, sys, tempfile, uuid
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

NOT_RUN = 2


class _NoCuda(Exception):
    pass


def _posterior(reply):
    """The distributions in a successful bayesian_inference reply. The handler answers with the JSON text
    {"results": {variable: {"probabilities": {state: p}, "entropy": e}}, "evidence": ..., "timeout": ...}.
    Returned: {variable: probabilities} for every variable whose probabilities are numbers between 0 and 1 that
    sum to 1. Empty for an error reply, for text that is not that JSON, and for a result without such an entry."""
    if reply.get("isError"):
        return {}
    try:
        results = json.loads(reply["content"][0]["text"])["results"]
    except (KeyError, IndexError, TypeError, ValueError):
        return {}
    if not isinstance(results, dict):
        return {}

    def is_distribution(d):
        return (isinstance(d, dict) and len(d) > 0
                and all(isinstance(p, (int, float)) and not isinstance(p, bool) and 0 <= p <= 1 for p in d.values())
                and abs(sum(d.values()) - 1.0) < 1e-6)

    found = {var: r.get("probabilities") for var, r in results.items() if isinstance(r, dict)}
    return {var: d for var, d in found.items() if is_distribution(d)}


def _hermetic():
    d = tempfile.mkdtemp(prefix="mmts-gate-")
    os.environ["MEMORY_MCP_DATA_DIR"] = d
    os.environ["CHROMA_PERSIST_DIR"] = os.path.join(d, "chroma")
    # Hostile ambient default: the source constructor must explicitly opt out.
    os.environ["ANONYMIZED_TELEMETRY"] = "True"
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
        call = lambda n, a: json.dumps(handle_call_tool(n, a, tool), default=str)

        for text, why in [(TEXT, "gate")] + [(extra, "reinforce") for extra in REINFORCE]:
            stored = call("memory_store", {"text": text, "metadata": {
                "who": "gate", "when": "2026-07-06", "project": "triplecheck", "why": why}})
            if json.loads(stored).get("isError"):
                failures.append(f"memory_store failed: {stored[:300]}")

        # (1) exact-canary fusion
        fused = call("unified_search", {"query": "zebra-quasar reactor", "limit": 5})
        if CANARY not in fused:
            failures.append(f"fusion did not return exact canary {CANARY}")

        # (2) graph tier participates: its entity resolves via hipporag. Only RESULT parts count, and only for a
        # word that is in every stored note and not in the query: the reply's header echoes the query, so a
        # search for the query's own words passed on an empty result.
        graph_out = call("hipporag_retrieve", {"query": "Wilhelmina Ashgrove triplecheck", "limit": 5})
        results = [c.get("text", "") for c in json.loads(graph_out).get("content", [])
                   if c.get("text", "").lstrip().startswith("Result ")]
        if not any("GuardSpine" in r for r in results):
            failures.append("graph/hipporag tier returned no stored note for a graph-only entity")

        # (3) bayesian tier ran: a successful reply that holds a probability distribution. A digit anywhere in
        # the reply used to count, so an error such as "expected 2 states" passed.
        bay = call("bayesian_inference", {"query": "Wilhelmina Ashgrove"})
        if not _posterior(json.loads(bay)):
            failures.append(f"bayesian tier did not produce a numeric posterior: {bay[:400]}")

        # (4) POISON: kill the graph tier, fusion must OBSERVABLY change (not silently identical)
        setattr(tool, "hipporag_service", None)
        if getattr(tool, "nexus_processor", None):
            setattr(tool.nexus_processor, "graph_query_engine", None)
        poisoned = call("hipporag_retrieve", {"query": "Wilhelmina Ashgrove triplecheck", "limit": 5})
        if poisoned == graph_out:
            failures.append("disabling graph tier did not change output - tier is not load-bearing (silent single-tier)")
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
