"""04.46 / brain-growth4.1: private task capacity and durable control barrier.

Hermes@0a374d167 kanban_db_dispatch.py:_tick_spawn_budget (2208+) counts live
work against a common host cap. reference@bc909070 chat_run_manager.py:start_run
(127-231) serializes the current-state recheck and claim. Here the durable starts
are the reservations; one PG transaction lock protects increases and controls.
No transaction holding this lock enters runtime or acquires another run lock.
"""
from types import SimpleNamespace
from sqlalchemy import and_, exists, func, or_, select

from agentogami.contracts import Cancelled, GuardViolation, Principal, PrincipalKind, RunScope
from agentogami.capabilities.tasks.mutations import SetTaskState, state_conditions
from agentogami.hosts.task_accounting import (
    TERMINAL, TaskAccountingActive, TaskAccountingUnavailable, TaskUnresolvedWork, quiescent_usage)
from agentogami.hosts.improvement_task import ORIGIN, improvement_task_id
from agentogami.hosts.self_test_task import self_test_task_id
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.task_start_schema import starts
from agentogami.hosts import task_starter_rows as rows
from agentogami.kernel.budget import MODEL_PURPOSES
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.state import tables
from agentogami.kernel.state.advisory import advisory_key, bounded_xact_lock
from agentogami.kernel.state.repositories import in_scope
from agentogami.kernel.state.request_keys import request_key_digest

ACTIVE = frozenset({"active", "waiting", "verifying"})


class TaskCapacityFull(GuardViolation):
    """The deployment's task-run capacity cannot hold one more claim. P37 / an evaluation that has other
    attempts open waits for one of them (a slot frees when its run ends) instead of failing."""


class TaskAllowanceEnded(GuardViolation):
    """The source task's own allowance (its runs, spend or deadline) cannot hold one more evaluation claim: raised before
    anything is written. P37 (round-7 review): a later scripted turn of a conversation ends the conversation, graded from
    the turns already run, when a sibling attempt of the same job took the allowance meanwhile. a person's Resume of a
    paused task meets the same end (`check_transition`)."""


class TaskPersonCapFull(GuardViolation):
    """The person's own cap of tasks holding live work is full (`max_active_tasks_per_principal`). A class of its own so
    a person's Resume can be answered without reading the message."""


class TaskControlRefused(GuardViolation):
    """A person's Stop, Pause or Resume refused for a reason the HTTP route says in plain words. `kind` is `approval`
    (the policy asks a reviewer to approve `set_task_state`; this entry has no approval operation), `paused` (a policy control
    pauses `set_task_state` or the whole assistant), `authority` (the caller lacks current human authority over tasks) or `unconfirmed`
    (a pending claim of the task may already have been admitted, so a Resume waits)."""

    def __init__(self, message: str, *, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


MODEL_VALUES = [purpose.value for purpose in MODEL_PURPOSES]


def rests_open(task):
    """round 11: whether a task rests `open` between its claims: a build's host-made improvement task (no work of its own;
    the critic's and the rounds' claims activate it, `rest_improvement_task` returns it to `open`). A Resume or the model's
    `set_task_state(active)` of it makes it `open` (capabilities/tasks/mutations.state_conditions), so it never holds one of the
    person's places as `active` with no run."""
    from agentogami.hosts.improvement_task import is_improvement_task
    return is_improvement_task(task)


def host_build_task(task):
    """True only for a build approval's host-made self-test or improvement task (hosts/self_test_task.py,
    hosts/improvement_task.py): its id must be the one the host derives from the approval its source names, so a task
    the model made (`create_task` ids hash other inputs) never passes, whatever its source says."""
    source = task.get("source_message")
    if not isinstance(source, dict) or not isinstance(source.get("approval_id"), str):
        return False
    derive = {"self-test": self_test_task_id, ORIGIN: improvement_task_id}.get(source.get("origin"))
    return derive is not None and task.get("task_id") == derive(task.get("client_id"), task.get("tenant_id"),
                                                                 source["approval_id"])


# Defined here, not in hosts/quality_authority.py: the served host loads this module and must not load that one
# (tests/fixtures/served_host_modules.txt, a list that may only shrink).
EVALUATE_SCOPE = "workspace.evaluate"


def task_authority_scopes(task) -> tuple[str, ...]:
    """The scopes, any one of which the creator of `task` must hold now to keep it running: `tasks.write` always; for a build's host-made
    self-test or improvement task (`host_build_task`), carried under their one build approval, also the evaluate scope, so a customer
    without `tasks.write` can run their own self-test (Issue #112). This only adds: whoever held `tasks.write` keeps every right."""
    return ("tasks.write", EVALUATE_SCOPE) if host_build_task(task) else ("tasks.write",)


class TaskControls:
    def __init__(self, *, authority, config, clock, saved_runs=None, hard_runs=None):
        self.authority, self.config, self.clock = authority, config, clock
        self.execution_scope = None
        # `saved_runs(uow)` is the operator's saved background-task limit (or None: the file's, `config`), read at each
        # claim in the claim's own unit of work; never cached, so a save applies at the next claim with no restart.
        self.saved_runs = saved_runs
        # The hard bound of the startup invariant (the worker's `claim_limit` - 1, hosts/wiring.py), which no saved or
        # pending state may exceed; `None` where a caller states none.
        self.hard_runs = hard_runs

    async def runs_limit(self, uow):
        """The deployment's task-run capacity in force now: the operator's saved limit, else the file's."""
        saved = None if self.saved_runs is None else await self.saved_runs(uow)
        return self.config.max_task_runs_per_deployment if saved is None else saved

    async def lock(self, uow):
        # Policy precedes cap; callers either already own the run lock or never
        # take one in this transaction. A client-wide cap includes every tenant.
        # Both waits are bounded.
        await current_revision(uow)
        await bounded_xact_lock(uow.session, advisory_key("task-controls:" + uow.scope.client_id), lock="task-controls")

    async def policy(self, uow):
        revision = await current_revision(uow)
        if revision is None or any(control.get("tool") is None and
            control.get("tenant_id") in (None, uow.scope.tenant_id)
            for control in revision.content.get("controls", ())):
            raise TaskControlRefused("task work is paused", kind="paused")
        return revision

    async def current_actor(self, actor, need: str | tuple[str, ...] = "tasks.write"):
        """The person's current authority over tasks: a user the deployment still knows, with `need` in both the token's scopes and
        the deployment's record. The write routes need `tasks.write`; the list needs `tasks.read` (review: the read does the
        same revocation and kind checks as the write)."""
        current = await self.authority.current(actor.client_id, actor.tenant_id, actor.subject_id)
        if (current is None or current.principal.kind is not PrincipalKind.USER
                or (current.principal.client_id, current.principal.tenant_id, current.principal.subject_id)
                != (actor.client_id, actor.tenant_id, actor.subject_id)
                or actor.kind is not PrincipalKind.USER
                or not any(scope in actor.scopes and scope in current.principal.scopes
                           for scope in ((need,) if isinstance(need, str) else need))):
            raise TaskControlRefused("task control requires current human authority", kind="authority")
        return current.principal

    async def claims(self, uow, task_id):
        return [dict(row) for row in (await uow.session.execute(select(starts).where(
            starts.c.task_id == task_id, *in_scope(starts, uow.scope)).order_by(starts.c.seq))).mappings()]

    @staticmethod
    def _occupied():
        # Terminal status alone is not quiescence: a run still live, an unknown or admitted operation, an
        # unsettled non-model reservation (a child's or a tool's allowance) and a missing root ledger retain
        # capacity until their durable close. A MODEL attempt's hold does not: the unknown cost of a
        # request that was cut or timed out keeps its hold by design and nothing settles it
        # later, so counting it would fill a slot for good (two such evaluation tasks filled
        # max_active_tasks_per_principal=2 and refused every later self-test). It is spend, counted at its
        # whole bound by `task_accounting.quiescent_usage`, not unfinished work; a live run's
        # in-flight call is covered by `live`.
        runs, ops, reservations, budget = tables.runs, tables.operations, tables.reservations, tables.budget_scopes
        family = and_(runs.c.client_id == starts.c.client_id, runs.c.tenant_id == starts.c.tenant_id,
                      runs.c.root_run_id == starts.c.run_id)
        live = exists(select(1).select_from(runs).where(family, runs.c.status.not_in(TERMINAL)))
        unresolved = exists(select(1).select_from(runs.join(ops, and_(ops.c.client_id == runs.c.client_id,
            ops.c.tenant_id == runs.c.tenant_id, ops.c.run_id == runs.c.run_id))).where(
                family, ops.c.status.in_(["admitted", "unknown"])))
        held = exists(select(1).select_from(runs.join(reservations, and_(
            reservations.c.client_id == runs.c.client_id, reservations.c.tenant_id == runs.c.tenant_id,
            reservations.c.run_id == runs.c.run_id))).where(
                family, reservations.c.status != "settled", reservations.c.purpose.not_in(MODEL_VALUES)))
        ledger = exists(select(1).select_from(budget).where(budget.c.client_id == starts.c.client_id,
            budget.c.tenant_id == starts.c.tenant_id, budget.c.kind == "root_run",
            budget.c.key == starts.c.run_id, budget.c.period == "run"))
        return or_(starts.c.status == "pending", and_(starts.c.status == "admitted",
                   or_(live, unresolved, held, ~ledger)))

    def holds_place(self):
        """The one rule for a task holding one of the person's places, as a SQL condition on `tasks`: a claim of it is
        occupied (`_occupied`: a pending claim, a live run, an unresolved or unknown operation (I7), a non-model hold, a missing
        ledger) whatever the task's state says, or it is in an active state and has started no run (T04.46). Task state is never
        run state (L6), so a task whose runs have all ended and quiesced holds nothing. `capacity` counts these and the person's
        list shows them, so the two cannot disagree (review)."""
        key = (starts.c.client_id == tasks.c.client_id, starts.c.tenant_id == tasks.c.tenant_id, starts.c.task_id == tasks.c.task_id)
        holds_claim = exists(select(1).select_from(starts).where(*key, self._occupied()))
        return or_(holds_claim, and_(tasks.c.state.in_(sorted(ACTIVE)), ~self._started()))

    @staticmethod
    def _started():
        return exists(select(1).select_from(starts).where(
            starts.c.client_id == tasks.c.client_id, starts.c.tenant_id == tasks.c.tenant_id,
            starts.c.task_id == tasks.c.task_id, starts.c.status == "admitted"))

    async def counted(self, uow, principal):
        """The tasks of `principal` that hold a place toward the person's cap (`holds_place`), as dicts."""
        query = select(*tasks.c).where(tasks.c.client_id == uow.scope.client_id, tasks.c.tenant_id == principal.tenant_id,
                                       tasks.c.principal["subject_id"].astext == principal.subject_id, self.holds_place())
        return [dict(row) for row in (await uow.session.execute(query)).mappings()]

    async def holding(self, uow, actor):
        """The actor's own tasks that hold a place (`holds_place`, whatever their state) or are paused, or are open (the
        scanner starts them, and the person may stop one first), as dicts with their `started_at`. A stopped or finished task that
        still holds a place is listed: it still counts toward the cap, and the person should see why. Ownership is
        `rows.may_control`, the rule `owned_task` uses, applied to every row after the query, so the list and the control cannot
        disagree."""
        # DECISION-NEEDED: no limit on the paused tasks listed; a person with very many may need a page or an archive — see .
        key = (starts.c.client_id == tasks.c.client_id, starts.c.tenant_id == tasks.c.tenant_id, starts.c.task_id == tasks.c.task_id)
        # Explicit correlation: the inner select sits two levels under `tasks`, where automatic correlation would join every task.
        runs_of = select(starts.c.run_id).where(*key, starts.c.run_id.is_not(None)).correlate(tasks)
        began = (select(func.min(tables.runs.c.created_at)).where(
            tables.runs.c.client_id == tasks.c.client_id, tables.runs.c.tenant_id == tasks.c.tenant_id,
            tables.runs.c.run_id.in_(runs_of)).correlate(tasks)).scalar_subquery()
        query = (select(*tasks.c, began.label("started_at"), self.holds_place().label("holds_a_place")).where(
            *in_scope(tasks, uow.scope), or_(tasks.c.state.in_(["paused", "open"]), self.holds_place()),
            or_(tasks.c.owner_subject_id == actor.subject_id, tasks.c.members.contains([actor.subject_id])))
            .order_by(tasks.c.state.in_(["paused", "stopped", "done", "partial"]), began.nulls_last(), tasks.c.task_id))
        found = [dict(row) for row in (await uow.session.execute(query)).mappings() if rows.may_control(row, actor)]
        for row in found:
            row["can_resume"] = row["state"] == "paused" and not await self._resume_allowance_ended(uow, row)
        # A build's host-made improvement task never starts on its own (its critic's and rounds' claims activate it), so
        # an idle `open` one is not listed (its Resume did nothing and its Stop silently ended the build's improvement loop), nor
        # one paused for `limits` whose allowance has ended (nothing to offer). Every other one is listed: one that holds a place
        # (a claim, or left active with no run), so every task the cap counts is; and, review F1, every PAUSE, above all
        # the person's own, with its Resume: the model cannot resume a person's pause and claims need open or active, so a
        # hidden one would end the loop with nothing visible. Its id must be the one the host derives (`is_improvement_task`), so
        # a forged origin is listed as any other task.
        from agentogami.capabilities.tasks.mutations import LIMITS_PAUSE, PERSON_PAUSE
        from agentogami.hosts.improvement_task import is_improvement_task

        from agentogami.capabilities.tasks.workbench import is_workbench

        def idle(row):
            # RF-19: an open workbench is the designer's folder, not background work: it never starts a run, so nothing to stop.
            if not row["holds_a_place"] and row["state"] == "open" and is_workbench(row):
                return True
            # A build's host-made task (self-test or improvement) that the HOST paused (its
            # time window, its next claim reopens it) is the platform's plumbing, not the person's work; it is listed only while
            # it holds a place (it runs for them) or the person paused it (it waits for their Resume)
            if (not row["holds_a_place"] and host_build_task(row) and row["state"] == "paused"
                    and row["waiting_reason"] != PERSON_PAUSE):
                return True
            return not row["holds_a_place"] and is_improvement_task(row) and (row["state"] == "open" or (
                row["state"] == "paused" and row["waiting_reason"] == LIMITS_PAUSE and not row["can_resume"]))
        found = [row for row in found if not idle(row)]
        for row in found:
            row.pop("holds_a_place")
            # Which host-made task it is (the host's derived id, never the row's word alone), for its title in Studio's language
            row["kind"] = row["source_message"]["origin"].replace("-", "_") if host_build_task(row) else None
        return found

    async def _resume_allowance_ended(self, uow, task):
        """Whether the person's own Resume of this paused task would end in `TaskAllowanceEnded` (`allowance_ended`, person=True). An
        accounting refusal (a run still stopping, an unknown step, unreadable usage) is not an ended allowance: the Resume itself
        answers it in its own words, so it is not a reason to hide the button."""
        try:
            return await self.allowance_ended(uow, task, person=True)
        except (TaskAccountingActive, TaskUnresolvedWork, TaskAccountingUnavailable):
            return False

    async def capacity(self, uow, task, *, new_claim=False):
        await self._person_capacity(uow, task)
        occupied = (await uow.session.execute(select(starts.c.tenant_id, starts.c.task_id, starts.c.seq)
            .where(starts.c.client_id == uow.scope.client_id, self._occupied()))).all()
        # Lowering the limit never stops a task that already holds a place; it only refuses a claim that would add one.
        if len(occupied) + int(new_claim) > await self.runs_limit(uow):
            raise TaskCapacityFull("task deployment capacity is full")

    async def admission_capacity(self, uow, task, claim):
        """The check at the admission of `claim`, a claim that is already PENDING. A pending claim already holds its
        place (`_occupied` counts it), so admitting it adds none, and the deployment limit was checked when it was claimed. It is not
        asked again here: an operator who lowers the limit under the places already held (say 5 to 2 with 3 claims pending behind
        the out-of-credits back-off) must not strand those claims for good. The person's own cap still applies.

        The hard bound of the startup invariant (`claim_limit` - 1, `hard_runs`) applies by RANK: `claim` is admitted when the places
        AHEAD of it number fewer than `hard_runs`. Ahead of it are the occupants that are not pending (admitted claims whose run is
        live or unresolved) and the pending claims ordered before it by the `starts` table's own key, `(tenant_id, task_id, seq)`
        (the table has no creation time; the key is a total, stable order, not arrival order). So after a restart with a smaller
        `AGENTOGAMI_CLAIM_LIMIT` a pending backlog above the bound is admitted one claim at a time as places free (a backlog of pending
        claims alone never frees a place, so a bare count above the bound would admit none of them)."""
        await self._person_capacity(uow, task)
        if self.hard_runs is not None:
            rows = (await uow.session.execute(select(starts.c.tenant_id, starts.c.task_id, starts.c.seq, starts.c.status)
                .where(starts.c.client_id == uow.scope.client_id, self._occupied()))).all()
            mine = (task["tenant_id"], claim.task_id, claim.seq)
            ahead = sum(1 for tenant_id, task_id, seq, status in rows
                        if status != "pending" or (tenant_id, task_id, seq) < mine)
            if ahead >= self.hard_runs:
                raise TaskCapacityFull("task deployment capacity is full")

    async def _person_capacity(self, uow, task):
        principal = Principal.model_validate(task["principal"])
        # P115 (G3 runs 11-12): the place is held by live work, as Hermes' _tick_spawn_budget counts it and as brain-growth
        # 4.1 sizes the caps ("so a conversation always finds a slot"). `holds_place` is the rule (a claim of the task is
        # occupied, or it is in an active state with no run started yet); two finished sandbox tasks that stayed `active` once
        # filled the place for good.
        owner_tasks = {(row["tenant_id"], row["task_id"]) for row in await self.counted(uow, principal)}
        owner_tasks.add((task["tenant_id"], task["task_id"]))
        # G3 run 14: the person's own tasks (two brain sandbox tasks with an unknown call, rightly held) filled the cap,
        # and every case attempt of the build's self-test was refused, so the run was dead. A host-made build task (self-
        # test, improvement) is the build card's work, bounded by the card's cap, its run count, the evaluation's own
        # width and the deployment cap below: the person's cap does not refuse it. It still takes its place there,
        # so the person's own tasks are refused as before (brain-growth 4.1).
        if (len(owner_tasks) > self.config.max_active_tasks_per_principal
                and not host_build_task(task)):
            raise TaskPersonCapFull("task principal capacity is full")

    async def admission_guard(self, uow, run):
        # Descendants inherit the exact admitted root binding, never a session
        # label, link or caller-provided task ID. No additional run lock is taken.
        binding = (await uow.session.execute(select(starts).where(*in_scope(starts, uow.scope),
            starts.c.run_id == run.root_run_id, starts.c.status == "admitted"))).mappings().first()
        if binding is None:
            return
        await self.policy(uow)
        await self.lock(uow)
        root = await uow.runs.get(run.root_run_id)
        if (root.parent_run_id is not None or root.session_id != binding["session_id"]
                or root.principal.subject_id != run.principal.subject_id):
            raise GuardViolation("task root binding changed")
        task = await rows.owned_task(uow, binding["task_id"], root.principal)
        await self.current_actor(Principal.model_validate(task["principal"]), need=task_authority_scopes(task))
        if task["state"] not in {"active", "verifying"}:
            raise Cancelled()

    async def transition(self, uow, actor, task_id, expected_revision, state, reason):
        # The host's context lets the reserved pause reasons through (the model's own validation refuses them).
        args = SetTaskState.model_validate({"task": task_id, "expected_revision": expected_revision, "state": state, "reason": reason},
                                           context={"host": True})
        revision = await self.policy(uow)
        # This private human-control entry has no redeemed approval operation.
        # A configured approval ceiling must use the governed tool path instead.
        if "set_task_state" in revision.content.get("approvals", {}):
            raise TaskControlRefused("task control requires policy approval", kind="approval")
        if any(control.get("tool") == "set_task_state" and
               control.get("tenant_id") in (None, uow.scope.tenant_id)
               for control in revision.content.get("controls", ())):
            raise TaskControlRefused("task control is paused by policy", kind="paused")
        await self.lock(uow)
        task = await rows.owned_task(uow, task_id, actor, lock=True)
        await self.current_actor(actor)
        facts = {"task_id": task_id, "task": task, "person": True,   # the person's own control: a person's pause is theirs to undo
                 "rests_open": rests_open(task)}
        prepared = state_conditions(args, SimpleNamespace(_task_facts=facts))
        if prepared["changed"]:
            # This change moves the task's revision, so a pending claim written for the old one can never be admitted
            # (admission requires the claim's revision). Retire it here, in this unit, so no pause, resume or stop strands it.
            await self._retire_stale_claim(uow, actor, task, resuming=state in ACTIVE and task["state"] == "paused")
        await self.check_transition(uow, task, state, person=True)
        return task, prepared

    async def _retire_stale_claim(self, uow, actor, task, *, resuming):
        """Retire the task's pending, never-admitted claim, by the evidence rule of `TaskStarter.retire_pending`: no run request for its
        key and no run of its session beyond the ones the task knows (a lost acknowledgement never proves absence, I7). With such
        evidence nothing is retired: a Pause or Stop goes on, and a Resume is refused (kind `unconfirmed`)."""
        existing = await self.claims(uow, task["task_id"])
        if not existing or existing[-1]["status"] != "pending" or existing[-1]["run_id"] is not None:
            return
        pending = existing[-1]
        request = (await uow.session.execute(select(tables.run_requests.c.run_id).where(
            tables.run_requests.c.request_key == request_key_digest(pending["request_key"]),
            *in_scope(tables.run_requests, uow.scope)).limit(1))).first()
        known = {row["run_id"] for row in existing if row["status"] == "admitted" and row["seq"] < pending["seq"]}
        session_runs = set((await uow.session.execute(select(tables.runs.c.run_id).where(
            tables.runs.c.session_id == pending["session_id"], *in_scope(tables.runs, uow.scope)))).scalars())
        if request is not None or not session_runs <= known:
            if resuming:
                raise TaskControlRefused("task claim has admission evidence; reconcile instead", kind="unconfirmed")
            return
        await rows.retire_claim(uow, SimpleNamespace(**pending), actor, self.clock())

    async def allowance_ended(self, uow, task, *, person=False):
        """The one allowance rule of a Resume: the task's spend, its runs or its time are used up. `check_transition` raises
        `TaskAllowanceEnded` on it, and the list (`holding`) asks it to tell the person whether Resume can work, so the two cannot
        disagree. Read-only and unlocked (`lock=False`): the caller holds the task admission barrier, or only reads.

        For the person's own Resume, a run the pause cut mid model call leaves its MODEL hold unsettled; it counts as
        spent at its bound (the evaluation's P25 rule) instead of refusing the resume for good. the governed tool path (the
        brain's `set_task_state`) counts a model hold only when the gateway recorded it as final (`attempt.unsettled`); one with no
        such record may still settle above its bound, and refuses. The accounting refusals (`TaskAccountingActive` and the others)
        are the caller's."""
        # Time and runs first: they need no usage proof, so a task past its deadline or out of runs reads as ended even while a step of
        # its tree is still unsettled (the accounting refusals below would otherwise offer a Resume that can never work).
        # (2), round-10 review: a build's host-made improvement task has no time of its own to use up: its window is renewed at
        # each claim (`improvement_task.renew_improvement_window`), so its frozen deadline ends nothing; its runs and spend still do.
        if not rests_open(task) and self.clock() >= RunScope.model_validate(task["scope_snapshot"]).deadline:
            return True
        claims = await self.claims(uow, task["task_id"])
        if sum(row["status"] != "retired" for row in claims) >= task["max_runs"]:
            return True
        spent = await quiescent_usage(uow, claims, lock=False, held_ok=True, model_holds_only=True, final_only=not person)
        return bool(spent >= task["spend_limit"])

    async def check_transition(self, uow, task, state, *, person=False):
        if state in ACTIVE and task["state"] not in ACTIVE:
            if await self.allowance_ended(uow, task, person=person):
                raise TaskAllowanceEnded("task total allowance ended")
            await self.current_actor(Principal.model_validate(task["principal"]), need=task_authority_scopes(task))
            await self.capacity(uow, task)
