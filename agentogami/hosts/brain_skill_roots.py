"""The brain host composes the skills the
operator switched on, once, when it starts.

**When.** `load_brain_skills` runs in `open_kernel` before the brain's spec is checked and registered. It reads the client's
switched-on set from the store (`hosts/brain_skill_store.py`, read only), and returns the brain's spec with the set applied: the
built-in playbooks it switches off left out, and one pinned `LocalSkillSpec` per added skill appended (`skills/<name>-<16 hex>`,
`skill_roots.skill_folder`, listed). Compose then builds the brain from that spec like any other (only compose builds agents): the
added skills' descriptions join the layer-4 catalog and their bodies come through `invoke_skill`. A set saved later takes effect
at the next start (Q2): a running agent is never patched, and a run keeps the spec it was pinned to.

**Nothing set, nothing changed.** With no saved set, or one that switches nothing, the spec is the client's own, byte for byte, so
its hash and the prompt cache are what they were. Under `AGENTOGAMI_BRAIN_PROMPT=p10` the brain's agent.yaml has no skills, and
the overlay adds none. The repository's `agent.yaml` is never written (`brain_client_writer.py --check` is unchanged).

**The root.** Compose reads every skill of one spec from one root. A spec with added skills is read from a root on the
deployment's data volume, `<workspaces>/.platform/brain-skill-root/<key>/`, keyed by the built-in playbooks' own paths and pins (so
an image whose playbooks differ gets its own root, and a host still running the old image keeps its folders). It holds a copy of
each built-in playbook at its own `skills/<name>` (copied from the image only when its tree matches the pin agent.yaml names) and
every version the store retains, each at its content address. A spec with no added skill is read from the client folder, as
before.

**A run that waits across a release.** A run is pinned to the spec it started on, and that spec to the playbooks' texts of its
release, which the next image no longer has. So every start keeps this image's playbooks in its root, added skills or not, and a
spec of the brain that names other playbooks than this image's is read from the kept root that holds every one of its pins: the
waiting run goes on with exactly the text it started with. With no such root it is refused at assembly, as before.

**Verified on every read.** Every assembly re-reads and re-verifies each pin there (`composer.py`), so a file changed under the root
fails closed; at the next start a folder that no longer matches its pin is moved aside and laid out again from the store, whose bytes are
re-verified by pin on every read.

**No saved set can stop the brain from starting (review round 1, finding 1).** Each added skill is laid out and read back with the
tree reader compose verifies with, in its own try; one that fails (its kept bytes no longer match their pin, its row is gone, a
newer image gave a built-in its name, or its files cannot be laid out and verified on this server) is left out with a fixed reason
in `skipped`, which the admin page shows. Any other failure of the overlay logs and returns the client's spec unchanged, with
`skipped` saying the added skills could not be prepared. The save runs the same layout check first
(`brain_skill_store.layout_findings`), so such a skill is normally refused there, with its file. A built-in playbook of the image
that is broken is not this module's to judge: the overlay steps aside and compose's own check refuses the start with the same
report as before (finding 6).

**Housekeeping (finding 7).** Folders moved aside are kept up to `QUARANTINE_KEEP` (newest first) and roots of other images up to
`OTHER_ROOTS_KEEP` (most recently used first), and beyond that every root an unfinished run is read from; the rest are removed at
start.

**Which runs.** A run pinned to a spec whose added skill was later retired still assembles: the store retains every version an
unfinished run names, and this start lays them all out under the same root. Two hosts reading one set build one spec (the
entries are sorted and pinned), so they register one spec hash.

Benchmark: hermes-agent@0a374d16 `tools/skills_sync.py` (module doc: bundled skills copied into the user's folder; the user's
copy survives updates) -> adapted: the image's playbooks are copied into a deployment-owned root only when they match their pin,
keyed by those pins, never edited there; deepagents@4394bcd `libs/deepagents/deepagents/middleware/skills.py` (module doc: later
sources override earlier ones) -> rejected: a name equal to a built-in is refused at save and skipped here (Q4).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import shutil
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from agentogami.contracts import AgentSpec, LocalSkillSpec, Scope
from agentogami.hosts.skill_roots import lay_out, skill_folder

__all__ = ['BrainSkillRoots', 'LoadedBrainSkills', 'load_brain_skills']

logger = logging.getLogger(__name__)

ROOT_DIR = Path('.platform') / 'brain-skill-root'
QUARANTINE_DIR = '.quarantine'
CHECK_DIR = '.checks'   # activation's scratch folders (server_findings), removed after each check
# NET-NEW: folders moved aside kept for a person to look at; the same number as the earlier sets a roll back keeps
# (`brain_skill_store.MAX_SET_HISTORY`): enough to see a repeating problem, bounded so a bad folder cannot fill the volume.
QUARANTINE_KEEP = 20
# NET-NEW: roots of other images kept beside the current one: a rolling deploy runs at most two images at once, and one more keeps
# the image before that for a quick roll back of the release.
OTHER_ROOTS_KEEP = 2
REASONS = {
    'unknown': 'its kept version is no longer in the store',
    'pin_mismatch': 'its kept text no longer matches its pin',
    'name_taken': 'a built-in playbook now has this name',
    'layout': 'its files could not be laid out and verified on this server',
    'whole': 'the added skills could not be prepared',
    'root': "the skill folder on this server cannot be verified where the brain reads it (for example, its path holds a link)",
    'catalog': 'the skill list would not fit',
}
_ADDED = re.compile(r'^skills/(?P<name>[a-z0-9][a-z0-9._-]*)-(?P<hex>[0-9a-f]{16})$')


def is_added(entry: Any) -> bool:
    """Whether a skill entry of the brain's spec is an added (overlay) skill: a local path at its content address."""
    if not isinstance(entry, LocalSkillSpec):
        return False
    match = _ADDED.match(entry.path)
    return match is not None and entry.hash[7:23] == match.group('hex')


def _key(built_ins: list[LocalSkillSpec]) -> str:
    material = '\n'.join(f'{entry.path} {entry.hash}' for entry in sorted(built_ins, key=lambda item: item.path))
    return hashlib.sha256(material.encode('utf-8')).hexdigest()[:16]


@dataclass(frozen=True)
class LoadedBrainSkills:
    """What this host started with: the spec it registered, the set's revision (0: none), the added pins, the built-ins switched
    off, what could not load (name, reason), the built-in playbooks (name -> description, pin), the root, and the names of the
    tools the brain holds (set after assembly; the admin routes' checks read them)."""

    spec: AgentSpec
    set_revision: int = 0
    pins: tuple[str, ...] = ()
    disabled: tuple[str, ...] = ()
    skipped: tuple[tuple[str, str], ...] = ()
    built_ins: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    root: Path | None = None
    known_tools: frozenset[str] = frozenset()
    reserved: frozenset[str] = frozenset()   # every playbook name the image ships, whatever prompt version runs (finding 7)
    server_check: Any = None   # (name, files) -> findings: compose's own check under this server's skill root (`server_findings`)

    def descriptions(self) -> dict[str, str]:
        return {name: description for name, (description, _) in self.built_ins.items()}


class BrainSkillRoots:
    """The composer's skill-root hook for the brain's spec (`Composer(_skill_root_for=...)`, after the workspaces' own).
    `built_ins` are the image's playbook entries (agent.yaml's), whose paths and pins key the root."""

    def __init__(self, data_root: Path, brain_name: str, built_ins: Sequence[LocalSkillSpec] = ()) -> None:
        self.base = Path(data_root).absolute() / ROOT_DIR
        self.brain_name = brain_name
        self.built_ins = frozenset((entry.path, entry.hash) for entry in built_ins)
        self.root = self.base / _key(list(built_ins))

    def root_for(self, spec: Any) -> Path | None | bool:
        """None for a spec that is not the brain's, or that has only this image's playbooks (the client folder is then the root);
        this image's root when an added skill joins them (some may be switched off) and the root exists; the kept root of an earlier
        image for a spec that names other playbooks than this image's, when one holds every pin of it (`_kept_root`). Without it:
        False (every pin refused) for a spec with an added skill, None otherwise (the client folder then refuses the pin that
        changed). Nothing is laid out here, at assembly."""
        if getattr(spec, 'name', None) != self.brain_name:
            return None
        added = any(is_added(entry) for entry in spec.skills)
        others = {(entry.path, entry.hash) for entry in spec.skills if isinstance(entry, LocalSkillSpec) and not is_added(entry)}
        if len(others) != sum(1 for entry in spec.skills if not is_added(entry)):
            return False if added else None
        if not others <= self.built_ins:
            return self._kept_root(spec) or (False if added else None)
        if not added:
            return None
        return self.root if self.root.is_dir() and not self.root.is_symlink() else False

    def _kept_root(self, spec: Any) -> Path | None:
        """The first root under the data folder that holds every skill `spec` pins, each read and hashed now. A choice only: compose
        verifies each pin at it again."""
        from agentogami.kernel.compose.skill_pins import SkillPinRefused, skill_tree_pin
        for root in _roots(self.base):
            try:
                if all(skill_tree_pin(root / entry.path) == entry.hash for entry in spec.skills):
                    return root
            except SkillPinRefused:
                continue
        return None


def _roots(base: Path) -> list[Path]:
    """Every image's root under the data folder, by name."""
    try:
        return sorted(item for item in base.iterdir()
                      if re.fullmatch(r'[0-9a-f]{16}', item.name) and item.is_dir() and not item.is_symlink())
    except OSError:
        return []


def _quarantine(base: Path, target: Path) -> None:
    aside = base / QUARANTINE_DIR / f'{target.name}.{time.time_ns()}'
    aside.parent.mkdir(parents=True, exist_ok=True)
    target.rename(aside)
    logger.error("brain skills: a folder under the skill root no longer matched its pin and was moved aside (%s)", aside.name)


def _lay_out_checked(base: Path, root: Path, package: dict, folder: str) -> None:
    """Lay one package out at `folder`; a folder there that differs is moved aside and laid out again."""
    try:
        lay_out(root, package, folder=folder)
    except ValueError:
        _quarantine(base, root / folder)
        lay_out(root, package, folder=folder)


def _built_ins(client_root: Path, entries: list[LocalSkillSpec]) -> dict[str, tuple[str, str, dict[str, str], str]]:
    """name -> (description, pin, files, path) of each built-in playbook, read from the image's folder through the pin check
    (a folder that does not match agent.yaml's pin is refused here as compose would refuse it)."""
    from agentogami.capabilities.skills.loader import discover_skills
    from agentogami.kernel.compose.skill_pins import SkillPinRefused, skill_tree_snapshot
    found = {}
    for entry in entries:
        files: dict[str, bytes] = {}
        pin, body, _scripts = skill_tree_snapshot((client_root / entry.path).resolve(strict=True), files=files)
        if pin != entry.hash:
            raise SkillPinRefused("a built-in playbook does not match the pin agent.yaml names")
        [skill] = discover_skills(((body, True),))
        text = {'SKILL.md': body.decode('utf-8'), **{path: data.decode('utf-8') for path, data in files.items()}}
        found[skill.name] = (skill.description, pin, text, entry.path)
    return found


def _reserved_names(client_root: Path) -> frozenset[str]:
    """The names of the playbooks the image ships in its client folder (`skills/*/SKILL.md`), under any prompt version."""
    from agentogami.capabilities.skills.loader import discover_skills
    names = set()
    try:
        folders = sorted((Path(client_root) / 'skills').iterdir())
    except OSError:
        return frozenset()
    for folder in folders:
        try:
            [skill] = discover_skills((((folder / 'SKILL.md').read_bytes(), True),))
            names.add(skill.name)
        except (OSError, ValueError, UnicodeError):
            continue
    return frozenset(names)


def _keep_built_ins(base: Path, root: Path, built_ins: Mapping[str, tuple]) -> None:
    """Keep this image's playbooks in its root, for the runs that still name them once the next image has replaced them. Best effort: a
    data folder that cannot be written never stops the start (such a run is then refused at assembly after the next release)."""
    try:
        root.mkdir(parents=True, exist_ok=True)
        for name, (_, pin, files, path) in built_ins.items():
            _lay_out_checked(base, root, {'name': name, 'pin': pin, 'files': files}, path)
        os_touch(root)
    except (OSError, ValueError):
        logger.exception("brain skills: this release's playbooks could not be kept; a run that waits across the next release cannot go on")


def _tidy(base: Path, root: Path, used: Collection[Path] = ()) -> None:
    """Keep the newest `QUARANTINE_KEEP` folders moved aside, the `OTHER_ROOTS_KEEP` most recently used roots of other images and the
    roots in `used` (an unfinished run is read from them)."""
    try:
        aside = sorted((base / QUARANTINE_DIR).iterdir(), key=lambda item: item.stat().st_mtime, reverse=True) \
            if (base / QUARANTINE_DIR).is_dir() else []
        for old in aside[QUARANTINE_KEEP:]:
            shutil.rmtree(old, ignore_errors=True)
        others = sorted((item for item in _roots(base) if item.name != root.name), key=lambda item: item.stat().st_mtime, reverse=True)
        for old in others[OTHER_ROOTS_KEEP:]:
            if old not in used:
                shutil.rmtree(old, ignore_errors=True)
    except OSError:
        logger.warning("brain skills: the skill root could not be tidied")


def compose_refused(spec: AgentSpec, root: Path, entries: Sequence[LocalSkillSpec], *, env: str, secrets: Any) -> list[int]:
    """The indexes of `entries` that compose would refuse at `root`: the very check registration and every assembly run
    (`skill_pins.review_skill_pins`: no link anywhere in the path, the exact tree reader, the pin, the audience rules). Confirmation
    review: a pre-check of our own that resolved links first disagreed with compose on a data folder whose path holds a link."""
    from agentogami.kernel.compose.skill_pins import review_skill_pins
    probe = spec.model_copy(update={'skills': tuple(entries)})
    reviews = review_skill_pins(probe, root=root, env=env, secrets=secrets)
    return [index for index in range(len(entries))
            if not (reviews.get(str(index), {}).get('status') == 'reviewed' and reviews[str(index)].get('changed') is False
                    and not reviews[str(index)].get('audience_refused') and not reviews[str(index)].get('execution_refused'))]


class _RootRefused(Exception):
    """Compose would refuse the built-in copies at this root: no added skill can load from it."""


def _verified(root: Path, item: Any, accepted_bodies: list[bytes], check) -> bool:
    """Lay one added version out (a folder there that differs is moved aside first) and run compose's own check on it: True
    when compose accepts it at this root and its metadata loads beside the built-ins and the skills accepted so far."""
    from agentogami.capabilities.skills.loader import discover_skills
    from agentogami.kernel.compose.skill_pins import SkillPinRefused
    folder = skill_folder(item.name, item.pin)
    try:
        _lay_out_checked(root.parent, root, item.package(), folder)
        if check(root, [LocalSkillSpec(path=folder, hash=item.pin, listed=True)]):
            raise ValueError('compose refuses it')
        body = item.files['SKILL.md'].encode('utf-8')   # the bytes the pin just verified
        discover_skills(tuple((data, True) for data in (*accepted_bodies, body)))
        accepted_bodies.append(body)
        return True
    except (SkillPinRefused, ValueError, OSError, UnicodeError, KeyError):
        shutil.rmtree(root / folder, ignore_errors=True)   # ours, content-addressed: never left half-made for the next start
        return False


def server_findings(base: Path, spec: AgentSpec, env: str, secrets: Any, name: str, files: Mapping[str, str]) -> list:
    """Activation's check (confirmation review, point 1): lay the files out in a scratch folder under this server's own skill
    root and run compose's check there, so a skill compose would refuse at the next start (a link in the data folder's path, a
    name compose cannot read) is refused now, with the reason, instead of being skipped later."""
    import tempfile

    from agentogami.capabilities.skills.lint import LintFinding
    from agentogami.capabilities.skills.proposal import text_tree_pin
    pin = text_tree_pin(dict(files))
    try:
        (base / CHECK_DIR).mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='check-', dir=base / CHECK_DIR) as scratch:
            # the scratch path as compose would be given it: no resolving, so a link in the data folder's path stays visible
            root = base / CHECK_DIR / Path(scratch).name
            lay_out(root, {'name': name, 'pin': pin, 'files': dict(files)})
            refused = compose_refused(spec, root, [LocalSkillSpec(path=skill_folder(name, pin), hash=pin, listed=True)],
                                      env=env, secrets=secrets)
    except (OSError, ValueError):
        refused = [0]
    if refused:
        return [LintFinding('SKILL.md', 0, 'server', 'this server cannot verify the skill where the brain reads it (for example, '
                                                     "the data folder's path holds a link): nothing was saved; ask for the "
                                                     'deployment to be fixed')]
    return []


async def load_brain_skills(host: Any, client: Any, data_root: Path) -> LoadedBrainSkills:
    """`_load`, plus the activation check bound to this server's skill root (`server_findings`)."""
    from functools import partial
    loaded = await _load(host, client, data_root)
    check = partial(server_findings, Path(data_root).absolute() / ROOT_DIR, client.spec, client.deploy.environment, host.secrets)
    return replace(loaded, server_check=check)


async def _load(host: Any, client: Any, data_root: Path) -> LoadedBrainSkills:
    """The brain's spec with the client's switched-on set applied, and the root laid out (see the module docstring). Reads only.
    `DatabaseNotMigrated` when the store's tables are not there yet; no other failure here stops the start."""
    from functools import partial

    from sqlalchemy import exc as sa_exc

    from agentogami.hosts import brain_skill_store as store
    from agentogami.hosts.wiring import DatabaseNotMigrated, schema_is_behind
    from agentogami.kernel.compose.skill_pins import SkillPinRefused
    from agentogami.kernel.state import CLIENT_WIDE_TENANT

    spec: AgentSpec = client.spec
    reserved = await asyncio.to_thread(_reserved_names, client.root)
    entries = [entry for entry in spec.skills if isinstance(entry, LocalSkillSpec) and not is_added(entry)]
    if not spec.skills or len(entries) != len(spec.skills):
        return LoadedBrainSkills(spec=spec, reserved=reserved)   # p10 (no playbooks), or a spec this host does not shape: as it is
    try:
        built_ins = await asyncio.to_thread(_built_ins, client.root, entries)
    except (SkillPinRefused, OSError, ValueError, UnicodeError):
        # finding 6: a broken playbook of the image is compose's to refuse, with the same report as before this feature
        logger.error("brain skills: a built-in playbook could not be read; the start goes on without added skills")
        return LoadedBrainSkills(spec=spec, reserved=reserved)
    reserved = reserved | frozenset(built_ins)
    descriptions = {name: (description, pin) for name, (description, pin, _, _) in built_ins.items()}
    roots = BrainSkillRoots(data_root, spec.name, entries)
    await asyncio.to_thread(_keep_built_ins, roots.base, roots.root, built_ins)
    scope = Scope(client_id=host.settings.client_id, tenant_id=CLIENT_WIDE_TENANT)
    whole = (('*', REASONS['whole']),)
    try:
        async with host.units(scope) as uow:
            current = await store.read_set(uow, client_id=scope.client_id)
            retained = await store.retained_revisions(uow, client_id=scope.client_id)
            unfinished = await store.specs_of_unfinished_runs(uow, client_id=scope.client_id)
            problems = {}
            names = {item.pin: item.name for item in await store.list_revisions(uow, client_id=scope.client_id)}
            for pin in current.pins:
                try:
                    await store.read_revision(uow, client_id=scope.client_id, pin=pin)
                except store.SkillStoreRefused as refused:
                    problems[pin] = refused.code
    except sa_exc.ProgrammingError as error:
        if not schema_is_behind(error):
            logger.exception("brain skills: the skill set could not be read; the brain starts without added skills")
            return LoadedBrainSkills(spec=spec, skipped=whole, built_ins=descriptions, reserved=reserved)
        raise DatabaseNotMigrated() from None
    except Exception:  # noqa: BLE001 - finding 1 (b): a saved set never stops the start
        logger.exception("brain skills: the skill set could not be read; the brain starts without added skills")
        return LoadedBrainSkills(spec=spec, skipped=whole, built_ins=descriptions, reserved=reserved)
    await asyncio.to_thread(lambda: _tidy(roots.base, roots.root, {roots.root_for(old) for old in unfinished}))
    try:
        check = partial(compose_refused, spec, env=client.deploy.environment, secrets=host.secrets)
        return await asyncio.to_thread(_compose, spec, entries, built_ins, descriptions, reserved, current, retained, problems,
                                       names, Path(data_root).absolute() / ROOT_DIR, check)
    except _RootRefused:
        logger.error("brain skills: compose cannot verify skills at this server's skill root; the brain starts without added skills")
        return LoadedBrainSkills(spec=spec, set_revision=current.revision, skipped=(('*', REASONS['root']),),
                                 built_ins=descriptions, reserved=reserved)
    except Exception:  # noqa: BLE001 - finding 1 (b): any other failure leaves the client's own spec, and says so
        logger.exception("brain skills: the added skills could not be prepared; the brain starts without them")
        return LoadedBrainSkills(spec=spec, set_revision=current.revision, skipped=whole, built_ins=descriptions,
                                 reserved=reserved)


def _compose(spec, entries, built_ins, descriptions, reserved, current, retained, problems, names, base, check) -> LoadedBrainSkills:
    """The synchronous part of `load_brain_skills`: lay the root out and build the spec (any exception: the caller's fallback)."""
    root = base / _key(entries)
    by_pin = {item.pin: item for item in retained}
    active = set(current.pins)
    if retained:
        root.mkdir(parents=True, exist_ok=True)
        for name, (_, pin, files, path) in built_ins.items():
            _lay_out_checked(base, root, {'name': name, 'pin': pin, 'files': files}, path)
        for item in retained:
            if item.pin not in active:
                # versions an unfinished run or an earlier set names (a run pinned before a retire); best effort
                try:
                    _lay_out_checked(base, root, item.package(), skill_folder(item.name, item.pin))
                except (OSError, ValueError):
                    logger.warning("brain skills: a retained version could not be laid out (%s)", item.pin[:23])
    if current.revision == 0 or (not current.pins and not current.disabled):
        return LoadedBrainSkills(spec=spec, set_revision=current.revision, built_ins=descriptions, reserved=reserved)
    disabled = tuple(name for name in current.disabled if name in built_ins)
    kept = [entry for entry in entries if built_ins_name(built_ins, entry) not in disabled]
    bodies = [files['SKILL.md'].encode('utf-8') for name, (_, _, files, _) in built_ins.items() if name not in disabled]
    added, skipped = [], []
    root_checked = False
    for pin in current.pins:
        item = by_pin.get(pin)
        code = problems.get(pin) or (None if item is not None else 'unknown')
        if code is None and item.name in reserved:
            code = 'name_taken'
        if code is None and not root_checked:
            if not root.is_dir() or check(root, kept):
                raise _RootRefused()   # compose would refuse the built-in copies here, so every added skill with them
            root_checked = True
        if code is None and not _verified(root, item, bodies, check):
            code = 'layout'
        if code is None:
            added.append(item)
        else:
            skipped.append((item.name if item is not None else names.get(pin, pin[:23]), REASONS.get(code, REASONS['layout'])))
    if added:
        # confirmation review, point 2: the whole list must fit at start too (a newer image's playbooks may have grown it)
        from agentogami.capabilities.skills.lint import lint_catalog
        rows = [(name, description) for name, (description, _) in descriptions.items() if name not in disabled]
        too_many = lint_catalog(rows + [(item.name, item.description) for item in added])
        if too_many:
            skipped.extend((item.name, f"{REASONS['catalog']}: {too_many[0].message}") for item in added)
            added = []
    for name, reason in skipped:
        logger.error("brain skills: the added skill %s is not loaded: %s", name, reason)
    extra = [LocalSkillSpec(path=skill_folder(item.name, item.pin), hash=item.pin, listed=True)
             for item in sorted(added, key=lambda value: value.name)]
    overlaid = spec.model_copy(update={'skills': (*kept, *extra)})
    loaded = LoadedBrainSkills(spec=AgentSpec.model_validate(overlaid.model_dump(mode='json')), set_revision=current.revision,
                               pins=tuple(item.pin for item in added), disabled=disabled, skipped=tuple(skipped),
                               built_ins=descriptions, root=root if added else None, reserved=reserved)
    logger.info("brain skills: started with set %d: %d added, %d built-ins off, %d not loaded", current.revision, len(added),
                len(disabled), len(skipped))
    return loaded


def os_touch(path: Path) -> None:
    """Mark a root as used now (the housekeeping keeps the most recently used roots)."""
    import os
    try:
        os.utime(path)
    except OSError:
        pass


def built_ins_name(built_ins: dict, entry: LocalSkillSpec) -> str | None:
    return next((name for name, value in built_ins.items() if value[3] == entry.path), None)


def with_tools(loaded: LoadedBrainSkills, tools: Any) -> LoadedBrainSkills:
    """The same record with the names of the tools the assembled brain holds."""
    return replace(loaded, known_tools=frozenset(getattr(tool, 'name', tool) for tool in tools))
