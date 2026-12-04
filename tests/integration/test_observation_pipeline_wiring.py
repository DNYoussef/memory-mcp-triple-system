"""Acceptance gate for the observation auto-capture pipeline wiring.

Guards the two regressions that made `observation_timeline` return empty:

  Bug #2 (read path): the MCP runtime built its KVStore on "kv_store.db" while
      the capture hooks wrote to "agent_kv.db" -- reads and writes hit different
      files. Guarded by test_runtime_uses_canonical_db_name.

  Bug #1 (write path): the PostToolUse/SessionStart/Stop hooks were never wired
      into Claude Code's settings, so nothing was captured at all. Guarded by
      test_claude_settings_wire_capture_hooks.

The existing tests/unit/test_e2e_autocapture.py injects ONE store into both the
writer and reader, so it cannot catch a writer/reader file-path mismatch. This
gate asserts the PRODUCTION wiring instead.

Hermetic: every DB lives under tmp_path. Canary-asserted: a unique marker string
must survive the round trip, not merely "non-empty".
"""

import io
import json
from pathlib import Path

import pytest


from src.stores.kv_store import KVStore, DEFAULT_DB_NAME
from src.models.observation_types import Session
from src.services.observation_bridge import ObservationBridge

REPO_ROOT = Path(__file__).resolve().parents[2]


# --- Bug #2: runtime and hooks must resolve the SAME database file -----------


def test_canonical_db_name_is_agent_kv():
    """The one source of truth for the store filename."""
    assert DEFAULT_DB_NAME == "agent_kv.db"


def test_hooks_reach_the_store_only_through_the_owner():
    """Runtime and hooks must not resolve different stores. Since the owner cutover (2026-12-02) the hooks resolve
    no store file at all: they hold no DB path, import no store code, and call the owner's endpoint (B6 default
    http://127.0.0.1:47821/mcp), the same one the clients use."""
    import importlib

    hook_files = sorted(
        p for p in (REPO_ROOT / "src" / "hooks").glob("*.py") if p.name != "__init__.py"
    )
    assert len(hook_files) == 8, [
        p.name for p in hook_files
    ]  # all of them: 6 hooks, owner_client, submit_spool
    for path in hook_files:
        mod = importlib.import_module(f"src.hooks.{path.stem}")
        assert not hasattr(
            mod, "DEFAULT_DB"
        ), f"{mod.__name__} still names a store file"
        source = path.read_text(encoding="utf-8")
        for needle in (
            "KVStore",
            "memory-mcp-data",
            DEFAULT_DB_NAME,
            "sqlite3",
            "chromadb",
            "src.stores",
            "from ..",
        ):
            assert needle not in source, f"{mod.__name__} mentions {needle}"
    owner_client = (REPO_ROOT / "src" / "hooks" / "owner_client.py").read_text(
        encoding="utf-8"
    )
    assert '"http://127.0.0.1:47821/mcp"' in owner_client


def test_runtime_uses_canonical_db_name():
    """service_wiring and http_server must build KVStore on DEFAULT_DB_NAME.

    Fails before the fix: both hardcode the literal "kv_store.db" for the
    runtime KVStore, so observation_timeline reads an empty file.
    """
    wiring = (REPO_ROOT / "src" / "mcp" / "service_wiring.py").read_text(
        encoding="utf-8"
    )
    http = (REPO_ROOT / "src" / "mcp" / "http_server.py").read_text(encoding="utf-8")

    # The exact divergent constructions that caused the bug must be gone.
    assert (
        'data_dir / "kv_store.db"' not in wiring
    ), "service_wiring still builds the runtime KVStore on kv_store.db"
    assert (
        'data_dir, "kv_store.db"' not in http
    ), "http_server still builds the runtime KVStore on kv_store.db"
    # ...and they must reference the shared constant.
    assert "DEFAULT_DB_NAME" in wiring
    assert "DEFAULT_DB_NAME" in http


def test_runtime_resolver_yields_canonical_db(tmp_path, monkeypatch):
    """Behavioral guard: the REAL runtime resolver must build its KVStore on
    agent_kv.db, not just contain the constant in source (kills grep false-pass).
    """
    import importlib

    monkeypatch.setenv("MEMORY_MCP_DATA_DIR", str(tmp_path))
    http = importlib.import_module("src.mcp.http_server")
    monkeypatch.setattr(http, "_kv_store", None, raising=False)

    store = http.get_kv_store()
    assert Path(store.db_path).name == DEFAULT_DB_NAME
    assert Path(store.db_path).parent == tmp_path  # resolver honored the env dir


def test_observation_written_by_writer_is_seen_by_reader(tmp_path):
    """Canary round trip across two KVStores on the SAME canonical file.

    Models production: the hook writes via one KVStore instance, the MCP
    runtime reads via another. They must point at the same file.
    """
    db = tmp_path / DEFAULT_DB_NAME
    canary = "CANARY-obs-7f3a9c"

    writer = KVStore(str(db))
    session = Session(project="gate-test")
    writer.create_session(session.to_dict())
    bridge = ObservationBridge(kv_store=writer)
    bridge.capture_tool_use(
        session_id=session.session_id,
        tool_name="Bash",
        tool_input={"command": canary},
        tool_result="ok",
        project="gate-test",
    )
    writer.close()

    reader = KVStore(str(db))  # independent instance, same file
    obs = reader.get_observations(project="gate-test")
    reader.close()

    assert any(
        canary in o["content"] for o in obs
    ), "reader could not see the observation the writer stored"


# --- Bug #1: the capture hooks must actually run end to end ------------------


def test_post_tool_handler_captures_observation(tmp_path, monkeypatch):
    """Drive the real PostToolUse handler and confirm it persists a canary.

    Proves the handler logic is healthy -- so the empty timeline was wiring,
    not a broken handler.
    """
    from src.hooks import owner_client as oc
    from src.hooks import post_tool_handler as h

    canary = "CANARY-hook-b2e1d8"
    # Since the owner cutover (2026-12-02) PostToolUse persists the observation to the hook spool (hook-state);
    # submit_spool.py stores spooled observations through the owner as session summaries.
    monkeypatch.setattr(oc, "STATE", tmp_path / "hook-state")
    payload = json.dumps(
        {
            "session_id": "hook-test-session",
            "tool_name": "Bash",
            "tool_input": {"command": canary},
            "tool_result": "done",
        }
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))

    h.main()

    obs = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in oc.obs_files(oc.STATE / "spool" / "hook-test-session")
    ]
    assert any(
        canary in o["input"] for o in obs
    ), "PostToolUse handler did not persist the observation"


def test_claude_settings_wire_memory_hooks_once_in_loaded_user_settings():
    """Loaded user settings must register each memory hook exactly once."""
    claude_dir = Path.home() / ".claude"
    settings_path = claude_dir / "settings.json"
    if not settings_path.exists():
        pytest.skip("no ~/.claude settings file present (CI/fresh checkout)")
    # Assert the FULL handler script path, not just the basename -- a hook
    # pointing at the wrong repo would silently run unfixed code.
    hooks_dir = "D:/Projects/memory-mcp-triple-system/src/hooks"
    wanted = {
        "PostToolUse": [f"{hooks_dir}/post_tool_handler.py"],
        "SessionStart": [f"{hooks_dir}/session_start_handler.py"],
        "Stop": [f"{hooks_dir}/stop_handler.py"],
        "UserPromptSubmit": [
            f"{hooks_dir}/prompt_marker_handler.py",
            f"{hooks_dir}/user_prompt_memory_handler.py",
        ],
        "PreToolUse": [f"{hooks_dir}/pre_tool_memory_gate.py"],
    }

    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    merged_hooks = settings.get("hooks", {}) or {}
    local_path = claude_dir / "settings.local.json"
    if local_path.exists():
        local = json.loads(local_path.read_text(encoding="utf-8"))
        assert not local.get(
            "hooks"
        ), "home-local hook copy would duplicate registration"

    missing = []
    duplicates = []
    for event, command_paths in wanted.items():
        entries = merged_hooks.get(event)
        blob = (
            json.dumps(entries).replace("\\\\", "/").replace("\\", "/")
            if entries
            else ""
        )
        for command_path in command_paths:
            count = blob.count(command_path)
            if count == 0:
                missing.append(f"{event} -> {command_path}")
            elif count > 1:
                duplicates.append(f"{event} -> {command_path} ({count})")
    assert not missing, f"memory hooks not wired in loaded settings: {missing}"
    assert not duplicates, f"duplicate memory hook registrations: {duplicates}"
    pretool_groups = merged_hooks.get("PreToolUse", [])
    matching_groups = [
        group
        for group in pretool_groups
        if group.get("matcher") == "Write|Edit|NotebookEdit"
        and "pre_tool_memory_gate.py" in json.dumps(group.get("hooks", []))
    ]
    assert len(matching_groups) == 1, "memory gate must use the exact edit matcher"
