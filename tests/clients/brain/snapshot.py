"""The workspace-tree snapshot the brain tests compare before and after a call (moved from test_legacy_retirement.py, 05.73)."""
from __future__ import annotations

import hashlib
from pathlib import Path


def _snapshot(root: Path):
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in root.rglob("*") if p.is_file()}
