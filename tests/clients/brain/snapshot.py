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


# Every start of the brain host keeps its release's playbooks on the data volume (hosts/brain_skill_roots.py), so that a run which
# waits across a release can still be read. It is written when the host starts, whatever conversations there are: no read or write of
# one. It is the only folder a tripwire around a reopen or a resume leaves out, and `_playbook_snapshot` watches it on its own.
def _workspace_snapshot(workspaces: Path):
    """`_snapshot` of the data folder without the folder the host's start writes."""
    return {path: seen for path, seen in _snapshot(workspaces).items() if path not in _playbook_snapshot(workspaces)}


def _playbook_snapshot(workspaces: Path):
    """`_snapshot` of that folder alone, by the same relative paths."""
    from agentogami.hosts.brain_skill_roots import ROOT_DIR
    kept = ROOT_DIR.as_posix() + '/'
    return {path: seen for path, seen in _snapshot(workspaces).items() if path.startswith(kept)}
