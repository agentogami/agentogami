"""The brain skills the operator adds
from the admin panel, the ONE writer of `brain_skill_revisions` and `brain_skill_sets` (migration 0056, `PRIVATE_TABLE_WRITERS`).

**Versions.** A saved skill is an immutable version keyed by its content pin ('s tree pin over its files, `proposal.
text_tree_pin`): its name, description, files (`SKILL.md` and optional `references/`, `templates/`, `assets/` text files; no
`scripts/` in this feature) and who saved it. Saving the same bytes again is the same row. An edit is a new version with a new
pin; nothing is overwritten (the table refuses an UPDATE). Every version passes `capabilities/skills/lint.py` before it is kept.

**The switched-on set.** One row per client: the pins switched on, the built-in playbooks switched off (Q4: off, never replaced),
and up to `MAX_SET_HISTORY` earlier sets. Activating, retiring and rolling back are all one thing: saving a new set, made from the
`revision` the caller read; a stale one is `SkillSetConflict` and nothing is written (the caps pattern, `kernel/budget/caps.py`).
On every save each version is read again (its pin recomputed from its files: a mismatch refuses) and linted again with the tools
the brain has now, and the whole list is linted for count, names and the catalog budget. A set takes effect when the brain host
next starts (Q2; `hosts/brain_skill_roots.py`); this module never touches a running agent.

**Isolation.** Every read and write names the client; the admin routes pass the deployment operator's own client
(`admin_routes.deployment_operator`). A pin another client kept is unknown here.

**Retention.** A version is kept while the current set, an earlier set kept for a roll back, or the spec snapshot of any
unfinished run names it (a run pinned to a spec whose skill was later retired must still assemble, the lesson). Past
`MAX_KEPT_REVISIONS` a save prunes the others first; if it is still full the save is refused.

**Who may call it.** Only the admin routes (`hosts/admin_brain_skills.py`) write, under a signed-in admin's request; the brain
host's start only reads (`hosts/brain_skill_roots.py`). No brain tool imports this module (tests/hosts/test_brain_skill_store.py
checks the import graph and the brain census).

Benchmark: hermes-agent@0a374d16 `tools/skill_manager_tool.py:_create_skill` / `_edit_skill` / `_guarded_write` (scan the new
content, restore the original when the scan blocks; an existing skill name refuses a create) and `tools/write_approval.py` (a
gate that stages agent writes for a human; off by default) -> adopted: nothing is kept before the checks pass, and the
pinned bytes are the only copy; changed: versions are immutable rows by pin (Hermes edits the file in place), and the human is
the only writer (no agent write to stage at all). Locking and the stale-save refusal: `kernel/budget/caps.py:save_caps`.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from pydantic import ValidationError
from sqlalchemy import Column, DateTime, Integer, MetaData, Table, Text, and_, delete, func, select, update
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert

from agentogami.capabilities.skills.lint import LintFinding, lint_catalog, lint_skill
from agentogami.capabilities.skills.proposal import text_tree_pin
from agentogami.contracts import TERMINAL_RUN_STATUSES, AgentSpec
from agentogami.kernel.state import CLIENT_WIDE_TENANT, tables

__all__ = ['MAX_KEPT_REVISIONS', 'MAX_SET_HISTORY', 'BrainSkillChecks', 'SkillRevision', 'SkillSet', 'SkillSetConflict',
           'SkillStoreRefused', 'active_overlay', 'brain_skill_revisions', 'brain_skill_sets', 'list_revisions', 'read_revision',
           'read_set', 'retained_revisions', 'save_revision', 'save_set', 'specs_of_unfinished_runs']

logger = logging.getLogger(__name__)

# NET-NEW: the same bound as a workspace's designed skill pins (`skill_packages.MAX_DESIGNED_SKILLS`, docs/REFERENCE-PARAMETERS.md):
# a version is kept per edit so a set and an unfinished run keep their bytes; past it the unneeded ones are pruned.
MAX_KEPT_REVISIONS: Final = 256
# NET-NEW: earlier sets kept for a roll back; a roll back further than this is a new set made by hand from kept versions.
MAX_SET_HISTORY: Final = 20

# Host tables (migration 0056; 0057 added `brain_skill_sets.created_at`), not in the kernel's metadata; `PRIVATE_TABLE_WRITERS`
# names this module, their one writer.
_metadata = MetaData()
brain_skill_revisions = Table(
    'brain_skill_revisions', _metadata,
    Column('client_id', Text, primary_key=True), Column('pin', Text, primary_key=True),
    Column('tenant_id', Text, nullable=False), Column('name', Text, nullable=False), Column('description', Text, nullable=False),
    Column('files', JSONB, nullable=False), Column('cautions', JSONB, nullable=False), Column('created_by', Text, nullable=False),
    Column('created_at', DateTime(timezone=True), nullable=False, server_default=func.now()))
brain_skill_sets = Table(
    'brain_skill_sets', _metadata,
    Column('client_id', Text, primary_key=True), Column('tenant_id', Text, nullable=False),
    Column('pins', JSONB, nullable=False), Column('disabled', JSONB, nullable=False), Column('history', JSONB, nullable=False),
    Column('revision', Integer, nullable=False), Column('updated_by', Text, nullable=False),
    Column('created_at', DateTime(timezone=True), nullable=False, server_default=func.now()),   # migration 0057
    Column('updated_at', DateTime(timezone=True), nullable=False, server_default=func.now()))


class SkillStoreRefused(ValueError):
    """A save or a read refused; `code` is a short id, `str()` one plain sentence, `findings` the lint's (file, line, rule, fixed
    message). Nothing is written."""

    def __init__(self, code: str, sentence: str, findings: Sequence[LintFinding] = ()) -> None:
        super().__init__(sentence)
        self.code = code
        self.findings = tuple(findings)


class SkillSetConflict(Exception):
    """A set saved from a revision that is no longer the current one. Nothing is written."""


@dataclass(frozen=True)
class BrainSkillChecks:
    """What the checks need from the running brain host: the names of the tools the brain holds and the built-in playbooks
    (name -> description), which an added skill may switch off but never replace."""

    known_tools: frozenset[str]
    built_ins: Mapping[str, str]
    # Review round 1, finding 7: the names of every playbook the image ships (its client folder's skills/), refused for an added
    # skill whatever prompt version runs (under p10 `built_ins` is empty, and a later p11 start would skip such a skill)
    reserved: frozenset[str] = frozenset()
    # confirmation review, point 1: compose's own check under this server's skill root ((name, files) -> findings), which the brain
    # host gives (`brain_skill_roots.server_findings`); without it only the portable-name and temporary-folder check runs
    layout: Any = None

    def taken(self) -> frozenset[str]:
        return frozenset(self.built_ins) | self.reserved


@dataclass(frozen=True)
class SkillRevision:
    pin: str
    name: str
    description: str
    files: Mapping[str, str]
    cautions: tuple[dict, ...]
    created_by: str
    created_at: datetime | None

    def package(self) -> dict[str, Any]:
        """The package `skill_roots.lay_out` writes at its content address."""
        return {'name': self.name, 'pin': self.pin, 'files': dict(self.files)}


@dataclass(frozen=True)
class SkillSet:
    """The switched-on set; revision 0 when nothing was ever saved (no added skill, every built-in on)."""

    pins: tuple[str, ...]
    disabled: tuple[str, ...]
    revision: int
    updated_by: str | None
    updated_at: datetime | None
    history: tuple[dict, ...] = ()

    def summary(self) -> dict[str, Any]:
        return {'pins': list(self.pins), 'disabled': list(self.disabled), 'revision': self.revision,
                'updated_by': self.updated_by, 'updated_at': None if self.updated_at is None else self.updated_at.isoformat()}


def _revision(row: Any, *, verify: bool = True) -> SkillRevision:
    files = dict(row.files)
    if verify and (not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items())
                   or text_tree_pin(files) != row.pin):
        # The bytes no longer hash to their pin (a row changed behind the store): never served, never laid out.
        logger.error("brain skill store: a kept version does not match its pin (client=%s)", row.client_id)
        raise SkillStoreRefused('pin_mismatch', 'A kept version of this skill no longer matches its pin; it cannot be used.')
    return SkillRevision(pin=row.pin, name=row.name, description=row.description, files=files,
                         cautions=tuple(row.cautions or ()), created_by=row.created_by, created_at=row.created_at)


def layout_findings(name: str, files: Mapping[str, str]) -> list[LintFinding]:
    """Review round 1, finding 1 (c): the check the brain host's start runs (`brain_skill_roots`), run at save: every path must be
    one compose can read (`skill_pins._portable`), and the files laid out in a temporary folder must hash to their pin through the
    same tree reader compose verifies with. A skill that would be skipped at the next start is refused here, with the file."""
    import tempfile

    from agentogami.hosts.skill_roots import lay_out
    from agentogami.kernel.compose.skill_pins import SkillPinRefused, portable, skill_tree_snapshot
    findings = []
    for path in sorted(files):
        try:
            portable(path)
        except (SkillPinRefused, UnicodeError):
            findings.append(LintFinding(path, 0, 'layout', 'this file name cannot be kept on the server (a reserved or '
                                                         'non-portable name): rename the file'))
    if findings:
        return findings
    pin = text_tree_pin(dict(files))
    try:
        with tempfile.TemporaryDirectory(prefix='brain-skill-check-') as scratch:
            folder = lay_out(Path(scratch).resolve(strict=True), {'name': name, 'pin': pin, 'files': dict(files)})
            read, _, _ = skill_tree_snapshot(folder.resolve(strict=True))
    except (SkillPinRefused, ValueError, OSError):
        return [LintFinding('SKILL.md', 0, 'layout', 'the skill could not be laid out and read back the way the brain host reads it')]
    if read != pin:
        return [LintFinding('SKILL.md', 0, 'layout', 'the skill laid out on the server does not hash to its pin')]
    return []


def _checks_refusal(findings: Sequence[LintFinding], sentence: str) -> SkillStoreRefused:
    return SkillStoreRefused('refused', sentence, findings)


async def read_revision(uow: Any, *, client_id: str, pin: str) -> SkillRevision:
    """One kept version of this client, its pin recomputed from its files; `SkillStoreRefused('unknown')` when this client
    holds no such pin, `('pin_mismatch')` when its files no longer hash to it."""
    row = (await uow.session.execute(select(brain_skill_revisions).where(
        brain_skill_revisions.c.client_id == client_id, brain_skill_revisions.c.pin == pin))).first()
    if row is None:
        raise SkillStoreRefused('unknown', 'There is no kept version with that pin.')
    return _revision(row)


async def list_revisions(uow: Any, *, client_id: str) -> list[SkillRevision]:
    """Every kept version of this client, newest first (not re-verified: a list; every use reads one with `read_revision`)."""
    rows = (await uow.session.execute(select(brain_skill_revisions).where(brain_skill_revisions.c.client_id == client_id)
                                      .order_by(brain_skill_revisions.c.created_at.desc(), brain_skill_revisions.c.pin))).all()
    return [_revision(row, verify=False) for row in rows]


async def read_set(uow: Any, *, client_id: str, lock: bool = False) -> SkillSet:
    query = select(brain_skill_sets).where(brain_skill_sets.c.client_id == client_id)
    row = (await uow.session.execute(query.with_for_update() if lock else query)).first()  # writer-check: brain_skill_sets
    if row is None:
        return SkillSet(pins=(), disabled=(), revision=0, updated_by=None, updated_at=None)
    return SkillSet(pins=tuple(row.pins), disabled=tuple(row.disabled), revision=row.revision, updated_by=row.updated_by,
                    updated_at=row.updated_at, history=tuple(row.history or ()))


async def _unfinished_snapshots(uow: Any, client_id: str) -> list[dict]:
    """The distinct spec snapshots, as stored, that the unfinished runs of this client are pinned to."""
    runs, snapshots = tables.runs, tables.spec_snapshots
    rows = (await uow.session.execute(
        select(snapshots.c.spec).distinct().select_from(runs.join(snapshots, and_(
            snapshots.c.client_id == runs.c.client_id, snapshots.c.spec_hash == runs.c.spec_hash)))
        .where(runs.c.client_id == client_id, runs.c.status.notin_([status.value for status in TERMINAL_RUN_STATUSES])))).all()
    return [spec or {} for (spec,) in rows]


async def _named_by_unfinished_runs(uow: Any, client_id: str) -> set[str]:
    """Every skill pin the spec snapshot of an unfinished run of this client names."""
    return {entry['hash'] for spec in await _unfinished_snapshots(uow, client_id) for entry in spec.get('skills') or ()
            if isinstance(entry, dict) and isinstance(entry.get('hash'), str)}


async def specs_of_unfinished_runs(uow: Any, *, client_id: str) -> list[AgentSpec]:
    """The specs the unfinished runs of this client are pinned to, for the start's housekeeping of the kept playbooks; a snapshot
    this release cannot read any more is left out (compose refuses it anyway)."""
    found = []
    for stored in await _unfinished_snapshots(uow, client_id):
        try:
            found.append(AgentSpec.model_validate(stored))
        except ValidationError:
            continue
    return found


async def _retained_pins(uow: Any, client_id: str, current: SkillSet) -> set[str]:
    pins = set(current.pins) | {pin for earlier in current.history for pin in earlier.get('pins', ())}
    return pins | await _named_by_unfinished_runs(uow, client_id)


async def retained_revisions(uow: Any, *, client_id: str) -> tuple[SkillRevision, ...]:
    """Every version a set, an earlier set or an unfinished run names, each re-verified: what the brain host lays out at start
    so any spec it may assemble finds its bytes. A version that no longer matches its pin is left out (and logged), so a spec
    naming it fails closed at assembly."""
    current = await read_set(uow, client_id=client_id)
    keep = await _retained_pins(uow, client_id, current)
    if not keep:
        return ()
    rows = (await uow.session.execute(select(brain_skill_revisions).where(
        brain_skill_revisions.c.client_id == client_id, brain_skill_revisions.c.pin.in_(sorted(keep))))).all()
    found = []
    for row in rows:
        try:
            found.append(_revision(row))
        except SkillStoreRefused:
            continue
    return tuple(sorted(found, key=lambda item: (item.name, item.pin)))


async def active_overlay(uow: Any, *, client_id: str) -> tuple[SkillSet, tuple[SkillRevision, ...]]:
    """The current set and its versions, each read again (pin recomputed); `SkillStoreRefused` when one cannot be used."""
    current = await read_set(uow, client_id=client_id)
    return current, tuple([await read_revision(uow, client_id=client_id, pin=pin) for pin in current.pins])


async def _prune(uow: Any, client_id: str, saved: str, current: SkillSet) -> None:
    """Past `MAX_KEPT_REVISIONS`, delete the versions nothing retains (oldest first; never `saved`, the one being kept); refuse
    when it is still full. `current` was read with the set row locked (review round 1, finding 4): a set save waits for this unit,
    so it can never switch on a version this prune deletes."""
    count = (await uow.session.execute(select(func.count()).select_from(brain_skill_revisions)
                                       .where(brain_skill_revisions.c.client_id == client_id))).scalar_one()
    if count <= MAX_KEPT_REVISIONS:
        return
    keep = await _retained_pins(uow, client_id, current) | {saved}
    spare = (await uow.session.execute(select(brain_skill_revisions.c.pin).where(
        brain_skill_revisions.c.client_id == client_id, brain_skill_revisions.c.pin.notin_(sorted(keep)))
        .order_by(brain_skill_revisions.c.created_at, brain_skill_revisions.c.pin).limit(count - MAX_KEPT_REVISIONS))).scalars().all()
    if len(spare) < count - MAX_KEPT_REVISIONS:
        raise SkillStoreRefused('full', f'{MAX_KEPT_REVISIONS} versions are kept and every one is still in use: retire a skill '
                                        'and wait for the conversations that use it to finish.')
    await uow.session.execute(delete(brain_skill_revisions).where(brain_skill_revisions.c.client_id == client_id,  # writer-check: brain_skill_revisions
                                                                  brain_skill_revisions.c.pin.in_(spare)))
    logger.info("brain skill store: pruned %d unused versions (client=%s)", len(spare), client_id)


async def save_revision(uow: Any, checks: BrainSkillChecks, *, client_id: str, name: str, files: Mapping[str, str],
                        created_by: str) -> SkillRevision:
    """Keep one version after every check of `lint.py` passes (`SkillStoreRefused('refused', findings=...)` otherwise). The
    same bytes again are the same version. Saving switches nothing on."""
    if not isinstance(created_by, str) or not created_by:
        raise SkillStoreRefused('invalid', 'A version needs the person who saved it.')
    if isinstance(files, Mapping) and any(isinstance(path, str) and path.split('/')[0] == 'scripts' for path in files):
        raise SkillStoreRefused('invalid', 'A brain skill holds text only: no scripts/ folder.')
    verdict = lint_skill(name, files, known_tools=checks.known_tools, taken_names=checks.taken())
    if not verdict.ok or verdict.pin is None:
        raise _checks_refusal(verdict.findings, 'The skill did not pass the checks; nothing was saved.')
    canonical = dict(files)   # the exact text the scan read and pinned
    laid = await asyncio.to_thread(layout_findings, name, canonical)
    if not laid and checks.layout is not None:
        laid = await asyncio.to_thread(checks.layout, name, canonical)
    if laid:
        raise _checks_refusal(laid, 'The skill did not pass the checks; nothing was saved.')
    # lock order (state/lock_order.py): the set row first, then this client's version rows
    current = await read_set(uow, client_id=client_id, lock=True)
    await uow.session.execute(pg_insert(brain_skill_revisions).values(  # writer-check: brain_skill_revisions
        client_id=client_id, tenant_id=CLIENT_WIDE_TENANT, pin=verdict.pin, name=name, description=verdict.description,
        files=canonical, cautions=list(verdict.cautions), created_by=created_by)
        .on_conflict_do_nothing(index_elements=['client_id', 'pin']))
    await _prune(uow, client_id, verdict.pin, current)
    logger.info("brain skill store: kept version name=%s pin=%s by=%s (client=%s)", name, verdict.pin[:23], created_by, client_id)
    return await read_revision(uow, client_id=client_id, pin=verdict.pin)


async def save_set(uow: Any, checks: BrainSkillChecks, *, client_id: str, pins: Sequence[str], disabled: Sequence[str],
                   revision: int, updated_by: str) -> SkillSet:
    """Switch on exactly `pins` and switch off exactly `disabled` (built-in names), made from `revision`. Every version is read
    again and checked again; the whole list must fit. `SkillSetConflict` when `revision` is stale, `SkillStoreRefused` when a
    check refuses; nothing is written either way. Takes effect at the brain host's next start (Q2)."""
    if (isinstance(revision, bool) or not isinstance(revision, int) or revision < 0
            or not isinstance(updated_by, str) or not updated_by):
        raise SkillStoreRefused('invalid', 'A set needs the revision it was made from and the person who saves it.')
    pins, disabled = list(pins), list(disabled)
    if len(set(pins)) != len(pins) or len(set(disabled)) != len(disabled):
        raise SkillStoreRefused('invalid', 'A pin or a built-in playbook is named twice.')
    if not set(disabled) <= set(checks.built_ins):
        raise SkillStoreRefused('invalid', 'Only a built-in playbook can be switched off.')
    current = await read_set(uow, client_id=client_id, lock=True)
    if current.revision != revision:
        raise SkillSetConflict('The skill set was changed by someone else since it was read: reload it and try again.')
    chosen = [await read_revision(uow, client_id=client_id, pin=pin) for pin in pins]
    findings: list[LintFinding] = []
    for item in chosen:
        verdict = lint_skill(item.name, item.files, known_tools=checks.known_tools, taken_names=checks.taken())
        found = list(verdict.findings) or await asyncio.to_thread(layout_findings, item.name, dict(item.files))
        if not found and checks.layout is not None:
            found = await asyncio.to_thread(checks.layout, item.name, dict(item.files))
        findings.extend(LintFinding(f'{item.name}/{finding.path}', finding.line, finding.rule, finding.message)
                        for finding in found)
    entries = [(name, description) for name, description in sorted(checks.built_ins.items()) if name not in disabled]
    entries += [(item.name, item.description) for item in chosen]
    findings.extend(lint_catalog(entries))
    if findings:
        raise _checks_refusal(findings, 'The set did not pass the checks; nothing was switched.')
    values = dict(pins=sorted(pins, key=lambda pin: next(item.name for item in chosen if item.pin == pin)),
                  disabled=sorted(disabled), revision=revision + 1, updated_by=updated_by, updated_at=func.now())
    if current.revision == 0:
        written = await uow.session.execute(pg_insert(brain_skill_sets).values(  # writer-check: brain_skill_sets
            client_id=client_id, tenant_id=CLIENT_WIDE_TENANT, history=[], **values)
            .on_conflict_do_nothing(index_elements=['client_id']).returning(brain_skill_sets.c.revision))
    else:
        history = ([current.summary(), *current.history])[:MAX_SET_HISTORY]
        written = await uow.session.execute(update(brain_skill_sets).where(  # writer-check: brain_skill_sets
            brain_skill_sets.c.client_id == client_id, brain_skill_sets.c.revision == revision).values(history=history, **values)
            .returning(brain_skill_sets.c.revision))
    if written.first() is None:   # the caps pattern: a conditional write, so of two saves from one revision one lands
        raise SkillSetConflict('The skill set was changed by someone else since it was read: reload it and try again.')
    logger.info("brain skill store: set revision %d -> %d pins=%d disabled=%s by=%s (client=%s)", revision, revision + 1,
                len(pins), sorted(disabled), updated_by, client_id)
    return await read_set(uow, client_id=client_id)
