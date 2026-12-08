"""T02.24: tool activity through the authenticated run stream, with a fake model."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from test_api import ALICE, api_client, api_db, fetch, no_network, on_the_host, start
from test_api_events import WITHIN, events_of, executing, has_event, watching
from wiring_harness import edit_yaml, new_id, settings_for
import tool_progress_probe as probe

_RUNTIME = str(Path(__file__).resolve().parents[1] / "kernel" / "runtime")
if _RUNTIME not in sys.path:
    sys.path.insert(0, _RUNTIME)
from execute_harness import Call, StreamCensus, Turn


def tool_frames(viewer):
    return [frame for frame in viewer.frames if frame[0] == "delta" and frame[1].startswith("tool.")]


@pytest.mark.postgres
def test_tool_frames_pair_by_call_id_and_carry_no_id(api_db, tmp_path):
    root = probe_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = StreamCensus([
        Turn(calls=(Call("text.progress", {"text": "one two"}, "call-a"),
                    Call("text.progress", {"text": "three"}, "call-b"))),
        Turn(text="done"),
    ])

    async def scenario():
        probe.state = probe.State("wait")
        async with watching(settings, root, model=model) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            viewer = watch.view(run_id, ALICE)
            await viewer.until(has_event("run.admitted"), "admission")
            worker = await executing(watch, run_id)
            await viewer.until(lambda v: len(tool_frames(v)) == 2, "both parallel starts")
            assert len(probe.state.calls) == 2  # both bodies entered before either can return
            probe.state.release.set()
            await asyncio.wait_for(worker, WITHIN)
            await viewer.ended()
            return viewer

    viewer = on_the_host(root, scenario())
    frames = tool_frames(viewer)
    assert len(frames) == 4, viewer.frames
    for call_id, preview in (("call-a", "one two"), ("call-b", "three")):
        pair = [frame for frame in frames if frame[2]["tool_call_id"] == call_id]
        assert [frame[1] for frame in pair] == ["tool.started", "tool.completed"]
        assert list(pair[0][2]) == ["tool_call_id", "tool", "preview"]
        assert list(pair[1][2]) == ["tool_call_id", "tool", "duration", "error", "preview"]
        assert pair[0][2]["preview"] == preview
        assert pair[1][2]["error"] is False
        assert pair[1][2]["duration"] >= 0
    assert not [frame for frame in viewer.frames if frame[0] == "event"
                and frame[2] in ("tool.started", "tool.completed")]


def probe_client(tmp_path):
    root = api_client(tmp_path)
    edit_yaml(root / "agent.yaml", lambda spec: spec["tools"].update(modules=["tool_progress_probe"]))
    return root


@pytest.mark.postgres
@pytest.mark.parametrize("mode", ["raised", "returned", "timeout", "stop", "cancel"])
def test_every_started_tool_gets_one_completed_on_error_timeout_and_stop(api_db, tmp_path, mode):
    root = probe_client(tmp_path)
    name = "text.short" if mode == "timeout" else "text.progress"

    async def scenario():
        probe.state = probe.State(mode)
        model_waiting, model_release = asyncio.Event(), asyncio.Event()

        async def finish(sent):
            if mode == "timeout":
                model_waiting.set()
                await model_release.wait()
            return Turn(text="done")

        model = StreamCensus([Turn(calls=(Call(name, {"text": mode}, "call-end"),)), finish])
        async with watching(settings_for(api_db, tmp_path, root), root, model=model) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            viewer = watch.view(run_id, ALICE)
            await viewer.until(has_event("run.admitted"), "admission")
            worker = await executing(watch, run_id)
            await asyncio.wait_for(probe.state.entered.wait(), WITHIN)
            if mode in ("stop", "cancel"):
                if mode == "stop":
                    response = await watch.client.post(f"/api/runs/{run_id}/cancel", headers=ALICE)
                    assert response.status_code == 202
                else:
                    worker.cancel()
            if mode == "timeout":
                await asyncio.wait_for(model_waiting.wait(), WITHIN)
                await viewer.until(lambda v: len(tool_frames(v)) == 2, "timeout completion")
                # Release the abandoned child while this segment still owns the
                # channel and the next model reply is gated. A duplicate must be
                # visible here; a stale-owner fence after terminal cannot hide it.
                probe.state.release.set()
                await asyncio.wait_for(probe.state.finished.wait(), WITHIN)
                model_release.set()
            try:
                await asyncio.wait_for(worker, WITHIN)
            except asyncio.CancelledError:
                assert mode in ("stop", "cancel")
            if mode == "cancel":
                await viewer.until(lambda v: len(tool_frames(v)) == 2, "cancel completion")
                await viewer.leave()
            else:
                await viewer.ended()
            # The timeout child ignored its first cancellation. Its eventual finish must
            # not publish a second completion, even with a viewer still subscribed.
            async with watch.kernel.deltas.subscribe(run_id) as late:
                probe.state.release.set()
                if mode == "timeout":
                    await asyncio.wait_for(probe.state.finished.wait(), WITHIN)
                watch.kernel.deltas.end(run_id)
                extra = [item async for item in late]
            return viewer, extra

    viewer, extra = on_the_host(root, scenario())
    pair = tool_frames(viewer)
    assert [frame[1] for frame in pair] == ["tool.started", "tool.completed"]
    assert {frame[2]["tool_call_id"] for frame in pair} == {"call-end"}
    assert pair[1][2]["error"] is True
    assert extra == []


@pytest.mark.postgres
def test_denied_or_invalid_call_gets_no_tool_frames(api_db, tmp_path):
    root = probe_client(tmp_path)
    model = StreamCensus([
        Turn(calls=(Call("text.denied", {"text": "no"}, "denied"),
                    Call("text.progress", {"text": []}, "invalid"))), Turn(text="done"),
    ])

    async def scenario():
        probe.state = probe.State("success")
        async with watching(settings_for(api_db, tmp_path, root), root, model=model) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            viewer = watch.view(run_id, ALICE)
            await viewer.until(has_event("run.admitted"), "admission")
            await asyncio.wait_for(await executing(watch, run_id), WITHIN)
            await viewer.ended()
            rows = await fetch(watch.host, "SELECT payload FROM messages WHERE run_id=:r", r=run_id)
            return viewer, rows, probe.state.entered.is_set()

    viewer, rows, entered = on_the_host(root, scenario())
    assert not entered
    assert tool_frames(viewer) == []
    assert any(frame[0] == "event" and frame[2] == "tool.denied" for frame in viewer.frames)
    assert any("invalid" in str(row) and "retry-prompt" in str(row) for row in rows)


@pytest.mark.postgres
def test_tool_frames_never_stored_or_replayed(api_db, tmp_path):
    root = probe_client(tmp_path)
    model = StreamCensus([Turn(calls=(Call("text.progress", {"text": "wait"}, "call-live"),)), Turn(text="done")])

    async def scenario():
        probe.state = probe.State("wait")
        async with watching(settings_for(api_db, tmp_path, root), root, model=model) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            first = watch.view(run_id, ALICE)
            await first.until(has_event("run.admitted"), "admission")
            worker = await executing(watch, run_id)
            await first.until(lambda v: len(tool_frames(v)) == 1, "tool start")
            cursor = max(seq for seq, _ in events_of(first.frames))
            await first.leave()
            back = watch.view(run_id, ALICE, last_event_id=str(cursor))
            await back.until(lambda v: v.status == 200 and b": open" in v.body, "reconnect")
            assert tool_frames(back) == []
            probe.state.release.set()
            await asyncio.wait_for(worker, WITHIN)
            await back.ended()
            final = watch.view(run_id, ALICE, after_seq="0")
            await final.ended()
            durable = await fetch(watch.host, "SELECT type FROM outbox_events WHERE run_id=:r", r=run_id)
            return first, back, final, durable

    first, back, final, durable = on_the_host(root, scenario())
    assert [frame[1] for frame in tool_frames(first)] == ["tool.started"]
    assert [frame[1] for frame in tool_frames(back)] == ["tool.completed"]
    assert tool_frames(final) == []
    assert {row["type"] for row in durable}.isdisjoint({"tool.started", "tool.completed"})
    assert any(frame[0] == "event" and frame[2] == "run.completed" for frame in final.frames)


@pytest.mark.postgres
def test_tool_frame_publish_failure_never_fails_run(api_db, tmp_path, monkeypatch):
    from agentogami.kernel.events.deltas import DeltaChannel
    from agentogami.kernel.events.tool_progress import ToolStarted, ToolCompleted
    original = DeltaChannel.publish
    attempts = []

    def raising(self, run_id, item, **kwargs):
        if isinstance(item, (ToolStarted, ToolCompleted)):
            attempts.append(type(item))
            raise RuntimeError("broken live publisher")
        return original(self, run_id, item, **kwargs)

    monkeypatch.setattr(DeltaChannel, "publish", raising)
    root = api_client(tmp_path)
    model = StreamCensus([Turn(calls=(Call("text.word_count", {"text": "one two"}, "call-safe"),)), Turn(text="done")])

    async def scenario():
        async with watching(settings_for(api_db, tmp_path, root), root, model=model) as watch:
            run_id = (await start(watch, ALICE, new_id("session"))).json()["run_id"]
            await asyncio.wait_for(await executing(watch, run_id), WITHIN)
            return (await watch.client.get(f"/api/runs/{run_id}", headers=ALICE)).json()

    result = on_the_host(root, scenario())
    assert result["status"] == "completed"
    assert result["output"] == "done"
    assert attempts == [ToolStarted, ToolCompleted]
