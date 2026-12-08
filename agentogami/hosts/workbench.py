"""RF-19 (review finding B3): the host makes the designer's workbench task (capabilities/tasks/workbench.py).

The pattern (hosts/self_test_task.py): the host makes the task itself, from trusted state only, the first time a
designer conversation's own tool call names the workbench id derived for its workspace. One per agent workspace and owner
(the id is derived from them, so a replay or a second conversation reuses it), owned by the workspace owner, linked to each
designer conversation of that workspace that uses it, scoped to the workbench tools, with no spend and no run of its own
(the task scanner never starts it). Nothing the model sends names or shapes it: the model can only send the id this host
derives, and a call naming any other missing id is refused as before.

A designer conversation is the authenticated owner's root run in `brain:<workspace>` or in a fresh conversation whose chain
starts there (kernel/runtime/workspace_reads.verified_workspace): never a built agent's `agent:` conversation or one continued
from it, the person's home, a task's own session, a helper (child) run or a run without a person. Every workbench call is
bound to that conversation's own workspace again (`check_bound`), never to a link.

Imported lazily (only on the workbench path), so the served host of a delivered agent never loads it
(tests/fixtures/served_host_modules.txt).
"""
from __future__ import annotations

import re

from sqlalchemy import select

from agentogami.capabilities.tasks.adapter import TaskRefused, fingerprint
from agentogami.capabilities.tasks.host_tasks import insert_host_link, insert_host_task_if_absent
from agentogami.capabilities.tasks.workbench import OBJECTIVE, ORIGIN, TOOLS, is_workbench, workbench_task_id
from agentogami.contracts import GuardViolation, NotFound, PrincipalKind
from agentogami.hosts.task_schema import links, tasks, todos
from agentogami.kernel.policy.session_grants import human_session
from agentogami.kernel.state.repositories import in_scope

SCHEMA = {'tasks': tasks, 'todos': todos, 'links': links}
_FRESH = re.compile(r"session_[0-9a-f]{32}")
_MAX_FRESH_HOPS = 64   # the existing NET-NEW provenance bound (hosts/brain.py _MAX_FRESH_HOPS)


async def designer_workspace(uow, run):
    """The workspace of `run`'s designer conversation, or None when the run is not one (see the module docstring)."""
    if run.principal.kind is not PrincipalKind.USER or run.parent_run_id is not None or run.root_run_id != run.run_id:
        return None
    if not (run.session_id.startswith('brain:') or _FRESH.fullmatch(run.session_id)):
        return None
    from agentogami.kernel.runtime.workspace_reads import verified_workspace
    try:
        found = await verified_workspace(uow, run, max_hops=_MAX_FRESH_HOPS)
    except (GuardViolation, NotFound):
        return None
    if found is None or found.subject_id != run.principal.subject_id:
        return None
    if run.session_id.startswith('brain:') and run.session_id != 'brain:' + found.workspace_id:
        return None
    # Review M2: a fresh conversation counts only when its chain starts in the designer's own `brain:<workspace>`; one continued
    # from the built agent's `agent:<workspace>` chat (verified_workspace accepts that source too) is not a design conversation.
    if await _chain_start(uow, run) != 'brain:' + found.workspace_id:
        return None
    return found.workspace_id


async def _chain_start(uow, run):
    """The session the fresh chain of `run` starts in (verified_workspace has already proved the chain: same owner, same
    attribution, bounded); None past the bound."""
    from agentogami.kernel.runtime.workspace_reads import admission_payload
    for _ in range(_MAX_FRESH_HOPS + 1):
        payload = await admission_payload(uow, run)
        if payload is None or payload.fresh_from is None:
            return run.session_id
        run = await uow.runs.get(payload.fresh_from)
    return None


def workbench_id_for(run, workspace_id):
    return workbench_task_id(run.client_id, run.tenant_id, run.principal.subject_id, workspace_id)


def _refused(tool, why):
    return TaskRefused(f"{tool} refused on the workbench: {why}")


async def check_bound(uow, run, task, tool, *, authority):
    """Review I2: a workbench is used only from a design conversation of its OWN workspace, proved from trusted state on every
    call (the run's verified workspace equals the task's, and the id derived for that run and workspace is the task's id),
    never from a conversation link the model could have made. Then the person (`check_person`). Raises a named refusal."""
    source = task['source_message'] or {}
    workspace_id = await designer_workspace(uow, run)
    if workspace_id is None or workspace_id != source.get('workspace_id') or workbench_id_for(run, workspace_id) != task['task_id']:
        raise _refused(tool, "this workbench belongs to another agent's design conversations. Use the workbench task this "
                             "conversation's status line names; the home conversation and a built agent's chat have none.")
    await check_person(uow, run, tool, authority=authority)


NOT_STAFF = "it is only for the client's own staff, so work it out without running code."
# A turn the host starts by itself has no person present (origin `unclassified`), so it runs no code and writes no workbench file
#, except the platform's own turns the owner allowed to test and fix (`person_or_improving`).
WOKEN = ("this turn was started by the platform, not by the client (the autopilot window fixes instructions only), so it runs "
         "no code and writes no files. Fix the instructions, or report to the client.")


async def is_staff(authority, principal):
    """Review I5: the deployment's CURRENT record of the person says client staff. Fails closed: no authority, no
    record, or anything but True is not staff."""
    if authority is None:
        return False
    current = await authority.current(principal.client_id, principal.tenant_id, principal.subject_id)
    return current is not None and current.client_staff is True


async def person_or_improving(uow, run) -> bool:
    """A turn the person started (`human_session`), or 's one exception to the platform's turn after a build
    (hosts/improve_after_build.py `improving_turn`), in which the owner let the designer test and fix on its own; the
    autopilot's wake is that exception too."""
    if await human_session(uow, run):
        return True
    from agentogami.hosts.improve_after_build import improving_turn
    return await improving_turn(uow, run)


async def check_person(uow, run, tool, *, authority, woken=WOKEN, not_staff=NOT_STAFF, refuse=None):
    """Review I5: who may use the workbench, on every call. Before RF-19 every EXECUTE needed a staff reviewer (consume.py, the
    task scope's approving staff); the workbench has no card, so the person themself must be client staff now, whatever scopes
    a token or an invite grant holds. A customer is refused by name. And only in a turn the person started (`human_session`: the
    authenticated_human origin): never in a turn the platform started by itself, such as the autopilot window's wake.

    RF-18b (manager decision 1, 2026-11-16): `try_draft` is held to this same rule; it passes its own words and refusal
    (`woken`, `not_staff`, `refuse`), the checks are these."""
    refuse = _refused if refuse is None else refuse
    if not await person_or_improving(uow, run):
        raise refuse(tool, woken)
    if not await is_staff(authority, run.principal):
        raise refuse(tool, not_staff)


async def ensure_workbench(uow, run, task_id, *, authority, tool='run_code'):
    """Make the workbench `task_id` names, or link this conversation to it, when `task_id` is the workbench the host derives
    for `run`'s designer conversation; True then. False (and nothing written) for any other id: the ordinary task checks
    answer it. The model cannot stop, pause, revise or link it (capabilities/tasks/workbench.refuse_lifecycle, review I1); a
    workbench found in another state stays so, and the execution check refuses it by its state."""
    if not isinstance(task_id, str) or not task_id.startswith('task_'):
        return False
    # No row lock here: the execution check takes the policy lock before the task lock (hosts/task_execution.py). Two first
    # calls at once both insert; the second waits for the first unit and its inserts do nothing (review M3), then the ordinary
    # checks read the task the first one made.
    found = (await uow.session.execute(select(tasks).where(*in_scope(tasks, uow.scope),
        tasks.c.task_id == task_id))).mappings().first()
    if found is not None and not is_workbench(dict(found)):
        return False
    workspace_id = await designer_workspace(uow, run)
    if workspace_id is None or workbench_id_for(run, workspace_id) != task_id:
        return False
    await check_person(uow, run, tool, authority=authority)   # nothing is made or linked for a person who may not use it
    common = {'client_id': run.client_id, 'tenant_id': run.tenant_id, 'revision': 0}
    link = dict(link_id=fingerprint([task_id, 'conversation', run.session_id]), task_id=task_id,
                kind='conversation', target=run.session_id)
    if found is None:
        scope = run.scope.model_dump(mode='json')
        # The workbench's fixed tools, not this run's: the task never runs by itself, and every call is still gated by its own
        # run's scope; a first call from a run that offered fewer tools must not narrow the workbench for every later run.
        scope['allowed_tools'] = sorted(TOOLS)
        # The run that made it ties it to the workspace for deletion (hosts/task_erasure.py reads `run_id`, as for the self-test
        # task): retiring the workspace erases the workbench and its files (design 5.4, review C1). `is_workbench` never reads it.
        source = {'origin': ORIGIN, 'workspace_id': workspace_id, 'run_id': run.run_id}
        # The rows go through the tasks capability's own writer (the single-writer map: cap_tasks is capabilities/tasks').
        await insert_host_task_if_absent(uow.session, SCHEMA, common=common,
            task=dict(task_id=task_id, owner_subject_id=run.principal.subject_id,
                principal=run.principal.model_dump(mode='json'), members=[], repository=None, base_revision=None,
                objective=OBJECTIVE, source_message=source, constraints=[], done_criteria=[], state='open',
                waiting_reason=None, scope_snapshot=scope, spend_limit=0, max_runs=1, auto_resume=False,
                auto_resume_operation=None, execution_scope_operation=None, resume_cap=0,
                task_session_id='task_session_' + task_id, creation_key='workbench:' + workspace_id,
                fingerprint=fingerprint({'source': source, 'tools': sorted(TOOLS)})),
            link=link)
        return True
    await insert_host_link(uow.session, SCHEMA, common=common, link=link)   # nothing when this conversation is linked already
    return True


async def folder_bytes(uow, task_id, *, replacing=None):
    """The bytes of the workbench's current files (its manifest: work/ and the saved run outputs under .execution/), leaving out
    the file at `replacing` (a write replaces it; a list of paths for a write of several files)."""
    from sqlalchemy import func
    from agentogami.hosts.task_schema import files, workspaces
    manifest = (await uow.session.execute(select(workspaces.c.manifest).where(*in_scope(workspaces, uow.scope),
        workspaces.c.task_id == task_id))).scalar_one_or_none() or {}
    replaced = {replacing} if isinstance(replacing, str) else set(replacing or ())
    ids = sorted(file_id for path, file_id in manifest.items() if path not in replaced)
    if not ids:
        return 0
    return int(await uow.session.scalar(select(func.coalesce(func.sum(files.c.size), 0)).where(*in_scope(files, uow.scope),
        files.c.task_id == task_id, files.c.file_id.in_(ids), files.c.deleted.is_(False))))


async def check_room(uow, task_id, tool, *, adding, replacing=None):
    """Review I3: refuse, by name, a write or a run that could take the folder past FOLDER_BYTES. A write adds its own bytes
    (and frees the file it replaces); a run adds at most what the host saves of its output (SPILL_BYTES, stdout and stderr
    together, under .execution/). Checked at preparation and again at admission."""
    from agentogami.capabilities.tasks.workbench import FOLDER_BYTES
    # Run outputs alone never fill it: the list keeps the outputs of the newest RETAINED_RUNS runs (hosts/sandbox_outputs.py,
    # review round 2 R4), at most RETAINED_RUNS x SPILL_BYTES = 100,000,000 bytes, plus the room one run is admitted with.
    used = await folder_bytes(uow, task_id, replacing=replacing)
    if used + adding > FOLDER_BYTES:
        mib = FOLDER_BYTES // (1024 * 1024)
        what = (f"this write would bring it to {(used + adding) / 1048576:.1f} MiB" if replacing is not None else
                f"it holds {used / 1048576:.1f} MiB and a run may save up to {adding / 1000000:g} MB of output")
        raise _refused(tool, f"the workbench folder is full ({mib} MiB, counting the saved output of earlier runs under "
                             f".execution/): {what}. Write less, or overwrite a large file under work/ with a smaller one; "
                             "if that is not enough, tell the client the workbench has no room left.")


WORKBENCH_SCOPES = frozenset({"tools.execute", "tasks.read", "tasks.write"})   # run_code/run_in_sandbox and the ws_ tools


async def workbench_state(units, principal, workspace_id, run_id):
    """(the workbench's task state for the person's workspace, or None before its first call made it; whether the run `run_id`
    is a turn the platform started by itself; whether it is a Chat-mode run), read only."""
    from agentogami.kernel.policy import scope_of
    task_id = workbench_task_id(principal.client_id, principal.tenant_id, principal.subject_id, workspace_id)
    async with units(scope_of(principal)) as uow:
        state = (await uow.session.execute(select(tasks.c.state).where(*in_scope(tasks, uow.scope),
            tasks.c.task_id == task_id))).scalar_one_or_none()
        run = await uow.runs.get(run_id)
        return state, not await person_or_improving(uow, run), run.mode == 'chat'


# Review round 2 (minor a): the read tools check only the host's conversation link (they run in the capability, with no host
# preparation), so the lines say only that runs and writes are refused, and the woken line that reads still work.
NO_WORKBENCH = "No workbench runs or writes for this person: work it out without running code."
WOKEN_LINE = ("No workbench runs or writes in this turn: the platform started it by itself. Reading the files already there "
              "with ws_read and ws_list still works.")


def workbench_status(principal, workspace_id, state, *, staff, woken=False, chat=False, sandbox=True):
    """The designer's per-turn workbench line (layer 7, hosts/brain.py): its id, whether it exists yet, and the fixed scope in
    plain words. A person without the workbench scopes (Issue #112, a customer holds neither tools.execute nor the
    task scopes, so the tools are not offered) or who is not client staff (review I5: the calls refuse them) hears that there
    is none, because the static prompt is one text for everyone. None (no line) in a Chat-mode run (review M4). `sandbox`: whether
    the caller's profile offers run_in_sandbox (the lean profile does not); the brain's host adapter decides it, so the core
    names no client (tests/test_client_boundary.py)."""
    from agentogami.capabilities.tasks.workbench import WALL_TIME_S
    if chat:
        return None   # review M4: Chat mode offers no task or execute tool, so the line would describe tools it has not
    if not WORKBENCH_SCOPES <= set(principal.scopes) or staff is not True:
        return NO_WORKBENCH
    if woken:
        return WOKEN_LINE
    task_id = workbench_task_id(principal.client_id, principal.tenant_id, principal.subject_id, workspace_id)
    # Review I1: the model cannot stop it (refused by name) and the person's task list does not show it, so a state other than
    # open says only what is true: it runs nothing now. Who moved it is not claimed.
    status = ("empty: your first run_code or ws_write makes it" if state is None else
              "ready" if state in ("open", "active") else f"{state}, so it runs nothing now: work it out without running code")
    runs = "run_code, run_in_sandbox" if sandbox else "run_code"   # P14 offers no run_in_sandbox
    return (f"Workbench task: {task_id} ({status}). {runs} and the ws_ file tools on it need no card: no "
            f"network, no credentials, no package installs, {WALL_TIME_S:g} seconds a run; your files go under work/.")
