"""The seams between the engine and a platform's billing (`hosts/billing_port.py`, `hosts/team_join.py`, `hosts/services.py`).

Billing is a provider: the engine's built-in module or an installed host plugin whose module defines `billing_for`. These pin
- the team-join hook: yes by default; a registered rule refuses with its own code and sentence, and the built-in billing registers
  today's rule (and its sentence) when it attaches;
- the hand-over switch: with no billing plugin, `serve` builds the built-in billing and `create_app` mounts its routes; with one
  installed, the plugin builds the billing and mounts it, and the built-in mount steps aside (the two never both mount);
- the public agent door's pause and the hosted-run allowance reach billing only through the billing object it was handed;
- the built-in billing object has every member of `BillingPort`.
No billing library is needed: the billing objects here are stand-ins, and the built-in module imports its library lazily.
"""
from __future__ import annotations

import asyncio
import sys
from types import ModuleType, SimpleNamespace

import pytest
from fastapi import APIRouter
from fastapi.routing import iter_route_contexts

from agentogami.hosts import billing as builtin_billing
from agentogami.hosts import billing_agents, services, workspace_owner
from agentogami.hosts.__main__ import platform_billing
from agentogami.hosts.agent_gateway import AgentGateway
from agentogami.hosts.billing_port import BillingPort, account_of, tenant_of
from agentogami.hosts.team_join import JoinRefused, may_add_members, set_team_join_rule

PLUGIN = "commerce_seam_probe_plugin"


def _drive(coro):
    return asyncio.run(coro)


# --- the team-join hook ---------------------------------------------------------------------------------------------------


def test_with_no_rule_every_account_may_add_people() -> None:
    assert _drive(may_add_members(SimpleNamespace(), "acct-a")) is None
    assert _drive(may_add_members(SimpleNamespace(_team_join_rule=None), "acct-a")) is None


def test_a_registered_rule_decides_and_its_refusal_is_sent_as_it_is() -> None:
    kernel, asked = SimpleNamespace(), []

    async def rule(account: str) -> JoinRefused | None:
        asked.append(account)
        return None if account == "ok" else JoinRefused("seats_full", "This account has no seat left.", status=409)

    set_team_join_rule(kernel, rule)
    assert _drive(may_add_members(kernel, "ok")) is None
    assert _drive(may_add_members(kernel, "full")) == JoinRefused("seats_full", "This account has no seat left.", 409)
    assert asked == ["ok", "full"]
    set_team_join_rule(kernel, None)
    assert _drive(may_add_members(kernel, "full")) is None, "removing the rule allows again"


class _Service:
    """The billing library's service, as far as the team rule and `attach` use it."""

    def __init__(self, live_agents: object = 0) -> None:
        self.live_agents, self.hooks, self.asked = live_agents, [], []

    def on(self, name, handler) -> None:
        self.hooks.append(name)

    async def feature_value(self, account: str, name: str, default: object) -> object:
        self.asked.append((account, name))
        return self.live_agents


def _attached(service: _Service, *, comped: bool = False, test_mode: bool = False) -> tuple[builtin_billing.Billing, SimpleNamespace]:
    kernel = SimpleNamespace(budget=SimpleNamespace())
    billing = builtin_billing.Billing.__new__(builtin_billing.Billing)
    billing.service, billing.kernel = service, kernel

    async def is_comped(tenant: str) -> bool:
        return comped

    async def welcome(tenant: str) -> bool:
        return True

    billing.comped, billing.welcome, billing.stripe_test_mode = is_comped, welcome, lambda: test_mode
    billing.attach()
    return billing, kernel


def test_the_built_in_billing_registers_its_team_rule_with_its_own_sentence() -> None:
    service = _Service(live_agents=0)
    billing, kernel = _attached(service)
    assert kernel._billing is billing and kernel._team_join_rule == billing.team_join_rule
    refused = _drive(may_add_members(kernel, "t-free"))
    assert refused == JoinRefused("plan_required", builtin_billing.TEAM_PLAN_REQUIRED, 402)
    assert service.asked == [(account_of("t-free"), "live_agents")]
    service.live_agents = 2
    assert _drive(may_add_members(kernel, "t-paid")) is None
    service.live_agents = True   # a flag is not a count
    assert _drive(may_add_members(kernel, "t-odd")) is not None


def test_a_comped_account_passes_and_stripe_test_mode_never_unlocks_a_team() -> None:
    _, kernel = _attached(_Service(live_agents=0), comped=True)
    assert _drive(may_add_members(kernel, "t-comped")) is None
    _, kernel = _attached(_Service(live_agents=5), test_mode=True)
    assert _drive(may_add_members(kernel, "t-test")) is not None


# --- the billing object's members ----------------------------------------------------------------------------------------


def test_the_built_in_billing_has_every_member_of_the_port() -> None:
    wanted = {name for name in dir(BillingPort) if not name.startswith("_")} | set(BillingPort.__annotations__)
    assert wanted >= {"service", "attach", "run", "close", "comped", "owner_pause", "require_live_slot"}
    missing = {name for name in wanted - {"service"} if not callable(getattr(builtin_billing.Billing, name, None))}
    assert not missing, f"the built-in billing lacks {sorted(missing)}"


def test_the_account_helpers_are_the_ports_and_the_owner_helpers_are_neutral() -> None:
    assert builtin_billing.account_of is account_of and builtin_billing.tenant_of is tenant_of
    assert account_of("t1") == "acct:t1" and tenant_of("acct:t1") == "t1" and tenant_of("other") is None and tenant_of("acct:") is None
    assert billing_agents.workspace_owner is workspace_owner.workspace_owner
    assert billing_agents.owner_lookup is workspace_owner.owner_lookup


def test_the_agent_door_asks_the_billing_objects_own_pause_check() -> None:
    made = []

    class Pause:
        def __init__(self, billing, owners, clock) -> None:
            self.billing, self.owners, self.clock = billing, owners, clock

        async def reason(self, workspace_id: str) -> str | None:
            return "agent_paused" if workspace_id == "ws-out" else None

    class Billing:
        def owner_pause(self, owners, *, clock=None):
            made.append(owners)
            return Pause(self, owners, clock)

    clock = object()
    door = SimpleNamespace(kernel=SimpleNamespace(_billing=None), _pause=None, golive=SimpleNamespace(products=None),
                           client_id="c1", _clock=clock)
    assert _drive(AgentGateway._paused(door, "ws-out")) is None, "billing off: never paused"
    first = Billing()
    door.kernel._billing = first
    assert _drive(AgentGateway._paused(door, "ws-out")) == "agent_paused"
    assert _drive(AgentGateway._paused(door, "ws-in")) is None
    assert len(made) == 1 and door._pause.clock is clock, "built once per billing object"
    door.kernel._billing = Billing()
    _drive(AgentGateway._paused(door, "ws-in"))
    assert len(made) == 2, "a new billing object gets its own check"


# --- the hand-over switch ------------------------------------------------------------------------------------------------


@pytest.fixture
def plugin(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """A host plugin module that brings billing: `billing_for` builds the billing object, `mount` mounts its routes."""
    module = ModuleType(PLUGIN)
    module.built, module.mounted = [], []

    class PluginBilling:
        attached = False

        def attach(self) -> None:
            self.attached = True

    def billing_for(kernel):
        module.built.append(kernel)
        return PluginBilling()

    def mount(app, *, kernel, authenticator, billing=None):
        module.mounted.append(billing)
        if billing is None:
            return
        router = APIRouter()

        @router.get("/api/billing/plans")
        async def plans() -> dict:
            return {"plans": []}

        app.include_router(router)

    def plain_mount(app, **_):
        return None

    module.billing_for, module.mount, module.plain_mount = billing_for, mount, plain_mount
    monkeypatch.setitem(sys.modules, PLUGIN, module)
    return module


def _installed(monkeypatch: pytest.MonkeyPatch, *pairs: tuple[str, str]) -> None:
    monkeypatch.setattr(services, "_entries", lambda: tuple(services.ServiceEntry(*pair) for pair in sorted(pairs)))


def test_billing_provider_is_the_one_plugin_that_brings_billing(monkeypatch, plugin) -> None:
    _installed(monkeypatch)
    assert services.billing_provider() is None
    _installed(monkeypatch, ("host:plain", f"{PLUGIN}:plain_mount"), ("brain.kernel", "agentogami.hosts.brain:host_brain_deps"))
    assert services.billing_provider() is plugin.billing_for, "a plugin module that defines billing_for brings billing"
    plugin.billing_for = None
    assert services.billing_provider() is None, "a module without a callable billing_for brings none"


def test_two_plugins_that_bring_billing_stop_the_host(monkeypatch, plugin) -> None:
    other = ModuleType(PLUGIN + "_two")
    other.billing_for, other.mount = plugin.billing_for, plugin.mount
    monkeypatch.setitem(sys.modules, other.__name__, other)
    _installed(monkeypatch, ("host:one", f"{PLUGIN}:mount"), ("host:two", f"{other.__name__}:mount"))
    with pytest.raises(RuntimeError, match="more than one host plugin brings billing"):
        services.billing_provider()


def test_serve_builds_billing_from_the_plugin_when_one_is_installed_and_the_built_in_otherwise(monkeypatch, plugin, caplog) -> None:
    built_in = []

    class BuiltIn:
        def attach(self) -> None:
            built_in.append("attached")

    monkeypatch.setattr(builtin_billing, "billing_for", lambda kernel: built_in.append(kernel) or BuiltIn())
    kernel = object()
    monkeypatch.delenv(builtin_billing.CONFIG_VAR, raising=False)
    _installed(monkeypatch, ("host:cloud", f"{PLUGIN}:mount"))
    assert platform_billing(kernel) is None and plugin.built == [] and built_in == [], "no billing config: no billing at all"

    monkeypatch.setenv(builtin_billing.CONFIG_VAR, "/nowhere/billing.yaml")
    _installed(monkeypatch)
    assert isinstance(platform_billing(kernel), BuiltIn) and built_in == [kernel, "attached"]

    built_in.clear()
    _installed(monkeypatch, ("host:cloud", f"{PLUGIN}:mount"))
    with caplog.at_level("INFO", logger="agentogami.hosts"):
        made = platform_billing(kernel)
    assert made.attached and plugin.built == [kernel] and built_in == [], "the plugin builds it; the built-in module is not asked"
    assert f"billing: on, served by {plugin.billing_for.__module__}" in caplog.text, "the start-up log names who serves billing"

    mine = SimpleNamespace(attach=lambda: built_in.append("harness"))
    assert platform_billing(kernel, lambda k: mine) is mine and built_in == ["harness"], "a test harness's own factory wins"


@pytest.mark.postgres
def test_create_app_mounts_the_built_in_billing_only_while_no_plugin_brings_billing(pg_schema, monkeypatch, plugin) -> None:
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.testing.reference.harness import ReferenceKernel

    mounted_built_in = []
    monkeypatch.setattr(builtin_billing, "mount_billing", lambda app, billing, authenticator: mounted_built_in.append(billing))
    billing = object()

    async def paths(kernel, given):
        app = create_app(kernel, await authenticator_for(kernel), billing=given)
        return {getattr(route, "path", "") for route in iter_route_contexts(app.routes)}

    _installed(monkeypatch)
    ReferenceKernel(pg_schema)._drive(lambda kernel: paths(kernel, billing))
    assert mounted_built_in == [billing] and plugin.mounted == []

    mounted_built_in.clear()
    _installed(monkeypatch, ("host:cloud", f"{PLUGIN}:mount"))
    routes = ReferenceKernel(pg_schema)._drive(lambda kernel: paths(kernel, billing))
    assert mounted_built_in == [], "the built-in mount steps aside"
    assert plugin.mounted == [billing] and "/api/billing/plans" in routes, "the plugin is handed the billing object and mounts it"

    plugin.mounted.clear()
    routes = ReferenceKernel(pg_schema)._drive(lambda kernel: paths(kernel, None))
    assert mounted_built_in == [] and plugin.mounted == [None] and "/api/billing/plans" not in routes, "billing off: nothing mounts"
