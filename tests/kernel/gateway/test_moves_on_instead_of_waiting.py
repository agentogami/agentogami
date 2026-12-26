"""A provider that asks for a long wait, or that does not start to answer, is left for the next model of the chain.

What a visitor saw: the first provider answered HTTP 521 at once and asked for a wait of 120 s; the run waited the two minutes and
asked the same provider again, while the chain's second provider was healthy and was never asked. Another visitor waited three
minutes for a provider that had accepted the request and sent nothing.

The rule: with another model of the chain left whose key is there, a wait longer than `LONGEST_WAIT_S` is not taken and the request
goes on to that model at once; and an attempt is given `FIRST_TOKEN_S` to start its answer, then the request goes on to that model.
Each move is a switch like every other: a new attempt, admitted and recorded as `fallback`. With no model left, the waits are the
ones they were (`test_retry_fallback.py`, `test_stream_progress.py`)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import yaml
from budget_harness import RecordingEmit, make_budget
from gateway_harness import WIRES, BudgetDb, Gateway, gateway, run_deps
from sqlalchemy.ext.asyncio import AsyncEngine
from test_byok_model_chain import DEV_DEPLOY, REPO, _ceiling, _secrets, _spec
from test_stream_progress import (FOX, MAIN, PING, _at_once, _attempts, _closing, _delta, _held, _heard, _keep_alives, _opening,
                                  _run, _slow, _stalled)

from agentogami.contracts import AgentSpec, SecretErrorKind, SecretUnavailable
from agentogami.kernel.compose import Composer, load_deploy
from agentogami.kernel.compose.composer import _first_token_s
from agentogami.kernel.gateway import Wire
from agentogami.kernel.gateway.model import FIRST_TOKEN_S, LONG_THINKING_FIRST_TOKEN_S, STALE_READ_S
from agentogami.kernel.gateway.retry import BACKOFF_BASE_S, LONGEST_WAIT_S, Step, next_step
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Error, Paced, Text, VirtualClock, keep_alives_only

NEXT, THIRD = "census-next", "census-third"
STREAMED = pytest.mark.parametrize("stream", [False, True], ids=["request", "stream"])


async def _no_key() -> Any:
    raise SecretUnavailable("next_api_key", SecretErrorKind.NOT_CONFIGURED)


async def _answer(gw: Gateway, run: Any, stream: bool) -> str:
    if stream:
        return (await _run(gw, run_deps(run)))[1].output
    return (await gw.agent.run("hi", deps=run_deps(run))).output


def _asked(attempts: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(attempt["purpose"], attempt["model"]) for attempt in attempts]


# --------------------------------------------------------------------------------------------
# A long wait the provider asks for.
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
@STREAMED
@pytest.mark.parametrize("status", [503, 521, 529])
@pytest.mark.parametrize("wire", WIRES)
def test_a_provider_that_asks_for_two_minutes_is_left_for_the_next_model_at_once(
    gateway_db: BudgetDb, wire: Wire, status: int, stream: bool
) -> None:
    """The visitor's case. No wait is taken, the first provider is asked once, and the next model's answer is the run's."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Error(status, "web server is down", retry_after="120"), Text(FOX)], SqlUnitOfWorkFactory(engine),
                     fallbacks=[NEXT])
        return gw, await _answer(gw, run, stream)

    gw, output = gateway_db.run(go)
    assert output == FOX and gw.waits == []
    assert _asked(_attempts(gateway_db, gw, run)) == [("main", MAIN), ("fallback", NEXT)]


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_with_no_other_model_the_wait_the_provider_asks_for_is_taken(gateway_db: BudgetDb, wire: Wire) -> None:
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Error(521, "web server is down", retry_after="120"), Text(FOX)], SqlUnitOfWorkFactory(engine))
        return gw, await _answer(gw, run, True)

    gw, output = gateway_db.run(go)
    assert output == FOX and gw.waits == [120.0]
    assert _asked(_attempts(gateway_db, gw, run)) == [("main", MAIN), ("retry", MAIN)]


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_a_short_wait_is_taken_and_the_same_model_asked_again(gateway_db: BudgetDb, wire: Wire) -> None:
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Error(503, "busy", retry_after="4"), Text(FOX)], SqlUnitOfWorkFactory(engine), fallbacks=[NEXT])
        return gw, await _answer(gw, run, True)

    gw, output = gateway_db.run(go)
    assert output == FOX and gw.waits == [4.0]
    assert _asked(_attempts(gateway_db, gw, run)) == [("main", MAIN), ("retry", MAIN)]


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_attack_a_next_model_with_no_key_is_not_a_model_to_go_to(gateway_db: BudgetDb, wire: Wire) -> None:
    """A deployment with one key names a second provider it has no key for. To leave the first provider for that one would end the
    run ("the AI service is not set up"), where the wait saves it: the wait is taken, as with no model left."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Error(521, "web server is down", retry_after="120"), Text(FOX)], SqlUnitOfWorkFactory(engine),
                     fallbacks=[NEXT], provider_changes={NEXT: {"api_key": None, "key_source": _no_key}})
        return gw, await _answer(gw, run, True)

    gw, output = gateway_db.run(go)
    assert output == FOX and gw.waits == [120.0]
    assert _asked(_attempts(gateway_db, gw, run)) == [("main", MAIN), ("retry", MAIN)]


def test_the_longest_wait_leaves_our_own_first_backoff_alone() -> None:
    """The rule is about the length of the wait, whoever set it. Our own first backoff (2 to 3 s) is under it, so a passing error
    still gets its one retry on the same model; the bound itself is still waited."""
    assert BACKOFF_BASE_S * 1.5 < LONGEST_WAIT_S
    for kind in ("overloaded", "server", "timeout"):
        assert next_step(kind, 1, fallback_left=True, wait_s=LONGEST_WAIT_S) is Step.RETRY
        assert next_step(kind, 1, fallback_left=True, wait_s=LONGEST_WAIT_S + 0.1) is Step.SWITCH
        assert next_step(kind, 1, fallback_left=False, wait_s=600.0) is Step.RETRY


# --------------------------------------------------------------------------------------------
# No first token.
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("silence", ["no event", "opened"])
@pytest.mark.parametrize("wire", WIRES)
def test_a_model_that_does_not_start_its_answer_is_left_for_the_next_one(gateway_db: BudgetDb, wire: Wire, silence: str) -> None:
    """HTTP 200, then only keep-alives: before any event, or after the event that opens the stream and says nothing yet
    (`message_start`, an empty role chunk). The attempt is cut `FIRST_TOKEN_S` after it was sent, the same model is not asked
    again, and the cut attempt keeps its whole hold: nobody knows what the provider bills for it."""
    run = gateway_db.seed_run()
    clock = VirtualClock()
    opening = _at_once(_opening(wire)[:1])
    silent = (keep_alives_only(clock, 400.0) if silence == "no event" else
              Paced(tuple([(12.0, opening[0][1])] + _keep_alives(400.0)), clock))

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [silent, Text(FOX)], SqlUnitOfWorkFactory(engine), fallbacks=[NEXT], progress_clock=clock,
                     unbilled_errors_source="the provider's page: an error response is not billed")
        events, result = await _run(gw, run_deps(run))
        return gw, events, result.output

    gw, events, output = gateway_db.run(go)
    assert clock.cuts == [FIRST_TOKEN_S]
    assert output == FOX and gw.waits == []
    first, second = _attempts(gateway_db, gw, run)
    assert _asked([first, second]) == [("main", MAIN), ("fallback", NEXT)]
    assert _held(first) and second["status"] == "settled"
    assert [event["attempt_id"] for event in gateway_db.events(run) if event["type"] == "attempt.unsettled"] == [first["attempt_id"]]
    if silence == "no event":
        assert _heard(events) == FOX, "the next model's answer is streamed to the reader as it is written"


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_two_silent_models_are_left_in_turn_and_the_last_one_has_the_whole_read_window(gateway_db: BudgetDb, wire: Wire) -> None:
    """The third model starts after 100 s: nobody is left to go to, so it is waited for."""
    run = gateway_db.seed_run()
    clock = VirtualClock()
    late = keep_alives_only(clock, 100.0, then=[*_opening(wire), _delta(wire, "text", FOX), *_closing(wire)])

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [keep_alives_only(clock, 400.0), keep_alives_only(clock, 400.0), late], SqlUnitOfWorkFactory(engine),
                     fallbacks=[NEXT, THIRD], progress_clock=clock)
        return gw, await _answer(gw, run, True)

    gw, output = gateway_db.run(go)
    assert output == FOX and clock.cuts == [FIRST_TOKEN_S, 2 * FIRST_TOKEN_S]
    assert _asked(_attempts(gateway_db, gw, run)) == [("main", MAIN), ("fallback", NEXT), ("fallback", THIRD)]


@pytest.mark.postgres
@pytest.mark.parametrize("kind", ["text", "thinking"])
@pytest.mark.parametrize("wire", WIRES)
def test_attack_a_slow_answer_that_has_started_is_not_cut(gateway_db: BudgetDb, wire: Wire, kind: str) -> None:
    """Pieces 28 s apart with another model left, thinking or text: every gap after the first token has the whole read window, and
    the answer is the first model's."""
    run = gateway_db.seed_run()
    clock = VirtualClock()
    slow = _slow(wire, clock, kind, [*FOX[:3], FOX[3:]] if kind == "text" else ["one", "two", "three"], FIRST_TOKEN_S - 2.0,
                 block=kind)
    later = Paced(tuple(_at_once(_opening(wire, kind)) + [(1.0, _delta(wire, kind, "the ")), (STALE_READ_S - 1.0, PING),
                                                          (0.5, _delta(wire, "text" if wire == "openai" else kind, "end"))]
                        + _at_once(_closing(wire))), clock)

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [slow, later] if kind == "text" else [slow], SqlUnitOfWorkFactory(engine), fallbacks=[NEXT],
                     progress_clock=clock)
        first = await _answer(gw, run, True)
        return gw, first, await _answer(gw, run, True) if kind == "text" else "the end"

    gw, first, second = gateway_db.run(go)
    assert (first, second) == (FOX, "the end") and clock.cuts == []
    assert {request["model"] for request in _attempts(gateway_db, gw, run)} == {MAIN}


@pytest.mark.postgres
@pytest.mark.parametrize("silence", ["no event", "opened"])
def test_attack_a_silent_model_is_waited_for_when_the_next_one_has_no_key(gateway_db: BudgetDb, silence: str) -> None:
    run = gateway_db.seed_run()
    clock = VirtualClock()
    silent = keep_alives_only(clock, 400.0) if silence == "no event" else _stalled("anthropic", clock)

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway("anthropic", [silent, Text(FOX)], SqlUnitOfWorkFactory(engine), fallbacks=[NEXT], progress_clock=clock,
                     provider_changes={NEXT: {"api_key": None, "key_source": _no_key}})
        return gw, await _answer(gw, run, True)

    gw, output = gateway_db.run(go)
    assert output == FOX and clock.cuts == [STALE_READ_S]
    assert _asked(_attempts(gateway_db, gw, run)) == [("main", MAIN), ("retry", MAIN)]


# --------------------------------------------------------------------------------------------
# How long each role waits for its first token.
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("thinking,expected", [
    (None, FIRST_TOKEN_S), ("off", FIRST_TOKEN_S), ("low", FIRST_TOKEN_S),
    ("medium", LONG_THINKING_FIRST_TOKEN_S), ("high", LONG_THINKING_FIRST_TOKEN_S),
])
def test_an_agent_set_to_think_long_is_given_longer(gateway_db: BudgetDb, thinking: str | None, expected: float) -> None:
    """The composer says it, per role; the gateway knows no role's name. A provider may send nothing while the model thinks."""

    async def go(engine: AsyncEngine) -> Any:
        made = Composer(client_id="c1", deploy=load_deploy(DEV_DEPLOY), units=SqlUnitOfWorkFactory(engine),
                        budget=make_budget(RecordingEmit()), secrets=_secrets(), ceiling=_ceiling,
                        http_client=httpx.AsyncClient(), _thinking=None if thinking is None else {"main": thinking})
        return await made.assemble(await made.register(_spec()))

    assert gateway_db.run(go).engine.model.first_token_s == expected


def test_the_brain_is_given_longer() -> None:
    """Its design turns think for a minute and more over a large prompt before the first token."""
    brain = AgentSpec.model_validate(yaml.safe_load((REPO / "clients/brain/agent.yaml").read_text(encoding="utf-8")))
    assert _first_token_s(brain, None) == LONG_THINKING_FIRST_TOKEN_S > FIRST_TOKEN_S
    assert LONG_THINKING_FIRST_TOKEN_S < STALE_READ_S, "a bound above the read window would never be the one that cuts"
