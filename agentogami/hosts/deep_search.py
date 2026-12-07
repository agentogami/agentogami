"""04.64 / design10.4, fixed web-child validation and sourced results.

The explicit development opt-in reuses04.63's plan and ordinary admission.
The parent operation is WRITE_RECONCILABLE; only its child is read-only.
"""
from sqlalchemy import select

from agentogami.capabilities.deep_search.report import validate_report
from agentogami.contracts import EffectClass, GuardViolation, LookupFound, LookupIndeterminate, Scope
from agentogami.hosts.delegation import _DelegationPolicy
from agentogami.kernel.compose.composer import _tool_authority
from agentogami.kernel.dispatch.children import ChildAdmissionAuthorization, deep_search_binding
from agentogami.kernel.runtime.children import child_outcome
from agentogami.kernel.state import tables

WEB_TOOLS = frozenset({"web_fetch", "web_search"})


async def sourced_receipt(runtime, child_ref, receipt):
    """Validate only the exact persisted child's observed web citations."""
    async with runtime._units(Scope.system(child_ref.client_id)) as uow:
        child = await uow.runs.get(receipt["child_run_id"])
        if child.spec_hash != child_ref.spec_hash or await child_outcome(uow, child) != receipt:
            raise GuardViolation("deep-search outcome differs from its pinned child")
        result = {**receipt, "output": None, "partial": None}
        field = "output" if receipt["status"] == "completed" else "partial"
        if field == "partial" and receipt["partial"] is None:
            return result
        events = tables.outbox_events
        rows = (await uow.session.execute(select(events.c.payload).where(
            events.c.client_id == child.client_id, events.c.tenant_id == child.tenant_id,
            events.c.run_id == child.run_id, events.c.type == "citation.emitted"))).scalars()
        observed = {row["source"] for row in rows if row["tool"] in WEB_TOOLS}
        try:
            result[field] = validate_report(receipt[field], observed).model_dump(mode="json")
        except ValueError:
            if field == "output":
                result["status"] = "failed"
            result["error"] = "Child did not return a valid sourced report."
        return result


def bind_deep_search(runtime, composer, child_ref, *, child_engine, policy, authority, waiter=None):
    """Return binding and authorization; install neither in a production host.

    The policy must come from 04.61's immutable assembly, with one exact child.
    Positive-depth production validation remains unchanged. Sealed test hosts
    supply their explicit private policy just as 04.60-62 already do.
    """
    if (type(policy) is not _DelegationPolicy or policy.parent_ref != runtime._spec_ref
            or policy.max_depth != 1 or policy.config.allowed_specs != (child_ref,)
            or len(policy.children) != 1 or policy.children[0].ref != child_ref):
        raise GuardViolation("deep search requires one pinned child and depth one")
    surface = composer._assembled_surface(child_ref, engine=child_engine)
    pinned = policy.children[0]
    # Pattern from deepagents@4394bcd examples/deep_research/agent.py:
    # research_sub_agent (42-47): an explicit research-only tool collection.
    # Our complete assembled ownership/effects are checked, not model tool names.
    if (frozenset(tool.name for tool in surface.tools) != WEB_TOOLS
            or any(tool.effect is not EffectClass.READ or surface.capability_of.get(tool.name) != "web"
                   for tool in surface.tools)
            or pinned.tools != surface.tools
            or pinned.authority != tuple(_tool_authority(tool) for tool in surface.tools)):
        raise GuardViolation("deep-search child must contain only assembled web READ tools")

    async def joined(deps, child_id):
        receipt = await (runtime._wait_child if waiter is None else waiter)(deps, child_id)
        return await sourced_receipt(runtime, child_ref, receipt)

    async def lookup(key):
        found = await runtime._lookup_child(child_ref.client_id, key, tool=declaration, spec_ref=child_ref)
        if isinstance(found, LookupFound):
            return LookupFound(receipt=await sourced_receipt(runtime, child_ref, found.model_dump(mode="json")["receipt"]))
        return LookupIndeterminate(reason="no verified terminal deep-search child")

    declaration, sdk = deep_search_binding(spec_ref=child_ref, starter=runtime.start_child,
        lookup=lookup, child_scope=policy.scope_for, waiter=joined)
    authorization = ChildAdmissionAuthorization(declaration, authority,
        allowed_specs=(child_ref,), max_depth=1, scope_policy=policy)
    return declaration, sdk, authorization
