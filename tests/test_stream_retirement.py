"""Bounded stream-resource retirement regressions."""

from __future__ import annotations

import threading

from brain.ext.workspace_hub import StreamHub


def test_discard_releases_ring_wakes_reader_and_preserves_other_streams() -> None:
    hub = StreamHub()
    hub.publish("agent:old", "run_started", "ws_a", {"canary": "old"})
    hub.publish("ws:ws_a", "file_changed", "ws_a", {"path": "needs.md"})
    first, stale = hub.read("agent:old", 0, timeout=0)
    assert not stale and first[-1]["seq"] == 1

    result = {}
    obtained = threading.Event()
    proceed = threading.Event()
    real_stream = hub._stream

    def tracked_stream(name: str):
        stream = real_stream(name)
        if name == "agent:old":
            obtained.set()
            assert proceed.wait(timeout=2)
        return stream

    hub._stream = tracked_stream

    def blocked_read() -> None:
        result["value"] = hub.read("agent:old", 1, timeout=30)

    reader = threading.Thread(target=blocked_read)
    reader.start()
    assert obtained.wait(timeout=1)
    assert hub.discard("agent:old") is True
    proceed.set()
    reader.join(timeout=2)

    assert not reader.is_alive()
    assert result["value"] == ([], False)
    assert "agent:old" not in hub._streams
    assert "ws:ws_a" in hub._streams
    assert hub.discard("agent:old") is False


def test_cursor_from_prior_streamhub_is_immediately_stale() -> None:
    """A cursor from before a restart is answered as stale, never as 'nothing new' (moved from the deleted
    tests/test_p3_phase4_rehydrate.py, 05.73; the route-level twin is tests/hosts/test_workspace_events.py::
    test_t0510_workspace_event_stale_ahead_and_malformed_cursor_recover)."""
    old = StreamHub()
    for index in range(4):
        old.publish("agent:stable", "text_delta", "ws_old", {"text": str(index)})
    restarted = StreamHub()
    events, stale = restarted.read("agent:stable", 4, timeout=0)
    assert events == [] and stale is True
