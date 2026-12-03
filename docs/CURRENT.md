# Memory MCP - Current Contract (2026-12-03)

How the system works. The server running today is commit `630c5906`; the **Belief web** bullet under Retrieval
and the `find_holes` tool are in this branch and are not deployed yet. Where an older document under `docs/` disagrees with this file or with
[OWNER-DEPLOYMENT.md](OWNER-DEPLOYMENT.md), those two files are right. History lives under `docs/project-history/`.

## What changed in the 2026-12 release

- **Single owner.** One process (`deploy/owner/owner.py`) opens the data directory, serves MCP over HTTP on
  `127.0.0.1:47821` with a bearer token per agent, runs one tool call at a time and supervises one worker.
  Claude Code and Codex no longer launch their own stdio servers against the data directory.
- **One embedder.** `google/embeddinggemma-2` (pinned revision, float32, CUDA, offline) replaced the earlier
  model in every path: store, search, chunker, HTTP and Obsidian sync. The live store was re-embedded into a new
  collection generation with ids unchanged.
- **Idempotent `memory_store`.** Repeats are safe; partial writes are repaired from a frozen plan.
- **Task linking by metadata.** Exact `project`, `bead`, `who` and `when` filters, and task recall in
  `hipporag_retrieve`; no task nodes in the graph.
- **Hooks through the owner.** The memory hooks call the owner over HTTP and never open the data directory.

## Entry points

- **Owner (production):** `python deploy/owner/owner.py <owner-config.json>` -> MCP Streamable HTTP at
  `http://127.0.0.1:47821/mcp` (header `Authorization: Bearer <token>`) and `GET /health`.
- **Worker:** `python -m src.mcp.stdio_server` (`src/mcp/stdio_server.py` -> `protocol_handler` ->
  `request_router.handle_call_tool`). The owner starts it. Run it by hand only for development, and never next
  to an owner on the same data directory.
- **HTTP API (older):** `uvicorn src.mcp.http_server:app` (FastAPI, API key). Not used by the deployed clients.

## Embeddings

- `src/indexing/embedding_pipeline.py`: `google/embeddinggemma-2` at revision
  `f9972ac22e696a105c482202646979e33e4b5a1e` (the full id is required), float32, CUDA only
  (no CPU fallback), `EMBEDDING_MODE=local`, Hugging Face cache offline. Any other model id, revision or device
  is refused with a named error.
- Width 768, read from the model and recorded on each collection. The vector store refuses a vector it did not
  produce, one made with another prompt, one of another width, or a write onto a collection recorded for
  another model.
- Queries use the model's QUERY prompt; stored and compared text uses the DOCUMENT prompt. Batch size 1, so a
  text always gets the identical vector.
- Collections are per model generation. `<data dir>/active-generation.json` names the active one (production:
  `memory_chunks_g2`); the logical name `memory_chunks` binds to it.

## Storage

- `MEMORY_MCP_DATA_DIR` is the root: `chroma/` (vectors), `graph.json`, `agent_kv.db` (the KV store; the belief web's tables live in
  the same file), `events.db`,
  `query_traces.db`, the idempotency receipts and `active-generation.json`.
- One data root for everything (`resolve_persist_dir` in `src/indexing/vector_indexer.py`): environment
  (`MEMORY_MCP_DATA_DIR/chroma` or `CHROMA_PERSIST_DIR`) > config storage pair > default > `/data/chroma`.
  Inconsistent inputs are refused with a `ValueError`, and an explicit persist directory must be the folder the
  environment names, so vectors, graph, KV, events and receipts can never land under two roots.
- The data directory must exist before the owner starts; the owner does not create it.
- The owner holds `<data dir>/.memory-owner.lock` (byte-locked for its whole life). A second owner exits with
  code 3. Backups must skip this file.
- `OBSIDIAN_VAULT_PATH` enables `obsidian_sync`; unset, the tool says it is not configured.

## Tools (19)

vector_search, unified_search, memory_store, graph_query, bayesian_inference, find_holes, entity_extraction,
hipporag_retrieve, detect_mode, lifecycle_status, obsidian_sync, beads_ready_tasks, beads_task_detail,
beads_query_tasks, observation_timeline, kv_get, kv_set, kv_delete, context_retrieve.
Schemas: `src/mcp/tool_registry.py`.

## How each part works

- **Store** (`memory_store`): a note's identity is its exact text, project set, author, caller date and task id.
  The first write freezes a plan (chunks, row metadata, graph effects) and the chunk vectors, then writes vector
  rows, graph and one logical event in plan order and completes a receipt. An identical repeat re-verifies and
  changes nothing (`already_stored`); the same identity with other metadata is `conflict`; an authority that
  cannot be verified is `uncertain` with nothing written. Ids: `mi2:` (note), `mc2:` (chunk), content-derived,
  never reused. Every note carries who, when, project and why. Code: `src/services/memory_ingestion_service.py`,
  `src/stores/idem_v2.py`.
- **Vector** (`vector_search`): HNSW over the active generation. A migrated generation uses inner product
  (`ip`) for unit-length vectors, which the pinned model produces and every write enforces; for unit vectors
  this ranks exactly as cosine. (Chroma's cosine space renormalizes on write and so does not read back the exact
  bytes.) Any other normalization declaration (`none`, undeclared) gets `l2`. Score = 1 - distance / 2, clamped to [0, 1].
- **Graph** (`hipporag_retrieve`, `graph_query`): entities -> graph nodes -> multi-hop retrieval of connected
  chunks. With `bead`, `hipporag_retrieve` switches to task recall: the memories tagged with that task plus the
  memories that mention the same entities.
- **Bayesian** (`bayesian_inference`): a network built from the current stored-memory graph (parents capped,
  cached per graph version, built in the background for fused reads, so the tier contributes nothing until it
  is ready). This is the default backend (`belief_web.backend: pgmpy_legacy`).
- **Decision capture**: a `memory_store` with metadata `type: decision` also writes one decision observation,
  with its `why`, that `observation_timeline` lists (`obs_type: decision`). The store handler writes it; the
  hooks do not. The row belongs to the note (its id is `decision:` plus the note's first chunk id), so a repeat
  of the note adds nothing and replaces nothing. The reply says `Decision: captured`, or `Decision capture
  failed (...)`: the note is stored either way, and repeating the call writes the missing row. The row keeps a
  redacted preview of the text, the redacted `why` and the redacted project labels, and no caller keys; a
  decision with several projects is listed under each of them. No error observation is written for a failed
  store, and `observation_timeline` does not print the `why` yet.
- **Belief web**: `memory_store` metadata may carry `beliefs` (key, claim, value, source_type, optional
  observed_at, reliability, links) and `because`. They are recorded after the note is stored and verified, in
  tables inside `agent_kv.db` (`belief_web.ingest: false` turns recording off). Each entry is recorded once per
  note: a repeat of the same note skips the entries that are already in (`Beliefs: recorded 0 (1 already
  recorded)`) and tries a rejected entry again, so it is reported again or recorded once it is valid. A note with several project labels files its beliefs under the
  first. `find_holes` (read-only) lists the weakest beliefs (contradicted, outdated_memory, contradicted_pair,
  stale, unsupported, weak_load_bearing); `lifecycle_status` adds belief counts. With `belief_web.backend:
  belief_web`, `bayesian_inference` answers from the belief web instead, matching the query to claims with the
  pinned model (DOCUMENT prompt) at `belief_web.match_threshold` (default 0.7559, chosen on
  `tests/fixtures/belief_match_labeled.json` by `scripts/choose_match_threshold.py`). Code: `src/belief_web/`.
- **Unified fusion** (`unified_search`): recall all tiers -> combine (vector 0.4 / graph 0.4 / bayesian 0.2) ->
  filter -> dedupe -> rank -> rerank -> compress. Exact filters (`project`, `bead`, `who`, `when`) are applied
  before ranking. Degrades cleanly when a tier returns nothing.
- **Mode** (`detect_mode`): execution / planning / brainstorming; sets result count and token budget.
- **Lifecycle** (`lifecycle_status`): active -> demoted -> archived -> rehydratable on elapsed time
  (`last_accessed_ts`).
- **KV** (`kv_get`, `kv_set`, `kv_delete`): key-value store with optional TTL.
- **Context injection** (`context_retrieve`): relevant memory for a client to inject into a prompt.
- **Hooks** (`src/hooks/`): SessionStart, UserPromptSubmit, PreToolUse, PostToolUse and Stop handlers for Claude
  Code and Codex. They talk to the owner (`src/hooks/owner_client.py`), keep their own state under
  `~/.memory-owner/hook-state`, and submit observations in batches (`src/hooks/submit_spool.py`). While
  `hook-state/submit.hold` exists nothing is submitted.

## Verification

- Doc accuracy: `python scripts/check_docs.py` (run by the unit suite through `tests/unit/test_docs_accuracy.py`).
- Unit suite: `pytest tests/unit -q`. Integration: `pytest tests/integration -q` (CUDA worker environment and the
  model required).
- Production cutover, 2026-12-03: a fresh backup restored and compared; the store migrated and verified (ids
  unchanged, search before and after); owner healthy; one read per agent token; a scripted first write found
  again by search; a kv round trip; and a verified backup taken with the owner running. See
  [OWNER-DEPLOYMENT.md](OWNER-DEPLOYMENT.md).
