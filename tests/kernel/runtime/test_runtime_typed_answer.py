"""A typed agent's run (`AgentSpec.output`; context/typed_answer.py, events/answer_schema.py, runtime's end of a run).

Every test runs on the real `Composer` and the census transport (`execute_harness`), so the check is the one compose builds,
inside the SDK's own output retries (`OUTPUT_RETRIES`, 3), and the end is runtime's.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
import runtime_probe_tools  # noqa: F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import LIMITS, LOOK, Call, CountingBudget, Rig, Turn, spec
from runtime_harness import RuntimeDb

from agentogami.contracts import AgentSpec
from agentogami.kernel.compose.engine import OUTPUT_RETRIES
from agentogami.kernel.context.identity import IdentityCheck
from agentogami.kernel.context.typed_answer import TypedAnswerCheck
from agentogami.kernel.events.answer_schema import OutputInvalid

pytestmark = pytest.mark.postgres

INVOICE = {
    "type": "object",
    "required": ["number", "total"],
    "properties": {"number": {"type": "string"}, "total": {"type": "number"}, "key": {"type": "string", "pattern": "^sk-"}},
    "additionalProperties": False,
}
GOOD = '{"number": "INV-7", "total": 120.5}'
# The value the model wrote must never reach the retry prompt, an event or the stored result
WRONG = '{"number": "INV-7", "total": "PRIVATE-VALUE-4471"}'


def typed(always: bool = False) -> AgentSpec:
    raw = spec().model_dump(mode="json")
    raw["output"] = {"schema": INVOICE, "always": always}
    return AgentSpec.model_validate(raw)


def ended(rig: Rig, run_id: str) -> tuple[Any, Any]:
    run = rig.db.run_row(run_id)
    return run["status"], run["result"]


def failed_reason(rig: Rig, run_id: str) -> dict[str, Any]:
    [failed] = [event for event in rig.events(run_id) if event["type"] == "run.failed"]
    return failed["payload"]


def test_a_wrong_answer_is_asked_again_and_the_run_stores_the_bare_json_of_the_right_one(runtime_db: RuntimeDb) -> None:
    rig = Rig(runtime_db, [Turn(text=WRONG), Turn(text="```json\n" + GOOD + "\n```")], agent=typed())

    outcome = rig.execute("read the invoice")

    assert outcome.error is None
    assert ended(rig, outcome.lease.run_id) == ("completed", GOOD), "the bare JSON text, the fence taken off"
    assert len(rig.census.requests) == 2
    retry = json.dumps(json.loads(rig.census.requests[1].body)["messages"][-1])   # the request's last message: the retry prompt
    assert "$.total must be of type" in retry and "PRIVATE-VALUE-4471" not in retry, \
        "the retry prompt names the place and the rule, never the value"


def test_four_wrong_answers_fail_the_run_output_invalid_and_no_prose_is_stored(runtime_db: RuntimeDb) -> None:
    """The attack: a model that never matches the schema. The fourth wrong answer is the last the output budget allows: the
    check raises `OutputInvalid`, the run ends `failed` with the registry's `output_invalid`, and its result is empty (not the
    last attempt, which is not the answer)."""
    prose = "I could not read the total, sorry. PRIVATE-VALUE-4471"
    rig = Rig(runtime_db, [Turn(text=WRONG)] * OUTPUT_RETRIES + [Turn(text=prose)], agent=typed(always=True))

    outcome = rig.execute("read the invoice")

    assert isinstance(outcome.error, OutputInvalid)
    run_id = outcome.lease.run_id
    assert ended(rig, run_id) == ("failed", None)
    assert len(rig.census.requests) == OUTPUT_RETRIES + 1
    payload = failed_reason(rig, run_id)
    assert (payload["error"], payload["reason"]) == ("OutputInvalid", "output_invalid")
    assert all("PRIVATE-VALUE" not in json.dumps(event["payload"]) for event in rig.events(run_id))


def test_prose_passes_when_always_is_false_and_goes_back_when_it_is_true(runtime_db: RuntimeDb) -> None:
    question = "Which invoice do you mean: the March one or the April one?"
    loose = Rig(runtime_db, [Turn(text=question)], agent=typed())
    outcome = loose.execute("read the invoice")
    assert outcome.error is None and ended(loose, outcome.lease.run_id) == ("completed", question)

    strict = Rig(runtime_db, [Turn(text=question), Turn(text=GOOD)], agent=typed(always=True))
    outcome = strict.execute("read the invoice")
    assert outcome.error is None and ended(strict, outcome.lease.run_id) == ("completed", GOOD)
    assert "was not a JSON object" in strict.census.requests[1].body.decode()


def test_an_answer_that_redaction_changes_fails_the_run_output_invalid(runtime_db: RuntimeDb) -> None:
    """The check passed on the model's text, but the stored result is redacted: a secret-shaped value becomes `[REDACTED]`, which
    no longer matches `^sk-`. Runtime validates once more after redaction, so the run fails as the check would, and the
    redacted JSON is not stored as if it were a valid answer."""
    leaked = json.dumps({"number": "INV-7", "total": 1, "key": "sk-ant-api03-" + "A" * 40})
    rig = Rig(runtime_db, [Turn(text=leaked)], agent=typed())

    outcome = rig.execute("read the invoice")

    run_id = outcome.lease.run_id
    assert ended(rig, run_id) == ("failed", None)
    assert failed_reason(rig, run_id)["reason"] == "output_invalid"
    assert len(rig.census.requests) == 1, "the model's text matched: no retry"


def test_the_step_limit_summary_of_a_typed_agent_ends_limit_reached_not_failed(runtime_db: RuntimeDb) -> None:
    """The summary's answer is prose by design. The check is skipped once the run's stop is set, so a typed agent with
    `always` still ends `limit_reached(tool_calls)` with its summary, after one summary request and no re-ask, even when
    earlier wrong answers spent the whole output budget (the check would otherwise fail the run `output_invalid`)."""
    limits = LIMITS.model_copy(update={"tool_calls": 2})
    batch = tuple(Call(LOOK, {"key": f"k{n}"}) for n in range(3))
    turns = [*[Turn(text=WRONG)] * OUTPUT_RETRIES, Turn(calls=batch), Turn(text="Stopped: k0 to k2 are left.")]
    rig = Rig(runtime_db, turns, limits=limits, agent=typed(always=True))

    outcome = rig.execute(budget_type=CountingBudget)

    assert outcome.error is None
    run = rig.db.run_row(outcome.lease.run_id)
    assert (run["status"], run["limit_reason"]) == ("limit_reached", "tool_calls")
    assert len(rig.census.requests) == OUTPUT_RETRIES + 2


def test_the_typed_answer_check_follows_the_identity_check_only_in_a_typed_agent(runtime_db: RuntimeDb) -> None:
    engines: list[Any] = []

    def keep(composer):
        class Seen:
            async def assemble(self, spec_ref):
                assembled = await composer.assemble(spec_ref)
                engines.append(assembled)
                return assembled
        return Seen()

    assert Rig(runtime_db, [Turn(text=GOOD)], agent=typed()).execute(assembler=keep).error is None
    assert Rig(runtime_db, [Turn(text=GOOD)]).execute(assembler=keep).error is None
    typed_agent, plain = engines
    top = list(typed_agent.engine.root_capability.capabilities)
    at = next(index for index, cap in enumerate(top) if type(cap) is IdentityCheck)
    assert type(top[at + 1]) is TypedAnswerCheck and typed_agent.output is not None
    assert not any(type(cap) is TypedAnswerCheck for cap in plain.engine.root_capability.capabilities)
    assert plain.output is None
