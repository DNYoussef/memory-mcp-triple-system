"""
Pytest configuration and fixtures
Shared test utilities for all test modules.
"""

import gc
import os
import pytest
import sys
import tempfile
from pathlib import Path

# Add src to path for imports
src_path = Path(__file__).parent.parent / "src"
sys.path.insert(0, str(src_path))

# Add tests to path for fixture imports
tests_path = Path(__file__).parent
sys.path.insert(0, str(tests_path))

# Import fixtures from real_services module
pytest_plugins = ["fixtures.real_services"]


def _skip_without_cuda(outcome):
    """The pinned embedder has no CPU fallback (1A), so on a machine without CUDA a test that reaches it cannot
    run. It is skipped by the error the product itself raises, not by a list of test names kept here. With CUDA
    present the same error is a failure, as before."""
    exc = outcome.excinfo
    if exc is None:
        return
    from src.indexing.embedding_pipeline import EmbeddingDeviceError

    if isinstance(exc[1], EmbeddingDeviceError):
        import torch

        if not torch.cuda.is_available():
            outcome.force_exception(
                pytest.skip.Exception("pinned embedder needs CUDA (no CPU fallback)")
            )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_setup(item):
    _skip_without_cuda((yield))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    _skip_without_cuda((yield))


@pytest.fixture(scope="session", autouse=True)
def _isolate_data_dir():
    """Point the default data dir at a writable temp location when the env
    hasn't set one, so components never fall back to '/data' (unwritable on
    CI -> PermissionError). Honors an explicit MEMORY_MCP_DATA_DIR."""
    if not os.environ.get("MEMORY_MCP_DATA_DIR"):
        os.environ["MEMORY_MCP_DATA_DIR"] = tempfile.mkdtemp(prefix="mmcp-test-data-")
    yield


@pytest.fixture(autouse=True)
def _release_chroma_backends(tmp_path_factory):
    """Stop the Chroma backends a test opened in a temporary folder (pytest's or tempfile's) when it ends.
    Chroma flake lane: chromadb keeps one backend per folder for the life of the process (about 15 threads and
    7 MB each, growing). Never released, a full unit run ended with 107 backends, 1595 threads and 11.2 GB private
    memory, and one run failed with SQLite "out of memory" while opening a backend. Kept: backends made before the
    test, outside the temp folders, or on the session's MEMORY_MCP_DATA_DIR (shared singletons may live there).
    """
    try:
        from chromadb.api.client import SharedSystemClient
    except ImportError:
        yield
        return
    before = set(SharedSystemClient._identifier_to_system)
    yield
    temp = (str(tmp_path_factory.getbasetemp()), tempfile.gettempdir())
    shared = os.environ.get("MEMORY_MCP_DATA_DIR")
    for ident in set(SharedSystemClient._identifier_to_system) - before:
        if ident.startswith(temp) and not (shared and ident.startswith(shared)):
            SharedSystemClient._identifier_to_system.pop(ident).stop()
    gc.collect()  # the stopped backends' Rust handles (threads, files) close only when collected


@pytest.fixture(scope="session")
def test_data_dir():
    """Get test data directory."""
    return Path(__file__).parent / "test_data"


@pytest.fixture
def sample_texts():
    """Sample texts for testing."""
    return [
        "This is the first test sentence.",
        "Here is another sentence for testing.",
        "A third sentence to complete the set.",
    ]
