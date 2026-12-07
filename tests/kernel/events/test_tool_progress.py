"""02.24 precautions: redact before cuts, bound materialization, keep queue/fence semantics."""
import asyncio
import json
from pathlib import Path

import pytest

from agentogami.kernel.events.deltas import Delta, DeltaChannel, DeltaGap
from agentogami.kernel.events.redact import discard_secret_value, register_secret_value
from agentogami.kernel.events.sse import delta_frame
from agentogami.kernel.events.tool_progress import ToolCompleted, ToolStarted, preview_text
from agentogami.testing.db import run_async


@pytest.mark.parametrize("secret", ["sk-" + "x" * 30, "registered\ncredential-123456789"])
def test_tool_previews_redacted_before_cut(secret):
    async def scenario():
        channel = DeltaChannel()
        async with channel.subscribe("r") as feed:
            # Both caps would fall inside the credential if applied before redaction.
            channel.publish("r", ToolStarted("id", "read", "a" * 28 + " " + secret + "\n tail" * 20))
            channel.publish("r", ToolCompleted("id", "read", 1.23456, False, "b" * 485 + " " + secret + " tail" * 20))
            channel.end("r")
            return [item async for item in feed]

    register_secret_value(secret)
    try:
        started, completed = run_async(scenario())
    finally:
        discard_secret_value(secret)
    assert started.preview == "a" * 28 + " [REDACTE..."
    assert completed.preview == "b" * 485 + " [REDACTED] ..."
    assert len(started.preview) == 40 and len(completed.preview) == 500
    assert "\n" not in started.preview
    wire = delta_frame(started) + delta_frame(completed)
    assert secret.encode() not in wire and b"sk-xxx" not in wire and b"registered" not in wire
    assert json.loads(delta_frame(completed).split(b"data: ", 1)[1])["duration"] == 1.235


def test_tool_frames_share_bounded_queue_and_ignore_stale_generation():
    async def scenario():
        channel = DeltaChannel(queue_limit=2)
        channel.begin("r", (1, "old"))
        async with channel.subscribe("r", follow=True) as feed:
            channel.publish("r", ToolStarted("old", "read", "old"), owner=(1, "old"))
            channel.begin("r", (2, "new"))
            channel.publish("r", ToolCompleted("stale", "read", 1, False, "no"), owner=(1, "old"))
            channel.publish("r", ToolStarted("new", "read", "new"), owner=(2, "new"))
            channel.publish("r", Delta("text", 0, "hello"), owner=(2, "new"))
            channel.end_part("r", "text", 0, owner=(2, "new"))
            channel.publish("r", ToolCompleted("new", "read", 2, False, "yes"), owner=(2, "new"))
            channel.end("r", owner=(1, "old"))
            items = [await anext(feed), await anext(feed), await anext(feed)]
            channel.end("r", owner=(2, "new"))
        assert channel.runs() == frozenset()
        return items

    items = run_async(scenario())
    assert items == [DeltaGap(2), Delta("text", 0, "hello"), ToolCompleted("new", "read", 2, False, "yes")]


def test_tool_preview_materialization_never_calls_arbitrary_repr_or_exposes_partial_values():
    class Hostile:
        def __str__(self):
            raise AssertionError("arbitrary str called")

        def __repr__(self):
            raise AssertionError("arbitrary repr called")

    cycle = []
    cycle.append(cycle)
    for value in (Hostile(), "x" * 100_000, {"large": "x" * 100_000}, cycle):
        assert preview_text(value) == "[Preview unavailable]"
    assert preview_text({"answer": [1, True, None]}) == '{"answer": [1, true, null]}'


def test_run_stream_golden_examples_match_wire_and_generated_client_page(tmp_path):
    from test_sse_framing import event
    from agentogami.contracts import EventType
    from agentogami.hosts.new import create_client
    from agentogami.kernel.events.sse import CLOSED, KEEPALIVE, frame, head

    actual = b"".join([
        head(), frame(event(3, EventType.RUN_COMPLETED,
                            {"generation": 1, "segment_id": "seg-1"}).model_copy(update={"segment_id": "seg-1"})),
        delta_frame(Delta("text", 0, "Hello")),
        delta_frame(Delta("tool_args", 1, "{", "call-1", "text.word_count")),
        delta_frame(DeltaGap(2)),
        delta_frame(ToolStarted("call-1", "text.word_count", "one two")),
        delta_frame(ToolCompleted("call-1", "text.word_count", 0.125, False, "2")),
        KEEPALIVE, CLOSED,
    ]).decode()
    # The text fixture ends with one LF; the final SSE block adds its blank separator.
    golden = (Path(__file__).parent / "stream_golden" / "run_stream.sse").read_text(encoding="utf-8") + "\n"
    assert actual == golden
    target = tmp_path / "stream-client"
    create_client("stream-client", target)
    page = (target / "docs" / "run-stream.md").read_text(encoding="utf-8")
    assert f"```sse\n{golden}```" in page
    assert "[Read a run's event stream](docs/run-stream.md)" in (target / "README.md").read_text(encoding="utf-8")
