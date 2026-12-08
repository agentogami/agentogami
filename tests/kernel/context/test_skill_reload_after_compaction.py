"""Compaction says which skill texts the model no longer sees.

When a request shows an old `invoke_skill` result only as its reload marker, compaction records that call for the run, so the
next `invoke_skill` of that skill returns the full text again instead of the "already open above" stub. A skill text compaction
kept verbatim stays open (no record). Pattern from hermes-agent@0a374d16 tools/skills_tool_dedup.py:reset_skill_view_dedup
(called on context compression).
"""
import pytest
from pydantic_ai import RunContext
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.usage import RunUsage

from agentogami.capabilities.skills.loader import already_open
from agentogami.kernel import compose
from agentogami.kernel.context.compaction import pruned_skill_results
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census.models import CensusTransport, Text
from budget_harness import NOW
from compose_harness import RecordingEmit, fixed_ceiling, make_budget, run_deps
from test_compaction import _build_context, _project, _seed_history, _summarizer, _turns
from test_summary_validation import VALID_SUMMARY


@pytest.mark.postgres
@pytest.mark.parametrize("size", [5_000, 5_001])
def test_a_skill_text_compaction_cut_to_its_marker_is_loaded_in_full_again(context_db, size):
    db = context_db
    run = db.seed_run()
    messages = _turns(16_000)
    body = "OLD-SKILL-" + "s" * (size - len("OLD-SKILL-"))
    messages[1].parts.append(ToolCallPart("invoke_skill", {"name": "guide"}, "old-skill"))
    messages[2].parts[:0] = [ToolReturnPart("invoke_skill", body, "old-skill")]
    _seed_history(db, run, messages)
    transport = CensusTransport("anthropic", [Text(VALID_SUMMARY)])

    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        model = _summarizer(units, transport, make_budget(RecordingEmit()))
        processor = compose.build_compaction(_build_context(model), units=units, window=80_000, clock=lambda: NOW)
        ctx = RunContext(deps=run_deps(run, await fixed_ceiling()(None)), model=model, usage=RunUsage())
        assert pruned_skill_results(run.run_id) == frozenset(), "nothing recorded before a request"
        await _project(processor, ctx, messages, ModelRequestParameters())
        pruned = pruned_skill_results(run.run_id)
        # the originals still hold the body: only the record tells the skill tool the model no longer sees it
        assert already_open(messages, "guide", body, pruned) is (size == 5_000), (size, pruned)
        assert pruned == (frozenset({"old-skill"}) if size == 5_001 else frozenset())
    db.run(scenario)


@pytest.mark.postgres
def test_a_family_opened_before_a_compaction_stays_offered_after_it(context_db):
    """The opened families are read from the run's originals, which compaction never changes; the wire copy may show the
    playbook only as its reload marker, and its tools are still offered."""
    from pydantic_ai.messages import ModelMessagesTypeAdapter
    from agentogami.kernel.compose.on_demand import offered, opened_skills
    db = context_db
    run = db.seed_run()
    messages = _turns(16_000)
    body = "CONNECTIONS-PLAYBOOK-" + "c" * 6_000
    messages[1].parts.append(ToolCallPart("invoke_skill", {"name": "connections"}, "opened"))
    messages[2].parts[:0] = [ToolReturnPart("invoke_skill", body, "opened")]
    _seed_history(db, run, messages)
    original = ModelMessagesTypeAdapter.dump_json(messages)
    transport = CensusTransport("anthropic", [Text(VALID_SUMMARY)])

    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        model = _summarizer(units, transport, make_budget(RecordingEmit()))
        processor = compose.build_compaction(_build_context(model), units=units, window=80_000, clock=lambda: NOW)
        ctx = RunContext(deps=run_deps(run, await fixed_ceiling()(None)), model=model, usage=RunUsage(), messages=messages)
        projected = await _project(processor, ctx, messages, ModelRequestParameters())
        shown = {p.tool_call_id: p.content for m in projected for p in m.parts if isinstance(p, ToolReturnPart)}
        assert shown["opened"].startswith("[SKILL_PRUNED:"), "the wire copy shows the playbook as its marker"
        assert ModelMessagesTypeAdapter.dump_json(ctx.messages) == original, "the run's originals are unchanged"
        assert offered({"test_connection": frozenset({"connections"})}, opened_skills(ctx.messages), "test_connection")
    db.run(scenario)
