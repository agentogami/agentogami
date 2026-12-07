"""Each workspace's designed skills, laid out per workspace from its own package store.

A skill the brain writes for an agent is kept by its pin in the workspace's package store (`SkillPackageStore.
skill_commit_designed`), and read from a root of that workspace alone: `<workspace>/.skill-root/skills/<name>-<16 hex>`.
The composer verifies a workspace agent's pinned skills at that root (`Composer(_skill_root_for=...)`), never at the
deployment's client root that every workspace and the brain's own skills share; a folder that is missing (a stack rebuild,
a clean-up) is laid out again from the store by its pin; a pin the workspace's store does not hold is simply not found, so a
design that names another workspace's folder, or one of the brain's own skills, is refused as an unverifiable pin. The
sandbox mounts, for an agent whose skills have scripts, a folder of that agent's own skills only
(`<workspace>/.skill-mounts/<agent>/<folder>`, world-readable, read-only in the container). Both live inside the workspace
folder, so retiring the workspace erases them with everything else.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from pathlib import Path

from brain.ext.workspace import WorkspaceError

__all__ = ['WorkspaceSkillRoots', 'lay_out', 'skill_folder']

ROOT_DIR = '.skill-root'
MOUNT_DIR = '.skill-mounts'
_WORKSPACE = re.compile(r'^ws_[0-9a-f]{12}$')


def skill_folder(name: str, pin: str) -> str:
    """Where a designed skill is pinned: `skills/<name>-<first 16 hex of its pin>` (content-addressed)."""
    return f'skills/{name}-{pin[7:23]}'


def lay_out(root, package: dict, *, base: str = 'skills', folder: str | None = None) -> Path:
    """Write the package's files at its content address under `root` (`<root>/<base>/<name>-<16 hex>`), or at `folder`
    (relative to `root`; SK-A4's copies of the brain's built-in playbooks keep their own `skills/<name>`), atomically: the
    files into a hidden staging folder, then one rename. A folder already there must hold exactly these files (it is never
    trusted and never overwritten); a rename that loses a race to another writer of the same bytes is a success."""
    from agentogami.kernel.compose.skill_pins import SkillPinRefused, skill_tree_pin
    if folder is None:
        folder = skill_folder(package['name'], package['pin'])
        folder = folder if base == 'skills' else folder.split('/', 1)[1]
    target = Path(root).absolute() / folder

    def same() -> bool:
        try:
            return not target.is_symlink() and skill_tree_pin(target) == package['pin']
        except SkillPinRefused:
            return False

    if target.exists() or target.is_symlink():
        if not same():
            raise ValueError(f'the folder for skill {package["name"]!r} already holds files that differ from the ones sent; '
                             'change the skill\'s text and send it again')
        return target
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    os.chmod(parent, 0o755)
    staging = Path(tempfile.mkdtemp(prefix='.writing-', dir=parent))
    try:
        for relative, text in package['files'].items():
            path = staging / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8', newline='')
        for directory in [staging, *[p for p in staging.rglob('*') if p.is_dir()]]:
            os.chmod(directory, 0o755)
        for file in staging.rglob('*'):
            if file.is_file():
                os.chmod(file, 0o644)
        os.rename(staging, target)
    except OSError:
        # Another writer laid out the same bytes at the same moment (the target is there and matches): done. Anything else
        # is the caller's failure, with the staging folder removed either way.
        shutil.rmtree(staging, ignore_errors=True)
        if not (target.exists() and same()):
            raise
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return target


class WorkspaceSkillRoots:
    """The per-workspace skill roots of one host's workspaces (`ProductServices`): the composer's hook and the sandbox's."""

    def __init__(self, products):
        self._products = products

    def _workspace(self, spec):
        """(store, workspace id) when `spec` is a live workspace's agent (its name is the workspace id, set by the build);
        None when it is not shaped like one (the brain's own spec, any other client); False when it is shaped like one and
        there is no live workspace of that name (unknown, retired, no store): the caller then refuses, never reads elsewhere."""
        name = getattr(spec, 'name', None)
        if not isinstance(name, str) or not _WORKSPACE.fullmatch(name):
            return None
        store = self._products.store()
        if store is None:
            return False
        try:
            store._find(name)
            if store.retirement_state(name) is not None:
                return False
        except (KeyError, WorkspaceError, OSError):
            return False
        return store, name

    def root(self, store, wid: str) -> Path:
        return store._find(wid) / ROOT_DIR

    def _kept(self, store, wid, pins):
        """The designed packages of this workspace that hold these pins; a pin it does not hold is not here."""
        from agentogami.hosts.skill_packages import SkillPackageStore
        try:
            return SkillPackageStore(store).designed_skill_packages(wid, set(pins))
        except (WorkspaceError, OSError, ValueError, KeyError):
            return ()

    def root_for(self, spec) -> Path | None | bool:
        """The root the composer verifies this agent's skills at, with every folder its pins name laid out from the store;
        None for a spec that is not shaped like a workspace's agent (the client root is then the root); False to refuse every
        pin of the spec (the composer does): a workspace-shaped name with no live workspace, and any pin that is not one
        this workspace's designer kept and scanned (`designed_skills`), whatever sits in a folder at its path."""
        found = self._workspace(spec)
        if found is None or found is False:
            return found
        store, wid = found
        root = self.root(store, wid)
        pins = {entry.hash: entry.path for entry in spec.skills if hasattr(entry, 'path')}
        kept = {package['pin']: package for package in self._kept(store, wid, pins)}
        for pin, path in pins.items():
            package = kept.get(pin)
            if package is None or path != skill_folder(package['name'], pin):
                return False
        for package in kept.values():
            try:
                lay_out(root, package)
            except (OSError, ValueError):
                return False      # a different folder at that address: never trusted, never overwritten
        return root

    def mount_for(self, spec) -> str | None:
        """The folder the sandbox mounts read-only at /skills for this agent: its own skills that have scripts, nothing else;
        None when it has no code sandbox, none of its skills has a script, or the folder holds anything but exactly those
        skills (an entry planted beside them, a file that no longer matches its pin): then nothing is mounted. The
        `skills_for` hook of `CodeSandboxHost`."""
        from agentogami.kernel.compose.skill_pins import SkillPinRefused, skill_tree_pin
        found = self._workspace(spec)
        if not found or 'code_sandbox' not in spec.capabilities:
            return None
        store, wid = found
        pins = {entry.hash for entry in spec.skills if hasattr(entry, 'path')}
        scripted = [package for package in self._kept(store, wid, pins)
                    if any(path.startswith('scripts/') for path in package['files'])]
        if not scripted:
            return None
        key = hashlib.sha256('\n'.join(sorted(package['pin'] for package in scripted)).encode('utf-8')).hexdigest()[:16]
        mount = store._find(wid) / MOUNT_DIR / key
        expected = {skill_folder(package['name'], package['pin']).split('/', 1)[1]: package['pin'] for package in scripted}
        try:
            for package in scripted:
                lay_out(mount, package, base='')
            for entry in list(mount.iterdir()):         # a crash-left staging folder is ours: clean it, never mount it
                if entry.name.startswith('.writing-') and entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
            if {entry.name for entry in mount.iterdir()} != set(expected) or any(
                    skill_tree_pin(mount / name) != pin for name, pin in expected.items()):
                return None
        except (OSError, ValueError, SkillPinRefused):
            return None
        os.chmod(mount, 0o755)
        os.chmod(mount.parent, 0o755)
        return str(mount)
