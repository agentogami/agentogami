"""T02.49, part 2: a rotated provider key rebuilds the SDK client, with no restart (work item 02.49;
runtime-hosts.md section 2 row 02.49 and section 6 T02.49; spec 01 section 4.1 L55; gateway-budget.md
section 4; design section 4.4 L330, section 7.2 steps 1-3, section 12.1 L1123, section 12.2 L1212-1223).

An SDK client keeps the key it was built with, so a secret resolved once would outlive its rotation.
`build_model` therefore takes a key source for each provider model (`ProviderModel.key_source`) and the
gateway resolves it at the top of every attempt, BEFORE the attempt is admitted (`ChainLink.refresh`):
when the resolved key's digest changed, the model's SDK client is rebuilt with the new key (Hermes
`agent/auxiliary_client.py:_pool_credential_digest`, whose digest enters the client's cache key); when it
did not, the same client serves the attempt.

The keys here are planted values; every test runs the REAL SDK clients on the census transport with the
real environment adapter (`EnvSecretResolver(environ=<a dict the test changes>)`), on both anthropic
wires and for a request and a stream:

- `test_rotated_key_rebuilds_sdk_client_without_restart` (T02.49's fifth test): request 1 carries key A
  (the anthropic wire's `x-api-key`, the openai wire's `Authorization: Bearer`), the dict is set to key
  B with no rebuild of the agent or the model, request 2 carries key B on a NEW SDK client, request 3
  keeps that client. No log record holds either key.
- `test_a_retry_resolves_the_key_again`, `test_a_switch_to_a_fallback_resolves_the_fallbacks_own_key`: a
  retry and a switch are new attempts, so each resolves again (the key is rotated during the wait before
  the retry; the fallback's own key is rotated while the main model answers with a rate limit).
- `test_unresolvable_key_at_use_is_never_admitted`: a key that no longer resolves raises
  `SecretUnavailable` with no reservation and nothing sent; no log record or error text holds the value.
- `test_unchanged_key_keeps_its_client`, `test_concurrent_refreshes_rebuild_the_client_once`: the digest
  decides, whatever `Secret` object the source hands back; one rotation is one rebuild, with no lock.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from budget_harness import RecordingEmit, make_budget
from gateway_harness import BASE_URLS, WIRES, BudgetDb, SeededRun, bound, offline, price, run_deps
from pydantic_ai import Agent
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.adapters.secrets import EnvSecretResolver, variable_for
from agentogami.contracts import RunDeps, Secret, SecretErrorKind, SecretRef, SecretUnavailable
from agentogami.kernel.dispatch.ledger import TokenLedger
from agentogami.kernel.gateway import Fallback, GovernedModel, ModelGuard, ProviderModel, Wire, build_model
from agentogami.kernel.gateway import build as build_module
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census.models import CensusTransport, Error, Reply, SentRequest, Text

# Planted values: distinctive, never a real credential. Every "never printed" assertion greps for them.
KEY_A = "sk-planted-rotation-a-31f7c20e5b94"
KEY_B = "sk-planted-rotation-b-8d02a6e41c7f"
REF = SecretRef(secret="acme/prod/anthropic")
VARIABLE = variable_for(REF)
SIDE_REF = SecretRef(secret="acme/prod/side")
SIDE_VARIABLE = variable_for(SIDE_REF)
KEY_SIDE_A = "sk-planted-side-a-5b60d3a91e27"
KEY_SIDE_B = "sk-planted-side-b-c4f8172a0d36"

HOWS = ("request", "stream")
"""A model request through `Agent.run`, and a stream through `Agent.run_stream_events`."""


@dataclass
class Rotating:
    """One wire's governed model whose key comes from the environment adapter over `environ`."""

    wire: Wire
    environ: dict[str, str]
    transport: CensusTransport
    http_client: httpx.AsyncClient
    model: GovernedModel
    agent: Agent[RunDeps, str]
    waits: list[float] = field(default_factory=list)

    def client(self, index: int = 0) -> Any:
        """The SDK client the chain's model `index` sends with now."""
        return self.model.chain[index].client  # type: ignore[attr-defined]


async def rotating_gateway(
    wire: Wire,
    replies: Iterable[Reply],
    units: SqlUnitOfWorkFactory,
    environ: dict[str, str],
    *,
    during_wait: Callable[[], None] = lambda: None,
    fallback: SecretRef | None = None,
) -> Rotating:
    """`build_model` as compose calls it: each provider's key resolved once, at assemble, into `api_key`, and
    the resolver's `resolve(ref)` as its `key_source`. `during_wait` runs in the gateway's sleep, the wait
    before a retry (no test waits). `fallback` names the reference of the role's one fallback model, which
    is on a provider of its own."""
    resolver = EnvSecretResolver(environ=environ)
    waits: list[float] = []

    async def provider(name: str, ref: SecretRef) -> ProviderModel:
        return ProviderModel(
            wire=wire, base_url=BASE_URLS[wire], model_name=name, api_key=await resolver.resolve(ref),
            max_output_tokens=8192, key_source=functools.partial(resolver.resolve, ref),
        )

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        during_wait()

    transport = CensusTransport(wire, replies)
    http_client = httpx.AsyncClient(transport=transport)
    fallbacks = [] if fallback is None else [Fallback(await provider("fallback-model", fallback), bound=bound, cost=price)]
    model = build_model(
        "brain",
        await provider("census-model", REF),
        budget=make_budget(RecordingEmit()),
        units=units,
        bound=bound,
        cost=price,
        fallbacks=fallbacks,
        http_client=http_client,
        sleep=sleep,
    )
    agent = Agent(model, deps_type=RunDeps, capabilities=[ModelGuard(TokenLedger(), model)])
    return Rotating(wire, environ, transport, http_client, model, agent, waits)


async def reserved(engine: AsyncEngine, run: SeededRun) -> list[Any]:
    """The run's reservations, read on a connection of its own: only what was committed."""
    async with engine.connect() as conn:
        return list(await conn.execute(text("SELECT attempt_id FROM reservations WHERE run_id = :r"), {"r": run.run_id}))


async def ask(gw: Rotating, run: SeededRun, how: str) -> None:
    """One model request of `run`, as a request or as a stream read to its end."""
    if how == "request":
        await gw.agent.run("hi", deps=run_deps(run))
        return
    async with gw.agent.run_stream_events("hi", deps=run_deps(run)) as events:
        async for _event in events:
            pass


def credential(wire: Wire, key: str) -> tuple[str, ...]:
    """What a request authenticated with `key` carries: the anthropic wire's `x-api-key` value, the openai
    wire's `Authorization` header value."""
    return (key,) if wire == "anthropic" else (f"Bearer {key}",)


def sent_credential(wire: Wire, request: SentRequest) -> tuple[str, ...]:
    """The credential a request carried (see `credential`)."""
    return request.header("x-api-key" if wire == "anthropic" else "authorization")


def in_log(caplog: pytest.LogCaptureFixture, *values: str) -> list[str]:
    """The planted values that appear in any log record of the test (its message, its arguments)."""
    text = caplog.text + "".join(f"{record.getMessage()}{record.args!r}" for record in caplog.records)
    return [value for value in values if value in text]


@pytest.mark.postgres
@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("wire", WIRES)
def test_rotated_key_rebuilds_sdk_client_without_restart(
    gateway_db: BudgetDb, wire: Wire, how: str, caplog: pytest.LogCaptureFixture
) -> None:
    """T02.49: request 1 carries key A; the environment is set to key B with no rebuild of the agent or the
    model; request 2 carries key B and the SDK client is a new one; request 3, with the same key B, reuses
    that client. The old client is left as it is (its stream may be in flight on another run; the caller's
    transport stays open), as Hermes leaves an evicted client to the GC. All three attempts are admitted
    and match the census one to one, and no log record holds a key."""
    run = gateway_db.seed_run()
    environ = {VARIABLE: KEY_A}
    caplog.set_level(logging.DEBUG)

    async def go(engine: AsyncEngine) -> tuple[Rotating, list[Any], tuple[Any, ...]]:
        gw = await rotating_gateway(
            wire, [Text("one"), Text("two"), Text("three")], SqlUnitOfWorkFactory(engine), environ
        )
        before = (gw.agent, gw.agent.model, gw.model, *gw.model.chain)
        clients = []
        for key in (KEY_A, KEY_B, KEY_B):
            environ[VARIABLE] = key
            await ask(gw, run, how)
            clients.append(gw.client())
        assert not gw.http_client.is_closed, "the caller's transport is never closed"
        assert not clients[0].is_closed(), "the old client is left alone"
        return gw, clients, before

    gw, clients, before = gateway_db.run(go)
    assert [sent_credential(wire, request) for request in gw.transport.requests] == [
        credential(wire, KEY_A), credential(wire, KEY_B), credential(wire, KEY_B)
    ]
    assert clients[1] is not clients[0], "a rotated key builds a new SDK client"
    assert clients[1].api_key == KEY_B and clients[0].api_key == KEY_A
    assert clients[2] is clients[1], "the same key keeps its client"
    assert all(client.max_retries == 0 for client in clients), "a rebuilt client keeps its zero retries"
    after = (gw.agent, gw.agent.model, gw.model, *gw.model.chain)
    assert all(now is then for now, then in zip(after, before, strict=True)), "nothing was rebuilt but the client"
    reservations = gateway_db.reservations(run)
    assert [row["status"] for row in reservations] == ["settled"] * 3
    assert gw.transport.check([row["attempt_id"] for row in reservations]) == []
    assert in_log(caplog, KEY_A, KEY_B) == []


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_a_retry_resolves_the_key_again(gateway_db: BudgetDb, wire: Wire, caplog: pytest.LogCaptureFixture) -> None:
    """Design section 7.2 step 6: a retry is a new attempt, so it resolves the key again. The first attempt
    is answered with a 529 under key A, the key is rotated in the wait before the retry, and the retry
    carries key B on a new client; each attempt has its own reservation."""
    run = gateway_db.seed_run()
    environ = {VARIABLE: KEY_A}
    caplog.set_level(logging.DEBUG)

    async def go(engine: AsyncEngine) -> Rotating:
        gw = await rotating_gateway(
            wire, [Error(status=529), Text("ok")], SqlUnitOfWorkFactory(engine), environ,
            during_wait=lambda: environ.update({VARIABLE: KEY_B}),
        )
        await ask(gw, run, "request")
        return gw

    gw = gateway_db.run(go)
    assert [sent_credential(wire, request) for request in gw.transport.requests] == [
        credential(wire, KEY_A), credential(wire, KEY_B)
    ]
    assert len(gw.waits) == 1
    assert [row["purpose"] for row in gateway_db.reservations(run)] == ["main", "retry"]
    assert in_log(caplog, KEY_A, KEY_B) == []


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_a_switch_to_a_fallback_resolves_the_fallbacks_own_key(
    gateway_db: BudgetDb, wire: Wire, caplog: pytest.LogCaptureFixture
) -> None:
    """Design section 7.2 step 6, a switch to the role's fallback is a new attempt, and the fallback
    is a model of its own provider, with its own key. The main model answers a rate limit, and while it does
    the fallback's key is rotated: the switch carries the new key, on a new client of the fallback's chain
    link, and the main model's key and client are untouched."""
    run = gateway_db.seed_run()
    environ = {VARIABLE: KEY_A, SIDE_VARIABLE: KEY_SIDE_A}
    caplog.set_level(logging.DEBUG)

    async def rate_limited(request: SentRequest) -> Error:
        environ[SIDE_VARIABLE] = KEY_SIDE_B
        return Error(status=429)

    async def go(engine: AsyncEngine) -> tuple[Rotating, Any, Any]:
        gw = await rotating_gateway(
            wire, [rate_limited, Text("from the fallback")], SqlUnitOfWorkFactory(engine), environ, fallback=SIDE_REF
        )
        built = (gw.client(0), gw.client(1))
        await ask(gw, run, "request")
        return gw, built, (gw.client(0), gw.client(1))

    gw, built, now = gateway_db.run(go)
    assert [sent_credential(wire, request) for request in gw.transport.requests] == [
        credential(wire, KEY_A), credential(wire, KEY_SIDE_B)
    ]
    assert [request.model for request in gw.transport.requests] == ["census-model", "fallback-model"]
    assert now[0] is built[0], "the main model's client is untouched"
    assert now[1] is not built[1] and now[1].api_key == KEY_SIDE_B
    assert [row["purpose"] for row in gateway_db.reservations(run)] == ["main", "fallback"]
    assert in_log(caplog, KEY_A, KEY_SIDE_A, KEY_SIDE_B) == []


@pytest.mark.postgres
@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("wire", WIRES)
def test_unresolvable_key_at_use_is_never_admitted(
    gateway_db: BudgetDb, wire: Wire, how: str, caplog: pytest.LogCaptureFixture
) -> None:
    """T02.49: the variable is removed between two requests. The second raises `SecretUnavailable` (the
    reference's name and the kind) before anything is admitted: no reservation row, nothing on the
    transport, no retry or failover (it is not a provider error). The value is in no log record and not in
    the error's `str` or `repr`. When the variable returns, the next request is sent with the new key."""
    run = gateway_db.seed_run()
    environ = {VARIABLE: KEY_A}
    caplog.set_level(logging.DEBUG)

    async def go(engine: AsyncEngine) -> tuple[Rotating, SecretUnavailable, list[Any]]:
        gw = await rotating_gateway(wire, [Text("one"), Text("three")], SqlUnitOfWorkFactory(engine), environ)
        await ask(gw, run, how)
        del environ[VARIABLE]
        with pytest.raises(SecretUnavailable) as unavailable:
            await ask(gw, run, how)
        admitted = await reserved(engine, run)
        environ[VARIABLE] = KEY_B
        await ask(gw, run, how)
        return gw, unavailable.value, admitted

    gw, error, admitted_after_failure = gateway_db.run(go)
    assert (error.name, error.kind) == (REF.secret, SecretErrorKind.NOT_CONFIGURED)
    assert len(admitted_after_failure) == 1, "the unresolved attempt was never admitted"
    assert len(gw.waits) == 0, "and never retried"
    assert KEY_A not in f"{error!s}{error!r}" and KEY_B not in f"{error!s}{error!r}"
    assert in_log(caplog, KEY_A, KEY_B) == []
    assert [sent_credential(wire, request) for request in gw.transport.requests] == [
        credential(wire, KEY_A), credential(wire, KEY_B)
    ]
    assert len(gateway_db.reservations(run)) == 2


# The tests below need no database: `build_model` never touches the unit-of-work factory until a request.


def keyed_model(units: SqlUnitOfWorkFactory, source: Callable[[], Awaitable[Secret]], first: str = KEY_A) -> Any:
    """The `KeyedModel` of a one-model chain whose client was built with `first`."""
    model = build_model(
        "brain",
        ProviderModel(
            wire="anthropic", base_url=BASE_URLS["anthropic"], model_name="census-model", api_key=Secret(first),
            max_output_tokens=8192, key_source=source,
        ),
        budget=make_budget(RecordingEmit()),
        units=units,
        bound=bound,
        cost=price,
    )
    return model.chain[0]


def test_unchanged_key_keeps_its_client() -> None:
    """The digest of the resolved key decides, not the `Secret` object: the source hands back a new
    `Secret` of the same value each time (as the environment adapter does) and the SDK client stays; the
    source is asked at every refresh (resolve at use, no cache); a different value rebuilds the client."""
    asked: list[int] = []
    environ = {VARIABLE: KEY_A}
    resolver = EnvSecretResolver(environ=environ)

    async def source() -> Secret:
        asked.append(1)
        return await resolver.resolve(REF)

    async def scenario(units: SqlUnitOfWorkFactory) -> tuple[list[Any], Any]:
        keyed = keyed_model(units, source)
        clients = [keyed.client]
        for _ in range(3):
            await keyed.refresh()
            clients.append(keyed.client)
        environ[VARIABLE] = KEY_B
        await keyed.refresh()
        return clients, keyed.client

    clients, rotated = offline(scenario)
    assert len(asked) == 4
    assert all(client is clients[0] for client in clients)
    assert rotated is not clients[0] and rotated.api_key == KEY_B


def test_concurrent_refreshes_rebuild_the_client_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """No lock is needed: the only `await` of a refresh is the source's, and the digest check, the rebuild
    and the swap that follow it never yield to the loop. Eight attempts that all resolved the rotated key
    before any of them swapped therefore rebuild the client once: the first one swaps, the others find the
    digest already changed."""
    built: list[str] = []
    real = build_module._provider_model

    def counting(provider: ProviderModel, http_client: httpx.AsyncClient | None) -> Any:
        built.append(provider.api_key.reveal())
        return real(provider, http_client)

    monkeypatch.setattr(build_module, "_provider_model", counting)
    environ = {VARIABLE: KEY_A}
    resolver = EnvSecretResolver(environ=environ)

    async def source() -> Secret:
        await asyncio.sleep(0)  # every refresh is parked here, with the old key's client, before any swaps
        return await resolver.resolve(REF)

    async def scenario(units: SqlUnitOfWorkFactory) -> tuple[Any, Any]:
        keyed = keyed_model(units, source)
        before = keyed.client
        environ[VARIABLE] = KEY_B
        await asyncio.gather(*(keyed.refresh() for _ in range(8)))
        return before, keyed.client

    before, after = offline(scenario)
    assert built == [KEY_A, KEY_B], "the first build, then one rebuild"
    assert after is not before and after.api_key == KEY_B
