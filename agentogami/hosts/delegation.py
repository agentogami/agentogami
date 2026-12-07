"""Private pinned assembly adapter (04.61; design 10.4).

Not installed by production wiring until 04.63. This consumes completed Composer
surfaces, never model-supplied config or a mutable current-spec closure.

W11c (amending 's dev-only limit): `_ResearchPlan` also serves a designed
agent's helpers, in any environment, with children it derives and pins itself from the parent
(`designed_delegation.py`); the dev research inputs (`ResearchChildren`) stay dev-only.
"""
from dataclasses import dataclass
from types import MappingProxyType
from collections.abc import Mapping
import math
from datetime import timedelta

from agentogami.capabilities.delegation.config import DelegationConfig
from agentogami.capabilities.delegation.scope import child_scope
from agentogami.contracts import AgentSpec, EffectClass, GuardViolation, Limits, RunScope, SpecRef, SpecRejected
from agentogami.capabilities.delegation.scope import _keys
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.dispatch.children import ChildAdmissionAuthorization, delegate_binding
from agentogami.kernel.dispatch.fixtures import LostResponseDeclaration
from agentogami.kernel.budget.children import ChildAdmission
from agentogami.kernel.compose.composer import _tool_authority
from agentogami.kernel.compose.profiles import load_profile
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state.repositories import OperationRepository


@dataclass(frozen=True)
class DelegateLostResponseFixture(LostResponseDeclaration):
    """The lost-response fixture declaration of `delegate` and `deep_search` (04.63; design §10.3): the exact registered
    callback and the plan that holds it. Only data; the offline checker's harness is the test kit's
    (`agentogami/testing/delegate_fixture.py`), so the served host never imports the test kit (module review F4)."""
    spec: object
    callback: object
    plan: object


@dataclass(frozen=True)
class _Child:
    ref: SpecRef
    limits: Limits
    max_depth: int
    deadline_s: float
    tools: tuple
    authority: tuple
    blocked: frozenset


@dataclass(frozen=True)
class _DelegationPolicy:
    parent_ref: SpecRef
    config: DelegationConfig
    max_depth: int
    children: tuple[_Child, ...]
    inherited_denies: frozenset[str]
    units: object
    designed: bool = False

    def prepare(self, parent, ref, admitted_at, *, grant_id=None, used=None):
        child = next((child for child in self.children if child.ref == ref), None)
        if child is None:
            raise GuardViolation("child snapshot is not in the pinned assembly")
        if tuple(_tool_authority(tool) for tool in child.tools) != child.authority:
            raise GuardViolation("child assembled tool authority changed")
        limits, allowed = child.limits, frozenset(tool.name for tool in child.tools)
        if self.designed:
            # W11c: a designed parent's child gets its slice of what the parent RUN has (design 9.4), a narrowing only,
            # its floors capped at what the run has left (`used`); and READ tools only (review 1): the parent makes every
            # change, on the card the client or customer sees, never a sub-agent in its own hidden session.
            from agentogami.hosts.designed_delegation import slice_of
            limits = slice_of(parent.limits, child.limits, used=used)
            allowed = frozenset(tool.name for tool in child.tools if tool.effect is EffectClass.READ)
        requested = RunScope(allowed_tools=allowed,
            limits=limits, depth=parent.depth+1,
            deadline=min(parent.deadline, admitted_at+timedelta(seconds=child.deadline_s)))
        scope = child_scope(self.config, parent, requested, ref, client_id=self.parent_ref.client_id,
            max_depth=self.max_depth, child_max_depth=child.max_depth, final_tools=child.tools,
            blocked_keys=child.blocked, inherited_denies=self.inherited_denies,
            now=admitted_at, grant_id=grant_id)
        return ChildAdmission(scope, self.config.max_concurrent)

    async def __call__(self, uow, parent, deps, action, ref):
        if parent.spec_hash != self.parent_ref.spec_hash or parent.client_id != self.parent_ref.client_id:
            raise GuardViolation("parent differs from the pinned delegation assembly")
        operation = await OperationRepository(uow.session, uow.scope).by_call(*action.prepared.call_key)
        if operation is None or operation.admitted_at is None or operation.idempotency_key != action.idempotency_key:
            raise GuardViolation("child scope needs its committed operation timestamp")
        
        # deduct_org (171-267): a replay uses persisted request-keyed
        # admission identity, not another wall-clock start or a renewed timeout.
        # Current time/liveness are rechecked by runtime after this returns.
        used = await _used_before(uow, parent, operation.op_id) if self.designed else None
        return self.prepare(parent.scope, ref, operation.admitted_at, grant_id=action.grant_id, used=used)

    async def scope_for(self, deps, ref, action):
        async with self.units(scope_of(deps.identity.principal)) as uow:
            parent = await uow.runs.get(deps.identity.run_id)
            return (await self(uow, parent, deps, action, ref)).scope


async def _used_before(uow, parent, op_id):
    """W11c review 1: the model requests and tool calls the parent's run tree had used before the delegate call was admitted:
    model attempts reserved and operations recorded before that operation's own row (the database's clock on both). Fixed
    once the operation exists, so the admission, the tool's own scope and a replay all compute the same child scope."""
    from sqlalchemy import func, select
    from agentogami.kernel.state import tables
    operations, reservations, runs = tables.operations, tables.reservations, tables.runs
    mine = (operations.c.client_id == parent.client_id, operations.c.tenant_id == parent.tenant_id)
    created = (await uow.session.execute(select(operations.c.created_at).where(*mine,
        operations.c.op_id == op_id))).scalar_one()
    tree = select(runs.c.run_id).where(runs.c.client_id == parent.client_id, runs.c.tenant_id == parent.tenant_id,
                                       runs.c.root_run_id == parent.root_run_id)
    requests = (await uow.session.execute(select(func.count()).select_from(reservations).where(
        reservations.c.client_id == parent.client_id, reservations.c.tenant_id == parent.tenant_id,
        reservations.c.root_run_id == parent.root_run_id, reservations.c.created_at < created,
        reservations.c.purpose.in_(("main", "retry", "fallback", "output_retry"))))).scalar_one()
    calls = (await uow.session.execute(select(func.count()).select_from(operations).where(*mine,
        operations.c.run_id.in_(tree), operations.c.created_at < created))).scalar_one()
    return {"model_requests": int(requests), "tool_calls": int(calls)}


async def build_delegation_policy(composer, parent_ref, *, parent_engine, children,
                                  blocked_keys, inherited_denies, capability="delegation", config=None, designed=False):
    """Pin snapshots and full final tool collections from these exact engines.

    The host supplies authoritative denied aliases per child and inherited deny
    keys explicitly. No name prefix is treated as a grant or memory declaration.
    This prepares a private policy only; it never installs a delegate tool.
    """
    parent_spec = await composer._snapshot(parent_ref)
    composer._assembled_tools(parent_ref, engine=parent_engine)
    # W11c: a designed parent's pins and limits are the host's (`designed_delegation.pinned_config`), never its file's.
    config = (DelegationConfig.model_validate(parent_spec.capabilities.get(capability, {})) if config is None
              else DelegationConfig.model_validate(config))
    if not config.allowed_specs or config.max_concurrent is None:
        raise GuardViolation("delegation configuration is disabled")
    if set(children) != set(config.allowed_specs) or set(blocked_keys) != set(config.allowed_specs):
        raise GuardViolation("child assemblies and denied authority must exactly match the allowlist")
    pinned = []
    for ref in config.allowed_specs:
        spec = await composer._snapshot(ref)
        surface = composer._assembled_surface(ref, engine=children[ref])
        numbers = load_profile(spec.profile).run_limits(spec)
        spend = spec.budget.per_run_micro
        if spend is None or spec.budget.currency != parent_spec.budget.currency:
            raise GuardViolation("child budget currency or allowance differs from its parent")
        limits = Limits(model_requests=numbers.model_requests, tool_calls=numbers.tool_calls,
            active_time_s=float(numbers.active_time_s), policy_denials=numbers.max_policy_denials, spend=spend)
        pinned.append(_Child(ref, limits, numbers.max_depth, numbers.deadline_s,
            tuple(surface.tools), tuple(surface.authority), frozenset(blocked_keys[ref])))
    return _DelegationPolicy(parent_ref, config, load_profile(parent_spec.profile).run_limits(parent_spec).max_depth,
        tuple(pinned), frozenset(inherited_denies), composer._units, designed)


@dataclass(frozen=True)
class ResearchChildren:
    """Trusted snapshots/denied aliases; no tool or caller may supply these."""
    specs: object
    blocked_keys: object
    inherited_denies: object
    delegate_timeout_s: float | None = None

    def __post_init__(self):
        if not isinstance(self.specs, Mapping) or not isinstance(self.blocked_keys, Mapping):
            raise TypeError("research snapshots and deny lists must be mappings")
        specs = {SpecRef.model_validate(ref): AgentSpec.model_validate(spec) for ref, spec in self.specs.items()}
        blocked = {SpecRef.model_validate(ref): _keys(keys) for ref, keys in self.blocked_keys.items()}
        inherited = _keys(self.inherited_denies)  # raw validation BEFORE freezing.
        if set(specs) != set(blocked):
            raise ValueError("child snapshots need exact denied-authority keys")
        timeout = self.delegate_timeout_s
        if timeout is not None and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("delegate timeout must be finite and positive")
        object.__setattr__(self, 'specs', MappingProxyType(specs))
        object.__setattr__(self, 'blocked_keys', MappingProxyType(blocked))
        object.__setattr__(self, 'inherited_denies', inherited)


class _ResearchPlan:
    """Retain one original callback/fixture/pin plan; bind fresh runtime guards.

    A new ordinary host gets a new plan. Certification may retain the checked
    plan sequentially, never rebind a live callback to a competing host.
    """
    def __init__(self, client_id, parent, inputs, deploy):
        from agentogami.hosts import designed_delegation as designed
        # W11c (amending ): a designed agent's helpers, in any environment. Its children are derived here
        # from the parent this host serves and pinned exactly for this client; nothing is taken from outside.
        self.designed = inputs is None and designed.is_designed_parent(parent)
        if self.designed:
            children = designed.designed_children(client_id, parent)
            inputs = ResearchChildren(specs=children, blocked_keys={ref: () for ref in children}, inherited_denies=())
            if load_profile(parent.profile).run_limits(parent).max_depth != designed.HELPER_DEPTH:
                raise SpecRejected({'refusals': ['helpers go exactly one level deep: set limits.max_depth to 1']})
        elif type(inputs) is not ResearchChildren or parent.profile.value != 'research' or deploy.environment != 'dev':
            raise SpecRejected({'refusals': ['research requires explicit trusted dev child snapshots']})
        self.inputs, self.parent, self.deploy = inputs, parent, deploy
        self.parent_ref = SpecRef(client_id=client_id, name=parent.name, version=parent.version, spec_hash=spec_hash(parent))
        self.config = (designed.pinned_config(parent, tuple(inputs.specs)) if self.designed
                       else DelegationConfig.model_validate(parent.capabilities.get('delegation', {})))
        self.description = (designed.delegate_description(parent, inputs.specs) if self.designed else None)
        # W11c review 1: the model names a sub-agent; the host maps the name to its exact pin
        self.helper_pins = designed.helper_pins(parent, inputs.specs) if self.designed else None
        from agentogami.capabilities.deep_search.descriptor import DeepSearchConfig
        self.search_config = (None if 'deep_search' not in parent.capabilities else
                              DeepSearchConfig.model_validate(parent.capabilities['deep_search']))
        if self.search_config is not None and not self.search_config.allowed_specs:
            self.search_config = None
        self.web_child_refs = frozenset(() if self.search_config is None else self.search_config.allowed_specs)
        allowed = set(self.config.allowed_specs) | self.web_child_refs
        depth = load_profile(parent.profile).run_limits(parent).max_depth
        self.deployment_max_depth = getattr(deploy.capabilities.get('delegation'), 'max_depth', 0)
        if depth > self.deployment_max_depth:
            raise SpecRejected({'refusals': ['parent exceeds deployment delegation max_depth']})
        if set(inputs.specs) != allowed or not allowed:
            raise SpecRejected({'refusals': ['research snapshots differ from exact child allowlist']})
        for ref, child in inputs.specs.items():
            if (ref.client_id != client_id or ref.name != child.name or ref.version != child.version
                    or ref.spec_hash != spec_hash(child) or {'delegation', 'deep_search'} & set(child.capabilities)
                    or child.policy != parent.policy
                    or load_profile(child.profile).run_limits(child).max_depth != 0):
                raise SpecRejected({'refusals': ['research child snapshot is mismatched or not a depth0 leaf']})
        self.runtime = self.policy = self._tool = self._fixture = self._case = self._probe = None
        self.search_policy = self._search_tool = self._search_fixture = None
        self._owner = None

    def check_inputs(self, client_id, parent, inputs, deploy):
        if (self.parent_ref.client_id != client_id or parent != self.parent
                or (inputs is not None if self.designed else inputs is not self.inputs)
                or deploy != self.deploy or self.runtime is not None or self._owner is not None):
            raise GuardViolation('checked research plan differs or is already bound to a live host')

    def claim(self):
        # Synchronous before any construction await: one host owns this plan
        # until its AsyncExitStack closes, including preparation and binding.
        if self._owner is not None or self.runtime is not None:
            raise GuardViolation('research plan already claimed by another host')
        owner = object()
        self._owner = owner
        return owner

    def _require_owner(self, owner):
        if owner is None or self._owner is not owner:
            raise GuardViolation('research construction does not own this plan')

    def tool_for(self, ref, spec=None):
        """The retained delegate binding for this plan's parent `ref`, else None (`spec`: the composer's snapshot, unused)."""
        return self._tool_for(ref, "delegate")

    def search_for(self, ref):
        return self._tool_for(ref, "deep_search")

    def _tool_for(self, ref, name):
        search = name == "deep_search"
        if (ref != self.parent_ref or (self.search_config is None if search else not self.config.allowed_specs)):
            return None
        retained = self._search_tool if search else self._tool
        if retained is None:
            child_ref = next(iter(self.web_child_refs)) if search else None
            def selected_probe():
                return self._probe if self._probe is not None and self._probe.name == name else None
            async def starter(*args):
                if self.runtime is None:
                    raise GuardViolation('delegate runtime is not bound')
                # Terminal COMMIT and safe allocation closure are separate.
                # Reuse scanner's sole-writer sweep before a following child;
                # unsettled usage/unknown effects still retain their capacity.
                await self.runtime._sweep_child_allocations()
                probe = selected_probe()
                child = await (self.runtime.start_child(*args) if probe is None else probe.start(*args))
                if self._case is not None and self._case.spec.name == name:
                    self._case.child_started(child)
                return child
            async def lookup(key):
                if self.runtime is None:
                    raise GuardViolation('delegate runtime is not bound')
                probe = selected_probe()
                answer = await (self.runtime._lookup_child(self.parent_ref.client_id, key,
                    **({"tool": declaration, "spec_ref": child_ref} if search else {}))
                    if probe is None else probe.lookup(key))
                if search:
                    from agentogami.contracts import LookupFound
                    from agentogami.hosts.deep_search import sourced_receipt
                    if isinstance(answer, LookupFound):
                        return LookupFound(receipt=await sourced_receipt(self.runtime, child_ref,
                            answer.model_dump(mode="json")["receipt"]))
                return answer
            async def scope_for(deps, child, action):
                policy = self.search_policy if search else self.policy
                if policy is None:
                    raise GuardViolation('delegate policy is not bound')
                return await policy.scope_for(deps, child, action)
            async def waiter(deps, child):
                probe = selected_probe()
                receipt = await (self.runtime._wait_child(deps, child) if probe is None else probe.wait(deps, child))
                if search:
                    from agentogami.hosts.deep_search import sourced_receipt
                    return await sourced_receipt(self.runtime, child_ref, receipt)
                return receipt
            if search:
                from agentogami.kernel.dispatch.children import deep_search_binding
                declaration, tool = deep_search_binding(spec_ref=child_ref,
                    starter=starter, lookup=lookup, child_scope=scope_for, waiter=waiter)
            else:
                declaration, tool = delegate_binding(starter=starter, lookup=lookup, child_scope=scope_for, waiter=waiter,
                                                     description=self.description, helpers=self.helper_pins)
            timeout = self.inputs.delegate_timeout_s
            if timeout is not None:
                declaration = declaration.model_copy(update={'timeout_s': min(declaration.timeout_s, timeout)})
            # This declaration is lazy/static; only the offline checker runs setup (agentogami/testing/delegate_fixture.py).
            fixture = DelegateLostResponseFixture(declaration, tool.function, self)
            retained = declaration, tool, (fixture,)
            if search:
                self._search_fixture, self._search_tool = fixture, retained
            else:
                self._fixture, self._tool = fixture, retained
        return retained

    async def prepare(self, composer, parent_engine, children, *, owner):
        self._require_owner(owner)
        async def policy_for(capability, refs):
            return await build_delegation_policy(composer, self.parent_ref, parent_engine=parent_engine,
                children={ref: children[ref] for ref in refs},
                blocked_keys={ref: self.inputs.blocked_keys[ref] for ref in refs},
                inherited_denies=self.inputs.inherited_denies, capability=capability,
                config=self.config if self.designed and capability == "delegation" else None,
                designed=self.designed and capability == "delegation")
        policy = (None if not self.config.allowed_specs else
                  await policy_for("delegation", self.config.allowed_specs))
        search_policy = (None if self.search_config is None else
                         await policy_for("deep_search", self.search_config.allowed_specs))
        self._require_owner(owner)
        if any(item.max_depth > self.deployment_max_depth for item in (policy, search_policy) if item is not None):
            raise GuardViolation('assembled policy exceeds deployment max_depth')
        self.policy = policy
        self.search_policy = search_policy

    def bind(self, parent_runtime, authority, *, routed_runtime, owner):
        self._require_owner(owner)
        if self.runtime is not None or not any((self.policy, self.search_policy)):
            raise GuardViolation('research plan missing prepared pins or already bound')
        # W11c: a designed parent the brain's host serves among other specs (spec_routing) is bound to its own runtime;
        # the parent of a host (exported, research) to the routed facade whose default it is.
        if not (self.designed and routed_runtime is parent_runtime) and getattr(
                routed_runtime, 'default', None) is not parent_runtime:
            raise GuardViolation('delegate binding does not name the actual parent runtime')
        # start_child is a method of the concrete parent Runtime; assigning this
        # to its facade would shadow __getattr__ without authorizing admission.
        authorizations = {}
        for binding, policy in ((self._tool, self.policy), (self._search_tool, self.search_policy)):
            if policy is not None:
                if binding is None:
                    raise GuardViolation('research plan missing original child callback')
                authorizations[binding[0].name] = ChildAdmissionAuthorization(binding[0], authority,
                    allowed_specs=policy.config.allowed_specs, max_depth=policy.max_depth, scope_policy=policy)
        if set(authorizations) == {"delegate"}:
            parent_runtime._child_authorize = authorizations["delegate"]
        else:
            async def authorize(uow, parent, deps, action, ref):
                checker = authorizations.get(action.prepared.tool)
                if checker is None:
                    raise GuardViolation('child tool has no exact admission binding')
                return await checker(uow, parent, deps, action, ref)
            parent_runtime._child_authorize = authorize
        # Worker child claim/execute still traverses the existing routed facade.
        self.runtime = routed_runtime
        if self._case is not None:  # the offline checker's case brings its probe (module review F4: no test-kit import)
            self._probe = self._case.probe = self._case.probe_factory(routed_runtime, self._case.observer,
                after_terminal=self._case.after_terminal, tool=self._case.spec,
                child_ref=(next(iter(self.web_child_refs)) if self._case.spec.name == "deep_search" else None))

    def release(self, owner):
        self._require_owner(owner)
        self.runtime = self.policy = self._probe = None
        self.search_policy = None
        self._owner = None
