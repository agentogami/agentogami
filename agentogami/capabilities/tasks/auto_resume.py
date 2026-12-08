"""04.42 / D064,D068: person-approved automation over the scoped store only."""
from pydantic import Field, model_validator
from agentogami.contracts import ApprovalWhen, EffectClass, GuardViolation, ToolBinding, ToolOutcome, ToolSpec
from agentogami.kernel.state.advisory import LockBusy
from agentogami.capabilities.tasks.fixture import TaskLostResponseFixture
from .adapter import Input, fingerprint, plain


class SetAutoResume(Input):
    task: str = Field(min_length=1)
    expected_revision: int = Field(ge=0)
    on: bool
    resume_cap: int = Field(ge=0)

    @model_validator(mode="after")
    def bounded(self):
        if self.on != (self.resume_cap > 0):
            raise ValueError("automatic continuation requires a positive cap; otherwise it is zero")
        return self


def conditions(args, context):
    facts = getattr(context, "_task_resume_facts", None)
    if facts is None or facts["task_id"] != args.task:
        raise GuardViolation("automatic continuation requires trusted preparation")
    if facts["revision"] != args.expected_revision:
        raise GuardViolation("task automation revision changed")
    return plain(facts)


def receipt_key(task_id, key):
    return fingerprint([task_id, "set_auto_resume", key])


def receipt_fingerprint(prepared):
    return fingerprint({"tool": prepared.tool, "args": plain(prepared.args),
                        "preconditions": plain(prepared.preconditions)})


def make_tools(store, *, idempotency_window_s):
    if store is None:
        raise ValueError("automatic continuation requires the scoped task store")

    async def set_auto_resume(action, context):
        """Turn automatic continuation of a task on or off. On: after a run stops with work left, the platform starts
        the next run by itself, at most resume_cap times (a positive number); the client approves turning it on. Off: set
        on to false and resume_cap to 0. Use it only for a task the client wants to keep running unattended."""
        try:
            args = SetAutoResume.model_validate(plain(action.prepared.args))
            facts = plain(action.prepared.preconditions)
            key = receipt_key(args.task, action.idempotency_key)
            digest = receipt_fingerprint(action.prepared)
            async with store.transaction() as tx:
                if await tx.get("tasks", args.task) is None:
                    raise GuardViolation("task not found")
                prior = await tx.get("mutation_receipts", key)
                if prior is not None:
                    if prior["fingerprint"] != digest:
                        raise GuardViolation("automatic continuation key changed")
                    result = plain(prior["result"])
                else:
                    # Enabling, even at the same cap, has a new exact approved
                    # operation. Disabling an already-off setting is a no-op.
                    changed = args.on or facts["auto_resume"] or facts["resume_cap"] != 0
                    values = {"auto_resume": args.on, "resume_cap": args.resume_cap,
                              "auto_resume_operation": action.prepared.op_id if args.on else None}
                    if changed and await tx.compare_and_set("tasks", args.task,
                            expected_revision=facts["revision"], values=values) is None:
                        raise GuardViolation("task setting revision changed")
                    result = {"task_id": args.task, "revision": facts["revision"] + int(changed),
                              "auto_resume": args.on, "resume_cap": args.resume_cap}
                    await tx.insert("mutation_receipts", {"receipt_id": key, "task_id": args.task,
                        "tool": "set_auto_resume", "mutation_key": action.idempotency_key, "fingerprint": digest,
                        "base_revision": facts["revision"], "result": result})
            return ToolOutcome.success(model_result=result, receipt=result)
        except LockBusy as refused:
            # A bounded lock wait ran out inside the namespace transaction, before COMMIT: nothing was written (reference
            # run 9), so a retryable no-effect failure, never an uncertain write (design 7.6).
            return ToolOutcome.no_effect_failure(model_result=str(refused))
        except GuardViolation:
            return ToolOutcome.no_effect_failure(model_result="Task automation authorization or revision changed; propose again.")

    declaration = ToolSpec(name="set_auto_resume", version="1", effect=EffectClass.WRITE_IDEMPOTENT,
        scopes={"tasks.write"}, input_model=SetAutoResume,
        approval=ApprovalWhen(predicate=lambda prepared: prepared.args["on"]),
        resolve_resource=lambda args, context: "tasks:task:" + args.task, resolve_preconditions=conditions,
        idempotency_window_s=idempotency_window_s)
    return (ToolBinding(spec=declaration, fn=set_auto_resume,
        fixtures=(TaskLostResponseFixture(declaration, set_auto_resume, store),)),)
