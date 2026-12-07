"""T04.72: validate structured summaries and protected final projections."""
import pytest
import json
from dataclasses import replace
from pydantic_ai import RunContext
from pydantic_ai.messages import ModelMessagesTypeAdapter
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.usage import RunUsage
from sqlalchemy import select

from agentogami.kernel import compose
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.testing.census.models import CensusTransport, Text
from budget_harness import NOW
from compose_harness import RecordingEmit, fixed_ceiling, make_budget, run_deps
from test_compaction import _build_context, _project, _seed_history, _summarizer, _turns


# Independent expected contract: brain-growth4.5 / Hermes template sections.
SUMMARY_HEADINGS = (
    "Goal", "Constraints & Preferences", "Completed Actions", "Active State", "Blocked",
    "Key Decisions", "Errors & Fixes", "Resolved Questions", "Relevant Files", "Critical Context",
)
VALID_SUMMARY = "\n\n".join("## " + heading + "\nNone." for heading in SUMMARY_HEADINGS)


@pytest.mark.postgres
@pytest.mark.parametrize("bad", ["missing-goal", "over-cap", "fenced-goal", "empty-constraints", "reordered"])
def test_summary_missing_protected_item_rejected(context_db, bad):
    db = context_db
    run = db.seed_run()
    messages = _turns(19_000)
    _seed_history(db, run, messages)
    original = ModelMessagesTypeAdapter.dump_json(messages)
    summary = {
        "missing-goal": VALID_SUMMARY.replace("## Goal\nNone.\n\n", ""),
        "over-cap": VALID_SUMMARY + "\n" + "x" * 40_001,
        "fenced-goal": VALID_SUMMARY.replace("## Goal\nNone.", "```\n## Goal\nNone.\n```"),
        "empty-constraints": VALID_SUMMARY.replace("## Constraints & Preferences\nNone.", "## Constraints & Preferences"),
        "reordered": VALID_SUMMARY.replace("## Goal", "## Active State", 1),
    }[bad]
    transport = CensusTransport("anthropic", [Text(summary)])
    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        model = _summarizer(units, transport, make_budget(RecordingEmit()))
        processor = compose.build_compaction(_build_context(model), units=units, window=100_000, clock=lambda: NOW)
        ctx = RunContext(deps=run_deps(run, await fixed_ceiling()(None)), model=model, usage=RunUsage(), messages=messages)
        projected = await _project(processor, ctx, messages, ModelRequestParameters())
        assert ModelMessagesTypeAdapter.dump_json(projected) == original, "bad summary must fall back to unchanged history"
        async with units(run.scope) as uow:
            saved = (await uow.session.execute(select(tables.history_projections).where(
                tables.history_projections.c.run_id == run.run_id))).all()
        assert saved == [], "a rejected summary must never become a stored projection"
    db.run(scenario)
    assert len(transport.requests) == 1
    assert ModelMessagesTypeAdapter.dump_json(messages) == original


@pytest.mark.postgres
@pytest.mark.parametrize("size", [5_000, 5_001])
def test_old_skill_body_retains_exact_reload_marker_and_complete_parallel_group(context_db, size):
    from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
    from agentogami.kernel.context.pairs import split_pairs
    db = context_db
    run = db.seed_run()
    messages = _turns(16_000)
    body = "OLD-SKILL-EXACT-" + "s" * (size - len("OLD-SKILL-EXACT-"))
    recent = "RECENT-SKILL-EXACT-" + "r" * 6_001
    messages[1].parts.extend([ToolCallPart("invoke_skill", {"name": "guide"}, "old-skill"),
                              ToolCallPart("lookup", {}, "parallel")])
    messages[2].parts[:0] = [ToolReturnPart("invoke_skill", body, "old-skill"),
                             ToolReturnPart("lookup", "parallel exact result", "parallel")]
    messages += [ModelResponse(parts=[ToolCallPart("invoke_skill", {"name": "current"}, "new-skill")]),
                 ModelRequest(parts=[ToolReturnPart("invoke_skill", recent, "new-skill")])]
    _seed_history(db, run, messages)
    original = ModelMessagesTypeAdapter.dump_json(messages)
    transport = CensusTransport("anthropic", [Text(VALID_SUMMARY)])
    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        model = _summarizer(units, transport, make_budget(RecordingEmit()))
        processor = compose.build_compaction(_build_context(model), units=units, window=80_000, clock=lambda: NOW)
        ctx = RunContext(deps=run_deps(run, await fixed_ceiling()(None)), model=model, usage=RunUsage())
        projected = await _project(processor, ctx, messages, ModelRequestParameters())
        results = {p.tool_call_id: p.content for m in projected for p in m.parts if isinstance(p, ToolReturnPart)}
        marker = "[SKILL_PRUNED: content lost in compression; reload with invoke_skill(name='guide')]"
        assert results.get("old-skill") == (body if size == 5_000 else marker), "old skill bodies need exact retained prose or the canonical reload marker"
        assert results["new-skill"] == recent, "the current and two earlier turns stay whole"
        assert results["parallel"] == "parallel exact result"
        assert split_pairs(projected) == []
    db.run(scenario)
    assert len(transport.requests) == 1
    assert body not in transport.requests[0].body.decode(), "skill bodies are never summarized"
    assert ModelMessagesTypeAdapter.dump_json(messages) == original


@pytest.mark.postgres
@pytest.mark.parametrize("fault", ["objective", "unread", "unread-labels", "objective-no-fit"])
def test_final_projection_protected_check_follows_pairs_and_precedes_persistence(context_db, monkeypatch, fault):
    import httpx
    from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart, UserPromptPart
    from agentogami.contracts import Cost, LimitReached, Secret
    from agentogami.kernel.context import tail
    from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry
    from agentogami.kernel.gateway import ProviderModel, build_model
    from compose_harness import FAKE_KEY

    db = context_db
    run = db.seed_run()
    from sqlalchemy import update
    goal = "Preserve this exact original objective: café, reports only.\nDo not change its scope."
    db.execute(update(tables.runs).where(tables.runs.c.run_id == run.run_id).values(input=goal))
    messages = [*_turns(16_000), ModelResponse(parts=[ToolCallPart("lookup", {}, "unread-call")]),
                ModelRequest(parts=[ToolReturnPart("lookup", "UNREAD EXACT RESULT", "unread-call")])]
    _seed_history(db, run, messages)
    original = ModelMessagesTypeAdapter.dump_json(messages)
    transport = CensusTransport("anthropic", [Text(VALID_SUMMARY), Text("done")])
    # A projected copy is made by two producers, `with_head` (what the summary replaced, stated again after it) and
    # `with_tail` (the copy's own texts); the attack damages whichever runs
    producers = {"with_head": tail.with_head, "with_tail": tail.with_tail}
    def faulty_projection(history, *texts, _producer="with_tail"):
        # Deliberately faulty wire-copy producer, after pair validation. Both
        # sides of a tool group disappear together, so pairs alone cannot help.
        prepared = producers[_producer](history, *texts)
        if not any(any(key in (message.metadata or {}) for key in (
            "agentogami_history_projection", "agentogami_history_projection_pending")) for message in history):
            return prepared
        damaged = []
        for message in prepared:
            parts = []
            for part in message.parts:
                if fault.startswith("objective") and isinstance(part, UserPromptPart) and isinstance(part.content, str) and part.content.startswith("[protected context:"):
                    continue
                if fault == "unread" and isinstance(part, (ToolCallPart, ToolReturnPart)) and part.tool_call_id == "unread-call":
                    continue
                parts.append(part)
            damaged.append(replace(message, parts=parts))
        return damaged
    monkeypatch.setattr(tail, "with_tail", faulty_projection)
    monkeypatch.setattr(tail, "with_head", lambda history, *texts: faulty_projection(history, *texts, _producer="with_head"))
    if fault == "unread-labels":
        labelled = tail.labelled
        def faulty_labels(history, untrusted):
            prepared = labelled(history, untrusted)
            if not any("agentogami_history_projection_pending" in (m.metadata or {}) for m in history):
                return prepared
            return [replace(m, parts=[p for p in m.parts if not isinstance(p, (ToolCallPart, ToolReturnPart))
                                      or p.tool_call_id != "unread-call"]) for m in prepared]
        monkeypatch.setattr(tail, "labelled", faulty_labels)

    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        budget = make_budget(RecordingEmit())
        summary = _summarizer(units, transport, budget)
        main = build_model("main", ProviderModel(wire="anthropic", base_url="https://anthropic.test/api/anthropic",
            model_name="census-main", api_key=Secret(FAKE_KEY), max_output_tokens=10_000,
            window=64_000 if fault.endswith("no-fit") else 100_000),
            units=units, budget=budget, bound=lambda *_: Cost(amount=1_000, currency="USD"),
            cost=lambda _: Cost(amount=300, currency="USD"), http_client=httpx.AsyncClient(transport=transport))
        processor = compose.build_compaction(_build_context(summary), units=units, window=75_000, clock=lambda: NOW)
        status = tail.with_protected(tail.budget_status(budget, units, block=True), units, window=100_000)
        agent = compose.build_engine(name="protected-summary", model=main, kernel=KernelToolCapability(ToolRegistry()),
            instructions="test", status=status, context_processor=processor)
        if fault.endswith("no-fit"):
            with pytest.raises(LimitReached):
                await agent.run(goal, message_history=messages, deps=run_deps(run, await fixed_ceiling()(None), scopes=()))
        else:
            result = await agent.run(goal, message_history=messages, deps=run_deps(run, await fixed_ceiling()(None), scopes=()))
            assert result.output == "done"
        async with units(run.scope) as uow:
            saved = (await uow.session.execute(select(tables.history_projections).where(
                tables.history_projections.c.run_id == run.run_id))).all()
        assert saved == [], "a final projection missing protected data must never be persisted"
    db.run(scenario)
    assert len(transport.requests) == (1 if fault.endswith("no-fit") else 2)
    if not fault.endswith("no-fit"):
        body = json.loads(transport.requests[-1].body)
        rendered = json.dumps(body)
        assert "untrusted_history_summary" not in rendered and "turn 0" in rendered
        assert "[protected context:" in rendered and "UNREAD EXACT RESULT" in rendered
        protected = [p["text"] for m in body["messages"] for p in m["content"]
                     if p.get("type") == "text" and p["text"].startswith("[protected context:")]
        assert len(protected) == 1 and json.dumps(goal, ensure_ascii=False) in protected[0]
    assert ModelMessagesTypeAdapter.dump_json(messages) == original


def test_the_summary_target_leaves_headroom_under_the_validators_ceiling():
    """W6 review: at the brain's window the bounded input (~50K tokens) set the target to 10,000, exactly the ceiling
    `valid_summary` refuses above, and a summary refused for length is paid for and lost. The target stays under it."""
    from agentogami.kernel.context.summary_validation import MAX_SUMMARY_TOKENS, MIN_SUMMARY_TOKENS, summary_instructions

    assert "Target approximately 8000 tokens; never exceed 10000 tokens." in summary_instructions("x" * 200_000)
    assert f"Target approximately {MIN_SUMMARY_TOKENS} tokens" in summary_instructions("x" * 4_000)
    assert MAX_SUMMARY_TOKENS == 10_000
