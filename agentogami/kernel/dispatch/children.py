"""Kernel delegate binding and child-admission authority (04.60; design 10.4).

Private injected ports keep runtime/state/deps out of client ToolContext. Hosts
do not install this binding until 04.63. Defaults deny spawning; 04.61 owns the
configured limits and root reserve. Every effect uses ordinary dispatch first.
"""
from __future__ import annotations

from typing import Literal, Protocol
from dataclasses import dataclass
import inspect
import hashlib
import json

from pydantic import BaseModel, ConfigDict, Field, create_model
from pydantic_ai import RunContext
from pydantic_ai.tools import Tool

from agentogami.contracts import (
    Allow, ApprovalNever, ApprovalStatus, Ask, AuthorizedAction, EffectClass,
    GuardViolation, OperationStatus, PolicySpec, RunDeps, RunScope, SpecRef,
    ToolOutcome, ToolSpec,
)
from agentogami.kernel.dispatch.frontier import check_frontier
from agentogami.kernel.dispatch.native import authorized_for
from agentogami.kernel.dispatch.replay import stored_action
from agentogami.kernel.events.helper_tools import DEEP_SEARCH, DELEGATE
from agentogami.kernel.policy import evaluate
from agentogami.kernel.policy.consume import PolicyRefusal, current_requester
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.state.repositories import ApprovalRepository, OperationRepository


class ChildStarter(Protocol):
    async def __call__(self, parent: RunDeps, action: AuthorizedAction, spec_ref: SpecRef,
                       input: str, scope: RunScope) -> str: ...


class DelegateArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spec_ref: SpecRef
    input: str = Field(min_length=1)


class DeepSearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    input: str = Field(min_length=1, max_length=1000)  # Existing web query ceiling.


# Ported from hermes-agent@0a374d167 tools/delegate_tool.py:delegate_task
# (440-528), with changes: one durable call, trusted scope and no background loop
# or fresh budget. DeepAgents@4394bcd middleware/subagents.py:_build_task_tool
# (802-860) supplies the validated type/call identity and fresh single-input rule.
def delegate_binding(*, starter: ChildStarter, lookup, child_scope, waiter=None, description=None, helpers=None):
    """`description`: what the model reads about the tool, given by the trusted host (W11c: a designed agent's sub-agents,
    when to hand work over and how to write the hand-over, `hosts/designed_delegation.py`); text only, no authority.

    `helpers` (W11c review 1): {name: exact SpecRef} of a designed agent's pinned sub-agents. The model then names one by
    name (an enum of the names in the schema) instead of copying a 64-character pin: a wrong name fails input checking, so
    the model retries before anything is admitted. The host's pin of that name is bound into the call's resource key (as
    deep search binds its fixed child), which the admission and runtime check, so a stored call cannot change child."""
    if helpers:
        helpers = {str(name): SpecRef.model_validate(ref) for name, ref in dict(helpers).items()}
        input_model = create_model("DelegateToSubagentArgs", __config__=ConfigDict(extra="forbid"),
            helper=(Literal[tuple(helpers)], Field(description="The name of the sub-agent that does this lookup.")),
            input=(str, Field(min_length=1, description="The hand-over: Task, Context, Return.")))
        schema = input_model.model_json_schema()
        named = schema["properties"]["helper"]
        if "const" in named:   # one sub-agent: pydantic writes `const`; the model reads the same `enum` either way
            named["enum"] = [named.pop("const")]
        return _child_binding(DELEGATE, input_model, starter=starter, lookup=lookup,
            child_scope=child_scope, waiter=waiter, description=description, helpers=helpers, json_schema=schema)
    return _child_binding(DELEGATE, DelegateArgs, starter=starter, lookup=lookup,
        child_scope=child_scope, waiter=waiter, description=description)


def deep_search_binding(*, spec_ref: SpecRef, starter: ChildStarter, lookup, child_scope, waiter):
    """04.64: a durable parent operation with one host-pinned read-only child.

    This private binding does not install itself or authorize any child. The
    trusted host must pin the web assembly, policy and result validator first.
    """
    return _child_binding(DEEP_SEARCH, DeepSearchArgs, fixed_ref=spec_ref,
        starter=starter, lookup=lookup, child_scope=child_scope, waiter=waiter)


def _child_resource(args):
    return "runtime:child:" + hashlib.sha256(json.dumps(args,
        sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _child_binding(name, input_model, *, starter, lookup, child_scope, waiter, fixed_ref=None, description=None,
                   helpers=None, json_schema=None):
    async def lookup_outcome(key, context):
        return await lookup(key)

    def resource(args, context):
        # The ordinary dispatch resource key protects overlapping identical
        # requests; durable dedupe itself is the parent/call mapping in runtime.
        payload = args.model_dump(mode="json")
        if fixed_ref is not None:
            payload = {"spec_ref": fixed_ref.model_dump(mode="json"), **payload}
        if helpers is not None:
            payload = {"spec_ref": helpers[args.helper].model_dump(mode="json"), "input": args.input}
        return _child_resource(payload)

    declaration = ToolSpec(name=name, version="1", input_model=input_model,
        effect=EffectClass.WRITE_RECONCILABLE, scopes=frozenset(), approval=ApprovalNever(),
        lookup_outcome=lookup_outcome, resolve_resource=resource, untrusted=True)   # a helper reads what the parent never sees

    async def call(ctx: RunContext, /, **_args):
        action = authorized_for(declaration, ctx)
        if not isinstance(ctx.deps, RunDeps):
            raise GuardViolation("delegate requires the trusted parent run")
        args = input_model.model_validate(action.prepared.model_dump(mode="json")["args"])
        ref = fixed_ref if fixed_ref is not None else helpers[args.helper] if helpers is not None else args.spec_ref
        scope = child_scope(ctx.deps, ref, action)
        if inspect.isawaitable(scope):
            scope = await scope
        child = await starter(ctx.deps, action, ref, args.input, scope)
        if waiter is None:
            raise GuardViolation("delegate child-result join is not bound")
        receipt = await waiter(ctx.deps, child)
        return ToolOutcome.success(receipt=receipt, model_result=receipt)

    tool = Tool.from_schema(call, name=declaration.name,
        description=description or ("Research one public-web question and return a sourced report." if name == DEEP_SEARCH
                                    else "Start a permitted child on the supplied input in a fresh conversation."),
        # Pinned SDK ToolManager.get_parallel_execution_mode: any sequential
        # definition makes _agent_graph._call_tools await the WHOLE mixed batch
        # in order. This is the worker's exclusive slot-lending boundary.
        json_schema=json_schema or input_model.model_json_schema(), takes_ctx=True, sequential=True)
    return declaration, tool


@dataclass(frozen=True)
class ChildAdmissionAuthorization:
    """Recheck dispatch's committed authority inside the child's transaction.

    The runtime has already reserved the call and locked/fenced the parent. This
    checker takes no run lock and commits nothing. The policy read lock remains
    held until child admission commits. Explicit fixtures may set depth > 0;
    production has neither this binding nor a positive default.
    """

    tool: ToolSpec
    authority: object
    allowed_specs: tuple = ()
    max_depth: int = 0
    scope_policy: object = None

    def __post_init__(self):
        if type(self.max_depth) is not int or self.max_depth < 0:
            raise ValueError("delegation depth must be a nonnegative integer")
        object.__setattr__(self, "allowed_specs", tuple(self.allowed_specs))

    async def __call__(self, uow, parent, deps, action, spec_ref):
        if parent.scope.depth >= self.max_depth or spec_ref not in self.allowed_specs:
            raise PolicyRefusal("child spec or depth is not allowed")
        operation = await OperationRepository(uow.session, uow.scope).by_call(*action.prepared.call_key)
        if (operation is None or operation.status is not OperationStatus.ADMITTED
                or operation.generation != deps.identity.generation
                or operation.idempotency_key != action.idempotency_key
                or operation.approval_id != action.approval_id or operation.grant_id != action.grant_id
                or operation.grant_id is not None):
            raise GuardViolation("child has no matching committed dispatch admission")
        prepared = stored_action(operation, deps.identity, self.tool,
            action.prepared.call_key[1], action.prepared.model_dump(mode="json")["args"])
        if prepared != action.prepared:
            raise GuardViolation("child action differs from the committed operation")
        args = prepared.model_dump(mode="json")["args"]
        if self.tool.name == DELEGATE and "helper" in args and prepared.resource_key != _child_resource({
                "spec_ref": spec_ref.model_dump(mode="json"), "input": args.get("input")}):
            raise GuardViolation("delegate sub-agent pin differs from the committed operation")
        if self.tool.name == DEEP_SEARCH and prepared.resource_key != _child_resource({
                "spec_ref": spec_ref.model_dump(mode="json"),
                "input": prepared.model_dump(mode="json")["args"]["input"]}):
            raise GuardViolation("deep-search fixed child pin differs from the committed operation")
        await check_frontier(uow, parent.principal, prepared, self.tool)
        requester = await current_requester(self.authority, parent.principal, self.tool)
        if not parent.principal.scopes <= requester.principal.scopes:
            raise PolicyRefusal("parent authority was narrowed after admission")
        revision = await current_revision(uow)
        if revision is None:
            raise PolicyRefusal("child has no current policy")
        decision = evaluate(deps.identity.model_copy(update={"principal": requester.principal,
            "policy_revision": revision.revision}), prepared, scope=parent.scope,
            tool=self.tool, policy=PolicySpec.model_validate(revision.content))
        if not isinstance(decision, (Allow, Ask)):
            raise PolicyRefusal("current policy refused child admission")
        if operation.approval_id is not None:
            approval = await ApprovalRepository(uow.session, uow.scope).get(operation.approval_id)
            if (approval.status is not ApprovalStatus.CONSUMED or approval.op_id != operation.op_id
                    or approval.digest != operation.digest or approval.tool_version != self.tool.version
                    or isinstance(decision, Ask) and approval.reviewers != decision.reviewers):
                raise PolicyRefusal("child approval binding changed")
        elif isinstance(decision, Ask):
            raise PolicyRefusal("current policy requires a child approval")
        if self.scope_policy is None:
            raise GuardViolation("child configuration is not bound to an immutable assembly")
        return await self.scope_policy(uow, parent, deps, action, spec_ref)
