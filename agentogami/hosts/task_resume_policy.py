"""04.42 trusted preparation/recheck; no authority or SQL reaches task tools.

reference@bc909070 chat_run_manager.py:start_run rechecks current ownership within
the effect transaction. The existing task fence retains policy/reviewer checks.
"""
from copy import deepcopy
from dataclasses import dataclass
from sqlalchemy import select

from agentogami.contracts import GuardViolation, NotFound
from agentogami.capabilities.tasks.auto_resume import receipt_fingerprint, receipt_key
from agentogami.hosts.task_schema import mutation_receipts
from agentogami.hosts.task_starter_rows import owned_task
from agentogami.kernel.dispatch.tool_context import ClientToolContext
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.session_grants import human_session
from agentogami.kernel.state.repositories import in_scope


@dataclass(frozen=True)
class _ResumeContext(ClientToolContext):
    _task_resume_facts: object


def _facts(task):
    return {name: deepcopy(task[name]) for name in (
        "task_id", "revision", "auto_resume", "resume_cap", "auto_resume_operation", "state")}


class TaskResumePolicy:
    def __init__(self, units, *, authority, clock):
        self.units, self.authority, self.clock = units, authority, clock

    async def prepare(self, identity, context, args):
        async with self.units(scope_of(identity.principal)) as uow:
            run = await uow.runs.get(identity.run_id)
            if (run.principal != identity.principal or run.generation != identity.generation
                    or run.session_id != identity.session_id or not await human_session(uow, run)):
                raise GuardViolation("automatic continuation requires an authenticated human root")
            task = await owned_task(uow, args["task"], run.principal)
        from agentogami.capabilities.tasks.workbench import refuse_lifecycle
        refuse_lifecycle(task, "set_auto_resume")   # RF-19 review I1: the workbench never continues by itself
        return _ResumeContext(context.deps, _facts(task))

    async def fence_validate(self, uow, run, prepared, operation):
        if not await human_session(uow, run):
            raise GuardViolation("children and task runs cannot set automatic continuation")
        args = prepared.args
        try:
            task = await owned_task(uow, args["task"], run.principal, lock=True)
        except NotFound:
            raise GuardViolation("task automation access changed before mutation") from None
        from agentogami.capabilities.tasks.workbench import refuse_lifecycle
        refuse_lifecycle(task, "set_auto_resume")
        if args["on"] and (operation.approval_id is None or operation.grant_id is not None):
            raise GuardViolation("enabling automatic continuation requires exact approval")
        key = receipt_key(args["task"], operation.idempotency_key)
        prior = (await uow.session.execute(select(mutation_receipts).where(
            mutation_receipts.c.receipt_id == key, *in_scope(mutation_receipts, uow.scope)))).mappings().first()
        if prior is not None:
            if prior["fingerprint"] != receipt_fingerprint(prepared):
                raise GuardViolation("automatic continuation receipt changed")
            return  # Exact lost-response replay, after all current authority checks.
        if _facts(task) != prepared.model_dump(mode="json")["preconditions"]:
            raise GuardViolation("task automation facts changed after preparation")
