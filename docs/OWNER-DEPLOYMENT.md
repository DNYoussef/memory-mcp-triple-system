# Running the memory owner

The deployed shape: one owner process opens the data directory; every client and hook talks to it over MCP HTTP.
This is how the system has run in production since 2026-12-03 (Windows 10, RTX 2060 SUPER, Claude Code and
Codex as clients). The contract it serves is in [CURRENT.md](CURRENT.md).

## Why one owner

ChromaDB, the graph file and the SQLite stores are not safe with two writers. Before this release each client
started its own stdio server on the same folder. Now exactly one process holds the folder:

- `deploy/owner/owner.py` takes `<data dir>/.memory-owner.lock` (a byte lock held for its life). A second owner
  exits with code 3 and touches nothing.
- It serves MCP Streamable HTTP on `127.0.0.1` only (host and origin checked) and requires
  `Authorization: Bearer <token>`; tokens come from a file, one per agent. On `memory_store` the owner sets
  `who` from the caller's token, whatever the caller claims.
- It runs one tool call at a time. At most `max_waiting` calls (default 5: the running one plus 4 queued) are
  admitted; the next is refused at once with "memory busy, call NOT STARTED".
- It starts one worker (`python -m src.mcp.stdio_server`) inside a Windows job object, so the worker dies with
  the owner. The worker is `ready` once it answers MCP `initialize`; the embedding model loads on the first call
  that needs it. Deadlines: `initialize` `init_deadline_s` (120), first call `first_call_deadline_s` (300, it
  includes the model load), later calls `call_deadline_s` (120). A failed worker is restarted with backoff;
  after `breaker_threshold` (3) consecutive failures the breaker opens, the owner starts no more workers and
  `/health` reports `ok: false`.
- A call whose outcome is unknown (the worker died mid-call) is recorded and counted as `unresolved_records` in
  `/health`, and the caller gets an OUTCOME UNKNOWN reply instead of a silent retry.
- Logging: the owner writes its log lines to its own stderr (redirect it to a file when you start it). The
  worker's stderr is discarded on purpose, because it can contain query text; `<log_dir>/worker-gen<N>.stderr.log`
  holds only the owner's lifecycle lines for that worker. Tokens and tool arguments are never logged.

## Install

1. Python 3.12 and a CUDA-capable NVIDIA GPU. Create the worker environment from `requirements-worker-cuda.txt`
   (the exact set the release was gated with). The owner itself needs `mcp`, `uvicorn`, `starlette` and `anyio`;
   the worker environment has them.
2. Download `google/embeddinggemma-2` at the pinned revision into the Hugging Face cache the worker will use,
   once, online (you may first need to accept the model's terms on Hugging Face and log in with
   `huggingface-cli login`):
   ```
   set HF_HOME=C:\path\to\huggingface
   python -c "from huggingface_hub import snapshot_download; snapshot_download('google/embeddinggemma-2', revision='f9972ac22e696a105c482202646979e33e4b5a1e')"
   ```
   The worker then runs with `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1` (same `HF_HOME`) and refuses any
   other model, revision or device. The pin is `PIN_MODEL` / `PIN_REVISION` in
   `src/indexing/embedding_pipeline.py`, restated in `config/memory-mcp.yaml`.
3. Create the data directory (the owner does not create it) and a folder outside the repo for the owner, for
   example `~/.memory-owner/`, with:
   - `tokens.json`: `{"countersign": "<token>", "keel": "<token>"}`. Each token at least 32 characters and
     distinct, or the owner exits with code 4. The hooks use `countersign` for Claude Code and `keel` for Codex.
     Generate one with `python -c "import secrets;print(secrets.token_urlsafe(32))"`. Never commit or print them.
   - `owner-config.json`: start from `deploy/owner/owner-config.example.json`. `data_dir`, `port`, `tokens_file`,
     `registry_path`, `worker_cmd` and `log_dir` are required; `worker_env` is merged over the owner's
     environment for the worker. Set `collection` to the active collection the owner checks when a call's outcome
     is unknown: `memory_chunks` on a new store, or the name in `<data dir>/active-generation.json` once there is
     one (production: `memory_chunks_g2`).
4. Start it: `python deploy/owner/owner.py <owner-config.json> 2>> <log_dir>\owner.log`. Check it:
   `curl http://127.0.0.1:47821/health` -> `ok`, `worker.state` (`ready` once the worker answers `initialize`),
   `durable_ack`, `unresolved_records` (should be 0) and `waiting`.

To start it at logon, run it from a scheduled task with a small restart loop that follows the exit codes:
3 (another owner holds the lock), 4 (tokens file invalid) and 5 (cannot create the job object) must not be
retried; fix the cause. Production also uses a launcher that checks the model cache and freezes the validated
config before starting the owner; that launcher is machine-specific and not in this repo.

## Point the clients at it

Claude Code, in `~/.claude.json` under `mcpServers`:

```json
"memory-mcp": {"type": "http", "url": "http://127.0.0.1:47821/mcp",
               "headers": {"Authorization": "Bearer <countersign token>"}}
```

Codex, in `~/.codex/config.toml`. The token comes from the user environment variable `MEMORY_OWNER_TOKEN`, which
must hold the `keel` token (set it at User scope, then start Codex from a new shell):

```toml
[mcp_servers.memory-mcp]
url = "http://127.0.0.1:47821/mcp"
bearer_token_env_var = "MEMORY_OWNER_TOKEN"
startup_timeout_sec = 60.0
tool_timeout_sec = 2100.0
```

Remove any older entry that starts `src.mcp.stdio_server` for these clients: two servers on one data directory
is exactly what the owner exists to prevent.

## Hooks

The hooks in `src/hooks/` are stdlib only and never open the data directory, so they run from a plain copy with
the system Python. Copy them to a folder such as `~/.memory-owner/hooks` and register them:

| Event | Hook | Purpose |
|-------|------|---------|
| SessionStart | `session_start_handler.py` | inject prior context read through the owner; start the submitter |
| UserPromptSubmit | `prompt_marker_handler.py` | give each prompt a fresh marker (no owner call) |
| UserPromptSubmit | `user_prompt_memory_handler.py` | inject recent spooled observations that share a word with the prompt (no owner call) |
| PreToolUse (Write/Edit) | `pre_tool_memory_gate.py` | deny the first edit of a prompt until a memory search succeeded; then fail open |
| PostToolUse | `post_tool_handler.py` | record recall/edit/save receipts; spool one redacted observation |
| Stop | `stop_handler.py` | block the end of a turn while an edit is newer than the last saved memory (waiver: kv key `skip:<session_id>`); start the submitter |

Only SessionStart, the submitter, and Stop (a `kv_get` / `kv_delete` of the waiver key, only when an edit is
unsaved) call the owner; the prompt and tool hooks read and write hook state only, so a prompt never waits on
the owner.

Claude Code, in `~/.claude/settings.json` (one entry per event; the same shape for the others):

```json
"hooks": {
  "SessionStart": [{"hooks": [{"type": "command", "timeout": 15,
    "command": "python -s -B C:/Users/<you>/.memory-owner/hooks/session_start_handler.py"}]}],
  "PreToolUse": [{"matcher": "Write|Edit|NotebookEdit", "hooks": [{"type": "command", "timeout": 5,
    "command": "python -s -B C:/Users/<you>/.memory-owner/hooks/pre_tool_memory_gate.py"}]}]
}
```

Codex uses the same scripts from `~/.codex/hooks.json`. Codex runs a hook only once it is trusted: each hook
has a `[hooks.state.'<hooks.json path>:<event>:<group>:<index>']` table in `~/.codex/config.toml` whose
`trusted_hash` must equal the hash Codex computes for that hook. Approve the hooks in Codex when it asks, or
write those tables. `owner_client.py` and `submit_spool.py` must sit next to the hooks; the hooks import and
start them by name. The hooks pick the token by client: `countersign` for Claude Code, `keel` for Codex.

Environment, all optional: `MEMORY_OWNER_URL` (default `http://127.0.0.1:47821/mcp`), `MEMORY_OWNER_TOKENS`
(default `~/.memory-owner/tokens.json`), `MEMORY_HOOK_STATE` (default `~/.memory-owner/hook-state`). Hook state
(markers, the observation spool, batches, `submit.log`) lives there. While `hook-state/submit.hold` exists the
submitter sends nothing; create it to pause hook writes, delete it to resume.

## Backups

Back up the data directory with tools that tolerate a live owner:

- Copy SQLite databases with the SQLite online backup API, read-only (`?mode=ro`), never as plain files.
- Skip `.memory-owner.lock`, and never open the `-wal`, `-shm` or `-journal` sidecar of a database in the
  folder: the owner and SQLite hold byte locks on them, and a read fails with "Permission denied". Both were
  found by the first production backup after cutover.
- Restore into a separate folder and compare before trusting a backup.

## Changing the embedding model

Vectors live in a collection per model generation; `<data dir>/active-generation.json` names the active one.
A model change is a migration, not a setting: stop the owner, take a verified backup, re-embed every chunk into
a new generation with ids unchanged, verify ids and search results before and after, switch
`active-generation.json`, then start the owner. The worker refuses to write onto a collection recorded for
another model.

## Operating notes from the 2026-12-03 cutover

- Run cutover and maintenance scripts from an elevated PowerShell when they must pause scheduled tasks that run
  at the highest privilege level; a normal shell gets "Access is denied".
- Close every client first. A client that is still running, or starts again, can rewrite its own config file
  (Claude Code rewrites `~/.claude.json`) after you edited it.
- PowerShell `Set-StrictMode`: a function that returns `@(...)` hands back `$null` or a scalar for zero or one
  item; use `return ,@(...)` before calling `.Count`.
- A resumed step that already backed up a file must keep the first backup (the true original) and save later
  copies under new names.
- A resume that skips an earlier read-only check because a later step already started is trusting that check's
  old result. Resume soon, or re-run the check by hand if much time has passed.

## Recovery

- The owner will not start: read its stderr log and `<log_dir>/worker-gen<N>.stderr.log`. Exit 3 means another
  owner holds the lock: find that process; do not delete the lock file. A missing data directory fails at once
  (the owner does not create it).
- `unresolved_records` above 0: a call's outcome is unknown. The owner's reply says not to repeat the whole
  call; do as it says. Search first. For `memory_store` an identical repeat (same text and metadata) is
  idempotent by design and reports `already_stored` or repairs a partial write; `obsidian_sync` has no such
  guarantee.
- Bad data after a change: stop the owner, restore the last verified backup into the data directory, start the
  owner, then check `/health` and one search.
