"""item 10 S6.3: the tasks custodian's deletion port (S6.1/S6.2 pattern).

Tasks write `cap_tasks.tasks` and its dependents (`todos`, `links`, `workspaces`, `files`, `mutation_receipts`,
`starts`, `automatic_resumes`) and, for a task's verification, `cap_ver.results` (rows by `task_id`). A task
belongs to the workspace through the run that created it: `tasks.source_message.run_id` is a run of the
workspace, live (the immutable 0027 origin) or erased (the `erased_runs` receipts by `workspace_id`), found
through `kernel/policy/erasure.py:workspace_runs` the same way before and after the runtime purge (S6.1 C2).
Task starter runs admitted before the origin fix (d483a4b2; `Runtime._claimed_run_origin`) carry NO workspace
origin; they are never attributable here and are listed as `unattributed_runs`, never erased by this
custodian. Runs admitted since then inherit the origin of the run that created their task.

Three private steps for one workspace, called by the retirement coordinator (S8), never by a route:

1. `tasks_census(uow, workspace)`: plain scoped reads under the retirement barrier. Candidates are the tasks
   created by a run of the workspace plus any task that names a run, an operation or a conversation of the
   workspace. It refuses busy work (a task that is active, waiting or verifying; a pending start; a started
   run that is not finished: never cancels work for the owner) and a kept task that still holds a foreign
   key into the workspace's operations (`fk_task_execution_operation`: dispatch could never delete them). Rows
   that cannot be erased with the workspace are kept and listed: a task another owner or member shares, a task
   that also names a run of another workspace, a task not created by the workspace (switch
   `SHARED_REFERENCE_POLICY`; any value but keep_shared refuses instead). It returns one `task` member per
   erased task and the legacy blob names only tasks hold (S6.2 F6: a name an artifact row or write intent
   holds is dispatch's, frozen there or kept there; tasks never re-freeze it).
2. `check_tasks_manifest(uow, census)`: in the canonical binding-owned retirement transaction, after
   `publish_retirement` and before its COMMIT. Tasks keep no receipt table: the frozen manifest is their
   receipt. The census is repeated and must equal the given one and the frozen members and names.
3. `purge_tasks_rows(uow, workspace)`: only after that COMMIT and BEFORE dispatch's purge (/order:
   dispatch is the last operation-keyed purge; `fk_task_execution_operation` is a second foreign key into
   `operations`, so dispatch's purge refuses while a task still names one of its operations). Every task found must be a frozen
   member and every legacy name frozen; then it deletes the dependents, the verification results and the
   tasks, and verifies absence. A replay deletes nothing more. Physical bytes are S9's.

Pattern from hermes-agent@0a374d16 hermes_cli/profiles.py:delete_profile (L1779-1869: writers stopped first,
identity settled before the removal) (L225-302:
recheck in the changing transaction, refuse unknown outcomes), with changes: a durable scoped census refuses
instead of stopping work, and the purge is one database transaction that rolls back whole.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from sqlalchemy import delete, false, func, or_, select

from agentogami.contracts import TERMINAL_RUN_STATUSES, GuardViolation
from agentogami.hosts.task_schema import files, links, mutation_receipts, tasks, todos, workspaces
from agentogami.hosts.task_start_schema import automatic_resumes, starts
from agentogami.hosts.verification_schema import results as verification_results
from agentogami.kernel.policy.erasure import (
    CustodyRefused, erasure_scope, erasure_workspace, keeps_shared, refuse_inside_retirement, retired_lifecycle,
    workspace_runs,
)
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

MAX_MEMBERS = 10_000  # the manifest's NET-NEW member bound (workspace_lifecycle.ErasureManifest)
MAX_BLOBS = 20_000
_TERMINAL = tuple(sorted(status.value for status in TERMINAL_RUN_STATUSES))
_BUSY_STATES = ("active", "waiting", "verifying")  # capabilities/tasks/mutations.py: a task doing or awaiting work
_IDENTITY_DOMAIN = b"agentogami/erasure/tasks/task/v1\x00"
_PROVENANCE_DOMAIN = b"agentogami/erasure/tasks/task-provenance/v1\x00"
# Children first: every dependent row names its task by a foreign key (or, for results, by task_id).
_DEPENDENTS = (("verification_results", verification_results), ("mutation_receipts", mutation_receipts),
               ("automatic_resumes", automatic_resumes), ("starts", starts), ("files", files),
               ("workspaces", workspaces), ("links", links), ("todos", todos))


# F10 (S6.3 review), the smallest rule: under keep_shared a kept task that names one of the workspace's operations
# in `execution_scope_operation` refuses the whole census. The foreign key makes that operation undeletable, and
# keeping it would keep the run's operation payloads (arguments, receipts) with no owner to list them to; the
# owner is told exactly this and can remove or hand over the task first.
_PINNED_REASON = ("a task that is kept (shared with another owner, workspace or run) still holds one of the "
                  "workspace's operations (fk_task_execution_operation); remove or hand over that task first")


def _sha(domain: bytes, parts: list) -> str:
    return hashlib.sha256(domain + json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _in(column, values):
    return column.in_(sorted(values)) if values else false()


@dataclass(frozen=True)
class TasksCensus:
    """The erased tasks (members and legacy names to freeze) and the rows kept and listed."""

    workspace: object
    task_ids: tuple[str, ...]
    members: tuple[dict, ...]
    blobs: tuple[str, ...]
    shared: tuple[str, ...] = ()  # kept tasks, listed; empty unless the policy keeps shared references
    unattributed_runs: tuple[str, ...] = ()  # Started runs of NULL origin, kept and listed
    counts: dict = field(default_factory=dict, compare=False)

    @property
    def complete(self) -> bool:
        """False when anything related stays behind: never claim complete erasure then."""
        return not self.shared and not self.unattributed_runs


@dataclass(frozen=True)
class TasksPurge:
    """Rows deleted by this call (zero on a replay); absence is verified before it returns."""

    tasks: int
    todos: int
    links: int
    workspaces: int
    files: int
    mutation_receipts: int
    starts: int
    automatic_resumes: int
    verification_results: int


@dataclass
class _Rows:
    erased: dict  # task_id -> row of a task this workspace erases
    shared: set
    busy: set
    blocked: set
    unattributed: set
    names: dict  # task_id -> blob names its file rows hold
    held: set  # names an artifact row or write intent holds (dispatch's)

    def members(self, scope) -> set[tuple[str, str, str]]:
        return {("task", _sha(_IDENTITY_DOMAIN, [scope.client_id, scope.tenant_id, task_id]),
                 _sha(_PROVENANCE_DOMAIN, [task_id, row["creation_key"], row["fingerprint"], row["task_session_id"],
                                           row["owner_subject_id"], (row["source_message"] or {}).get("run_id")]))
                for task_id, row in self.erased.items()}

    def blobs(self) -> set[str]:
        return {name for task_id in self.erased for name in self.names.get(task_id, ()) if name not in self.held}


async def _task_rows(uow, scope, workspace) -> _Rows:
    run_ids, sessions, _ = await workspace_runs(uow, scope, workspace)
    ops = tables.operations
    op_ids = set((await uow.session.execute(select(ops.c.op_id).where(
        *in_scope(ops, scope), _in(ops.c.run_id, run_ids)))).scalars()) if run_ids else set()
    created = tasks.c.source_message["run_id"].astext
    # Candidates: created by a run of the workspace, or naming one of its runs, operations or conversations.
    candidates = set((await uow.session.execute(select(tasks.c.task_id).where(*in_scope(tasks, scope), or_(
        _in(created, run_ids), _in(tasks.c.execution_scope_operation, op_ids),
        _in(tasks.c.auto_resume_operation, op_ids))))).scalars())
    for table, columns in ((starts, ("run_id", "predecessor_run_id")), (automatic_resumes, ("run_id",))):
        candidates.update((await uow.session.execute(select(table.c.task_id).where(*in_scope(table, scope), or_(
            *(_in(table.c[name], run_ids) for name in columns), _in(table.c.authorization_op_id, op_ids))))).scalars())
    candidates.update((await uow.session.execute(select(links.c.task_id).where(
        *in_scope(links, scope), links.c.kind == "conversation", _in(links.c.target, sessions)))).scalars())
    rows = _Rows({}, set(), set(), set(), set(), {}, set())
    if not candidates:
        return rows
    ids = sorted(candidates)
    columns = [tasks.c[name] for name in ("task_id", "owner_subject_id", "members", "state", "source_message",
        "creation_key", "fingerprint", "task_session_id", "execution_scope_operation")]
    found = {row["task_id"]: dict(row) for row in (await uow.session.execute(
        select(*columns).where(*in_scope(tasks, scope), tasks.c.task_id.in_(ids)))).mappings()}
    started: dict[str, list] = {}
    for row in (await uow.session.execute(select(starts.c.task_id, starts.c.status, starts.c.run_id,
            starts.c.predecessor_run_id).where(*in_scope(starts, scope), starts.c.task_id.in_(ids)))).all():
        started.setdefault(row.task_id, []).append(row)
    resumed: dict[str, set] = {}
    for row in (await uow.session.execute(select(automatic_resumes.c.task_id, automatic_resumes.c.run_id).where(
            *in_scope(automatic_resumes, scope), automatic_resumes.c.task_id.in_(ids)))).all():
        resumed.setdefault(row.task_id, set()).add(row.run_id)
    for row in (await uow.session.execute(select(files.c.task_id, files.c.blob_name).where(
            *in_scope(files, scope), files.c.task_id.in_(ids)))).all():
        rows.names.setdefault(row.task_id, set()).add(row.blob_name)
    # The runs the candidates name outside the workspace: another proven origin (live or another workspace's
    # receipt) is shared; a NULL origin is legacy (task starter runs, always); no row and no receipt is nothing.
    named = {name for task_id in found for name in (
        *(run for row in started.get(task_id, ()) for run in (row.run_id, row.predecessor_run_id)),
        *resumed.get(task_id, ()), (found[task_id]["source_message"] or {}).get("run_id")) if name} - run_ids
    origin: dict[str, tuple] = {}
    if named:
        runs, erased = tables.runs, tables.erased_runs
        for row in (await uow.session.execute(select(runs.c.run_id, runs.c.workspace_id, runs.c.status,
                runs.c.lease_owner).where(*in_scope(runs, scope), runs.c.run_id.in_(sorted(named))))).all():
            origin[row.run_id] = (row.workspace_id, row.status in _TERMINAL and row.lease_owner is None)
        for run_id in (await uow.session.execute(select(erased.c.run_id).where(
                *in_scope(erased, scope), erased.c.run_id.in_(sorted(named))))).scalars():
            origin.setdefault(run_id, ("erased", True))
    legacy: dict[str, set] = {}
    for task_id in sorted(found):
        task = found[task_id]
        mine = (task["source_message"] or {}).get("run_id") in run_ids
        references = {row.run_id for row in started.get(task_id, ())} | {
            row.predecessor_run_id for row in started.get(task_id, ())} | resumed.get(task_id, set())
        references.discard(None)
        foreign = {run: origin[run] for run in references - run_ids if run in origin}
        if (task["state"] in _BUSY_STATES or any(row.status == "pending" for row in started.get(task_id, ()))
                or any(not terminal for _, terminal in foreign.values())):
            rows.busy.add(task_id)
        outsiders = set(task["members"] or ()) - {workspace.subject_id}
        if (not mine or task["owner_subject_id"] != workspace.subject_id or outsiders
                or any(workspace_id is not None for workspace_id, _ in foreign.values())):
            rows.shared.add(task_id)
        legacy[task_id] = {run for run, (workspace_id, _) in foreign.items() if workspace_id is None}
        rows.erased[task_id] = task
    # A name another task outside this closure also holds ties the tasks together (marking spreads until stable).
    every = {name for names in rows.names.values() for name in names}
    if every:
        for row in (await uow.session.execute(select(files.c.tenant_id, files.c.task_id, files.c.blob_name).where(
                files.c.client_id == scope.client_id, files.c.blob_name.in_(sorted(every))))).all():
            if row.tenant_id != scope.tenant_id or row.task_id not in rows.erased:
                rows.shared.update(task_id for task_id, names in rows.names.items() if row.blob_name in names)
        changed = True
        while changed:
            changed = False
            kept_names = {name for task_id in rows.shared for name in rows.names.get(task_id, ())}
            for task_id, names in rows.names.items():
                if task_id not in rows.shared and names & kept_names:
                    rows.shared.add(task_id)
                    changed = True
        art, intents = tables.artifacts, tables.artifact_write_intents
        rows.held.update((await uow.session.execute(select(art.c.name).where(
            art.c.client_id == scope.client_id, art.c.name.in_(sorted(every))))).scalars())
        for row in (await uow.session.execute(select(intents.c.blob_name, intents.c.temporary_name).where(
                intents.c.client_id == scope.client_id, or_(intents.c.blob_name.in_(sorted(every)),
                intents.c.temporary_name.in_(sorted(every)))))).all():
            rows.held.update(name for name in (row.blob_name, row.temporary_name) if name in every)
    # Only erased tasks are what is left in `erased`; the kept ones move out, remembered in `shared`.
    kept = {task_id: rows.erased.pop(task_id) for task_id in sorted(rows.shared)}
    rows.unattributed = set().union(*(legacy[task_id] for task_id in rows.erased)) if rows.erased else set()
    rows.blocked = {task_id for task_id, task in kept.items() if task["execution_scope_operation"] in op_ids}
    return rows


async def tasks_census(uow, workspace) -> TasksCensus:
    """Plain scoped reads only. Raises `CustodyRefused` (nothing written) or returns the tasks to erase."""
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    rows = await _task_rows(uow, scope, workspace)
    shared = sorted(rows.shared)
    if rows.busy or rows.blocked or (shared and not keeps_shared()):
        raise CustodyRefused("tasks", busy=sorted(rows.busy), residue=sorted(rows.blocked), shared=shared,
            reason=None if not rows.blocked else _PINNED_REASON)
    members, blobs = rows.members(scope), rows.blobs()
    if len(members) > MAX_MEMBERS or len(blobs) > MAX_BLOBS:
        raise GuardViolation("workspace task rows exceed the manifest bound")
    ids = sorted(rows.erased)
    counts = {"tasks": len(ids)}
    if ids:
        for name, table in _DEPENDENTS:
            counts[name] = await uow.session.scalar(select(func.count()).select_from(table).where(
                *in_scope(table, scope), table.c.task_id.in_(ids)))
    return TasksCensus(
        workspace=workspace, task_ids=tuple(ids),
        members=tuple({"custodian": "tasks", "kind": kind, "identity_digest": identity, "provenance_digest": provenance}
                      for kind, identity, provenance in sorted(members, key=lambda item: item[1])),
        blobs=tuple(sorted(blobs)), shared=tuple(shared), unattributed_runs=tuple(sorted(rows.unattributed)),
        counts=counts)


def _frozen(row) -> tuple[set[tuple[str, str, str]], set[str]]:
    document = row["manifest"] or {}
    members = {(member["kind"], member["identity_digest"], member["provenance_digest"])
               for member in document.get("members", ()) if member.get("custodian") == "tasks"}
    blobs = {blob["name"] for blob in document.get("blobs", ()) if blob.get("custodian") == "tasks"}
    return members, blobs


async def check_tasks_manifest(uow, census: TasksCensus) -> None:
    """In the retirement transaction, after `publish_retirement` and before its COMMIT: the census again, which
    must equal `census` and the frozen manifest's task members and legacy names. Writes nothing."""
    permit = getattr(uow, "_workspace_retirement_permit", None)
    if (not isinstance(census, TasksCensus) or permit is None or permit.uow is not uow
            or uow.session.get_transaction() is not permit.transaction or permit.workspace != census.workspace):
        raise GuardViolation("workspace retirement permit is unavailable")
    workspace = erasure_workspace(census.workspace)
    row = await retired_lifecycle(uow, workspace, ("retiring",))
    again = await tasks_census(uow, workspace)
    members, blobs = _frozen(row)
    if again != census or {(m["kind"], m["identity_digest"], m["provenance_digest"]) for m in census.members} != members:
        raise GuardViolation("tasks erasure census differs from the frozen manifest")
    if set(census.blobs) != blobs:
        raise GuardViolation("tasks erasure blob names differ from the frozen manifest")


async def purge_tasks_rows(uow, workspace) -> TasksPurge:
    """After the retirement COMMIT and BEFORE dispatch's purge: delete the workspace's task rows in the caller's unit.

    Refuses (deleting nothing) unless the lifecycle is `retiring`/`erased`, nothing is busy or blocked, every
    task found is a frozen member and every legacy name its files hold is frozen."""
    refuse_inside_retirement(uow)
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    row = await retired_lifecycle(uow, workspace)
    rows = await _task_rows(uow, scope, workspace)
    if rows.busy or rows.blocked or (rows.shared and not keeps_shared()):
        raise GuardViolation("workspace task rows changed after the retirement")
    members, blobs = _frozen(row)
    if not rows.members(scope) <= members:
        raise GuardViolation("workspace task rows differ from the frozen manifest")
    if not rows.blobs() <= blobs:
        raise GuardViolation("a stored name is not frozen in the retirement manifest")
    ids = sorted(rows.erased)
    counts = dict.fromkeys(("tasks", *(name for name, _ in _DEPENDENTS)), 0)
    if not ids:
        return TasksPurge(**counts)
    # Lock order: the tasks (sorted) before their dependents; no lifecycle, budget or event-sequence lock.
    await uow.session.execute(select(tasks.c.task_id).where(
        *in_scope(tasks, scope), tasks.c.task_id.in_(ids)).order_by(tasks.c.task_id).with_for_update())
    for name, table in _DEPENDENTS:
        counts[name] = (await uow.session.execute(delete(table).where(
            *in_scope(table, scope), table.c.task_id.in_(ids)))).rowcount
    counts["tasks"] = (await uow.session.execute(delete(tasks).where(
        *in_scope(tasks, scope), tasks.c.task_id.in_(ids)))).rowcount
    for name, table in (("tasks", tasks), *_DEPENDENTS):
        left = await uow.session.scalar(select(func.count()).select_from(table).where(
            *in_scope(table, scope), table.c.task_id.in_(ids)))
        if left:
            raise GuardViolation("workspace task erasure left rows")
    return TasksPurge(**counts)


__all__ = ["TasksCensus", "TasksPurge", "check_tasks_manifest", "purge_tasks_rows", "tasks_census"]
