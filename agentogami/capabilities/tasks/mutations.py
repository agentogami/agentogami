"""04.43 / brain-growth4.1 / design8.1,8.3: SQL-free task mutation callbacks.

Hermes@0a374d167 kanban_db.py:_claim_and_open_run supplies the conditional
update precaution; NamespaceStore owns our scoped CAS and transaction. Trusted
host preparation supplies detached snapshots; model arguments grant no facts.
"""
from copy import deepcopy
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator

from agentogami.contracts import ApprovalNever, ApprovalWhen, EffectClass, GuardViolation, ToolBinding, ToolOutcome, ToolSpec
from agentogami.kernel.state.advisory import LockBusy
from agentogami.capabilities.tasks.fixture import TaskLostResponseFixture
from .adapter import Input, TaskMoved, TaskRef, TaskRefused, TaskTransitionRefused, fingerprint, plain, needs_approval
from .execution_scope import TaskExecutionScope
from .todo_state import TODO_SCHEMA, apply_todos


class SourceMessage(Input):
    run_id: str = Field(min_length=1)
    idx: int = Field(ge=0)
    part: int = Field(ge=0)


class ReviseTask(TaskRef):
    expected_revision: int = Field(ge=0, description="The revision read_task showed; a moved task is refused.")
    constraints: list[str] | None = Field(default=None, description="The full new list of constraints; leave out to keep them.")
    done_criteria: list[str] | None = Field(default=None, description="The full new list of done criteria; leave out to keep them.")
    reason: str = Field(min_length=1, description="Why the client's new message changes the task.")
    source_message: SourceMessage = Field(description="The client's message that asks for the change: its run_id, idx and part.")
    execution_scope: TaskExecutionScope | None = Field(default=None, description="New sandbox scope; the client approves it.")
    clear_execution_scope: bool = Field(default=False, description="Remove the sandbox scope (not together with execution_scope).")

    @model_validator(mode="after")
    def change_supplied(self):
        if self.execution_scope is not None and self.clear_execution_scope:
            raise ValueError("scope cannot be set and cleared together")
        if not self.reason.strip() or (self.constraints is None and self.done_criteria is None
                                      and self.execution_scope is None and not self.clear_execution_scope):
            raise ValueError("revision requires a nonblank reason and constraints or done criteria")
        return self


class TodoItem(BaseModel):
    # Hermes's item schema allows additional properties; normalization retains
    # only its documented fields, without changing the model's submitted args.
    model_config = ConfigDict(extra="allow", frozen=True, strict=True)
    id: str
    content: str
    status: Literal["pending", "in_progress", "completed", "cancelled"]
    parent: str | None = None


class TodoWrite(TaskRef):
    todos: list[TodoItem] | None = None
    merge: bool = False

    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        # D101: the Hermes schema stays exact apart from our required task ref.
        schema = deepcopy(TODO_SCHEMA["parameters"])
        schema["properties"] = {"task": {"type": "string", "minLength": 1}, **schema["properties"]}
        schema["required"] = ["task"]
        return schema


# The pause reasons only the host writes. `PERSON_PAUSE` records that the signed-in person paused the task (Studio's Pause);
# `LIMITS_PAUSE` that the host paused it because its allowance ended (`TaskStarter._pause_expired`, `_initial_claim`). The model's
# SetTaskState refuses both (validated without the host's context), so a reason read back from a task is never the model's.
PERSON_PAUSE = "paused by the person"
LIMITS_PAUSE = "limits"
HOST_PAUSE_REASONS = frozenset({PERSON_PAUSE, LIMITS_PAUSE})


class SetTaskState(TaskRef):
    expected_revision: int = Field(ge=0, description="The revision read_task showed; a moved task is refused.")
    # done and partial are not offered: only the platform's verification completes a task (B2-07).
    state: Literal["open", "active", "waiting", "verifying", "paused", "stopped"]
    reason: str = Field(min_length=1, description="waiting: approval, input, child or schedule. stopped: cancelled or failed.")

    @model_validator(mode="after")
    def state_reason(self, info: ValidationInfo):
        if not self.reason.strip():
            raise ValueError("task transition requires a nonblank reason")
        host = bool((info.context or {}).get("host"))
        if self.state == "paused" and self.reason in HOST_PAUSE_REASONS and not host:
            raise ValueError("that pause reason is reserved for the host; give the reason you are pausing for")
        if self.state == "waiting" and self.reason not in {"approval", "input", "child", "schedule"}:
            raise ValueError("waiting requires approval, input, child or schedule")
        if self.state == "stopped" and self.reason not in {"cancelled", "failed"}:
            raise ValueError("stopped requires cancelled or failed")
        return self


_MOVED = ("The task changed since you read it (its revision is not the expected_revision you sent). Call read_task, "
          "then repeat this call with the revision it shows.")


def revise_conditions(args, context):
    facts = getattr(context, "_task_facts", None)
    if facts is None or facts.get("task_id") != args.task:
        raise GuardViolation("task mutation requires trusted host preparation")
    task = facts["task"]
    if task["revision"] != args.expected_revision:
        raise TaskMoved(_MOVED)
    values = {name: getattr(args, name) for name in ("constraints", "done_criteria") if getattr(args, name) is not None}
    if args.execution_scope is not None and args.execution_scope.goal != task["objective"]:
        raise TaskRefused("revise_task: the execution scope's goal must be the task's objective, word for word.")
    changed = (any(values[name] != task[name] for name in values) or args.execution_scope is not None
               or args.clear_execution_scope and task.get("execution_scope_operation") is not None)
    # Recomputed under completion's task lock: neither acceptance criteria nor
    # execution authority can change after verified terminal completion.
    if changed and task["state"] == "done":
        raise TaskRefused("revise_task: the task is done, so its constraints and done criteria can no longer change. "
                          "Create a new task for new work.")
    return {"task_id": args.task, "base_revision": task["revision"],
        "base_hash": fingerprint({name: task[name] for name in ("constraints", "done_criteria")}),
        "values": values, "changed": changed, "source_message": facts["source_message"],
        "requires_approval": args.execution_scope is not None,
        "requires_client_staff": args.execution_scope is not None,
        "source_hash": facts["source_hash"],
        "result": {"task_id": args.task, "revision": task["revision"]+int(changed), "changed": changed}}


def todo_conditions(args, context):
    facts = getattr(context, "_task_facts", None)
    if facts is None or facts.get("task_id") != args.task or "todos" not in facts:
        raise GuardViolation("todo mutation requires trusted host preparation")
    snapshot = facts["todos"]
    patch = None if args.todos is None else [item.model_dump(exclude_unset=True) for item in args.todos]
    result = {"task_id": args.task, **apply_todos(snapshot, patch, merge=args.merge)}
    return {"task_id": args.task, "base_revision": snapshot["revision"],
        "base_hash": fingerprint(plain(snapshot["todos"])), "result": result,
        "changed": result["revision"] != snapshot["revision"], "values": {"items": result["todos"]}}


def state_conditions(args, context):
    facts = getattr(context, "_task_facts", None)
    if facts is None or facts.get("task_id") != args.task:
        raise GuardViolation("task transition requires trusted host preparation")
    task = facts["task"]
    if task["revision"] != args.expected_revision:
        raise TaskMoved(_MOVED)
    # 04.90/04.92 own verified completion. No model flag or self-reported test
    # result may substitute for that unbuilt authoritative evidence port.
    if args.state in {"done", "partial"}:
        raise TaskRefused("set_task_state: a task is completed by the platform's verification of its done criteria, not by "
                          "this tool. Set it to verifying when the work is ready to check; do not set done or partial.")
    # A pause the person made binds the model until the person resumes. Fail closed: only the host's person path says
    # `person` in its facts; the model's path never does. The model may still stop the task, and may resume a `limits` pause.
    if (task["state"] == "paused" and task["waiting_reason"] == PERSON_PAUSE and args.state in {"active", "paused"}
            and not facts.get("person")):
        raise TaskRefused("set_task_state: the person paused this task; only they can resume it. Leave it paused and tell the "
                          "person what you need, or ask them to resume it.")
    transitions = {"open": {"active", "paused", "stopped"},
        "active": {"waiting", "verifying", "paused", "stopped"},
        "waiting": {"active", "verifying", "paused", "stopped"},
        "verifying": {"paused", "stopped"}, "paused": {"active", "stopped"},
        "done": set(), "partial": set(), "stopped": set()}
    if args.state != task["state"] and args.state not in transitions.get(task["state"], set()):
        allowed = ", ".join(sorted(transitions.get(task["state"], set()))) or "none (it is finished)"
        raise TaskTransitionRefused(f"set_task_state: a {task['state']} task cannot become {args.state}. From {task['state']} it can "
                                    f"become: {allowed}.", current=task["state"], target=args.state)
    reason = args.reason if args.state in {"waiting", "paused", "stopped"} else None
    values = {"state": args.state, "waiting_reason": reason}
    # round 11: a task the host says rests `open` (`rests_open`: a build's host-made improvement task, which has no work of
    # its own; its claims activate it) is resumed or set active to `open`, never `active` with no run, which would hold one of the
    # person's places with nothing to run. From `active` (a claim of it is being admitted) it is left as it is.
    if args.state == "active" and task["state"] in {"paused", "open"} and facts.get("rests_open") is True:
        values["state"] = "open"
    changed = any(task[name] != value for name, value in values.items())
    return {"task_id": args.task, "base_revision": task["revision"],
        "base_hash": fingerprint({"state": task["state"], "waiting_reason": task["waiting_reason"]}),
        "changed": changed, "values": values,
        "result": {"task_id": args.task, "revision": task["revision"]+int(changed), "state": values["state"],
                   "waiting_reason": reason, "changed": changed}}


def receipt_id(task, tool, key):
    return fingerprint([task, tool, key])


def receipt_fingerprint(prepared):
    if prepared.tool == "todo_write":
        facts = plain(prepared.preconditions)
        return fingerprint({"tool": prepared.tool, "task": facts["task_id"], "base_revision": facts["base_revision"],
            "base_hash": facts["base_hash"], "result": facts["result"]})
    return fingerprint({"tool": prepared.tool, "args": plain(prepared.args),
        "preconditions": plain(prepared.preconditions)})


def make_tools(store, *, idempotency_window_s):
    if store is None:
        raise ValueError("task mutations require the trusted scoped namespace store")

    async def mutate(action, context):
        try:
            model = {"revise_task": ReviseTask, "todo_write": TodoWrite, "set_task_state": SetTaskState}[action.prepared.tool]
            args = model.model_validate(action.prepared.model_dump(mode="json")["args"])
            facts = plain(action.prepared.preconditions)
            key = receipt_id(args.task, action.prepared.tool, action.idempotency_key)
            digest = receipt_fingerprint(action.prepared)
            async with store.transaction() as tx:
                if await tx.get("tasks", args.task) is None:
                    raise GuardViolation("task not found")
                saved = await tx.get("mutation_receipts", key)
                if saved is not None:
                    if saved["fingerprint"] != digest:
                        raise GuardViolation("task mutation key was reused with changed content")
                    result = plain(saved["result"])
                else:
                    table = "todos" if action.prepared.tool == "todo_write" else "tasks"
                    values = dict(facts["values"])
                    if action.prepared.tool == "revise_task" and facts["changed"]:
                        # Any changed goal constraints retire the prior scope. Only
                        # this exact newly approved revision can replace it.
                        values["execution_scope_operation"] = (action.prepared.op_id
                            if args.execution_scope is not None else None)
                    if facts["changed"] and await tx.compare_and_set(table, args.task,
                            expected_revision=facts["base_revision"], values=values) is None:
                        raise GuardViolation("task revision conflicts; read and propose again")
                    result = facts["result"]
                    await tx.insert("mutation_receipts", {"receipt_id": key, "task_id": args.task,
                        "tool": action.prepared.tool, "mutation_key": action.idempotency_key, "fingerprint": digest,
                        "base_revision": facts["base_revision"], "result": result})
            return ToolOutcome.success(model_result=result, receipt=result)
        except LockBusy as refused:
            # A bounded lock wait ran out inside the namespace transaction, before COMMIT: nothing was written (reference
            # run 9), so a retryable no-effect failure, never an uncertain write (design 7.6).
            return ToolOutcome.no_effect_failure(model_result=str(refused))
        except GuardViolation:
            return ToolOutcome.no_effect_failure(model_result="Task authorization or revision changed; read and propose again.")

    async def revise(action, context):
        """Change a task's constraints or done criteria (or its sandbox scope) after the client's new message asked for
        it. Send the FULL new list for each field you change. expected_revision comes from read_task; source_message
        points at the client's message that asks. The objective itself never changes: create a new task for new work."""
        if store is None:
            raise GuardViolation("task store unavailable")
        return await mutate(action, context)

    async def todo(action, context):
        if store is None:
            raise GuardViolation("task store unavailable")
        return await mutate(action, context)
    todo.__doc__ = TODO_SCHEMA["description"]

    async def state(action, context):
        """Move a task through its lifecycle: open, active, waiting (reason: approval, input, child or schedule),
        verifying (work ready for the platform to check), paused, stopped (reason: cancelled or failed). The platform sets
        done after verification; you cannot. expected_revision comes from read_task. A build's improvement task returns to
        open (its resting state) when asked to be active; its next critic or round run activates it, so do not ask again."""
        if store is None:
            raise GuardViolation("task store unavailable")
        return await mutate(action, context)

    revise_spec = ToolSpec(name="revise_task", version="1", effect=EffectClass.WRITE_IDEMPOTENT,
        scopes={"tasks.write"}, input_model=ReviseTask, approval=ApprovalWhen(predicate=needs_approval),
        resolve_resource=lambda args, ctx: "tasks:task:"+args.task, resolve_preconditions=revise_conditions,
        idempotency_window_s=idempotency_window_s)
    tools = [ToolBinding(spec=revise_spec, fn=revise,
        fixtures=(TaskLostResponseFixture(revise_spec, revise, store),))]
    todo_spec = ToolSpec(name="todo_write", version="1", effect=EffectClass.WRITE_IDEMPOTENT,
        scopes={"tasks.write"}, input_model=TodoWrite, approval=ApprovalNever(),
        resolve_resource=lambda args, ctx: "tasks:task:"+args.task, resolve_preconditions=todo_conditions,
        idempotency_window_s=idempotency_window_s)
    tools.append(ToolBinding(spec=todo_spec, fn=todo, fixtures=(TaskLostResponseFixture(todo_spec, todo, store),)))
    declaration = ToolSpec(name="set_task_state", version="1", effect=EffectClass.WRITE_IDEMPOTENT,
        scopes={"tasks.write"}, input_model=SetTaskState, approval=ApprovalNever(),
        resolve_resource=lambda args, ctx: "tasks:task:"+args.task, resolve_preconditions=state_conditions,
        idempotency_window_s=idempotency_window_s)
    tools.append(ToolBinding(spec=declaration, fn=state, fixtures=(TaskLostResponseFixture(declaration, state, store),)))
    return tuple(tools)
