"""The seams between the engine and a platform's billing (`hosts/billing_port.py`, `hosts/team_join.py`, `hosts/services.py`).

Billing is a provider: an installed host plugin whose module defines `billing_for`. The engine has no billing of its own. These pin
- the team-join hook: yes by default; a registered rule refuses with its own code and sentence;
- the provider switch: with no billing plugin, `serve` builds no billing (a log line says so when a billing config is set) and
  `create_app` mounts no billing route; with one installed, the plugin builds the billing and mounts it;
- the public agent door's pause reaches billing only through the billing object it was handed.
No billing library is needed: the billing objects here are stand-ins.
"""
from __future__ import annotations

import asyncio
import sys
from types import ModuleType, SimpleNamespace

import pytest
from fastapi import APIRouter
from fastapi.routing import iter_route_contexts

from agentogami.hosts import services
from agentogami.hosts.__main__ import platform_billing
from agentogami.hosts.agent_gateway import AgentGateway
from agentogami.hosts.billing_port import account_of, tenant_of
from agentogami.hosts.team_join import JoinRefused, may_add_members, set_team_join_rule

PLUGIN = "commerce_seam_probe_plugin"
CONFIG_VAR = "AGENTOGAMI_BILLING_CONFIG"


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


# --- the billing object --------------------------------------------------------------------------------------------------


def test_the_ports_account_helpers() -> None:
    assert account_of("t1") == "acct:t1" and tenant_of("acct:t1") == "t1" and tenant_of("other") is None and tenant_of("acct:") is None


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


def test_serve_builds_billing_only_from_an_installed_plugin(monkeypatch, plugin, caplog) -> None:
    kernel = object()
    monkeypatch.delenv(CONFIG_VAR, raising=False)
    _installed(monkeypatch, ("host:cloud", f"{PLUGIN}:mount"))
    assert platform_billing(kernel) is None and plugin.built == [], "no billing config: no billing at all"

    monkeypatch.setenv(CONFIG_VAR, "/nowhere/billing.yaml")
    _installed(monkeypatch)
    # Attack: a deployment that asks for billing (the config is set) but lost its billing plugin (an image built without it) must
    # not start with billing silently off, serving runs nobody is charged for: the start fails, and a deploy's check sees it.
    with pytest.raises(RuntimeError, match="no installed host plugin brings billing"):
        platform_billing(kernel)
    assert plugin.built == []

    _installed(monkeypatch, ("host:cloud", f"{PLUGIN}:mount"))
    with caplog.at_level("INFO", logger="agentogami.hosts"):
        made = platform_billing(kernel)
    assert made.attached and plugin.built == [kernel], "the plugin builds it"
    assert f"billing: on, served by {plugin.billing_for.__module__}" in caplog.text, "the start-up log names who serves billing"

    used = []
    mine = SimpleNamespace(attach=lambda: used.append("harness"))
    assert platform_billing(kernel, lambda k: mine) is mine and used == ["harness"], "a test harness's own factory wins"


@pytest.mark.postgres
def test_create_app_mounts_billing_routes_only_from_the_plugin_that_brings_billing(pg_schema, monkeypatch, plugin) -> None:
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.testing.reference.harness import ReferenceKernel

    billing = object()

    async def paths(kernel, given):
        app = create_app(kernel, await authenticator_for(kernel), billing=given)
        return {getattr(route, "path", "") for route in iter_route_contexts(app.routes)}

    _installed(monkeypatch)
    routes = ReferenceKernel(pg_schema)._drive(lambda kernel: paths(kernel, billing))
    assert not {path for path in routes if path.startswith("/api/billing")}, "the engine mounts no billing route of its own"

    _installed(monkeypatch, ("host:cloud", f"{PLUGIN}:mount"))
    routes = ReferenceKernel(pg_schema)._drive(lambda kernel: paths(kernel, billing))
    assert plugin.mounted == [billing] and "/api/billing/plans" in routes, "the plugin is handed the billing object and mounts it"

    plugin.mounted.clear()
    routes = ReferenceKernel(pg_schema)._drive(lambda kernel: paths(kernel, None))
    assert plugin.mounted == [None] and "/api/billing/plans" not in routes, "billing off: nothing mounts"
