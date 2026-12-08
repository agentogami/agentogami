"""A run never completes with the gateway's identity as its answer (context/identity.py).

Owner's chat with the first client's agent, 2026-11-08 (agent-aqt4aa): "گزارش کره جنوبی" was answered "I'm Claude Code,
Anthropic's official Claude command-line tool ...". The kernel refuses that reply with a `ModelRetry`; the SDK asks again
with the retry prompt as the request's last message, within the run's output retries.

Every test runs on the real `Composer` and the census transport (`execute_harness`).
"""

from __future__ import annotations

from typing import Any

import pytest
import runtime_probe_tools  # noqa: F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import Rig, Turn
from pydantic_ai.exceptions import UnexpectedModelBehavior
from runtime_harness import RuntimeDb

from agentogami.contracts import AgentAssembler, AssembledAgent, GovernanceBypass, SpecRef
from agentogami.kernel.compose.engine import OUTPUT_RETRIES
from agentogami.kernel.context.identity import IDENTITY_RETRY, IdentityCheck
from agentogami.kernel.context.recovery import RecoveryInRun

pytestmark = pytest.mark.postgres

LEAK = ("I'm Claude Code, Anthropic's official Claude command-line tool. I can help you write code, run commands, edit "
        "files, debug issues, and handle other development tasks. What can I help you with?")
ANSWER = "The South Korea report describes KOSBIR, KOTEC and the other support programs."


def ended(runtime_db: RuntimeDb, run_id: str) -> tuple[object, object]:
    run = runtime_db.run_row(run_id)
    return run["status"], run["result"]


def test_a_reply_that_claims_to_be_claude_code_is_asked_again_and_the_run_completes_with_its_own_answer(
        runtime_db: RuntimeDb) -> None:
    rig = Rig(runtime_db, [Turn(text=LEAK), Turn(text=ANSWER)])

    outcome = rig.execute("گزارش کره جنوبی")

    assert outcome.error is None
    assert ended(runtime_db, outcome.lease.run_id) == ("completed", ANSWER)
    assert len(rig.census.requests) == 2
    retry = rig.census.requests[1].body.decode()
    assert IDENTITY_RETRY in retry  # the retry prompt rides on the next request
    assert IDENTITY_RETRY not in rig.census.requests[0].body.decode()


def test_a_run_whose_every_reply_claims_to_be_claude_code_fails_and_never_completes_with_that_reply(
        runtime_db: RuntimeDb) -> None:
    """Every try leaks: the output retries are spent (`OUTPUT_RETRIES`, 3), the SDK raises `UnexpectedModelBehavior`, and
    runtime ends the run `failed`. Runtime's stopping rule keeps the run's own partial output as the failed run's result
    (`test_runtime_output_recovery.py`), which no public surface shows: the page and the widget answer only a `done` run
    (`delivery_widget.py`), and `/v1` and MCP give a failed run no content (`delivery_openai.py:outcome`). So a visitor
    reads the page's failure line, never the gateway's identity; the durable events never carry the text."""
    rig = Rig(runtime_db, [Turn(text=LEAK)] * (OUTPUT_RETRIES + 1))

    outcome = rig.execute("گزارش کره جنوبی")

    assert isinstance(outcome.error, UnexpectedModelBehavior)
    run_id = outcome.lease.run_id
    status, _ = ended(runtime_db, run_id)
    assert status == "failed"
    assert len(rig.census.requests) == OUTPUT_RETRIES + 1
    assert all(IDENTITY_RETRY in request.body.decode() for request in rig.census.requests[1:])
    assert rig.events(run_id)[-1]["type"] == "run.failed"
    assert all("Claude Code" not in str(event["payload"]) for event in rig.events(run_id))


def test_an_answer_about_claude_code_completes_on_its_first_reply(runtime_db: RuntimeDb) -> None:
    text = "Claude Code is Anthropic's command-line tool; the documents do not cover it."
    rig = Rig(runtime_db, [Turn(text=text)])

    outcome = rig.execute("what is claude code?")

    assert outcome.error is None
    assert ended(runtime_db, outcome.lease.run_id) == ("completed", text)
    assert len(rig.census.requests) == 1


class _Seen:
    """The composer, keeping the engine it assembled for the test to read."""

    def __init__(self, composer: AgentAssembler) -> None:
        self._composer = composer
        self.engines: list[Any] = []

    async def assemble(self, spec_ref: SpecRef) -> AssembledAgent:
        assembled = await self._composer.assemble(spec_ref)
        self.engines.append(assembled.engine)
        return assembled


def test_every_composed_engine_carries_the_identity_check_right_after_the_recovery_check(runtime_db: RuntimeDb) -> None:
    rig = Rig(runtime_db, [Turn(text=ANSWER)])
    seen: list[_Seen] = []

    def keep(composer: AgentAssembler) -> _Seen:
        seen.append(_Seen(composer))
        return seen[-1]

    outcome = rig.execute(assembler=keep)

    assert outcome.error is None
    [engine] = seen[0].engines
    top = list(engine.root_capability.capabilities)
    at = next(index for index, cap in enumerate(top) if type(cap) is RecoveryInRun)
    assert type(top[at + 1]) is IdentityCheck


IDENTITY_REFUSAL = "capabilities: the identity check is missing (design section 10.1 L984)"  # compose/engine.py


class _IdentityDropped(_Seen):
    """The composer, with the assembled engine's identity check dropped after assembly (review of finding 5; the
    recovery check's `_RecoveryTampered`, test_runtime_output_recovery.py)."""

    async def assemble(self, spec_ref: SpecRef) -> AssembledAgent:
        assembled = await super().assemble(spec_ref)
        top = assembled.engine.root_capability.capabilities
        [at] = [index for index, cap in enumerate(top) if type(cap) is IdentityCheck]
        del top[at]
        return assembled


def test_an_engine_without_the_identity_check_is_refused_at_run_start(runtime_db: RuntimeDb) -> None:
    """Run start holds the check (G12): an engine whose identity check was dropped after assembly never sends a request."""
    rig = Rig(runtime_db, [Turn(text="never asked")])

    outcome = rig.execute(assembler=_IdentityDropped)

    assert isinstance(outcome.error, GovernanceBypass)
    assert str(outcome.error) == IDENTITY_REFUSAL, outcome.error
    assert rig.census.requests == []
