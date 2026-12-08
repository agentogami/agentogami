"""04.75 deterministic tool-result projection and dispatch marker refusal."""

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic_ai import RunContext
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter, ModelRequest, ModelResponse, RetryPromptPart, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
from pydantic_ai.usage import RunUsage

from agentogami.contracts import EffectClass
from agentogami.kernel.context.layers import PLATFORM_INSTRUCTIONS
from agentogami.kernel.context.pairs import PairIntegrity, split_pairs
from agentogami.testing.db import run_async
from agentogami.testing.fakes.model import ScriptedModel

_RUNTIME = str(Path(__file__).resolve().parents[1] / "runtime")
if _RUNTIME not in sys.path:
    sys.path.insert(0, _RUNTIME)
from execute_harness import Call, Rig, Turn, spec  # noqa: E402
from runtime_harness import migrated_runtime_db  # noqa: E402
from test_dispatch_admission import authorize_rig  # noqa: E402
import shortening_probe_tools  # noqa: E402

NOTICE = (
    "Older tool results are gradually shortened to one line, such as `[web_fetch] url=… "
    "(40,000 chars, shortened)`; if you need the detail, run the tool again or read its reference."
)
MARKER = "⟪AGENTOGAMI-CONTEXT-COMPRESSION: 1"


@pytest.fixture(scope="module")
def shortening_db(pg_schema):
    yield from migrated_runtime_db(pg_schema)


def history(size=100_000):
    messages = [
        ModelRequest(parts=[UserPromptPart("user answer stays whole " + "u" * 1000)]),
        ModelResponse(parts=[ToolCallPart("web_fetch", {"url": "https://example.invalid/source"}, "old"),
                             ToolCallPart("invoke_skill", {"name": "guide"}, "skill"),
                             ToolCallPart("lookup", {}, "small")]),
        ModelRequest(parts=[ToolReturnPart("web_fetch", "x" * size, "old"),
                            ToolReturnPart("invoke_skill", "skill body " + "s" * 90_000, "skill"),
                            ToolReturnPart("lookup", "z" * 150, "small")]),
        ModelResponse(parts=[TextPart("old turn complete")]),
    ]
    for turn in range(1, 5):
        messages += [ModelRequest(parts=[UserPromptPart(f"user turn {turn}")]),
                     ModelResponse(parts=[ToolCallPart("lookup", {"query": str(turn)}, f"recent-{turn}")]),
                     ModelRequest(parts=[ToolReturnPart("lookup", "r" * 201, f"recent-{turn}")]),
                     ModelResponse(parts=[TextPart("done")])]
    return messages


async def project_async(messages):
    model = ScriptedModel([])
    received = []
    request = ModelRequestContext(model=model, messages=messages, model_settings=None,
                                  model_request_parameters=ModelRequestParameters())
    ctx = RunContext(deps=None, model=model, usage=RunUsage())

    async def handler(request):
        received.append(request.messages)
        return ModelResponse(parts=[TextPart("captured without a model call")])

    await PairIntegrity().wrap_model_request(ctx, request_context=request, handler=handler)
    assert model.requests == []
    return received[0]


def project(messages):
    return run_async(project_async(messages))


def returns(messages):
    return {part.tool_call_id: part.content for message in messages for part in message.parts
            if isinstance(part, ToolReturnPart)}


def destination(db, monkeypatch, value, effect=EffectClass.WRITE_UNSAFE):
    # These cases are about what dispatch does before admission, with no reviewer rule on the spec; `validate` now
    # refuses an asking tool without one, so the rule is off here.
    from agentogami.kernel.compose import validation
    monkeypatch.setattr(validation, "_RULES", tuple(r for r in validation._RULES if r[0] != "write-without-reviewer"))
    binding = shortening_probe_tools.effect_tool
    name = "looks_like_write" if effect is EffectClass.READ else "looks_like_read"
    changed = binding.spec.model_copy(update={"name": name, "effect": effect})
    fixtures = tuple(replace(fixture, spec=changed) for fixture in binding.fixtures) if effect.value.startswith("write_") else ()
    monkeypatch.setattr(shortening_probe_tools, "effect_tool", binding.model_copy(update={"spec": changed, "fixtures": fixtures}))
    rig = Rig(db, [Turn(calls=(Call(name, {"value": value}),)), Turn(text="done")],
              allowed_tools=frozenset({name}), scopes=frozenset({"tools.write"}),
              agent=spec(tools=("shortening_probe_tools",), profile="act"))
    authorize_rig(rig, monkeypatch)
    outcome = rig.execute()
    assert outcome.error is None
    return rig, outcome.lease.run_id


@pytest.mark.postgres
@pytest.mark.law("L4")
def test_shortening_tool_results_only_and_no_model_call(shortening_db, monkeypatch):
    original = history()  # 25K eligible old tokens, independent of protected skill/user text.
    frozen = ModelMessagesTypeAdapter.dump_json(original)
    projected = project(original)
    shortened = returns(projected)
    assert len(shortened["old"]) < 1000, "25K old tool result was not shortened"
    assert "[web_fetch]" in shortened["old"] and "100,000 chars" in shortened["old"]
    assert "shortened" in shortened["old"] and "old" in shortened["old"]
    assert "https://example.invalid/source" in shortened["old"]
    assert "\n" not in shortened["old"]
    # H3-05: recent-1 (51 tokens) left the protected turns after the 25K batch; it waits for the next 20K batch,
    # so the history the earlier requests sent stays the same bytes (was: shortened at once, the trickle).
    assert shortened["recent-1"] == returns(original)["recent-1"], "a result outside a 20K batch was shortened"
    for call_id in ("skill", "small", "recent-2", "recent-3", "recent-4"):
        assert shortened[call_id] == returns(original)[call_id]
    assert projected[0] is original[0]
    assert split_pairs(projected) == []
    assert ModelMessagesTypeAdapter.dump_json(original) == frozen
    assert ModelMessagesTypeAdapter.dump_json(project(projected)) == ModelMessagesTypeAdapter.dump_json(projected)
    for before, after in zip(original, projected):
        if isinstance(before, ModelResponse):
            assert before is after, "tool call arguments or response IDs were rewritten"
    assert NOTICE in PLATFORM_INSTRUCTIONS
    rig, run_id = destination(shortening_db, monkeypatch, shortened["old"])
    assert rig.probe.looked == [], "a shortened marker reached the write destination"
    assert shortening_db.rows("operations", "run_id=:r", {"r": run_id}) == []
    assert shortening_db.rows("approvals", "run_id=:r", {"r": run_id}) == []
    assert any(isinstance(part, ToolReturnPart) and "compression" in str(part.content).lower()
               for message in rig.stored(run_id) for part in message.parts)
    assert not [event for event in rig.events(run_id) if event["type"] == "operation.attempt"]


@pytest.mark.parametrize("size,shortened", [(79_996, False), (79_997, True), (80_000, True)])
def test_shortening_exact_threshold_excludes_protected_and_small_results(size, shortened):
    messages = history(size)
    messages[6].parts[0].content = "r" * 200
    frozen = ModelMessagesTypeAdapter.dump_json(messages)
    result = returns(project(messages))
    assert (result["old"] != "x" * size) is shortened
    assert result["recent-1"] == "r" * 200
    assert ModelMessagesTypeAdapter.dump_json(messages) == frozen


@pytest.mark.parametrize("layout,boundary_kind", [
    ("mixed", "user"), ("mixed", "retry"),
    ("separate", "user"), ("separate", "retry"),
    ("protected", "user"), ("protected", "retry"),
], ids=["mixed-user", "mixed-retry", "separate-user", "separate-retry", "protected-user", "protected-retry"])
def test_shortening_mixed_request_uses_the_protected_part_boundary(layout, boundary_kind):
    boundary = UserPromptPart("protected user input") if boundary_kind == "user" else RetryPromptPart("protected retry input")
    answer_text = "protected answer " + "u" * 1000
    answer = UserPromptPart(answer_text) if boundary_kind == "user" else RetryPromptPart(answer_text)
    old_call = ModelResponse(parts=[ToolCallPart("web_fetch", {"url": "https://example.invalid/old"}, "old")])
    old_result = ToolReturnPart("web_fetch", "x" * 100_000, "old")
    messages = [ModelRequest(parts=[UserPromptPart("old user turn")])]
    if layout == "protected":
        messages += [ModelResponse(parts=[TextPart("old turn done")]),
                     ModelRequest(parts=[boundary, answer]), old_call, ModelRequest(parts=[old_result])]
    else:
        messages.append(old_call)
        if layout == "mixed":
            messages.append(ModelRequest(parts=[old_result, boundary, answer]))
        else:
            messages += [ModelRequest(parts=[old_result]), ModelResponse(parts=[TextPart("old turn done")]),
                         ModelRequest(parts=[boundary, answer])]
    messages += [ModelResponse(parts=[ToolCallPart("lookup", {"query": "protected"}, "protected")]),
                 ModelRequest(parts=[ToolReturnPart("lookup", "p" * 100_000, "protected")]),
                 ModelResponse(parts=[TextPart("protected turn done")])]
    for turn in (2, 3):
        messages += [ModelRequest(parts=[UserPromptPart(f"protected user turn {turn}")]),
                     ModelResponse(parts=[TextPart("done")])]
    assert split_pairs(messages) == []
    frozen = ModelMessagesTypeAdapter.dump_json(messages)
    projected = project(messages)
    results = returns(projected)
    if layout == "protected":
        assert len(results["old"]) == 100_000
    else:
        assert len(results["old"]) < 1000, "25K old result before the protected part was retained"
        assert "shortened" in results["old"] and "reference=tool_call:old" in results["old"]
    assert results["protected"] == "p" * 100_000
    assert split_pairs(projected) == []
    assert ModelMessagesTypeAdapter.dump_json(messages) == frozen
    for before, after in zip(messages, projected):
        if isinstance(before, ModelResponse):
            assert before is after, "tool call arguments or IDs were rewritten"
        for part in before.parts:
            if part is boundary or part is answer:
                assert any(part is kept for kept in after.parts), "protected input part was rewritten or removed"
    assert ModelMessagesTypeAdapter.dump_json(project(projected)) == ModelMessagesTypeAdapter.dump_json(projected)


@pytest.mark.postgres
@pytest.mark.parametrize("shape", ["nested", "key", "partial", "unknown"])
def test_shortening_forged_marker_refuses_before_any_write_admission(shortening_db, monkeypatch, shape):
    value = [{"nested": {"content": MARKER}}] if shape == "nested" else {MARKER: "value"} if shape == "key" else MARKER
    rig, run_id = destination(shortening_db, monkeypatch, value,
                              EffectClass.UNKNOWN if shape == "unknown" else EffectClass.WRITE_UNSAFE)
    assert rig.probe.looked == [], "forged nested/cut marker reached destination"
    assert shortening_db.rows("operations", "run_id=:r", {"r": run_id}) == []
    assert shortening_db.rows("approvals", "run_id=:r", {"r": run_id}) == []
    assert not shortening_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert any(isinstance(part, ToolReturnPart) and "compression" in str(part.content).lower()
               for message in rig.stored(run_id) for part in message.parts)


@pytest.mark.postgres
@pytest.mark.parametrize("read", [False, True])
def test_shortening_read_and_literal_prefix_remain_usable(shortening_db, monkeypatch, read):
    value = MARKER if read else "⟪AGENTOGAMI-CONTEXT-COMPRESSION: {template}"
    rig, _ = destination(shortening_db, monkeypatch, value,
                         EffectClass.READ if read else EffectClass.WRITE_UNSAFE)
    assert len(rig.probe.looked) == 1
    assert rig.probe.looked[0][1] == {"value": value}


def test_shortening_structured_result_and_malformed_historical_args_stay_safe():
    messages = history()
    messages[1].parts[0].args = "not valid JSON"
    messages[2].parts[0].content = {"rows": "x" * 100_000}
    frozen = ModelMessagesTypeAdapter.dump_json(messages)
    projected = project(messages)
    assert "shortened" in returns(projected)["old"]
    assert split_pairs(projected) == []
    assert ModelMessagesTypeAdapter.dump_json(messages) == frozen


def test_shortening_keeps_an_existing_spilled_artifact_reference():
    from agentogami.kernel.dispatch.spill import persisted_block
    ref = "f" * 32
    messages = history()
    messages[1].parts.append(ToolCallPart("web_fetch", {"url": "https://example.invalid/large"}, "spilled"))
    messages[2].parts.append(ToolReturnPart("web_fetch", persisted_block("x" * 10_000, ref, "a" * 64), "spilled"))
    frozen = ModelMessagesTypeAdapter.dump_json(messages)
    shortened = returns(project(messages))["spilled"]
    assert f"reference=artifact:{ref}" in shortened, "shortening lost the usable persisted-output reference"
    assert "shortened" in shortened and "\n" not in shortened
    assert ModelMessagesTypeAdapter.dump_json(messages) == frozen


@pytest.mark.postgres
@pytest.mark.parametrize("profile", ["assist", "act"])
def test_shortening_composed_agents_send_projection_and_keep_original_rows(context_db, example_tools, profile):
    import httpx
    from context_harness import LIMITS, example, instructions_of
    from compose_harness import composer, run_deps
    from test_pairs import _deploy
    from test_compaction import _seed_history
    from agentogami.kernel.state import tables
    from agentogami.testing.census import model_census
    from agentogami.testing.census.models import CensusTransport, Text
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    from sqlalchemy import select

    db = context_db
    run = db.seed_run()
    messages = history()
    _seed_history(db, run, messages)
    frozen = ModelMessagesTypeAdapter.dump_json(messages)
    transport = CensusTransport("anthropic", [Text("done")])

    async def go(engine):
        made = composer(SqlUnitOfWorkFactory(engine), deploy=_deploy(window=256_000),
                        http_client=httpx.AsyncClient(transport=transport))
        ref = await made.register(example(profile=profile))
        built = await made.assemble(ref)
        await built.engine.run("current user input", message_history=messages,
                               deps=run_deps(run, built.ceiling), usage_limits=LIMITS)
        census = await model_census(SqlUnitOfWorkFactory(engine), run.scope, run.run_id, transport)
        assert census.summary() == "HTTP requests 1, reservations 1, mismatches 0"

    db.run(go)
    body = json.loads(transport.requests[0].body)
    results = {part["tool_use_id"]: part["content"] for message in body["messages"]
               if isinstance(message["content"], list) for part in message["content"] if part["type"] == "tool_result"}
    assert "shortened" in str(results["old"])
    assert "s" * 90_000 in str(results["skill"])
    assert "z" * 150 in str(results["small"])
    assert NOTICE in instructions_of(transport.requests[0], "anthropic")
    assert ModelMessagesTypeAdapter.dump_json(messages) == frozen
    rows = db.execute(select(tables.messages.c.payload).where(tables.messages.c.run_id == run.run_id)
                      .order_by(tables.messages.c.idx))
    assert [row[0] for row in rows] == ModelMessagesTypeAdapter.dump_python(messages, mode="json")


@pytest.mark.postgres
def test_shortening_write_probe_fixture_executes_original_unsafe_callback_after_reply_loss(pg_schema):
    from agentogami.contracts import AgentSpec
    from agentogami.kernel.compose import DeploySpec
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    from agentogami.testing.reference import writes

    binding = shortening_probe_tools.effect_tool
    [fixture] = binding.fixtures
    assert fixture.callback is binding.fn and fixture.spec == binding.spec
    assert fixture.spec.effect is EffectClass.WRITE_UNSAFE
    client = writes.fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw["tools"]["modules"] = ["shortening_probe_tools"]
    raw["policy"]["approvals"] = {}
    deployment = client.deploy.model_dump(mode="json")
    deployment["identity"]["tokens"][0]["scopes"] = ["tools.write"]
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deployment))
    migrate(pg_schema)
    with assembled(client, pg_schema) as composition:
        assert registered_fixtures(composition) == (fixture,)
        proof = lost_response(composition, pg_schema, fixture)
    assert checked_evidence(proof) and proof.mode == "WRITE_UNSAFE"
    assert proof.calls == ("send",) and proof.effects == 1 and proof.status == "unknown"
    assert len(proof.attempt_ids) == 1 and proof.result_status == "needs_reconciliation"


@pytest.mark.postgres
def test_shortening_after_optional_compaction_keeps_original_projection_identity(context_db):
    import hashlib
    from budget_harness import NOW
    from compose_harness import RecordingEmit, fixed_ceiling, make_budget, run_deps
    from test_compaction import _build_context, _project, _seed_history, _summarizer, _summary
    from agentogami.kernel import compose
    from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
    from agentogami.testing.census.models import CensusTransport, Text
    from sqlalchemy import select

    db = context_db
    run = db.seed_run()
    messages = history()
    _seed_history(db, run, messages)
    frozen = ModelMessagesTypeAdapter.dump_json(messages)
    transport = CensusTransport("anthropic", [Text(_summary("A counted compaction summary."))])

    async def go(engine):
        units = SqlUnitOfWorkFactory(engine)
        model = _summarizer(units, transport, make_budget(RecordingEmit()))
        # H3-04: shortening runs first, so the window is one still over its trigger AFTER the page is shortened
        # (~23K tokens of skill body and text; 32K's trigger, 24K, is no longer reached).
        processor = compose.build_compaction(_build_context(model), units=units, window=30_000, clock=lambda: NOW)
        ctx = RunContext(deps=run_deps(run, await fixed_ceiling()(None)), model=model, usage=RunUsage())
        compacted = await _project(processor, ctx, messages, ModelRequestParameters())
        assert len(transport.requests) == 1, "optional compaction remains a counted model call"
        projection_id = compacted[0].metadata["agentogami_history_projection"]
        before = await processor.store.get(ctx.deps.identity, projection_id)
        shortened = await project_async(compacted)
        assert len(transport.requests) == 1, "shortening called a model"
        assert shortened[0] is compacted[0]
        assert await processor.store.get(ctx.deps.identity, projection_id) == before
        [source] = before["source_ranges"]
        assert source["start"] == 0 and source["run_id"] == run.run_id
        assert before["source_hash"] == hashlib.sha256(
            ModelMessagesTypeAdapter.dump_json(messages[:source["end"]])).hexdigest()
        assert split_pairs(shortened) == []

    db.run(go)
    assert ModelMessagesTypeAdapter.dump_json(messages) == frozen
    rows = db.execute(select(tables.messages.c.payload).where(tables.messages.c.run_id == run.run_id)
                      .order_by(tables.messages.c.idx))
    assert [row[0] for row in rows] == ModelMessagesTypeAdapter.dump_python(messages, mode="json")


def _trickle_turn(number):
    return [ModelRequest(parts=[UserPromptPart(f"Client message {number}")]),
            ModelResponse(parts=[ToolCallPart("fetch_passage", {"id": f"p{number}"}, f"c{number}")]),
            ModelRequest(parts=[ToolReturnPart("fetch_passage", "passage text. " * 430, f"c{number}")]),
            ModelResponse(parts=[TextPart(f"Answer {number}")])]


def test_shortening_changes_the_sent_history_only_once_per_20k_batch():
    """H3-05 (review probe 2): after the first 20K batch, each new turn used to shorten the one result that had just
    left the protected turns, so the history sent three turns back changed on every turn and the provider cache was
    written again. The older FULL results are batched: they become one line all at once when they reach 20K again
    (opencode compaction.ts:prune, PRUNE_MINIMUM). Each result is 6,020 chars = 1,505 tokens, so a batch
    is 14 results: the first at turn 17 (turns 1-14 eligible), the next at turn 31 (turns 15-28)."""
    def wire(messages):
        return [ModelMessagesTypeAdapter.dump_json([m]).decode() for m in messages]

    history, previous, breaks = [], None, {}
    for number in range(1, 36):
        sent = wire(project(history + _trickle_turn(number)[:1]))
        if previous is not None:
            first = next((k for k, (a, b) in enumerate(zip(previous, sent)) if a != b), None)
            if first is not None:
                breaks[number] = first
        history = history + _trickle_turn(number)
        previous = wire(project(history))
    # turn 17: the first batch starts at turn 1's result (message 2); turn 31: the second at turn 15's (message 58).
    assert breaks == {17: 2, 31: 58}, breaks
    final = returns(project(history))
    assert all("shortened" in final[f"c{n}"] for n in range(1, 29))
    assert all("shortened" not in final[f"c{n}"] for n in range(29, 36)), "a result outside a batch was shortened"


@pytest.mark.postgres
def test_layer_7_reads_the_stored_history_not_the_shortened_copy(context_db):
    """H3-06 (review probe 3): with compaction off, the request tail handed the volatile function the copy shortening
    had changed, so the research the brain opened (a `research_read` result older than three turns) vanished from its
    "Conversation records" once that result was shortened. The volatile port reads the stored history; only
    the request copy is shortened."""
    import httpx
    from budget_harness import NOW  # noqa: F401 - the context harness's clock module
    from compose_harness import RecordingEmit, fixed_ceiling, make_budget, run_deps
    from test_compaction import _seed_history, _summarizer
    from brain import records
    from agentogami.kernel import compose
    from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    from agentogami.testing.census.models import CensusTransport, Text

    body = {"snapshot_id": "0123456789abcdef", "kind": "recommendation", "ref": "rec:budgets.R1", "id": "budgets.R1",
            "name": "Spend cap per run", "confidence_label": "strong", "basis": "observed in 5 harnesses",
            "confidence_why": "Hermes, Codex and OpenCode all cap spend per run; the cap is enforced before each call."}
    messages = [ModelRequest(parts=[UserPromptPart("turn 1")]),
                ModelResponse(parts=[ToolCallPart("research_read", {"ref": "rec:budgets.R1"}, "r1")]),
                ModelRequest(parts=[ToolReturnPart("research_read", json.dumps(body), "r1")]),
                ModelResponse(parts=[TextPart("noted")])]
    for number in range(2, 9):
        messages += [ModelRequest(parts=[UserPromptPart(f"turn {number}")]),
                     ModelResponse(parts=[ToolCallPart("fetch_passage", {"id": f"p{number}"}, f"c{number}")]),
                     ModelRequest(parts=[ToolReturnPart("fetch_passage", "passage text. " * 1200, f"c{number}")]),
                     ModelResponse(parts=[TextPart(f"answer {number}")])]
    db = context_db
    run = db.seed_run()
    _seed_history(db, run, messages)
    transport = CensusTransport("anthropic", [Text("done")])
    seen = []

    async def volatile(identity, history):
        seen.append([(r.snapshot_id, r.recommendation_id) for r in records.brain_state(history).opened])
        return None

    async def go(engine):
        units = SqlUnitOfWorkFactory(engine)
        model = _summarizer(units, transport, make_budget(RecordingEmit()), role="main")
        agent = compose.build_engine(name="h3-06", model=model, kernel=KernelToolCapability(ToolRegistry()),
                                     instructions="test", volatile=volatile)
        await agent.run("turn 9", message_history=messages, deps=run_deps(run, await fixed_ceiling()(None)))

    db.run(go)
    sent = transport.requests[0].body.decode("utf-8")
    assert "[research_read] ref=rec:budgets.R1 (310 chars, shortened)" in sent, "fixture: the read is shortened on the wire"
    assert seen == [[("0123456789abcdef", "budgets.R1")]], "layer 7 lost the research the brain opened"
