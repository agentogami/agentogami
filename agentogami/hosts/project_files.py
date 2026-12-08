"""WS-A (docs/use-cases/CLAUDE-CODE-STUDY.md section 3.3): the host's half of the brain's readable workspace.

`project_facet` binds project_list and project_read (`clients/brain/src/brain/project_files.py`) to ONE authenticated person and
ONE workspace, the design conversation's own (`hosts/brain.py` binds it from the run's verified workspace, only at prompt p12).
Every file is rendered on read from the records the platform already keeps; nothing is stored, so a file can never disagree with
the engine and there is no new table, writer or migration:

* PROJECT.md: `project_record.project_record` (the same derivation as Studio's read and the per-turn view) plus the pointer line;
* needs/user-needs.md, knowledge-map.md, lessons-learned.md, connections.md: the stored note files, read under the workspace writer;
* intent/client-said.md: the inputs of the workspace's design-conversation runs (`associated_workspace_runs`, the transcript's own
  association) whose immutable admission says a person sent them (`brain_designer_tools.person_sent`, the evidence checks'
  allow-list); the platform's own wake and Quality-tab texts are never the client's words;
* intent/conversation.md (item 6): the same runs, each with the designer's reply as the run stored it (`brain_resume.turn_reply`);
* design/draft.md: the typed draft (`designer_destination.read_draft`), connections by name only;
* tests/latest.md: the workspace's stored self-test reports (`evaluation_reports`), cases in the status line's buckets
  (`hosts.brain._case_buckets`) with the reason line it picks (`_not_passing_line`, `_reason_line`);
* progress/timeline.md: PROJECT.md's timeline plus the workspace's ready knowledge sources (`cap_knowledge.sources`, dated by their
  row) and the person's latest serving record of the committed build (`spec_approval_state`, subject `serving`);
* work/: the workbench task's manifest (`hosts/workbench.py`: the task id is derived from this person and workspace);
* progress/trials.md: the dry runs' receipts (`hosts/trial_receipts.py`), the one record here that is a stored file the
  host itself writes (engine-owned, never a model's or a person's);
* project/attempts.md: what failed, grouped by tool and stable reason code (`hosts/attempts.attempt_groups`): the failed
  receipts, dispatch's operation rows of the self-test and the test-set staging, and the guard's refusals the host appended to the
  engine-owned `project/attempts.json`.

Every read is scoped to the principal's client and tenant and to this workspace; the store's `owned` refuses another person's
workspace. A path outside the tree never reaches here (`project_files.tree_path`), and a record that cannot be read is said plainly
as a refusal, never guessed.

Benchmark: hermes-agent@0a374d16 tools/file_tools.py:read_file_tool reads files the agent's own folder holds; ours renders the files
from records on each read (no file the model or a person can plant is ever served for these paths).
"""
from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict

_log = logging.getLogger(__name__)

_POINTERS: "OrderedDict[tuple, tuple]" = OrderedDict()   # run slot -> (pointer_key, line)
_POINTER_RUNS = 256   # NET-NEW: runs whose pointer line is remembered at once (one short line each), as project_record._CACHE_RUNS


def _store_reads(products, principal, wid, rels):
    """The stored files `rels` of the owned workspace (None for a missing one), the status and the typed draft, under its writer."""
    from brain.designer_destination import read_draft
    from brain.ext.workspace import WorkspaceError
    from agentogami.hosts.project_record import _read_text
    store = products.owned(principal, wid)
    with store.writer(wid):
        texts = {rel: _read_text(store, wid, rel) for rel in rels}
        status = store.status(wid)
        try:
            draft = read_draft(store, wid)
            unreadable = False
        except WorkspaceError:
            draft, unreadable = None, True
    return texts, status, draft, unreadable


async def client_messages(kernel, principal, wid):
    """The messages a person sent in this workspace's design conversations, oldest first (`project_files.ClientMessage`)."""
    from brain.project_files import ClientMessage
    return tuple(ClientMessage(at, run.input, number) for run, at, number in await _person_turns(kernel, principal, wid))


async def conversation_turns(kernel, principal, wid):
    """Item 6: the turns of this workspace's design conversations, oldest first, both sides (`brain.conversation.Exchange`):
    each message a person sent (`_person_turns`, the same runs as intent/client-said.md) with the designer's reply as the run
    stored it (`brain_resume.turn_reply`)."""
    from brain.conversation import Exchange
    from agentogami.hosts.brain_resume import turn_reply
    return tuple(Exchange(run.input, *turn_reply(run.result, run.status.value, getattr(run.limit_reason, "value", None)), at=at,
                          conversation=number) for run, at, number in await _person_turns(kernel, principal, wid))


async def _person_turns(kernel, principal, wid):
    """(run, its time, its conversation number) for each run a person sent in this workspace's design conversations, oldest first:
    the runs the transcript associates (`associated_workspace_runs`) whose immutable admission says a person sent them
    (`brain_designer_tools.person_sent`); the platform's own wake, Quality-tab and scaffold inputs are never the client's words."""
    from sqlalchemy import select
    from agentogami.hosts.autopilot import WAKE_INPUT
    from agentogami.hosts.improve_after_build import BUILT_INPUT   # A platform start, never the person's
    from agentogami.hosts.improve_on_feedback import RAISED_INPUT   # A platform start too
    from agentogami.hosts.brain_designer_tools import person_sent
    from agentogami.hosts.project_record import _stamp
    from agentogami.hosts.quality_route import ROUTE_INPUT
    from agentogami.hosts.quality_weekly_start import WEEKLY_INPUT   # A platform start, never the person's
    from agentogami.hosts.scaffold_routes import is_scaffold_prompt
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.runtime.workspace_reads import associated_workspace_runs
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    runs, events = tables.runs, tables.outbox_events
    async with kernel.host.units(scope_of(principal)) as uow:
        associated = await associated_workspace_runs(uow, principal, wid, source_session=f"brain:{wid}")
        ids = [run.run_id for run, _ in associated]
        if not ids:
            return ()
        created = dict((await uow.session.execute(select(runs.c.run_id, runs.c.created_at).where(
            *in_scope(runs, uow.scope), runs.c.run_id.in_(ids)))).all())
        admitted = {run_id: payload for run_id, payload in (await uow.session.execute(select(events.c.run_id, events.c.payload).where(
            *in_scope(events, uow.scope), events.c.type == "run.admitted", events.c.run_id.in_(ids)))).all()}
    sessions, found = {}, []
    for run, _ in associated:
        if (run.run_id not in admitted or not person_sent(admitted[run.run_id]) or run.input in (WAKE_INPUT, BUILT_INPUT, RAISED_INPUT, ROUTE_INPUT, WEEKLY_INPUT)
                or is_scaffold_prompt(run.input)):
            continue
        number = sessions.setdefault(run.session_id, len(sessions) + 1)
        found.append((run, _stamp(created.get(run.run_id)) or "", number))
    return found


def _bucket(case):
    """A case's bucket, as the status line counts it (`hosts.brain._case_buckets`)."""
    result = case.get("result")
    if result == "indeterminate":
        return "no_result" if case.get("incomplete") else "undecided"
    return result if result in ("passed", "failed") else "invalid"


async def self_tests(kernel, products, principal, wid):
    """(the newest stored self-test, the one before it), each a `project_files.SelfTest` or None."""
    from agentogami.hosts.project_record import _db_part
    _, reports, candidates = await _db_part(kernel.host.engine, principal, wid)
    status = await asyncio.to_thread(lambda: products.owned(principal, wid).status(wid))
    return selftests_from(reports, status, candidates)


async def _committed_report(kernel, products, principal, wid):
    """The pointer line's "not passing": from the report the status line reads (`hosts.brain._latest_evaluation`: the newest
    stored report pinned to the committed build), so the two never disagree; None when the committed build has none."""
    from agentogami.hosts.project_record import _db_part
    _, reports, _ = await _db_part(kernel.host.engine, principal, wid)
    status = await asyncio.to_thread(lambda: products.owned(principal, wid).status(wid))
    return committed_not_passing(reports, status)


def committed_not_passing(reports, status):
    """Pure: the cases that did not pass in the newest report pinned to the committed build (`status.spec_ref`), chosen by
    (completed_at, evaluation_id) as the status line chooses it; None without a committed build or without such a report."""
    ref = status.get("spec_ref")
    mine = [((row["report"].get("completed_at") or ""), row["evaluation_id"], row["report"]) for row in reports
            if ref and isinstance(row["report"], dict) and (row["report"].get("pins") or {}).get("agent_spec_ref") == ref]
    if not mine:
        return None
    _, _, report = max(mine, key=lambda item: (item[0], item[1]))
    return sum(1 for case in report.get("cases") or () if isinstance(case, dict) and case.get("result") != "passed")


def selftests_from(reports, status, candidates=frozenset()):
    """Pure: the stored report rows (evaluation_id, phase, report) as (newest, the one before), dated by `completed_at`. Which
    build each tested comes from the binding's build receipts (`status.build_keys`), a candidate from the candidate records."""
    from brain.project_files import CaseLine, SelfTest
    from agentogami.capabilities.quality.trials import confirmation_text
    from agentogami.hosts.brain import _case_buckets, _not_passing_line, _reason_line
    # the public `ran_every_case`, imported with the function's other project_record reads (project_record imports the brain
    # package at import time, tests/fixtures/core_imports_brain.txt "adapter"; this module stays "lazy")
    from agentogami.hosts.project_record import _ref_key, _stamp, ran_every_case
    from agentogami.capabilities.quality.safety import hidden_row
    from agentogami.hosts.quality_evaluation import probe_mode, shown_evidence
    mode = probe_mode()
    by_ref = {_ref_key(row["spec_ref"]): row["version"] for row in (status.get("build_keys") or {}).values()
              if isinstance(row, dict) and isinstance(row.get("spec_ref"), dict) and type(row.get("version")) is int}
    dated = []
    for row in reports:
        report = row["report"] if isinstance(row["report"], dict) else {}
        at = _stamp(report.get("completed_at"))
        if at is None:
            continue
        pinned = (report.get("pins") or {}).get("agent_spec_ref")
        version = by_ref.get(_ref_key(pinned)) if isinstance(pinned, dict) else None
        tested = (f"build v{version}" if version is not None else "a candidate change of yours (not built)"
                  if isinstance(pinned, dict) and _ref_key(pinned) in candidates else "an earlier build")
        cases = [case for case in report.get("cases") or () if isinstance(case, dict)]
        # A row of a withheld check (a report stored before holds them, with the question as its name) is
        # never quoted: a not-passing one is named by `hidden_row`'s words, and the comparison by name leaves them out on both sides
        lines = tuple(CaseLine(hidden_row(case, mode=mode) or " ".join(str(case.get("name") or "(unnamed)").split())[:200], _bucket(case),
                               _reason_line(_not_passing_line(shown_evidence(case))),   # No judge reason of a held-out case
                               confirmation_text(case.get("confirmation")))
                      for case in cases if case.get("result") != "passed")
        results = tuple((" ".join(str(case.get("name") or "").split())[:200], _bucket(case)) for case in cases
                        if hidden_row(case, mode=mode) is None)
        own = len(report.get("own_safety_withheld") or ())
        withheld = len(report.get("safety_withheld") or ()) + own
        dated.append(((at, row["evaluation_id"]), SelfTest(row["evaluation_id"], at, tested, row["phase"] == "completed",
                                                          _case_buckets(cases), lines, results,
                                                          ran_every_case=row["phase"] != "completed" and ran_every_case(report),
                                                          withheld=withheld, own_withheld=own)))
    dated.sort(key=lambda item: item[0])
    latest = dated[-1][1] if dated else None
    before = dated[-2][1] if len(dated) > 1 else None
    return latest, before


WORK_NOTES_DIR = "work/notes/"   # The p14 brain's own notes files on its workbench, written with the ws_ tools


async def work_notes(kernel, principal, wid):
    """The person's workbench notes, {name under work/notes/: text}, each passed through `finish_text` (secret-shaped
    lines withheld, any forged step made inert); {} when there is no workbench or no notes file. The workbench is the one the host
    derives for this owner and workspace (capabilities/tasks/workbench.workbench_task_id), as `work_files` reads it."""
    from sqlalchemy import select
    from agentogami.capabilities.tasks.workbench import workbench_task_id
    from agentogami.contracts import BlobRef
    from agentogami.hosts.task_schema import files, tasks, workspaces
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state.repositories import in_scope
    task_id = workbench_task_id(principal.client_id, principal.tenant_id, principal.subject_id, wid)
    async with kernel.host.units(scope_of(principal)) as uow:
        held = (await uow.session.execute(select(tasks.c.task_id).where(*in_scope(tasks, uow.scope), tasks.c.task_id == task_id,
            tasks.c.owner_subject_id == principal.subject_id))).scalar_one_or_none()
        if held is None:
            return {}
        manifest = (await uow.session.execute(select(workspaces.c.manifest).where(*in_scope(workspaces, uow.scope),
            workspaces.c.task_id == task_id))).scalar_one_or_none() or {}
        ids = {path.removeprefix(WORK_NOTES_DIR): file_id for path, file_id in manifest.items()
               if path.startswith(WORK_NOTES_DIR) and len(path) > len(WORK_NOTES_DIR)}
        if not ids:
            return {}
        rows = (await uow.session.execute(select(files.c.file_id, files.c.blob_name, files.c.sha256, files.c.size).where(
            *in_scope(files, uow.scope), files.c.task_id == task_id, files.c.file_id.in_(list(ids.values())),
            files.c.deleted.is_(False)))).all()
    found = {row.file_id: row for row in rows}
    notes = {}
    for name, file_id in sorted(ids.items()):
        row = found.get(file_id)
        if row is not None:
            data = await kernel.host.artifacts.open(BlobRef(name=row.blob_name, sha256=row.sha256, size=row.size))
            notes[name] = finish_text(data.decode("utf-8", errors="replace"))
    return notes


async def work_files(kernel, principal, wid):
    """The workbench's files under work/ (name, size), or None when this person has no workbench for this workspace yet."""
    from sqlalchemy import select
    from brain.project_files import WorkFile
    from agentogami.capabilities.tasks.workbench import in_work_dir, workbench_task_id
    from agentogami.hosts.task_schema import files, tasks, workspaces
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state.repositories import in_scope
    task_id = workbench_task_id(principal.client_id, principal.tenant_id, principal.subject_id, wid)
    async with kernel.host.units(scope_of(principal)) as uow:
        held = (await uow.session.execute(select(tasks.c.task_id).where(*in_scope(tasks, uow.scope), tasks.c.task_id == task_id,
            tasks.c.owner_subject_id == principal.subject_id))).scalar_one_or_none()
        if held is None:
            return None
        manifest = (await uow.session.execute(select(workspaces.c.manifest).where(*in_scope(workspaces, uow.scope),
            workspaces.c.task_id == task_id))).scalar_one_or_none() or {}
        wanted = {file_id: path for path, file_id in manifest.items() if in_work_dir(path)}
        sizes = {} if not wanted else dict((await uow.session.execute(select(files.c.file_id, files.c.size).where(
            *in_scope(files, uow.scope), files.c.task_id == task_id, files.c.file_id.in_(sorted(wanted)),
            files.c.deleted.is_(False)))).all())
    return tuple(WorkFile(path, int(sizes[file_id])) for file_id, path in sorted(wanted.items(), key=lambda item: item[1])
                 if file_id in sizes)


async def _source_facts(kernel, principal, wid):
    """One dated fact per ready knowledge source of this workspace (its own row: name, kind, created_at)."""
    from sqlalchemy import select
    from brain.project_record import Fact
    from agentogami.capabilities.knowledge.store import sources
    from agentogami.hosts.project_record import _stamp
    async with kernel.host.engine.connect() as conn:
        rows = (await conn.execute(select(sources.c.source_id, sources.c.source, sources.c.kind, sources.c.created_at).where(
            sources.c.client_id == principal.client_id, sources.c.tenant_id == principal.tenant_id,
            sources.c.workspace_id == wid, sources.c.status == "ready"))).all()
    facts = []
    for source_id, name, kind, created_at in rows:
        at = _stamp(created_at)
        if at is not None:
            facts.append(source_fact(at, source_id, name, kind))
    return facts


def source_fact(at, source_id, name, kind):
    """The timeline line of one ready source: the platform's words, with the client's name for it in its own escaped, tagged span
    (rule 1: a name that imitates a platform fact stays data)."""
    from brain.project_files import name_span
    from brain.project_record import Fact
    kind = kind if kind in ("page", "document") else "source"
    return Fact(at, "source", f"Source read into the knowledge ({kind}): {name_span(name)}.", source_id, {"kind": kind})


def _serving_facts(kernel, products, principal, wid, facts):
    """The person's latest serving record (serve or stop) of the committed build, dated by its ledger event, and the committed
    build's Go live line with its channels (from its approved manifest's audience). (extra facts, the timeline with channels)."""
    from brain.project_record import Fact
    from agentogami.contracts import SpecRef
    from agentogami.hosts.committed_build import read_committed_build
    from agentogami.hosts.golive import _channels
    from agentogami.hosts.project_record import _stamp
    from agentogami.hosts.spec_approval import SERVING_SUBJECT, spec_approval_state
    store = products.owned(principal, wid)
    with store.writer(wid):
        status = store.status(wid)
        if not status.get("spec_ref"):
            return [], facts
        version, ref, manifest = read_committed_build(store, wid, principal, status, client_root=kernel.client.root)
        events = {event.get("event_id"): event for event in store._events(wid)}
    ref = ref if isinstance(ref, SpecRef) else SpecRef.model_validate(ref)
    serving = spec_approval_state(store, wid, principal, ref, subject=SERVING_SUBJECT)
    extra = []
    current = status.get("spec_current") if type(status.get("spec_current")) is int else None
    if (serving.approved or serving.rejected) and serving.event_id in events:
        at = _stamp(events[serving.event_id].get("at"))
        if at is not None:
            extra.append(Fact(at, "serving", (f"Serving of build v{current} started by the client." if serving.approved else
                                              f"Serving of build v{current} stopped by the client."), serving.event_id,
                              {"version": current, "serve": bool(serving.approved)}))
    words = {"authenticated_api": "the API", "public_widget": "a public chat page and website snippet"}
    channels = " and ".join(words[c] for c in _channels((manifest.get("spec") or {}).get("audience", "customer")))
    shown = tuple(Fact(f.at, f.kind, f"{f.text} Address kinds: {channels}.", f.ref, f.data)
                  if f.kind == "live" and (f.data or {}).get("version") == current else f for f in facts)
    return extra, shown


RISK_SUBJECT = "eval-risk"   # = hosts/quality_evaluation.RISK_SUBJECT (a test pins them equal; not imported: a heavy module)


def risk_facts(products, principal, wid):
    """Item 6: one dated fact per named risk the client accepted on the review card: the ledger's `user_confirmed` event
    of subject `RISK_SUBJECT`, which only the host's route for the person's own click writes (`quality_evaluation.record_named_risk`,
    through the ledger's one producer). The risk's wording and gates are not repeated: the event id is the record."""
    from brain.project_record import Fact
    from agentogami.hosts.project_record import _stamp
    store = products.owned(principal, wid)
    with store.writer(wid):
        events = store._events(wid)
    found = []
    for event in events:
        at = _stamp(event.get("at"))
        if event.get("type") == "user_confirmed" and event.get("subject") == RISK_SUBJECT and at and event.get("event_id"):
            found.append(Fact(at, "risk", "A named risk accepted by the client on the review card.", event["event_id"]))
    return found


async def timeline(kernel, products, authority, principal, wid, facts=None):
    """The full timeline: PROJECT.md's facts, the sources read, the serving record and (item 6) the accepted risks, oldest first."""
    if facts is None:
        facts = (await _record(kernel, products, authority, principal, wid))[0]
    shown = facts.timeline
    extra = []
    try:
        extra, shown = await asyncio.to_thread(_serving_facts, kernel, products, principal, wid, shown)
    except Exception:   # a projection: the rest of the timeline is still true
        _log.warning("serving facts unavailable", exc_info=True)
    try:
        extra += await asyncio.to_thread(risk_facts, products, principal, wid)
    except Exception:   # a projection: the rest of the timeline is still true
        _log.warning("risk facts unavailable", exc_info=True)
    extra += await _source_facts(kernel, principal, wid)
    return tuple(sorted((*shown, *extra), key=lambda fact: (fact.at, fact.kind, fact.ref)))


async def _record(kernel, products, authority, principal, wid):
    from agentogami.hosts.golive import golive_for
    from agentogami.hosts.project_record import project_record
    return await project_record(kernel, products, principal, wid, golive=golive_for(kernel, products, authority))


async def counts(kernel, products, authority, principal, wid, facts=None, facts_notes=None):
    """The pointer line's counts: needs, client messages, the draft hash, cases not passing, timeline events, work files, and (WS-C)
    the tried lines and the archived reasons, and the dry runs' receipts, and the open groups of failed attempts. A
    count that cannot be read is left out (the line then says "unknown"), never guessed. `facts_notes` is the notes record
    PROJECT.md was rendered from, so the two never disagree."""
    from brain import project_files as pf
    found = {}
    if facts is None:   # read once: the timeline and the attempts' build resets both use it
        try:
            facts = (await _record(kernel, products, authority, principal, wid))[0]
        except Exception:
            _log.warning("project tree facts unavailable", exc_info=True)
    texts, _, draft, _ = await asyncio.to_thread(_store_reads, products, principal, wid, (pf.NEEDS,))
    found["needs"] = pf.needs_count(texts[pf.NEEDS])
    found["draft"] = None if draft is None else draft.spec_hash
    notes = facts_notes if facts_notes is not None else await asyncio.to_thread(designer_notes, products, principal, wid)
    if not notes.unreadable:   # WS-C: the two files of the designer's notes (an unreadable record leaves them unknown)
        found["tried"], found["archived"] = notes.tried_count, notes.archive_count
    try:
        found["trials"] = await asyncio.to_thread(trial_count, products, principal, wid)
    except Exception:
        _log.warning("project tree count trials unavailable", exc_info=True)
    if facts is not None:
        try:
            from brain.attempts import open_groups
            from agentogami.hosts.attempts import attempt_groups
            found["attempts"] = len(open_groups((await attempt_groups(kernel, products, principal, wid, facts))[0]))
        except Exception:
            _log.warning("project tree count attempts unavailable", exc_info=True)
    for key, read in (("messages", lambda: client_messages(kernel, principal, wid)),
                      ("tests", lambda: _committed_report(kernel, products, principal, wid)),
                      ("events", lambda: timeline(kernel, products, authority, principal, wid, facts)),
                      ("work", lambda: work_files(kernel, principal, wid))):
        try:
            value = await read()
        except Exception:
            _log.warning("project tree count %s unavailable", key, exc_info=True)
            continue
        if key == "tests":
            found["not_passing"] = value
        elif key == "work":
            found["work"] = None if value is None else len(value)
        else:
            found[key] = len(value)
    return found


async def _withdrawn_requests(kernel, products, principal, wid, note):
    """The refs of connections.md's requests (`credential_erasure`'s block rule; a block that does not parse names nothing) that
    the draft no longer uses (`brain_designer_facts.needs_use`, the rule the Review card applies), sorted."""
    import json
    from agentogami.hosts.brain_designer_facts import needs_use
    from agentogami.hosts.credential_erasure import _BLOCK
    needs = {}
    for block in _BLOCK.findall(note or ""):
        try:
            need = json.loads(block)
        except ValueError:
            continue
        if isinstance(need, dict) and isinstance(need.get("ref"), str):
            needs[need["ref"]] = need   # the latest request of a ref supersedes an older one
    return sorted((await needs_use(kernel, products, principal, wid, needs)).withdrawn)


async def render(kernel, products, authority, principal, wid, path):
    """The whole text of one tree path, rendered now from the records (before `project_files.finish`)."""
    from brain import project_files as pf
    from brain.project_record import render_project
    if path == pf.PROJECT:
        facts, notes, legacy = await _record(kernel, products, authority, principal, wid)
        from agentogami.hosts.brain_resume import store_stamp
        # WS-C review I2: the record stamp is shown where the record is: in PROJECT.md as project_read renders it (the per-request
        # project block, `project_record.model_view`, is another render and carries no stamp)
        stamp = await asyncio.to_thread(lambda: store_stamp(products.owned(principal, wid), wid))
        # item 7: the reasons of the draft's accepted changes, from its own records, under "Why"
        from agentogami.hosts.project_record import design_reasons
        _, _, draft, _ = await asyncio.to_thread(_store_reads, products, principal, wid, ())
        return render_project(facts, notes, legacy, pointers=pf.pointer_line(
            await counts(kernel, products, authority, principal, wid, facts, notes)), stamp=stamp, reasons=design_reasons(draft))
    if path in (pf.TRIED, pf.WHY_ARCHIVE):   # WS-C: rendered from the designer's notes record, scanned as PROJECT.md's are
        notes = await asyncio.to_thread(designer_notes, products, principal, wid)
        return pf.render_tried(notes) if path == pf.TRIED else pf.render_why_archive(notes)
    if path in pf.NOTE_LABELS:
        texts, _, _, _ = await asyncio.to_thread(_store_reads, products, principal, wid, (path,))
        text = pf.render_note(path, texts[path])
        if path == pf.CONNECTIONS:   # The requests whose connector left the draft wait for nothing, and the read says so
            text += pf.render_withdrawn(await _withdrawn_requests(kernel, products, principal, wid, texts[path]))
        return text
    if path == pf.CLIENT_SAID:
        return pf.render_client_said(await client_messages(kernel, principal, wid))
    if path == pf.CONVERSATION:     # item 6: each side withheld and made inert whole, before its cut
        from brain.conversation import render_conversation
        return render_conversation(await conversation_turns(kernel, principal, wid), clean=finish_text)
    if path == pf.DRAFT:
        _, _, draft, unreadable = await asyncio.to_thread(_store_reads, products, principal, wid, ())
        if unreadable:
            raise pf.ProjectRefused("the saved draft could not be read; tell the client the draft needs repair")
        return pf.render_draft(draft)
    if path == pf.TESTS:
        return pf.render_tests(*await self_tests(kernel, products, principal, wid))
    if path == pf.TIMELINE:
        return pf.render_timeline(await timeline(kernel, products, authority, principal, wid))
    if path == pf.WORK:
        return pf.render_work(await work_files(kernel, principal, wid))
    if path == pf.TRIALS:
        return pf.render_trials(*await asyncio.to_thread(trials_record, products, principal, wid))
    if path == pf.ATTEMPTS:   # Rendered from the records on read
        from brain.attempts import render_attempts
        from agentogami.hosts.attempts import attempt_groups
        return render_attempts(*await attempt_groups(kernel, products, principal, wid))
    raise pf.ProjectRefused(f"{path!r} is not in this agent's project tree")


# DECISION-NEEDED: the study's Client column says the client "reads" the rendered files (intent/client-said.md, design/draft.md,
# tests/latest.md, progress/timeline.md) and PROJECT.md's pointer line; Studio's Files tab shows none of them yet, and Studio's
# PROJECT.md (hosts/project_record.py) has no pointer line. Should Studio show the same tree, and at which prompt version? — see
# docs/use-cases/CLAUDE-CODE-STUDY.md §3.3
def project_facet(kernel, products, authority, principal, wid):
    """The `_BoundProject` of `wid` for `principal` (the run's own; never an argument)."""
    from brain import project_files as pf
    from brain.bound_services import _BoundProject

    async def read(path):
        if pf.tree_path(path) != path:          # the tool checks it first; the host refuses anything else again
            raise pf.ProjectRefused(f"{path!r} is not in this agent's project tree")
        try:
            # every read proves ownership first, also for the files read from database rows alone (the store refuses another
            # person's workspace; a foreign and a missing one read the same)
            await asyncio.to_thread(products.owned, principal, wid)
            return finish_text(await render(kernel, products, authority, principal, wid, path))
        except pf.ProjectRefused:
            raise
        except Exception:
            _log.warning("project tree file %s unavailable for %s", path, wid, exc_info=True)
            raise pf.ProjectRefused(f"{path} could not be read from the records now; try again, and never guess what it holds")

    async def listing():
        listed = []
        for path, holds in pf.TREE:
            try:
                lines = len((await read(path)).splitlines())
            except pf.ProjectRefused:
                lines = None
            listed.append({"path": path, "holds": holds, "lines": lines})
        return {"files": listed, "read_with": "project_read(path, from, lines)"}

    return _BoundProject(listing=listing, read=read, workspace_id=wid)


def designer_notes(products, principal, wid):
    """The designer's notes record (project/notes.json) of the owned workspace, read under its writer and scanned whole, as
    PROJECT.md reads it (`project_record.scanned_notes`)."""
    from brain.project_record import NOTES_PATH, parse_notes
    from agentogami.hosts.project_record import _read_text, scanned_notes
    store = products.owned(principal, wid)
    with store.writer(wid):
        return scanned_notes(parse_notes(_read_text(store, wid, NOTES_PATH)))


def trials_record(products, principal, wid):
    """(the kept receipts, the folded count) of the owned workspace (`trial_receipts.read_receipts`)."""
    from agentogami.hosts.trial_receipts import read_receipts
    return read_receipts(products.owned(principal, wid), wid)


def trial_count(products, principal, wid):
    """Every receipt the workspace's dry runs left, the folded ones included (the pointer line's count)."""
    receipts, folded = trials_record(products, principal, wid)
    return len(receipts) + folded


def trials_stat(products, principal, wid):
    """The receipts file's size and time, so the pointer line is counted again after a try (`pointer_key`)."""
    from agentogami.hosts.trial_receipts import RECEIPTS_PATH
    try:
        stat = (products.owned(principal, wid)._find(wid) / RECEIPTS_PATH).stat()
        return stat.st_size, stat.st_mtime_ns
    except FileNotFoundError:
        return None


def finish_text(text):
    """Every rendered file, last (`project_files.finish`), with the repo's stronger credential test (review WS-A 1): a line the
    client surface's seven patterns miss (sk-proj-, sk_live_, github_pat_, glpat-, a JWT, a URL's password, a Bearer header) is
    withheld too."""
    from brain.project_files import finish
    from agentogami.hosts.client_export_knowledge import holds_secret_literal
    return finish(text, holds_secret_literal)


def _pointer_signal(kernel, principal, wid):
    """What the pointer counts read beyond the facts block's own sources: the draft file, the workbench's file revision, the
    workspace's ready sources (file stat, one row, one count) and the outcomes of this person's self-tests and test-set
    stagings that name this workspace (one count: a refused one moves the attempts count)."""
    from sqlalchemy import func, select
    from agentogami.capabilities.knowledge.store import sources
    from agentogami.capabilities.tasks.workbench import workbench_task_id
    from agentogami.hosts.attempts import QUALITY_TOOLS
    from agentogami.hosts.task_schema import workspaces
    from agentogami.kernel.state import tables
    ops = tables.operations
    return select(func.count()).select_from(sources).where(
        sources.c.client_id == principal.client_id, sources.c.tenant_id == principal.tenant_id, sources.c.workspace_id == wid,
        sources.c.status == "ready").scalar_subquery(), select(workspaces.c.files_revision).where(
        workspaces.c.client_id == principal.client_id, workspaces.c.tenant_id == principal.tenant_id,
        workspaces.c.task_id == workbench_task_id(principal.client_id, principal.tenant_id, principal.subject_id, wid)
        ).scalar_subquery(), select(func.count()).select_from(ops).where(
        ops.c.client_id == principal.client_id, ops.c.tenant_id == principal.tenant_id, ops.c.tool.in_(QUALITY_TOOLS),
        ops.c.status.in_(("failed", "succeeded")), ops.c.args["workspace_id"].astext == wid).scalar_subquery()


async def pointer_key(kernel, products, authority, principal, wid):
    """The records the pointer line depends on (review WS-A 4): the facts block's own change key (`project_record.change_key`:
    the watched workspace files, the serving state, the stored report count) plus the draft file, the workbench's file revision and
    the ready sources, so within a run the line is counted again exactly when a record it reads changes."""
    from sqlalchemy import select
    from agentogami.hosts.golive import golive_for
    from agentogami.hosts.project_record import change_key

    def draft_stat():
        try:
            stat = (products.owned(principal, wid)._find(wid) / "design" / "agent-draft.json").stat()
            return stat.st_size, stat.st_mtime_ns
        except FileNotFoundError:
            return None
    from agentogami.hosts.attempts import attempts_stat
    facts = await change_key(kernel, products, principal, wid, golive_for(kernel, products, authority))
    async with kernel.host.engine.connect() as conn:
        extra = tuple((await conn.execute(select(*_pointer_signal(kernel, principal, wid)))).one())
    return (facts, await asyncio.to_thread(draft_stat), extra, await asyncio.to_thread(trials_stat, products, principal, wid),
            await asyncio.to_thread(attempts_stat, products, principal, wid))


async def pointer_block(kernel, products, authority, principal, wid, run_id):
    """The per-request pointer line as a data block (layer 7, prompt p12 only), counted again whenever a record it reads changed
    (`pointer_key`), so it never disagrees with the facts block beside it; a run with nothing changed reuses its line."""
    from brain import project_files as pf
    slot = (principal.client_id, principal.tenant_id, principal.subject_id, wid, run_id)
    try:
        key = await pointer_key(kernel, products, authority, principal, wid)
        hit = _POINTERS.get(slot)
        if hit is not None and hit[0] == key:
            _POINTERS.move_to_end(slot)
            line = hit[1]
        else:
            line = pf.pointer_line(await counts(kernel, products, authority, principal, wid))
            _POINTERS[slot] = (key, line)
            _POINTERS.move_to_end(slot)
            while len(_POINTERS) > _POINTER_RUNS:
                _POINTERS.popitem(last=False)
    except Exception:
        _log.warning("project tree pointer unavailable", exc_info=True)
        return None
    return pointer_block_text(line)


POINTER_NOTE = "Counted by the platform from engine records, as data. Open a file with project_read."


def pointer_block_text(line):
    """The pointer line as its own data block (layer 7)."""
    from brain.prompt import _p9_block
    return _p9_block("## Project files", POINTER_NOTE, "project-files", line)
