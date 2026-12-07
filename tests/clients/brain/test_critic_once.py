"""B2-08: ask_critic is declared READ, but each call starts a durable critic run, spends a judge-model call and one
improvement round, and its run key is a fresh uuid4. A repeated call (the model asking twice in one response, or again in the
same run) spent again.

The smallest honest fix is a per-run cap: one critic run for each (task, evaluation, baseline) in a run. A repeat returns the
findings the first call got and asks nobody; a different evaluation is another round and runs. The reference: hermes-agent@0a374d16
tools/delegate_tool.py:delegate_task treats a child run as a side effect (never repeated for the same task in a batch); a repeat
spends one round at most, so the cost the finding names is gone while the class stays READ (its result is data, no operation row).
"""
import asyncio
import json

import pytest

from brain import improvement_tools as tools


class Critique:
    no_improvement_found = False
    refused = None

    def model_dump(self, mode):
        return {"findings": [{"n": 1}]}


class Refusal:
    refused = "the evaluation is not finished"


class FakeImprovement:
    def __init__(self, refuse=False, delay=0.0):
        self.calls, self.refuse, self.delay = [], refuse, delay

    async def critique(self, task, evaluation, baseline=None):
        self.calls.append((task, evaluation, baseline))
        await asyncio.sleep(self.delay)
        return Refusal() if self.refuse else Critique()


@pytest.fixture(autouse=True)
def _fresh():
    tools._ASKED.clear()
    yield
    tools._ASKED.clear()


def test_a_repeated_ask_in_one_run_returns_the_first_findings_and_asks_nobody():
    improvement = FakeImprovement()

    async def twice():
        first = await tools._ask_once("run-1", {"task": "t", "evaluation_id": "e"}, improvement)
        second = await tools._ask_once("run-1", {"task": "t", "evaluation_id": "e"}, improvement)
        return first, second
    first, second = asyncio.run(twice())
    assert first.kind.value == "success" and second.model_result == first.model_result
    assert improvement.calls == [("t", "e", None)], "the critic was asked once"


def test_two_identical_asks_at_the_same_time_run_the_critic_once():
    improvement = FakeImprovement(delay=0.05)

    async def together():
        return await asyncio.gather(*[tools._ask_once("run-1", {"task": "t", "evaluation_id": "e"}, improvement)
                                      for _ in range(3)])
    results = asyncio.run(together())
    assert len(improvement.calls) == 1 and len({r.model_result for r in results}) == 1


def test_another_evaluation_or_baseline_or_run_is_another_round_and_asks_again():
    improvement = FakeImprovement()

    async def many():
        await tools._ask_once("run-1", {"task": "t", "evaluation_id": "e1"}, improvement)
        await tools._ask_once("run-1", {"task": "t", "evaluation_id": "e2"}, improvement)
        await tools._ask_once("run-1", {"task": "t", "evaluation_id": "e1", "baseline_evaluation_id": "b"}, improvement)
        await tools._ask_once("run-2", {"task": "t", "evaluation_id": "e1"}, improvement)
    asyncio.run(many())
    assert len(improvement.calls) == 4


def test_a_refusal_is_not_remembered_so_the_ask_can_be_made_again_once_it_can_run():
    improvement = FakeImprovement(refuse=True)

    async def twice():
        first = await tools._ask_once("run-1", {"task": "t", "evaluation_id": "e"}, improvement)
        second = await tools._ask_once("run-1", {"task": "t", "evaluation_id": "e"}, improvement)
        return first, second
    first, second = asyncio.run(twice())
    assert first.kind.value == second.kind.value == "no_effect_failure"
    assert json.loads(first.model_result)["error"] == "the evaluation is not finished"
    assert len(improvement.calls) == 2, "nothing was spent by a refusal, so asking again is allowed"


def test_the_description_tells_the_model_a_repeat_costs_nothing_and_the_class_is_unchanged():
    from agentogami.kernel.compose.tools import collect_bindings
    from brain.kernel import MODULE
    [binding] = [found for found in collect_bindings((MODULE,)) if found.spec.name == "ask_critic"]
    import inspect
    assert "the same findings" in " ".join(inspect.getdoc(binding.fn).split())
    assert binding.spec.effect.value == "read"
