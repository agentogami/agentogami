"""The operator's model route takes effect when the brain's spec is assembled (`Composer(_route_for=...)`, the run-time side).

On the composer and Postgres, offline over the census transport: the hook's roles replace the spec's resolved roles, the role's model
first and its fallbacks behind it in the operator's order (the gateway's chain); a hook that answers None leaves the spec as it is; a
model no deploy row serves stops the assembly by name and nothing is sent (never a silent fall back to another model); an agent
assembled before the route changed keeps its chain; and an account's own brain model heads `main` with the operator's fallbacks behind
it (precedence: the account's choice, then the operator's route).
"""
from __future__ import annotations

import json
from typing import Any

import pytest
from gateway_harness import BudgetDb
from sqlalchemy.ext.asyncio import AsyncEngine
from test_byok_model_chain import LIMITS, _composer, _deps, _spec

from agentogami.contracts import SpecRejected
from agentogami.kernel.compose.composer import ModelChoice
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census.models import CensusTransport, Text

pytestmark = pytest.mark.postgres


def _names(model: Any) -> list[str]:
    return [link.model_name for link in model.chain]


class Hook:
    """The route hook: answers `route` for the spec named `own`, None for any other (a workspace agent)."""

    def __init__(self, route: dict[str, tuple[str, tuple[str, ...]]] | None, own: str = "brain") -> None:
        self.route, self.own, self.asked = route, own, []

    async def __call__(self, ref: Any) -> Any:
        self.asked.append(ref.name)
        return self.route if ref.name == self.own else None


def _routed(units: SqlUnitOfWorkFactory, census: CensusTransport, hook: Hook, choice: Any = None):
    made = _composer(units, census, choice)
    made._route_for = hook
    return made


def test_the_route_replaces_the_role_with_its_model_then_its_fallbacks_in_order(gateway_db: BudgetDb) -> None:
    census = CensusTransport("openai", [Text("hi")])
    run = gateway_db.seed_run()
    hook = Hook({"main": ("openai:gpt-5.4", ("anthropic:claude-sonnet-4-6", "anthropic:claude-opus-4-6"))})

    async def go(engine: AsyncEngine) -> Any:
        made = _routed(SqlUnitOfWorkFactory(engine), census, hook)
        assembled = await made.assemble(await made.register(_spec("brain")))
        await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)
        return assembled.engine.model

    model = gateway_db.run(go)
    assert _names(model) == ["gpt-5.4", "claude-sonnet-4-6", "claude-opus-4-6"]
    [request] = census.requests
    assert json.loads(request.body)["model"] == "gpt-5.4", "the operator's model answers first"
    assert hook.asked == ["brain"]


def test_a_spec_the_hook_does_not_answer_for_keeps_its_own_chain(gateway_db: BudgetDb) -> None:
    census = CensusTransport("anthropic", [])
    hook = Hook({"main": ("openai:gpt-5.4", ())})

    async def go(engine: AsyncEngine) -> Any:
        made = _routed(SqlUnitOfWorkFactory(engine), census, hook)
        return (await made.assemble(await made.register(_spec("ws_0123456789ab")))).engine.model

    assert _names(gateway_db.run(go)) == ["claude-opus-4-6", "claude-sonnet-4-6"]
    assert hook.asked == ["ws_0123456789ab"]


def test_attack_a_routed_model_no_deploy_row_serves_stops_the_assembly_and_nothing_is_sent(gateway_db: BudgetDb) -> None:
    census = CensusTransport("anthropic", [Text("hi")])
    for route in ({"main": ("anthropic:claude-unknown-9", ())}, {"main": ("anthropic:claude-sonnet-4-6", ("openai:gpt-unknown",))}):
        async def go(engine: AsyncEngine, route=route) -> Any:
            made = _routed(SqlUnitOfWorkFactory(engine), census, Hook(route))
            return await made.assemble(await made.register(_spec("brain")))

        with pytest.raises(SpecRejected, match="serves no"):
            gateway_db.run(go)
    assert census.requests == []


def test_an_agent_assembled_before_the_route_changed_keeps_its_chain(gateway_db: BudgetDb) -> None:
    census = CensusTransport("anthropic", [])
    hook = Hook(None)

    async def go(engine: AsyncEngine) -> tuple[Any, Any]:
        made = _routed(SqlUnitOfWorkFactory(engine), census, hook)
        ref = await made.register(_spec("brain"))
        before = (await made.assemble(ref)).engine.model
        hook.route = {"main": ("openai:gpt-5.4-mini", ("openai:gpt-5.4",))}
        after = (await made.assemble(ref)).engine.model
        return before, after

    before, after = gateway_db.run(go)
    assert _names(before) == ["claude-opus-4-6", "claude-sonnet-4-6"]
    assert _names(after) == ["gpt-5.4-mini", "gpt-5.4"]


def test_an_accounts_own_brain_model_heads_main_with_the_operators_fallbacks_behind_it(gateway_db: BudgetDb) -> None:
    census = CensusTransport("anthropic", [])
    hook = Hook({"main": ("openai:gpt-5.4", ("anthropic:claude-sonnet-4-6", "openai:gpt-5.4-mini"))})

    async def chosen(ref: Any) -> Any:
        return ModelChoice(model="anthropic:claude-opus-4-6", tune=False)

    async def go(engine: AsyncEngine) -> Any:
        made = _routed(SqlUnitOfWorkFactory(engine), census, hook, chosen)
        return (await made.assemble(await made.register(_spec("brain")))).engine.model

    assert _names(gateway_db.run(go)) == ["claude-opus-4-6", "claude-sonnet-4-6", "gpt-5.4-mini"]
