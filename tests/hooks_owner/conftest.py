"""The hooks suite drives Windows file locks (msvcrt) and Windows paths, so it is collected on Windows only."""
import sys

collect_ignore = [] if sys.platform == "win32" else ["test_hooks_owner.py"]
