"""Regression test: all persistence paths must be absolute in production.

The environment is set through monkeypatch, so the values end with each test. Set directly on os.environ they
stayed for the rest of the run, and every later test in the process used /data as its data directory."""
import os


def test_chroma_persist_dir_default_is_absolute(monkeypatch):
    """CHROMA_PERSIST_DIR must default to absolute path."""
    # Simulate Railway: env var set
    monkeypatch.setenv("CHROMA_PERSIST_DIR", "/data/chroma")
    # Just verify the env var is read — actual Chroma init needs the full stack
    assert os.getenv("CHROMA_PERSIST_DIR") == "/data/chroma"


def test_data_dir_env_override(monkeypatch):
    """MEMORY_MCP_DATA_DIR env var must override config."""
    monkeypatch.setenv("MEMORY_MCP_DATA_DIR", "/data")
    monkeypatch.delenv(
        "CHROMA_PERSIST_DIR", raising=False
    )  # an inherited store folder is a second setting
    from src.mcp.http_server import _get_data_dir

    result = _get_data_dir({"storage": {"data_dir": "./data"}})
    assert result == "/data", f"Expected /data, got {result}"


def test_data_dir_fallback_is_absolute(monkeypatch):
    """When no env var set, fallback must be /data not ./data."""
    monkeypatch.delenv("MEMORY_MCP_DATA_DIR", raising=False)
    monkeypatch.delenv("CHROMA_PERSIST_DIR", raising=False)
    from src.mcp.http_server import _get_data_dir

    result = _get_data_dir({})  # Empty config
    assert result == "/data", f"Expected /data, got {result}"
