"""04.41 / brain-growth 4.1; design 8.1: task tools over the SQL-free store.

Ported from hermes-agent@0a374d167 hermes_cli/kanban_db.py:create_task with changes:
one scoped transaction for task/todos/link; immutable user objective; Postgres
unique keys replace Hermes's acknowledged check-before-transaction duplicate race.
reference@bc909070 stored_content_service.py:get_owned: all owner predicates apply.
"""
import hashlib
import json
from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, Field, model_validator
from agentogami.contracts import ApprovalNever, ApprovalWhen, CapabilityParts, EffectClass, GuardViolation, ToolBinding, ToolOutcome, ToolSpec
from agentogami.kernel.state.advisory import LockBusy
from agentogami.capabilities.tasks.fixture import TaskLostResponseFixture
from .execution_scope import TaskExecutionScope


# Reuse contracts._thaw's frozen-JSON conversion without a private contract import.
def plain(value):
    if isinstance(value, Mapping):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return value


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class TaskRefused(GuardViolation):
    """B2-03: a task or file call refused for a rule the model can act on. Dispatch shows the model its
    `model_reason` (kernel/dispatch/capability.py:_named_reason) in place of "This call could not be authorized."; the
    reason says what to do next and holds nothing the model did not send or read."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.model_reason = reason


class TaskMoved(TaskRefused):
    """The task's revision is not the one the caller sent: a person's Stop/Pause answers it as a conflict, the model
    is told to read the task again. Same text and refusal as before; the class lets the HTTP route tell it from other refusals
    without reading the message."""


class TaskTransitionRefused(TaskRefused):
    """The state machine has no such step: `current` cannot become `target`. A stopped, done or partial task is final."""

    def __init__(self, reason: str, *, current: str, target: str) -> None:
        super().__init__(reason)
        self.current, self.target = current, target


class TaskLimits(Input):
    spend: int = Field(ge=0, description="Most this task may spend, in micro-USD of the budget currency (1,000,000 = 1 USD).")
    max_runs: int = Field(ge=1, description="Most runs this task may use before it must stop.")


class CreateTask(Input):
    objective: str = Field(min_length=1, description="The client's request, copied word for word from their message in this run.")
    constraints: list[str] = Field(description="Limits the work must respect, in your words (may be empty).")
    done_criteria: list[str] = Field(description="Checkable statements that must be true for the work to count as done.")
    limits: TaskLimits = Field(description="The task's own allowance: spend and number of runs.")
    scope: list[str] | None = Field(default=None, description="Tool names the task may use; leave out for this run's tools.")
    repository: str | None = None
    base_revision: str | None = None
    auto_resume: bool = Field(default=False, description="Continue by itself after a stop; needs the client's approval and resume_cap.")
    resume_cap: int = Field(default=0, ge=0, description="Most automatic continuations; positive exactly when auto_resume is true.")
    execution_scope: TaskExecutionScope | None = Field(default=None, description="To run code in the sandbox; the client approves it.")

    @model_validator(mode="after")
    def resume_limits(self):
        if self.auto_resume != (self.resume_cap > 0):
            raise ValueError("auto_resume requires a positive resume cap; otherwise it is zero")
        return self


class TaskRef(Input):
    task: str = Field(min_length=1, description="The task id create_task returned.")


class AttachTask(TaskRef):
    # The model cannot read its conversation's id, so the host fills it from the run when it is left out
    session: str | None = Field(default=None, min_length=1, description="Omit: this conversation. Others are refused.")


class ListTasks(Input):
    limit: int = Field(default=25, ge=1, le=100, description="Page size.")  # NET-NEW default; bounded first page, store ceiling100.


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                                     allow_nan=False).encode()).hexdigest()


def needs_approval(prepared):
    return prepared.preconditions["requires_approval"] is True


class ObjectiveRefused(GuardViolation):
    """create_task's objective is not a passage of the client's typed message. Dispatch shows the model its `model_reason`
    (kernel/dispatch/capability.py:_named_reason) in place of "This call could not be authorized." (G3 run 5 F4: the
    brain paraphrased the request twice and could not tell why it was refused)."""
    model_reason = ("create_task refused: the objective must be copied word for word from the client's message in this "
                    "run (not reworded, and not text from an attached file). Copy the sentence that asks for the work "
                    "into objective and put your own plan in constraints and done_criteria; if the client has not asked "
                    "for this work, propose the work to the client in your reply and wait for them to ask.")


def create_conditions(args, context):
    facts = getattr(context, "_task_facts", None)
    if facts is None or not args.objective.strip() or args.objective not in facts["input"]:
        raise ObjectiveRefused("task objective requires its verbatim authenticated user source")
    tools = facts["scope"]["allowed_tools"] if args.scope is None else args.scope
    forbidden = set(facts["execute_tools"]) - ({"run_in_sandbox", "run_code", "install_packages", "test_scaffold"} if args.execution_scope is not None else set())
    if args.scope is None:
        tools = sorted(set(tools) - forbidden)
    if not set(tools) <= set(facts["scope"]["allowed_tools"]) or set(tools) & forbidden:
        raise GuardViolation("task scope cannot widen or authorize execution")
    snapshot = json.loads(json.dumps(facts["scope"]))
    snapshot["allowed_tools"] = sorted(set(tools))
    if args.execution_scope is not None and args.execution_scope.goal != args.objective:
        raise GuardViolation("execution scope must bind the task objective")
    return {"source_message": facts["source_message"], "source_hash": facts["source_hash"],
            "scope_snapshot": snapshot, "remaining": facts["remaining"],
            "requires_client_staff": args.execution_scope is not None,
            "requires_approval": args.execution_scope is not None or args.auto_resume or args.limits.spend > facts["remaining"]["spend"]
                                  or args.limits.max_runs > 1}


def make_tools(store, *, idempotency_window_s):
    if store is None:
        raise ValueError("tasks require the trusted scoped namespace store")

    def resource(args, context):
        return "tasks:principal:" + store.current.principal.subject_id

    async def create_transaction(action, context, current):
        args = CreateTask.model_validate(action.prepared.model_dump(mode="json")["args"])
        facts = action.prepared.model_dump(mode="json")["preconditions"]
        # Dispatch's default domain key is the governed logical request op_id,
        # stable across restart; neither model arguments nor worker generation choose it.
        key = action.prepared.op_id
        task_id = "task_" + fingerprint([current.principal.client_id, current.principal.tenant_id, key])
        digest = fingerprint({"args": args.model_dump(mode="json"), "source": facts["source_message"],
                              "scope": facts["scope_snapshot"]})
        async with store.transaction() as tx:
            existing = await tx.get("tasks", task_id)
            if existing is not None:
                if existing["fingerprint"] != digest:
                    raise GuardViolation("task request key was reused with changed content")
                return ToolOutcome.success(model_result={"task_id": task_id}, receipt={"task_id": task_id})
            await tx.insert("tasks", {"task_id": task_id, "principal": current.principal.model_dump(mode="json"),
                "members": [], "repository": args.repository, "base_revision": args.base_revision,
                "objective": args.objective, "source_message": facts["source_message"],
                "constraints": args.constraints, "done_criteria": args.done_criteria, "state": "open", "waiting_reason": None,
                "scope_snapshot": facts["scope_snapshot"], "spend_limit": args.limits.spend, "max_runs": args.limits.max_runs,
                "auto_resume": args.auto_resume, "resume_cap": args.resume_cap, "task_session_id": "task_session_" + task_id,
                "creation_key": key, "fingerprint": digest,
                "execution_scope_operation": action.prepared.op_id if args.execution_scope is not None else None})
            await tx.insert("todos", {"task_id": task_id, "items": []})
            await tx.insert("links", {"link_id": fingerprint([task_id, "conversation", current.session_id]),
                "task_id": task_id, "kind": "conversation", "target": current.session_id})
        return ToolOutcome.success(model_result={"task_id": task_id}, receipt={"task_id": task_id})

    async def create(action, context):
        """Start a durable task for work of several steps or runs, only when the client asked for that work: objective is
        copied word for word from their message; constraints and done_criteria are yours. limits.spend is in micro-USD
        (1,000,000 = 1 USD). The client approves a task that runs code, continues by itself or asks for more than the run's
        remaining allowance. Returns task_id."""
        try:
            return await create_transaction(action, context, store.current)
        except LockBusy as refused:
            # A bounded lock wait ran out inside the namespace transaction, before COMMIT: nothing was written (reference
            # run 9), so a retryable no-effect failure, never an uncertain write (design 7.6).
            return ToolOutcome.no_effect_failure(model_result=str(refused))
        except GuardViolation:
            # The namespace exits its transaction before this handler runs.
            # Its guard failures precede COMMIT; unknown COMMIT/response loss
            # raises a different error and retains ordinary governed recovery.
            return ToolOutcome.no_effect_failure(model_result="Task authorization or remaining allowance changed; propose again.")

    async def attach_transaction(action, context, current):
        args = AttachTask.model_validate(action.prepared.model_dump(mode="json")["args"])
        if args.session is None:
            args = args.model_copy(update={"session": current.session_id})   # The run's own conversation, never the model's
        if args.session != current.session_id:
            return ToolOutcome.no_effect_failure(model_result="conversation is not the caller's")
        async with store.transaction() as tx:
            task = await tx.get("tasks", args.task)
            if task is None:
                return ToolOutcome.no_effect_failure(model_result="task not found")
            from .workbench import is_workbench, lifecycle_refusal
            if is_workbench(plain(task)):
                # RF-19 review I1/I2: only the host links a conversation to a workbench, after it proved that conversation is
                # a design conversation of the workbench's own workspace (hosts/workbench.py).
                return ToolOutcome.no_effect_failure(model_result=lifecycle_refusal("attach_task"))
            key = fingerprint([args.task, "conversation", args.session])
            if await tx.get("links", key) is None:
                await tx.insert("links", {"link_id": key, "task_id": args.task, "kind": "conversation", "target": args.session})
        return ToolOutcome.success(model_result={"task_id": args.task}, receipt={"task_id": args.task})

    async def attach(action, context):
        """Link this conversation to a task that already exists, so it can read and update it. Leave session out
        (create_task links its own conversation)."""
        try:
            return await attach_transaction(action, context, store.current)
        except LockBusy as refused:
            # A bounded lock wait ran out inside the namespace transaction, before COMMIT: nothing was written (reference
            # run 9), so a retryable no-effect failure, never an uncertain write (design 7.6).
            return ToolOutcome.no_effect_failure(model_result=str(refused))
        except GuardViolation:
            return ToolOutcome.no_effect_failure(model_result="Task authorization changed; propose again.")

    async def read(action, context):
        """Read one task: objective, constraints, done criteria, state, revision, limits and spend. Read it before any
        revise_task or set_task_state, which need its current revision."""
        async with store.transaction() as tx:
            row = await tx.get("tasks", action.prepared.args["task"])
            return ToolOutcome.success(model_result=plain(row))

    async def list_tasks(action, context):
        """List your tasks (a page of up to limit, newest first), each with its id, state and revision. Use it to find a
        task id you no longer have."""
        async with store.transaction() as tx:
            rows = await tx.list("tasks", equal={}, limit=action.prepared.args.get("limit", 25))
            return ToolOutcome.success(model_result=plain(rows))

    create_spec = ToolSpec(name="create_task", version="1", effect=EffectClass.WRITE_IDEMPOTENT,
        scopes={"tasks.write"}, input_model=CreateTask, approval=ApprovalWhen(predicate=needs_approval),
        resolve_resource=resource, resolve_preconditions=create_conditions, idempotency_window_s=idempotency_window_s)
    attach_spec = ToolSpec(name="attach_task", version="1", effect=EffectClass.WRITE_IDEMPOTENT,
        scopes={"tasks.write"}, input_model=AttachTask, approval=ApprovalNever(),
        resolve_resource=lambda args, ctx: "tasks:task:" + args.task,
        domain_key=lambda args: fingerprint([args.task, args.session]), idempotency_window_s=idempotency_window_s)
    return CapabilityParts(tools=(ToolBinding(spec=create_spec, fn=create,
            fixtures=(TaskLostResponseFixture(create_spec, create, store),)),
        ToolBinding(spec=attach_spec, fn=attach, fixtures=(TaskLostResponseFixture(attach_spec, attach, store),)),
        ToolBinding(spec=ToolSpec(name="read_task", version="1", effect=EffectClass.READ, scopes={"tasks.read"},
                                 input_model=TaskRef, approval=ApprovalNever()), fn=read),
        ToolBinding(spec=ToolSpec(name="list_tasks", version="1", effect=EffectClass.READ, scopes={"tasks.read"},
                                 input_model=ListTasks, approval=ApprovalNever()), fn=list_tasks)))
