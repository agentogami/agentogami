"""The workspace-tree snapshot the brain tests compare before and after a call (moved from test_legacy_retirement.py, 05.73)."""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

# The tripwires below compare the brain's tree before and after a run. A module a run imports for the first time would
# leave its bytecode cache there: that is the interpreter's write, not the run's, so it is switched off for the tests
# that load these helpers, and every other write still trips.
sys.dont_write_bytecode = True


def _snapshot(root: Path):
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in root.rglob("*") if p.is_file()}
