# Memory MCP Triple System

A local, single-owner memory server for AI coding agents (Claude Code and Codex). Agents store notes and search
them through the Model Context Protocol (MCP). Search fuses three tiers: vector similarity (ChromaDB), a HippoRAG
knowledge graph (NetworkX, multi-hop) and Bayesian inference over the stored-memory graph.

Status (2026-12-03): running in production on one Windows machine for two agents. The deployed code is the commit
this branch starts from (`630c5906`); what changed and why is in [docs/CURRENT.md](docs/CURRENT.md).

## How it runs

```
 Claude Code ----\                                   +--> ChromaDB  (vectors, collection per model generation)
                  >-- MCP over HTTP --> owner.py --> worker  --> NetworkX graph + SQLite (kv, events, receipts)
 Codex ----------/    127.0.0.1:47821   (one process     (src.mcp.stdio_server,
 hooks (both) ---/    bearer token      owns the data    one call at a time)
                      per agent         directory)
```

- **One owner.** `deploy/owner/owner.py` is the only process that opens the data directory. It holds a lock file
  there, serves MCP Streamable HTTP on `127.0.0.1`, checks a per-agent bearer token, runs one tool call at a time
  and supervises one worker (`python -m src.mcp.stdio_server`) with deadlines, bounded restarts and a circuit
  breaker. Clients never start their own server.
- **One embedder.** `google/embeddinggemma-2`, pinned to one revision, float32, CUDA only (no CPU fallback),
  loaded from the local Hugging Face cache with the network off. Vectors are 768-dimensional; the width is read
  from the model and recorded on each collection, and a write from any other model or width is refused.
  Store, search, chunker, HTTP and Obsidian sync all use the same instance.
- **Idempotent store.** A note's identity is its exact text, project set, author, caller date and task id.
  Repeating a `memory_store` changes nothing (`already_stored`); the same identity with other metadata is a
  `conflict`; a crash between steps is repaired from a frozen plan. Ids are content-derived (`mi2:` notes,
  `mc2:` chunks) and never reused.
- **Task linking by metadata.** `unified_search` and friends take exact filters (`project`, `bead`, `who`,
  `when`) applied before ranking. `hipporag_retrieve` with a `bead` switches to task recall: the memories tagged
  with that task plus the memories that mention the same entities, multi-hop. There are no task nodes in the
  graph.
- **Hooks through the owner.** The Claude and Codex memory hooks in `src/hooks/` talk to the owner over HTTP and
  never open the data directory. They spool observations locally and submit them in batches.

## The 19 MCP tools

`memory_store`, `vector_search`, `unified_search`, `context_retrieve`, `graph_query`, `hipporag_retrieve`,
`bayesian_inference`, `find_holes`, `entity_extraction`, `detect_mode`, `lifecycle_status`, `observation_timeline`,
`obsidian_sync`, `kv_get`, `kv_set`, `kv_delete`, `beads_ready_tasks`, `beads_task_detail`, `beads_query_tasks`.
Schemas: `src/mcp/tool_registry.py`.

## Requirements

- Windows (the owner uses Windows job objects and `msvcrt` locks).
- An NVIDIA GPU with CUDA (built and measured on an RTX 2060 SUPER).
- Python 3.12 for the worker. `requirements-worker-cuda.txt` is the exact, dependency-consistent set it was
  gated with; `requirements.txt` is the general set.
- The `google/embeddinggemma-2` weights in a local Hugging Face cache (the worker runs offline).

## Setup

1. Clone, then create the worker environment:
   ```
   python -m venv venv
   venv\Scripts\pip install -r requirements-worker-cuda.txt
   ```
2. Put the model at its pinned revision in your Hugging Face cache (one online download, then the worker runs
   offline). The exact command is in [docs/OWNER-DEPLOYMENT.md](docs/OWNER-DEPLOYMENT.md).
3. Create a tokens file outside the repo, one random token per agent, each at least 32 characters. The hooks
   look tokens up by these two names (`src/hooks/owner_client.py`):
   `{"countersign": "<token for Claude>", "keel": "<token for Codex>"}`. Never commit it.
4. Create the data directory. Copy `deploy/owner/owner-config.example.json` to a folder outside the repo, fill
   in the paths, then start the owner: `python deploy/owner/owner.py <owner-config.json>` (it logs to stderr).
   Check it: `GET http://127.0.0.1:47821/health` returns `ok`, the worker `state`, `durable_ack` and
   `unresolved_records`.
5. Point each client at `http://127.0.0.1:47821/mcp` with `Authorization: Bearer <its token>` (Codex reads the
   `keel` token from the `MEMORY_OWNER_TOKEN` environment variable). Details, hook installation, backups and
   recovery: [docs/OWNER-DEPLOYMENT.md](docs/OWNER-DEPLOYMENT.md).

For development without the owner, the worker still speaks MCP over stdio: `python -m src.mcp.stdio_server`.
Run only one process against a data directory at a time.

## Tests

```
pytest tests/unit -q
pytest tests/integration -q        # needs the CUDA worker environment and the model
```

`pytest.ini` uses strict markers (`unit`, `integration`, `slow`) and a coverage floor of 66%.

## Search behavior

- **Modes.** Queries are classified as execution, planning or brainstorming; the mode sets the result count and
  token budget (brainstorming recalls more broadly).
- **Fusion.** Vector, graph and Bayesian tiers are fused 0.4 / 0.4 / 0.2 by the Nexus pipeline
  (recall, filter, dedupe, rank, rerank, compress).
- **Lifecycle.** Chunks age from active to demoted to archived and can be rehydrated; aging runs on elapsed time
  (`last_accessed_ts`).
- **Tags.** Every stored note carries who, when, project and why.

## Obsidian

`obsidian_sync` (tool) and `scripts/obsidian_sync.py` sync markdown notes from a vault named by
`OBSIDIAN_VAULT_PATH`. Synced text goes through the same embedder and store as any other note.

## Documentation

- [docs/CURRENT.md](docs/CURRENT.md): the current runtime contract and what changed in the 2026-12 release.
- [docs/OWNER-DEPLOYMENT.md](docs/OWNER-DEPLOYMENT.md): running, operating, backing up and recovering the owner.
- [docs/README.md](docs/README.md): index of the older design and history documents. Many of them describe the
  earlier system (a stdio server per client and a smaller embedding model); where they disagree with the two
  files above, the two files above are right.

## License

MIT, see [LICENSE](LICENSE).
