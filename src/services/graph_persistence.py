"""
Graph Persistence - Focused component for graph save/load.

Extracted from GraphService to improve cohesion.
Single Responsibility: Graph persistence operations.

NASA Rule 10 Compliant: All functions <=60 LOC
"""

from pathlib import Path
from typing import Optional
import json
import os
import threading
import time
import networkx as nx
from loguru import logger

# 1B: on Windows os.replace fails while another handle holds graph.json open (a reader, a backup copy, an AV
# scan). Retry that briefly; a hold longer than this is not transient and the save fails, prior file intact.
REPLACE_RETRY_S = 2.0
REPLACE_RETRY_STEP_S = 0.05


def _replace(tmp: Path, target: Path) -> None:
    deadline = time.monotonic() + REPLACE_RETRY_S
    while True:
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            if os.name != "nt" or time.monotonic() >= deadline:
                raise
            time.sleep(REPLACE_RETRY_STEP_S)


def _fsync_dir(path: Path) -> None:
    """Make the rename durable. Windows cannot open a directory with os.open, so there it is skipped."""
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class GraphPersistence:
    """
    Handles graph save/load operations.

    Single Responsibility: Graph persistence.
    Cohesion: HIGH - all methods are I/O operations.
    MEM-005: Thread-safe with RLock for concurrent access.
    """

    def __init__(self, graph: nx.DiGraph, data_dir: Path):
        """
        Initialize with graph reference and data directory.

        Args:
            graph: NetworkX DiGraph reference
            data_dir: Directory for persistence
        """
        self.graph = graph
        self.data_dir = data_dir
        # MEM-005: Add lock for thread-safe persistence
        self._lock = threading.RLock()
        # P2-3: Dirty flag for incremental persistence
        self._dirty = False
        self.load_error: Optional[str] = None
        self._load_error_path: Optional[Path] = None

    def mark_dirty(self) -> None:
        """Mark graph as modified, requiring persistence on next save."""
        self._dirty = True

    def save(
        self,
        file_path: Optional[Path] = None,
        force: bool = False,
        graph: Optional[nx.DiGraph] = None,
    ) -> bool:
        """Save graph to JSON file. Thread-safe. Skips write if not dirty. graph: write this graph instead of the
        live one (GraphService.consolidate_entities saves its working copy, then makes it the live graph).
        """
        # MEM-005: Acquire lock before file operations
        with self._lock:
            if self.load_error:
                logger.error(f"Graph save refused: {self.load_error}")
                return False
            if not force and not self._dirty:
                logger.debug("Graph not dirty, skipping save")
                return True
            tmp = None
            try:
                if file_path is None:
                    file_path = self.data_dir / "graph.json"
                else:
                    file_path = Path(file_path)

                data = nx.node_link_data(self.graph if graph is None else graph)

                # 1B: write a sibling temp file and replace, so an interrupted save leaves the prior graph.
                # Named per process and thread: two writers never share a temp file.
                tmp = file_path.with_name(
                    f"{file_path.name}.{os.getpid()}-{threading.get_ident()}.tmp"
                )
                with open(tmp, "w") as f:
                    json.dump(data, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                _replace(tmp, file_path)
                tmp = None
                _fsync_dir(file_path.parent)

                self._dirty = False
                logger.info(f"Saved graph to {file_path}")
                return True
            except Exception as e:
                logger.error(f"Save failed: {e}")
                return False
            finally:
                if tmp is not None:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError as e:
                        logger.error(f"Could not remove temp graph file {tmp}: {e}")

    def load(self, file_path: Optional[Path] = None) -> Optional[nx.DiGraph]:
        """Load graph from JSON file. Thread-safe."""
        # MEM-005: Acquire lock before file operations
        with self._lock:
            try:
                if file_path is None:
                    file_path = self.data_dir / "graph.json"
                else:
                    file_path = Path(file_path)

                file_path = file_path.resolve()
                # Only reloading the failed path can release the write guard.
                if self.load_error and file_path != self._load_error_path:
                    logger.error(f"Graph load refused: {self.load_error}")
                    return None

                if not file_path.exists():
                    logger.warning(f"File not found: {file_path}")
                    return None

                with open(file_path, "r") as f:
                    data = json.load(f)

                loaded_graph = nx.node_link_graph(data, directed=True)
                self.load_error = None
                self._load_error_path = None
                logger.info(f"Loaded graph from {file_path}")
                return loaded_graph
            except Exception as e:
                if not self.load_error:
                    self.load_error = f"Graph load failed for {file_path}: {e}"
                    self._load_error_path = file_path
                logger.error(self.load_error)
                return None
