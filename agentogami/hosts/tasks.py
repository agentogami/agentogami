"""04.41 trusted task preparation and mutation guard (brain-growth4.1).

No database, history or authority object reaches capability callbacks. Facts are
detached; the operation digest binds them, and this guard verifies them again in
the store's transaction. Lock order: run, policy, root budget, capability roots.
"""
import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from copy import deepcopy

from sqlalchemy import or_, select
from agentogami.contracts import (Allow, ApprovalStatus, Ask, BudgetScopeKey, BudgetScopeKind, EffectClass,
    GuardViolation, OperationStatus, PolicySpec, PrincipalKind, RunFence, RunScope)
from agentogami.hosts.task_schema import task_tables, tasks, todos, links, mutation_receipts
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.dispatch.frontier import check_frontier
from agentogami.kernel.dispatch.replay import stored_action
from agentogami.kernel.dispatch.tool_context import ClientToolContext
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.consume import PolicyRefusal, current_requester
from agentogami.kernel.policy.evaluation import _evaluate
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.policy.session_grants import _validate_current, human_session
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import ApprovalRepository, OperationRepository, in_scope
from agentogami.kernel.budget.scopes import RUN_PERIOD


@dataclass(frozen=True)
class _TaskContext(ClientToolContext):
    _task_facts: object


class TaskPreflight:
    def __init__(self, *, units, budget, fence, authority, clock=None, controls=None, file_preflight=None,
                 blobs=None):
        self.units, self.budget, self.fence, self.authority = units, budget, fence, authority
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.controls = controls
        self.file_preflight = file_preflight
        # S4b: the task artifact guard whose written blobs this mutation fence publishes (one unit with
        # the files row); None keeps the bytes-first path.
        self.blobs = blobs
        from agentogami.hosts.task_execution import TaskExecutionAuthority
        self.execution = TaskExecutionAuthority(units=units, authority=authority, clock=self.clock)
        if controls is not None:
            controls.execution_scope = self.execution
        if file_preflight is not None and getattr(file_preflight, "authority", None) is None:
            file_preflight.authority = authority   # RF-19 review I5: the workbench's staff check on ws_write/ws_edit

    async def task_brief(self, deps, *, artifacts=None):
        """04.44: the request tail's private, scoped read; never a capability port."""
        from agentogami.hosts.task_context import read_task_brief
        return await read_task_brief(self.units, deps, artifacts=artifacts)

    async def _workbench(self, uow, run, tool, args):
        """RF-19: the first workbench tool call of a designer conversation that names its workbench makes it (or links this
        conversation to it), in this preparation's own unit, before the ordinary checks read it (hosts/workbench.py)."""
        from agentogami.capabilities.tasks.workbench import TOOLS
        # Test_scaffold too (a pure tool's tests); not one of the workbench's stored TOOLS, which an older row keeps
        if (tool in TOOLS or tool == "test_scaffold") and isinstance(args, dict):
            from agentogami.hosts.workbench import ensure_workbench
            await ensure_workbench(uow, run, args.get("task"), authority=self.authority, tool=tool)

    def prepared_key(self, identity, prepared, tool):
        if tool.name in {"ws_write", "ws_edit"}:
            from agentogami.capabilities.tasks.adapter import fingerprint, plain
            facts=plain(prepared.preconditions)
            if "files" in facts:   # A write of several files is keyed by every file of it, in the order sent
                return fingerprint([identity.principal.client_id,identity.principal.tenant_id,tool.name,facts["task_id"],
                    [[entry["path"],entry["base"],entry["result_sha256"]] for entry in facts["files"]]])
            return fingerprint([identity.principal.client_id,identity.principal.tenant_id,
                tool.name,facts["task_id"],facts["path"],facts["base"],facts["result_sha256"]])
        if tool.name != "todo_write":
            return None
        from agentogami.capabilities.tasks.adapter import fingerprint, plain
        facts = plain(prepared.preconditions)
        return fingerprint([identity.principal.client_id, identity.principal.tenant_id,
            tool.name, facts["task_id"], facts["base_revision"], fingerprint(facts["result"])])

    async def revision_source(self, uow, run, task, source):
        original = await uow.runs.get(source["run_id"])
        if (run.principal.kind is not PrincipalKind.USER or original.principal.subject_id != run.principal.subject_id
                or original.principal.kind is not PrincipalKind.USER or original.parent_run_id is not None):
            raise GuardViolation("task source is not the caller's authenticated user history")
        if original.session_id != run.session_id:
            linked = set((await uow.session.execute(select(links.c.target).where(*in_scope(links, uow.scope),
                links.c.task_id == task["task_id"], links.c.kind == "conversation",
                links.c.target.in_((original.session_id, run.session_id))))).scalars())
            linked.add(task["task_session_id"])
            if not {original.session_id, run.session_id} <= linked:
                raise GuardViolation("task source session is not linked to this task")
        # Historical authorship comes from the immutable admission event. Ending
        # a session/grant does not turn its real user input into synthetic text.
        events = tables.outbox_events
        origins = (await uow.session.execute(select(events.c.payload).where(*in_scope(events, uow.scope),
            events.c.run_id == original.run_id, events.c.session_id == original.session_id,
            events.c.type == "run.admitted"))).scalars().all()
        messages = tables.messages
        row = (await uow.session.execute(select(messages.c.idx, messages.c.payload).where(
            *in_scope(messages, uow.scope), messages.c.run_id == original.run_id
        ).order_by(messages.c.idx).limit(1))).mappings().first()
        if (len(origins) != 1 or origins[0].get("origin") != "authenticated_human" or row is None
                or row["idx"] != source["idx"] or row["payload"].get("kind") != "request"):
            raise GuardViolation("task source lacks authenticated stored provenance")
        parts = row["payload"].get("parts", [])
        if source["part"] >= len(parts):
            raise GuardViolation("task source user part is unavailable")
        part = parts[source["part"]]
        if part.get("part_kind") != "user-prompt" or not await self.is_prompt_content(uow, original, part.get("content")):
            raise GuardViolation("task source is not its actual user prompt")
        return {"source_message": source, "source_hash": hashlib.sha256(original.input.encode()).hexdigest()}

    async def is_prompt_content(self, uow, run, content):
        """The persisted user-prompt part is the run's typed input, or, for a run admitted with attachments, the typed input
        followed by the block the runtime rendered from them (lifecycle.py: `run.input + "\\n\\n" + rendered`), so a turn where the
        client hands over a file can still make a task (G3 run 5 F4). Only the typed input is ever the task's source words:
        callers still compare the objective with `run.input`, never with the attachment text."""
        if content == run.input:
            return True
        events = tables.outbox_events
        admitted = (await uow.session.execute(select(events.c.payload).where(*in_scope(events, uow.scope),
            events.c.run_id == run.run_id, events.c.session_id == run.session_id,
            events.c.type == "run.admitted"))).scalars().all()
        return (len(admitted) == 1 and bool(admitted[0].get("attachment_refs")) and isinstance(content, str)
                and content.startswith(run.input + "\n\n"))

    async def facts(self, uow, run, registry):
        if not await human_session(uow, run):
            raise GuardViolation("tasks require authenticated user input")
        messages = tables.messages
        row = (await uow.session.execute(select(messages.c.idx, messages.c.payload).where(
            messages.c.run_id == run.run_id, *in_scope(messages, uow.scope)
        ).order_by(messages.c.idx).limit(1))).mappings().first()
        if row is None or row["payload"].get("kind") != "request":
            raise GuardViolation("task source is not a persisted user request")
        # Runtime checkpoints the genuine initial prompt before the first model
        # request. Do not search later user-shaped synthetic context or tool text.
        candidates = [(i, part) for i, part in enumerate(row["payload"].get("parts", []))
                      if part.get("part_kind") == "user-prompt" and await self.is_prompt_content(uow, run, part.get("content"))]
        if len(candidates) != 1:
            raise GuardViolation("task source does not match authenticated input")
        left = await self.budget.remaining(uow, run.run_id)
        denied = [name for name in run.scope.allowed_tools
                  if registry.resolve(name) is None or registry.resolve(name).effect is EffectClass.EXECUTE]
        return {"input": run.input,
            "source_message": {"run_id": run.run_id, "idx": row["idx"], "part": candidates[0][0]},
            "source_hash": hashlib.sha256(run.input.encode()).hexdigest(),
            "scope": run.scope.model_dump(mode="json"), "execute_tools": denied,
            "remaining": {"spend": left.cost_left.amount, "model_requests": left.model_requests_left,
                          "tool_calls": left.tool_calls_left}}

    async def mutation_facts(self, uow, run, args, registry, *, tool="revise_task", locked=False):
        stmt = select(tasks).where(*in_scope(tasks, uow.scope), tasks.c.task_id == args["task"],
            or_(tasks.c.owner_subject_id == run.principal.subject_id,
                tasks.c.members.contains([run.principal.subject_id])))
        if locked:
            stmt = stmt.with_for_update()
        task = (await uow.session.execute(stmt)).mappings().first()
        if task is None:
            raise GuardViolation("task not found")
        from agentogami.capabilities.tasks.workbench import refuse_lifecycle
        refuse_lifecycle(dict(task), tool)   # RF-19 review I1: the platform keeps the workbench open (named refusal)
        facts = {"task_id": task["task_id"], "task": dict(task)}
        if tool == "set_task_state":
            from agentogami.hosts.task_controls import rests_open
            facts["rests_open"] = rests_open(dict(task))   # round 11 (capabilities/tasks/mutations.state_conditions)
            return facts
        if tool == "todo_write":
            stmt = select(todos).where(*in_scope(todos, uow.scope), todos.c.task_id == args["task"])
            if locked:
                stmt = stmt.with_for_update()
            current = (await uow.session.execute(stmt)).mappings().one()
            facts["todos"] = {"todos": current["items"], "revision": current["revision"]}
            return facts
        facts.update(await self.revision_source(uow, run, task, args["source_message"]))
        return facts

    async def prepare(self, identity, spec, context, registry, args=None):
        if spec.name in {"run_in_sandbox", "run_code", "install_packages", "test_scaffold"}:
            async with self.units(scope_of(identity.principal)) as uow:
                run = await uow.runs.get(identity.run_id)
                await self._workbench(uow, run, spec.name, args)
                facts = await self.execution.facts(uow, run, args)
                await self.execution.room(uow, facts, spec.name)   # RF-19: the workbench folder cap, at preparation
            return _TaskContext(context.deps, facts)
        if spec.name == "set_auto_resume":
            from agentogami.hosts.task_resume_policy import TaskResumePolicy
            return await TaskResumePolicy(self.units, authority=self.authority, clock=self.clock).prepare(
                identity, context, args)
        if spec.name not in {"create_task", "revise_task", "todo_write", "set_task_state", "ws_write", "ws_edit"}:
            return context
        async with self.units(scope_of(identity.principal)) as uow:
            run = await uow.runs.get(identity.run_id)
            if (run.principal != identity.principal or run.session_id != identity.session_id
                    or run.generation != identity.generation):
                raise GuardViolation("task preparation identity changed")
            if spec.name in {"ws_write", "ws_edit"}:
                if self.file_preflight is None:
                    raise GuardViolation("workspace preparation unavailable")
                if isinstance(args, dict) and args.get("task") is None:
                    # A call that leaves `task` out runs on this conversation's task (its workbench, or its one open
                    # task), resolved here from trusted state; the facts name it and the operation's digest binds it
                    from agentogami.hosts.task_files import conversation_task
                    args = {**args, "task": await conversation_task(uow, run)}
                await self._workbench(uow, run, spec.name, args)
                facts=await self.file_preflight.prepare(uow,run,args,spec.name)
            else:
                facts = (await self.facts(uow, run, registry) if spec.name == "create_task" else
                         await self.mutation_facts(uow, run, args, registry, tool=spec.name))
        return _TaskContext(context.deps, deepcopy(facts))

    def mutation_fence(self, registry, defaults):
        async def fence(uow, run_fence):
            run = await self.fence(uow, run_fence)
            authority, call = namespace_context()
            action = authorized_action()
            if (authority is None or call is None or action is None or authority.capability != "tasks"
                    or action.prepared.call_key[0] != run.run_id or action.generation != run.generation):
                raise GuardViolation("task mutation lacks current dispatch authority")
            tool = registry.resolve(action.prepared.tool)
            if tool is None:
                raise GuardViolation("task declaration unavailable")
            operation = await OperationRepository(uow.session, uow.scope).by_call(*action.prepared.call_key)
            if (operation is None or operation.status is not OperationStatus.ADMITTED
                    or operation.generation != run.generation or operation.idempotency_key != action.idempotency_key
                    or operation.approval_id != action.approval_id or operation.grant_id != action.grant_id):
                raise GuardViolation("task mutation differs from committed admission")
            prepared = stored_action(operation, authority.deps.identity, tool, action.prepared.call_key[1],
                                     action.prepared.model_dump(mode="json")["args"])
            if prepared != action.prepared:
                raise GuardViolation("task preparation differs from its committed operation")
            await check_frontier(uow, run.principal, prepared, tool)
            try:
                requester = await current_requester(self.authority, run.principal, tool)
            except PolicyRefusal:
                raise GuardViolation("task requester is no longer authorized") from None
            revision = await current_revision(uow)
            if revision is None:
                raise GuardViolation("task policy unavailable")
            decision = _evaluate(authority.deps.identity.model_copy(update={"principal": requester.principal,
                "policy_revision": revision.revision}), prepared, scope=run.scope, tool=tool,
                policy=PolicySpec.model_validate(revision.content), conditional_default=defaults.get(tool.name))
            if not isinstance(decision, (Allow, Ask)):
                raise GuardViolation("task policy refused mutation")
            if operation.grant_id is not None:
                grant, reason = await _validate_current(uow, run, tool, revision, self.authority,
                    decision if isinstance(decision, Ask) else None, expected_id=operation.grant_id)
                if grant is None or reason is not None:
                    raise GuardViolation("task session approval is no longer valid")
            if tool.name == "set_task_state":
                if self.controls is None:
                    raise GuardViolation("task controls are unavailable")
                await self.controls.lock(uow)
            if tool.name in {"create_task", "revise_task", "todo_write", "set_task_state", "set_auto_resume"}:
                key = BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key=run.root_run_id, period=RUN_PERIOD)
                if await self.budget._locked_row(uow, key, run) is None:
                    raise GuardViolation("task root budget unavailable")
            if tool.name == "set_auto_resume":
                from agentogami.hosts.task_resume_policy import TaskResumePolicy
                await TaskResumePolicy(self.units, authority=self.authority, clock=self.clock).fence_validate(
                    uow, run, prepared, operation)
            if tool.name in {"revise_task", "todo_write", "set_task_state"}:
                from agentogami.capabilities.tasks.mutations import (ReviseTask, receipt_id,
                    receipt_fingerprint, revise_conditions, TodoWrite, todo_conditions, SetTaskState, state_conditions)
                args = prepared.model_dump(mode="json")["args"]
                facts = await self.mutation_facts(uow, run, args, registry, tool=tool.name, locked=True)
                saved = (await uow.session.execute(select(mutation_receipts).where(
                    *in_scope(mutation_receipts, uow.scope), mutation_receipts.c.receipt_id ==
                    receipt_id(args["task"], tool.name, action.idempotency_key)))).mappings().first()
                if saved is not None:
                    if (saved["task_id"] != args["task"] or saved["tool"] != tool.name
                            or saved["mutation_key"] != action.idempotency_key
                            or saved["fingerprint"] != receipt_fingerprint(prepared)):
                        raise GuardViolation("task mutation receipt binding changed")
                else:
                    model, conditions = {"todo_write": (TodoWrite, todo_conditions),
                        "revise_task": (ReviseTask, revise_conditions), "set_task_state": (SetTaskState, state_conditions)}[tool.name]
                    if conditions(model.model_validate(args), _TaskContext(None, facts)) != prepared.model_dump(mode="json")["preconditions"]:
                        raise GuardViolation("task revision or user source changed")
                    if tool.name == "set_task_state":
                        await self.controls.check_transition(uow, facts["task"], args["state"])
            if tool.name == "create_task":
                facts = await self.facts(uow, run, registry)
                args = prepared.model_dump(mode="json")["args"]
                captured = prepared.model_dump(mode="json")["preconditions"]
                snapshot = RunScope.model_validate(captured["scope_snapshot"])
                if (captured["source_message"] != facts["source_message"] or captured["source_hash"] != facts["source_hash"]
                        or not args["objective"].strip() or args["objective"] not in facts["input"]
                        or snapshot.allowed_tools & (set(facts["execute_tools"]) -
                            ({"run_in_sandbox", "run_code", "install_packages", "test_scaffold"} if args.get("execution_scope") is not None else set()))):
                    raise GuardViolation("task user source or execution scope changed")
                run.scope.narrow(tools=snapshot.allowed_tools, limits=snapshot.limits,
                                 depth=snapshot.depth, deadline=snapshot.deadline)
                exact = args.get("execution_scope") is not None or args.get("auto_resume", False) or args["limits"]["spend"] > facts["remaining"]["spend"] or args["limits"]["max_runs"] > 1
                if exact and (operation.approval_id is None or operation.grant_id is not None):
                    raise GuardViolation("task remaining allowance changed; propose again for exact approval")
            if operation.approval_id is not None:
                approval = await ApprovalRepository(uow.session, uow.scope).get(operation.approval_id)
                reviewer = await self.authority.current(run.client_id, run.tenant_id, approval.decided_by)
                if (approval.status is not ApprovalStatus.CONSUMED or approval.op_id != operation.op_id
                        or prepared.preconditions.get("requires_client_staff") is True and (reviewer is None or reviewer.client_staff is not True)
                        or approval.digest != operation.digest or approval.tool_version != tool.version
                        or approval.requested_by != run.principal.subject_id
                        or reviewer is None or reviewer.principal.kind is not PrincipalKind.USER
                        or (reviewer.principal.client_id, reviewer.principal.tenant_id, reviewer.principal.subject_id)
                           != (run.client_id, run.tenant_id, approval.decided_by)
                        or not (reviewer.roles & approval.reviewers.roles)
                        or (approval.reviewers.not_requester and approval.decided_by == approval.requested_by)
                        or (isinstance(decision, Ask) and approval.reviewers != decision.reviewers)):
                    raise GuardViolation("task approval is no longer valid")
            elif isinstance(decision, Ask) and operation.grant_id is None:
                raise GuardViolation("task mutation requires approval")

            if tool.name in {"ws_write", "ws_edit"}:
                if self.file_preflight is None:
                    raise GuardViolation("workspace preparation unavailable")
                await self.file_preflight.check(uow,run,prepared,action.idempotency_key)

            async def live():
                now = self.clock()
                active = run.active_time_s + (0 if run.active_since is None else (now-run.active_since).total_seconds())
                if (authority.cancelled() or authority.deps.stop.is_set() or not authority.active or not call.active
                        or run.cancel_requested or run.lease_expires_at is None or now >= run.lease_expires_at
                        or now >= run.deadline or active >= run.scope.limits.active_time_s):
                    raise GuardViolation("task mutation is no longer live")
            await live()
            uow.before_commit(live)
            return run
        return fence if self.blobs is None else self.blobs.publishing(fence)
