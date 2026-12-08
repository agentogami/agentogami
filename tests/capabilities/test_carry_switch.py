"""review 1 of p13 (minors 1 and 2) and its safe cut: the carry of an unchanged set and world is OFF in the brain's p13 spec
until its fixes are reviewed; where a spec switches it on, only eval_run gets it (never run_agent_test, which the publication fence
does not admit), and the publication fence admits eval_run only for a store built with the carry on."""
import types

import pytest
import yaml

from agentogami.capabilities.quality.evaluation import make_evaluation_tools
from agentogami.contracts import ToolOutcome
from agentogami.hosts.quality import publication_tools


def test_the_publication_fence_admits_eval_run_only_where_the_carry_is_on():
    assert "eval_run" not in publication_tools(carry=False)
    assert "eval_run" in publication_tools(carry=True)
    assert publication_tools(carry=True) - {"eval_run"} == publication_tools(carry=False)


def test_only_eval_run_gets_the_carry_never_its_older_name():
    called = []

    class Service:
        async def admit(self, action):
            return ToolOutcome.success(model_result={"evaluation_id": "e1"})

    async def carry(action, named):
        called.append(action.prepared.tool)

    tools = {binding.spec.name: binding for binding in make_evaluation_tools(Service(), carry=carry)}
    from agentogami.testing.db import run_async

    def action(tool):
        prepared = types.SimpleNamespace(tool=tool, args={"workspace_id": "w1", "set_version": "a" * 64, "set_sha256": "b" * 64,
                                                          "fixture_version": "c" * 64, "fixture_sha256": "d" * 64})
        return types.SimpleNamespace(prepared=prepared)
    import agentogami.capabilities.quality.workspace_arg as arg
    original = arg.bound_args
    arg.bound_args = lambda prepared: dict(prepared.args)
    try:
        run_async(tools["run_agent_test"].fn(action("run_agent_test"), None))
        assert called == [], "run_agent_test never carries"
        run_async(tools["eval_run"].fn(action("eval_run"), None))
        assert called == ["eval_run"]
    finally:
        arg.bound_args = original


def test_the_p13_spec_ships_the_carry_switched_off():
    from pathlib import Path
    spec = yaml.safe_load((Path(__file__).resolve().parents[2] / "clients" / "brain" / "agent.yaml").read_text(encoding="utf-8"))
    assert spec["version"] == "v0-p13-scaffold1"
    assert spec["capabilities"]["quality"].get("carry_unchanged_for_build", False) is False


def _live_fakes(monkeypatch, tool):
    """The publication fence's live check with every condition but the tool's met (a quality invocation of this very action)."""
    import asyncio
    import agentogami.hosts.quality as quality
    identity = types.SimpleNamespace(run_id="r1", generation=1)
    deps = types.SimpleNamespace(identity=identity, stop=types.SimpleNamespace(is_set=lambda: False))
    authority = types.SimpleNamespace(active=True, capability="quality", cancelled=lambda: False, deps=deps, key=("k", "c1"))
    action = types.SimpleNamespace(prepared=types.SimpleNamespace(tool=tool, call_key=("r1", "c1")), generation=1)

    async def scenario():
        task = asyncio.current_task()
        call = types.SimpleNamespace(active=True, authority=authority, task=task, done=False)
        call.task = task
        monkeypatch.setattr(quality, "namespace_context", lambda: (authority, call))
        monkeypatch.setattr(quality, "authorized_action", lambda: action)
        bound = quality._BoundQuality(host=None, registry=None, spec_ref=None)
        results = []
        for carry in (False, True):
            token = quality._CARRY_OPEN.set(carry)
            try:
                bound.live(action)
                results.append("admitted")
            except quality.GuardViolation:
                results.append("refused")
            finally:
                quality._CARRY_OPEN.reset(token)
        return results
    from agentogami.testing.db import run_async
    return run_async(scenario())


def test_second_review_an_eval_run_action_is_refused_by_the_fence_unless_its_store_opened_with_the_carry(monkeypatch):
    """Second review of p13, finding 2: the fence's own live check admits eval_run only inside a transaction a carry-on store opened
    (`_QualityStore.transaction` sets `_CARRY_OPEN`), so it is strictly no wider than before the branch."""
    assert _live_fakes(monkeypatch, "eval_run") == ["refused", "admitted"]
    assert _live_fakes(monkeypatch, "approve_quality_set") == ["admitted", "admitted"], "the other tools as before"
