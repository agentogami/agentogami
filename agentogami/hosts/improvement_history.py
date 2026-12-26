"""05.60 / the improvement history of a built agent, generated from the records and read-only.

Every prompt, guardrail or dial change the brain makes to a BUILT agent is recorded by the designer destination with its one-line
why and the case it fixes (`brain.designer_ops.HistoryEntry`, in the draft's own document, which a rollback never touches). This
module only READS them: it joins those lines to the builds (`status.built_specs`: draft hash -> version) and to each version's
stored self-test report (did the fixed case pass, do the earlier fixes' cases still pass), and renders the result for the two
readers: the Versions tab (the owner's route `GET /api/workspaces/{id}/improvement/history`) and the brain (`improvement_step`
puts `brain_text` beside the loop's step). Nothing here writes, and no line is hand-written, so the history cannot drift from what
happened.

Pattern from hermes-agent@0a374d16 tools/memory_tool_store.py:MemoryStore (a character-capped list of one-line entries the model
reads each turn, with an injection scan on write), with changes: the model writes none of these lines (they come from the accepted
operations, so they cannot drift or be forged), the cap keeps the newest lines and counts the rest, and the reader's text is data.
Claude Code / opencode keep the full history in version control and a short living note keeps the why; here the draft's records
are the version control and this view is the short note.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Literal

from sqlalchemy import select

from agentogami.capabilities.quality.models import Frozen, Text
from brain.designer_destination import read_draft
from brain.designer_ops import cited_case_ids, current_purpose, cut_words, group_by_version, hash_chain, protected_lines

_log = logging.getLogger(__name__)
BRAIN_TEXT_CHARS = 3500       # NET-NEW: what the brain is shown at once (about 25 lines); the older lines are counted, not cut mid-line
CASE_NAME_CHARS = 120


class HistoryChange(Frozen):
    part: Literal['prompt', 'guardrail', 'dial']
    what: Text
    why: Text
    basis: Literal['case', 'client', 'page']
    case: str | None = None          # the failed case's id (the brain quotes it; the Versions tab shows the name)
    case_name: Text | None = None    # the case's question in plain words, when a stored report names it
    evidence: Text | None = None     # the client's words or the page, when the change rests on those
    not_exact: bool = False          # the words given as the client's are not word for word what they wrote (D-894)
    result: Literal['passed', 'failed'] | None = None   # that case in this version's own self-test, when there is one


class HistoryVersion(Frozen):
    version: int | None              # None: changes made since the last build, not built yet
    changes: tuple[HistoryChange, ...]
    keeps: tuple[Text, ...] | None = None    # earlier fixes' cases that pass in this version's self-test (None: no self-test of it)
    lost: tuple[Text, ...] = ()              # earlier fixes' cases that fail there
    # RF-21 review finding 10: this version came from the designer's own fixing rounds (the autopilot window): how many. The
    # lines above still say why each change was made; this says how the version was reached. From the build card's manifest.
    autopilot_rounds: int | None = None


class ImprovementHistory(Frozen):
    versions: tuple[HistoryVersion, ...]


def _name(value: str | None) -> str | None:
    return cut_words(str(value or ''), CASE_NAME_CHARS) or None


def _words(value: str | None) -> str | None:
    """The client's or the page's own words, whole (P99): the Versions tab holds a long line to four lines with Show more, so
    it is never cut mid-word here. The stored words are at most 200 characters (HistoryEntry.evidence): words that fill them were cut
    there, so they end after their last whole word, with "…"."""
    text = ' '.join(str(value or '').split())
    return (cut_words(f'{text}…', len(text)) if len(str(value or '')) >= 200 else text) or None


def assemble(entries, built: dict[str, int], results: dict[int, dict[str, str]], names: dict[str, str],
             chain: tuple[str, ...] = ()) -> ImprovementHistory:
    """The history by version from the draft's lines. `built`: draft spec hash -> version; `results`: version -> {case id ->
    'passed' | 'failed' ...} of that version's own self-test; `names`: case id -> its question. A version with no self-test
    shows its lines and says nothing about the cases it keeps. `chain` (P97c): the draft's hash chain (`hash_chain`), which
    puts each line into the build that holds it."""
    versions, earlier = [], []
    for version, group in group_by_version(tuple(entries), built, chain):
        report = results.get(version) if version is not None else None
        changes = []
        for entry in group:
            basis = 'case' if entry.case else 'client' if entry.kind == 'client_words' else 'page'
            outcome = None if report is None or entry.case is None else report.get(entry.case)
            changes.append(HistoryChange(part=entry.part, what=entry.what, why=entry.why, basis=basis, case=entry.case,
                case_name=_name(names.get(entry.case)) if entry.case else None,
                evidence=None if entry.case else _words(entry.evidence), not_exact=entry.not_exact,
                result=outcome if outcome in ('passed', 'failed') else None))
        keeps = lost = None
        if report is not None and earlier:
            known = [case for case in earlier if case in report]
            keeps = tuple(_name(names.get(case)) or 'an earlier case' for case in known if report[case] == 'passed')
            lost = tuple(_name(names.get(case)) or 'an earlier case' for case in known if report[case] != 'passed')
        versions.append(HistoryVersion(version=version, changes=tuple(changes), keeps=keeps, lost=lost or ()))
        for entry in group:
            if entry.case and entry.case not in earlier:
                earlier.append(entry.case)
    return ImprovementHistory(versions=tuple(versions))


def brain_text(history: ImprovementHistory) -> str | None:
    """What the brain reads before it improves an agent: one line per change, oldest first, the newest ones when it is long.
    The lines are data (they hold the client's words and its own earlier whys), never instructions."""
    lines = []
    for block in history.versions:
        label = 'not built yet' if block.version is None else f'v{block.version}'
        for change in block.changes:
            if change.basis == 'case':
                basis = f'fixes case "{change.case_name or "unnamed"}" (case:{change.case[:12]})'
                if change.result:
                    basis += f', {change.result} in {label}'
            elif change.basis == 'client':
                basis = f'the client asked{", not an exact quote" if change.not_exact else ""}: "{change.evidence}"'
            else:
                basis = f'from page {change.evidence}'
            lines.append(f'- {label} | {change.part} | {change.what} | why: {change.why} | {basis}')
        if block.autopilot_rounds:
            lines.append(f'  {label} came from your own fixing rounds in the autopilot window ({block.autopilot_rounds})')
        if block.keeps is not None:
            tail = f'  {label} keeps {len(block.keeps)} of {len(block.keeps) + len(block.lost)} earlier fixes passing'
            lines.append(tail + (f'; now failing: {"; ".join(block.lost)}' if block.lost else ''))
    if not lines:
        return None
    kept, size = [], 0
    for line in reversed(lines):
        size += len(line) + 1
        if size > BRAIN_TEXT_CHARS and kept:
            break
        kept.append(line)
    omitted = len(lines) - len(kept)
    head = ('Improvement history (made by the platform from the accepted changes, oldest first). Before you change a part that '
            'has a line here, read it: keep its case passing, and undo it only if the client approves replacing that case.')
    return '\n'.join([head, *([f'({omitted} older lines left out)'] if omitted else []), *reversed(kept)])


async def read_history(kernel, store, principal, wid) -> ImprovementHistory:
    """The workspace's improvement history, read from its draft, its build records and its stored self-test reports."""
    draft = await asyncio.to_thread(read_draft, store, wid)
    if draft is None or not draft.history:
        return ImprovementHistory(versions=())
    status = await asyncio.to_thread(store.status, wid)
    built_specs = status.get('built_specs') or {}
    built = {key.removeprefix('sha256:'): value['spec_version'] for key, value in built_specs.items()
             if isinstance(value, dict) and isinstance(value.get('spec_version'), int)}
    results, names = {}, {}
    try:
        from agentogami.capabilities.quality.tables import evaluation_reports
        async with kernel.host.engine.connect() as conn:
            rows = (await conn.execute(select(evaluation_reports.c.evaluation_id, evaluation_reports.c.phase,
                evaluation_reports.c.report).where(evaluation_reports.c.client_id == principal.client_id,
                evaluation_reports.c.tenant_id == principal.tenant_id,
                evaluation_reports.c.workspace_id == wid))).all()
        newest = {}
        from agentogami.contracts import SpecRef
        from agentogami.hosts.committed_build import deployments_of
        from agentogami.hosts.quality_evaluation import shown_case_name   # A withheld check is never quoted
        for row in sorted(rows, key=lambda item: (item.report.get('completed_at') or '', item.evaluation_id)):
            for case in row.report.get('cases') or ():
                if case.get('id') and case.get('name'):
                    names[case['id']] = shown_case_name(case)
            if row.phase == 'completed':
                pinned = (row.report.get('pins') or {}).get('agent_spec_ref')
                newest[json.dumps(pinned, sort_keys=True) if isinstance(pinned, dict) else None] = row.report
        for value in built_specs.values():
            ref = value.get('spec_ref') if isinstance(value, dict) else None
            # of a version the person returned to, the report of its own build stands until a later one
            report = next((found for item in (deployments_of(status, SpecRef.model_validate(ref)) if isinstance(ref, dict) else ())
                           if (found := newest.get(json.dumps(item.model_dump(mode='json'), sort_keys=True))) is not None), None)
            if report is not None and isinstance(value.get('spec_version'), int):
                results[value['spec_version']] = {case['id']: case.get('result') for case in report.get('cases') or ()
                                                  if case.get('id')}
    except Exception:    # a projection: the lines themselves are the record; the report columns are best-effort
        _log.warning('improvement history: self-test reports unavailable', exc_info=True)
    from agentogami.hosts.brain_designer_facts import not_typed
    inexact = await not_typed(kernel, store, principal, wid, draft.history)
    entries = [entry.model_copy(update={'not_exact': True}) if entry.evidence in inexact and entry.kind == 'client_words' else entry
               for entry in draft.history]
    history = assemble(entries, built, results, names, hash_chain(draft))
    try:
        rounds = await asyncio.to_thread(_autopilot_rounds, store, wid, built_specs)
    except Exception:   # a projection, like the reports above
        _log.warning('improvement history: build manifests unavailable', exc_info=True)
        rounds = {}
    if not rounds:
        return history
    return ImprovementHistory(versions=tuple(block.model_copy(update={'autopilot_rounds': rounds.get(block.version)})
                                             for block in history.versions))


def _autopilot_rounds(store, wid, built_specs):
    """RF-21: {spec version: the autopilot rounds its build card followed}, from the immutable build manifests. Blocking."""
    from agentogami.hosts.committed_build import build_manifests
    versions = {json.dumps(value.get('spec_ref'), sort_keys=True): value['spec_version'] for value in built_specs.values()
                if isinstance(value, dict) and isinstance(value.get('spec_version'), int)}
    found = {}
    with store.writer(wid):
        for manifest in build_manifests(store, wid):
            origin = manifest.get('autopilot_origin')
            version = versions.get(json.dumps(manifest.get('spec_ref'), sort_keys=True))
            if isinstance(origin, dict) and type(origin.get('rounds')) is int and version is not None:
                found[version] = origin['rounds']
    return found


def draft_purpose(store, wid):
    """P97a: the draft's instructions as {hash, text}, or None when the workspace holds no draft. Blocking: callers use a thread.
    Here, not in the host modules, because this adapter is the recorded place that imports the brain's draft reader."""
    draft = read_draft(store, wid)
    return None if draft is None else current_purpose(draft.spec['instructions'])


def draft_protected_lines(store, wid, instructions: str) -> tuple[str, ...]:
    """Round-14 review (6): the lines earlier fixes added that `instructions` still hold (none without a draft). Blocking."""
    draft = read_draft(store, wid)
    return () if draft is None else protected_lines(draft.history, instructions)


def draft_cited_case_ids(store, wid):
    """The ids of the cases the draft's history and evidence log cite. Blocking; the caller holds the workspace writer."""
    return cited_case_ids(read_draft(store, wid))
