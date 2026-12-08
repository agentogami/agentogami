"""A careful caller's argument form that loses nothing (a bare value where a list
is declared) is repaired by dispatch before it would be refused, and the repaired arguments are the call's from then on: the
ones prepared, digested (what an approval binds) and executed. A refusal with nothing lossless to repair stays the SDK's
counted retry and runs nothing. Through compose, on the census transport (`test_tool_exposure.py`'s harness)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import repair_probe_tools
from context_harness import BudgetDb, example
from pydantic_ai.messages import ModelRequest, RetryPromptPart, ToolReturnPart
from sqlalchemy.ext.asyncio import AsyncEngine

from compose_harness import DEADLINE, RecordingEmit, Text, ToolCallCensus, ToolUse, composer, run_deps  # noqa: F401,E402

from agentogami.contracts import RunDeps, RunScope
from agentogami.kernel.compose import collect_bindings
from agentogami.kernel.dispatch.prepare import action_digest
from agentogami.kernel.policy import root_scope
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import ToolCensus

from test_tool_exposure import LIMITS, USAGE_LIMITS, _deploy_on, _scope


def _drive(db: BudgetDb, turns: list[Any]):
    repair_probe_tools.PREPARED.clear()
    run = db.seed_run()
    deps = run_deps(run, _scope(), scopes=("probe.read",))
    specs = [binding.spec for binding in collect_bindings(["repair_probe_tools"])]
    deps = RunDeps(identity=deps.identity, scope=root_scope(deps.identity.principal, specs, LIMITS, DEADLINE), stop=deps.stop)
    census = ToolCallCensus("anthropic", turns)
    spec = example(name="argument-repair", tools={"modules": ["repair_probe_tools"]}, audience="internal")

    async def ceiling(_: Any) -> RunScope:
        return deps.scope

    async def go(engine: AsyncEngine):
        made = composer(SqlUnitOfWorkFactory(engine), deploy=_deploy_on("anthropic"),
                        http_client=httpx.AsyncClient(transport=census), ceiling=ceiling, observer=ToolCensus())
        assembled = await made.assemble(await made.register(spec))
        result = await assembled.engine.run("Figures, please.", deps=deps, usage_limits=USAGE_LIMITS)
        return result.all_messages()

    return deps, db.run(go)


def _parts(messages, kind):
    return [part for message in messages if isinstance(message, ModelRequest) for part in message.parts if isinstance(part, kind)]


@pytest.mark.postgres
def test_d749_a_bare_value_for_a_list_runs_as_a_one_item_list_and_that_list_is_what_is_digested(context_db: BudgetDb) -> None:
    deps, messages = _drive(context_db, [ToolUse("shop_figures", {"shops": "Harbour shop"}), Text("done")])
    assert not _parts(messages, RetryPromptPart), "the call was not refused"
    [(prepared, digest)] = repair_probe_tools.PREPARED
    assert json.loads(json.dumps(prepared)) == {"shops": ["Harbour shop"]}, "the arguments prepared and executed are the repaired ones"
    assert digest == action_digest(deps.identity.principal, tool="shop_figures", version="1", args={"shops": ["Harbour shop"]},
                                   resource=None, preconditions={}), "what an approval binds is what ran"
    [answer] = _parts(messages, ToolReturnPart)
    assert answer.content == "figures of Harbour shop"


@pytest.mark.postgres
def test_d749_attack_a_refusal_with_no_lossless_repair_stays_a_retry_and_runs_nothing(context_db: BudgetDb) -> None:
    _, messages = _drive(context_db, [ToolUse("shop_figures", {"shops": "Harbour shop", "shops_": "x"}), Text("done")])
    assert repair_probe_tools.PREPARED == [], "nothing ran"
    [retry] = _parts(messages, RetryPromptPart)
    assert "extra_forbidden" in json.dumps(retry.content) or "Extra inputs" in json.dumps(retry.content), retry.content
