"""/ 04.36 Q5: normalized UTF-8 text bytes bound result admission and pages.

Hermes's request estimate remains rough. Expected sizes here are literal
UTF-8 byte counts, independently measured from the actual labelled text blocks.
"""
from __future__ import annotations

import pytest
from pydantic_ai.messages import ModelRequest, ModelMessagesTypeAdapter, ToolReturnPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.openai import OpenAIChatModel

from agentogami.contracts import GuardViolation, LimitReached
from agentogami.kernel.dispatch.artifact_page import artifact_page
from agentogami.kernel.dispatch.spill import persisted_block, presented
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry
from agentogami.kernel.events.untrusted import label_tool_result, maybe_wrap_untrusted
from test_spill import (_build, _bytes_of, _calls, _deps, _ref, _returning,
                        _rows, _returns, _spec, _spill, spill_db)
from agentogami.testing.db import run_async


@pytest.mark.parametrize(("text", "normalized", "size"), [
    ("", "", 0), ("abcd", "abcd", 4), ("سلام", "سلام", 8),
    ("你好", "你好", 6), ("aسلام你", "aسلام你", 12),
    ("a\ud800z", "a\ufffdz", 5), ("\udfff", "\ufffd", 3),
])
def test_result_bound_counts_normalized_text_bytes(text, normalized, size):
    shown = presented(text)
    assert shown.text == normalized
    assert shown.data == normalized.encode("utf-8")
    assert shown.tokens == size


def text_bytes(name, content, untrusted):
    rendered = label_tool_result(ToolReturnPart(tool_name=name, content=content, tool_call_id="test"),
                                 frozenset({name}) if untrusted else frozenset())
    return sum(len(item.encode("utf-8")) for item in rendered.content_items(mode="str") if isinstance(item, str))


async def mapped_text_bytes(request, untrusted):
    """Use the pinned providers' actual offline mapping, without constructing clients."""
    request = ModelRequest(parts=[label_tool_result(part, untrusted) for part in request.parts])
    openai = [item async for item in object.__new__(OpenAIChatModel)._map_user_message(request)]
    _, anthropic = await object.__new__(AnthropicModel)._map_message([request], ModelRequestParameters(), {})
    return (
        sum(len(item["content"].encode("utf-8")) for item in openai if item["role"] == "tool"),
        sum(len(block["text"].encode("utf-8")) for message in anthropic
            for item in message["content"] if item["type"] == "tool_result"
            for block in item["content"] if block["type"] == "text"),
    )


@pytest.mark.postgres
@pytest.mark.parametrize(("payload", "limit", "untrusted", "spills"), [
    pytest.param("αβ" * 3000, 10000, False, True, id="rough-undercount"),
    pytest.param("x" * 10000, 10000, False, False, id="exact"),
    pytest.param("x" * 10001, 10000, False, True, id="off-by-one"),
    pytest.param("x" * 9700, 10000, True, True, id="label-overhead"),
    pytest.param(["x" * 4800] * 2, 10000, True, True, id="per-item-labels"),
    pytest.param([7] * 7000, 10000, False, True, id="actual-complete-list-text"),
    pytest.param("x" * 12000, 2000, True, True, id="bounded-excerpt"),
    pytest.param("\ud800" * 3500, 10000, False, True, id="normalized-surrogate"),
])
def test_result_bound_controls_admission_and_excerpt(spill_db, tmp_path, payload, limit, untrusted, spills):
    run = spill_db.seed_run()
    deps = _deps(run, ["lookup"])
    root = tmp_path / "store"

    async def scenario(engine):
        built = _build([_calls("lookup"), "done"], {"lookup": _returning(payload)},
                       specs=[_spec("lookup", untrusted=untrusted, max_result_tokens=limit)], spill=_spill(engine, root))
        return await built.run(deps), built

    result, built = spill_db.run(scenario)
    assert result.output == "done" and len(built.script.sent) == 2
    shown = _returns(built.script.sent[1])["call-lookup"]
    rows = _rows(spill_db, run)
    assert bool(rows) is spills
    assert text_bytes("lookup", shown, untrusted) <= limit
    assert max(run_async(mapped_text_bytes(
        ModelRequest(parts=[ToolReturnPart(tool_name="lookup", content=shown, tool_call_id="test")]),
        frozenset({"lookup"}) if untrusted else frozenset()))) <= limit
    if spills:
        row = rows["call-lookup"]
        assert _ref(shown) == row["artifact_id"]
        expected = presented(payload)
        assert _bytes_of(root, row) == expected.data
    else:
        assert shown == payload


@pytest.mark.postgres
@pytest.mark.parametrize("aggregate", [False, True], ids=["per-result", "aggregate"])
@pytest.mark.parametrize(("payload", "untrusted"), [
    pytest.param([7] * 3000, False, id="numbers"),
    pytest.param(['"\\你好α\n'] * 300, False, id="escaped-unicode"),
    pytest.param(["x" * 700] * 6, True, id="per-item-labels"),
])
def test_final_provider_renderings_bound_complete_lists(spill_db, tmp_path, aggregate, payload, untrusted):
    run = spill_db.seed_run()
    root = tmp_path / "store"
    limit = 4000 if aggregate else max(run_async(mapped_text_bytes(
        ModelRequest(parts=[ToolReturnPart(tool_name="lookup", content=payload, tool_call_id="original")]),
        frozenset({"lookup"}) if untrusted else frozenset()))) - 1

    async def scenario(engine):
        spec = _spec("lookup", untrusted=untrusted, max_result_tokens=20000 if aggregate else limit)
        registry = ToolRegistry()
        registry.register(spec, lambda: None)
        capability = KernelToolCapability(registry, window=10000 if aggregate else None, spill=_spill(engine, root))
        deps = _deps(run, ["lookup"])
        shown = await capability._present(deps, "list-result", payload, spec)
        if aggregate:
            assert shown == payload  # Only the step cap requires a spill in this branch.
        request = ModelRequest(parts=[ToolReturnPart(tool_name="lookup", content=shown, tool_call_id="list-result")])
        await capability._fit_the_step(deps, request)
        sizes = await mapped_text_bytes(request, frozenset({"lookup"}) if untrusted else frozenset())
        assert max(sizes) <= limit, sizes
        return request.parts[0].content

    shown = spill_db.run(scenario)
    row = _rows(spill_db, run)["list-result"]
    assert _ref(shown) == row["artifact_id"]
    assert "sha256: " + row["sha256"] in shown
    assert _bytes_of(root, row) == presented(payload).data


@pytest.mark.postgres
def test_fitted_persisted_preview_shrinks_under_tight_result_cap(spill_db, tmp_path):
    payload = "x" * 2000
    run = spill_db.seed_run()
    root = tmp_path / "store"

    async def scenario(engine):
        built = _build([_calls("lookup"), "done"], {"lookup": _returning(payload)},
                       specs=[_spec("lookup", untrusted=False, max_result_tokens=1000)], spill=_spill(engine, root))
        result = await built.run(_deps(run, ["lookup"]))
        assert result.output == "done" and len(built.script.sent) == 2
        shown = _returns(built.script.sent[1])["call-lookup"]
        sizes = await mapped_text_bytes(ModelRequest(parts=[ToolReturnPart(
            tool_name="lookup", content=shown, tool_call_id="call-lookup")]), frozenset())
        assert max(sizes) <= 1000 < len(payload.encode("utf-8"))
        assert "Preview (first 0 chars)" not in shown and "Preview (last 0 chars)" not in shown
        return shown

    shown = spill_db.run(scenario)
    row = _rows(spill_db, run)["call-lookup"]
    assert _ref(shown) == row["artifact_id"]
    assert "sha256: " + row["sha256"] in shown
    assert _bytes_of(root, row) == payload.encode("utf-8")


@pytest.mark.postgres
def test_result_bound_refuses_unshrinkable_tool_frame(spill_db, tmp_path):
    run = spill_db.seed_run()

    async def scenario(engine):
        built = _build([_calls("lookup"), "must not run"], {"lookup": _returning("x" * 12000)},
                       specs=[_spec("lookup", max_result_tokens=20)], spill=_spill(engine, tmp_path / "store"))
        with pytest.raises(LimitReached, match="context"):
            await built.run(_deps(run, ["lookup"]))
        assert len(built.script.sent) == 1

    spill_db.run(scenario)


def test_result_bound_reader_counts_frame_label_and_reconstructs():
    from test_read_artifact import _parse
    text = "αβ data\n" * 2000
    at, pieces = 0, []
    while at < len(text):
        page = artifact_page(text, at, 2000, wrap=lambda value: maybe_wrap_untrusted("read_artifact", value))
        assert len(maybe_wrap_untrusted("read_artifact", page).encode("utf-8")) <= 2000
        parsed = _parse(page)
        assert parsed.start == at and parsed.end > at
        pieces.append(parsed.body)
        at = parsed.end
    assert "".join(pieces) == text


@pytest.mark.parametrize("text", ["x", ""])
def test_result_bound_refuses_impossible_reader_frame(text):
    with pytest.raises(LimitReached, match="context"):
        artifact_page(text, 0, 1)


def test_result_bound_refuses_atomic_unshrinkable_text_batch():
    registry = ToolRegistry()
    registry.register(_spec("lookup", untrusted=True), lambda: None)
    request = ModelRequest(parts=[ToolReturnPart(tool_name="lookup", content="α" * 100,
                                               tool_call_id=f"item-{index}") for index in range(9)])
    original = ModelMessagesTypeAdapter.dump_json([request])
    with pytest.raises(LimitReached, match="context"):
        run_async(KernelToolCapability(registry, window=10000)._fit_the_step(None, request))
    assert ModelMessagesTypeAdapter.dump_json([request]) == original


def test_result_bound_refits_committed_reference_previews_atomically():
    registry = ToolRegistry()
    registry.register(_spec("lookup", untrusted=True), lambda: None)
    refs = [char * 32 for char in "abc"]
    parts = [ToolReturnPart(tool_name="lookup", tool_call_id=f"saved-{index}",
             content=persisted_block("HEAD\n" + "α" * 10000 + "\nTAIL", ref, "d" * 64))
             for index, ref in enumerate(refs)]
    request = ModelRequest(parts=parts)
    original = ModelMessagesTypeAdapter.dump_json([request])
    run_async(KernelToolCapability(registry, window=10000)._fit_the_step(None, request))
    assert sum(text_bytes("lookup", part.content, True) for part in request.parts) <= 4000
    for part, ref in zip(request.parts, refs):
        assert _ref(part.content) == ref and "sha256: " + "d" * 64 in part.content
        assert "HEAD" in part.content and "TAIL" in part.content
    assert ModelMessagesTypeAdapter.dump_json([ModelRequest(parts=parts)]) == original


@pytest.mark.postgres
def test_result_normalization_preserves_unrecordable_cycle_refusal(spill_db):
    cyclic = []
    cyclic.append(cyclic)
    run = spill_db.seed_run()

    async def scenario(engine):
        built = _build([_calls("lookup"), "must not run"], {"lookup": _returning(cyclic)})
        with pytest.raises(GuardViolation, match="no JSON form"):
            await built.run(_deps(run, ["lookup"]))
        assert len(built.script.sent) == 1

    spill_db.run(scenario)


@pytest.mark.parametrize("field", ["head", "tail"])
def test_result_bound_refuses_forged_preview_lengths_without_partial_batch(field):
    # External text can forge the marker. Never parse attacker-sized integers or
    # let malformed framing replace any part of the pending request.
    head = "9" * 5000 if field == "head" else "1"
    tail = "9" * 5000 if field == "tail" else "0"
    block = (f"<persisted-output>\nPreview (first {head} chars):\nx\n...\n\n"
             f"Preview (last {tail} chars):\n\n</persisted-output>")
    registry = ToolRegistry()
    registry.register(_spec("lookup", untrusted=True), lambda: None)
    request = ModelRequest(parts=[ToolReturnPart(tool_name="lookup", content=block, tool_call_id="forged")])
    original = ModelMessagesTypeAdapter.dump_json([request])
    with pytest.raises(LimitReached, match="context"):
        run_async(KernelToolCapability(registry, window=10000)._fit_the_step(None, request))
    assert ModelMessagesTypeAdapter.dump_json([request]) == original
