"""A chain link whose provider key is missing is a failed link of the chain, not the end of the run.

A role's chain is its model, then its fallbacks. When the first model's provider has no key (never set, or removed on the keys page
after the agent was assembled), the run goes on to the next model whose key resolves: the keyless link is recorded as an attempt
that was never sent, settled at 0 with `settled_zero: key_missing` (so the Overview counts it as a failed call and the next one as a
fallback), and the next link is admitted `fallback`. Only when no link of the role has a key is the run refused, as before, with
`SecretUnavailable` and nothing admitted or sent. A key the store cannot read for another reason (auth, network, timeout) is not a
missing key and still stops the request.

The same holds for the server file's own chain and for the operator's route (the route only rewrites the roles; the gateway runs
the chain). Offline, on the composer and Postgres, over the census transport.
"""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from budget_harness import RecordingEmit, make_budget
from gateway_harness import FAKE_KEY, BudgetDb
from sqlalchemy.ext.asyncio import AsyncEngine
from test_byok_model_chain import DEV_DEPLOY, LIMITS, _ceiling, _deps

from agentogami.adapters.secrets.env import EnvSecretResolver, variable_for
from agentogami.contracts import AgentSpec, Secret, SecretErrorKind, SecretRef, SecretUnavailable
from agentogami.kernel.compose import Composer, load_deploy
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census.models import CensusTransport, Text

pytestmark = pytest.mark.postgres

ANTHROPIC = variable_for(SecretRef(secret="anthropic_api_key"))
OPENAI = variable_for(SecretRef(secret="openai_api_key"))
BUDGET = {"mode": "brake", "currency": "USD", "per_run": 0.5, "per_deployment_day": 50.0}


def _spec(name: str = "brain", fallback: tuple[str, ...] = ("openai:gpt-5.4",)) -> AgentSpec:
    return AgentSpec.model_validate({
        "spec_version": 1, "name": name, "version": "1.0", "profile": "assist",
        "models": {"main": {"model": "anthropic:claude-opus-4-6", "max_output_tokens": 8192, "fallback": list(fallback)}},
        "instructions": "Answer in one word.", "budget": BUDGET,
    })


def _composer(units: SqlUnitOfWorkFactory, census: CensusTransport, secrets: Any, route: Any = None) -> Composer:
    async def route_for(ref: Any) -> Any:
        return route if ref.name == "brain" else None

    return Composer(client_id="c1", deploy=load_deploy(DEV_DEPLOY), units=units, budget=make_budget(RecordingEmit()),
                    secrets=secrets, ceiling=_ceiling, http_client=httpx.AsyncClient(transport=census),
                    _route_for=None if route is None else route_for)


def _settled(gateway_db: BudgetDb, run: Any) -> dict[str, dict[str, Any]]:
    return {event["attempt_id"]: event["payload"] for event in gateway_db.events(run) if event["type"] == "attempt.settled"}


def _record(gateway_db: BudgetDb, run: Any) -> list[tuple[str, str, str, int, str | None]]:
    """Each attempt of the run: its purpose, model, status, actual and why it settled at 0."""
    settled = _settled(gateway_db, run)
    return [(row["purpose"], row["model"], row["status"], row["actual"], settled.get(row["attempt_id"], {}).get("settled_zero"))
            for row in gateway_db.reservations(run)]


@pytest.mark.parametrize("routed", [False, True], ids=["server-file", "operator-route"])
def test_regression_a_keyless_first_link_is_recorded_and_the_run_completes_on_the_next_link(gateway_db: BudgetDb, routed: bool) -> None:
    """The defect: the first model's provider has no key and the second's has one. The run used to fail at assembly with
    `SecretUnavailable` ("the AI service is not set up") and the second model was never called. Now the run answers on the second,
    the first is on record as not served for a missing key, and nothing was sent to the first."""
    census = CensusTransport("openai", [Text("hi")])
    run = gateway_db.seed_run()
    secrets = EnvSecretResolver(environ={OPENAI: FAKE_KEY})   # no anthropic key at all
    route = {"main": ("anthropic:claude-opus-4-6", ("openai:gpt-5.4",))} if routed else None
    spec = _spec(fallback=("anthropic:claude-sonnet-4-6",)) if routed else _spec()

    async def go(engine: AsyncEngine) -> str:
        made = _composer(SqlUnitOfWorkFactory(engine), census, secrets, route)
        assembled = await made.assemble(await made.register(spec))
        result = await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)
        return result.output

    assert gateway_db.run(go) == "hi"
    assert [json.loads(request.body)["model"] for request in census.requests] == ["gpt-5.4"], "the keyless model was never sent"
    keyless, answered = _record(gateway_db, run)
    assert keyless == ("main", "claude-opus-4-6", "settled", 0, "key_missing")
    assert answered[:3] == ("fallback", "gpt-5.4", "settled") and answered[4] is None
    assert answered[3] > 0, "the answer was settled from its usage"


def test_a_key_removed_after_assembly_moves_the_next_request_to_the_fallback(gateway_db: BudgetDb) -> None:
    """The keys page removes the first model's key while the agent is assembled: the next request goes on to the fallback (the
    key is resolved at use), and the removed one is on record as `key_missing`."""
    census = CensusTransport("openai", [Text("hi")])
    run = gateway_db.seed_run()
    environ = {ANTHROPIC: FAKE_KEY, OPENAI: FAKE_KEY}

    async def go(engine: AsyncEngine) -> str:
        made = _composer(SqlUnitOfWorkFactory(engine), census, EnvSecretResolver(environ=environ))
        assembled = await made.assemble(await made.register(_spec()))
        del environ[ANTHROPIC]
        result = await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)
        return result.output

    assert gateway_db.run(go) == "hi"
    assert [(purpose, model, zero) for purpose, model, _status, _actual, zero in _record(gateway_db, run)] == [
        ("main", "claude-opus-4-6", "key_missing"), ("fallback", "gpt-5.4", None)]


def test_attack_no_link_with_a_key_is_the_existing_refusal_and_nothing_is_admitted_or_sent(gateway_db: BudgetDb) -> None:
    """Every link of the chain is keyless: the run is refused as before (`SecretUnavailable`, which Studio words as "the AI service is
    not set up"), naming the first link's reference; nothing is admitted and nothing is sent."""
    census = CensusTransport("openai", [Text("hi")])
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        made = _composer(SqlUnitOfWorkFactory(engine), census, EnvSecretResolver(environ={}))
        return await made.assemble(await made.register(_spec()))

    with pytest.raises(SecretUnavailable) as refused:
        gateway_db.run(go)
    assert (refused.value.name, refused.value.kind) == ("anthropic_api_key", SecretErrorKind.NOT_CONFIGURED)
    assert census.requests == [] and gateway_db.reservations(run) == []


def test_attack_every_key_removed_after_assembly_stops_the_request_with_the_refusal(gateway_db: BudgetDb) -> None:
    """Both keys are removed after assembly: the first link is recorded as `key_missing`, the last one ends the request with
    `SecretUnavailable` before it is admitted, and nothing is sent."""
    census = CensusTransport("openai", [Text("hi")])
    run = gateway_db.seed_run()
    environ = {ANTHROPIC: FAKE_KEY, OPENAI: FAKE_KEY}

    async def go(engine: AsyncEngine) -> Any:
        made = _composer(SqlUnitOfWorkFactory(engine), census, EnvSecretResolver(environ=environ))
        assembled = await made.assemble(await made.register(_spec()))
        environ.clear()
        return await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)

    with pytest.raises(SecretUnavailable) as refused:
        gateway_db.run(go)
    assert refused.value.name == "openai_api_key"
    assert census.requests == []
    assert [(purpose, model, zero) for purpose, model, _status, _actual, zero in _record(gateway_db, run)] == [
        ("main", "claude-opus-4-6", "key_missing")]


class Unreadable:
    """A key store that cannot read the first provider's key (it rejected our credentials): not a missing key."""

    def __init__(self) -> None:
        self.inner = EnvSecretResolver(environ={ANTHROPIC: FAKE_KEY, OPENAI: FAKE_KEY})
        self.broken = False

    async def resolve(self, ref: SecretRef) -> Secret:
        if self.broken and ref.secret == "anthropic_api_key":
            raise SecretUnavailable(ref.secret, SecretErrorKind.AUTH_FAILED)
        return await self.inner.resolve(ref)


def test_attack_a_key_store_failure_that_is_not_a_missing_key_still_stops_the_request(gateway_db: BudgetDb) -> None:
    """Only a missing key (`not_configured`, `empty_value`) is a failed link: a store that refuses our credentials is a fault of the
    deployment, and the request stops with it, unadmitted, as before."""
    census = CensusTransport("openai", [Text("hi")])
    run = gateway_db.seed_run()
    secrets = Unreadable()

    async def go(engine: AsyncEngine) -> Any:
        made = _composer(SqlUnitOfWorkFactory(engine), census, secrets)
        assembled = await made.assemble(await made.register(_spec()))
        secrets.broken = True
        return await assembled.engine.run("Say hi.", deps=_deps(run, assembled.ceiling), usage_limits=LIMITS)

    with pytest.raises(SecretUnavailable) as refused:
        gateway_db.run(go)
    assert refused.value.kind is SecretErrorKind.AUTH_FAILED
    assert census.requests == [] and gateway_db.reservations(run) == []
