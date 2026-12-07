"""brain.ext.workspace_hub — the workspace event hub (PLATFORM-CONTRACTS §5.2).

Moved from ``agentogami/ext/streams.py`` (05.73 prep): the retained WorkspaceStore
and the workspace event host own it; ``ext/streams.py`` is a shim until 05.73.

One :class:`StreamHub` holds named stream resources ("ws:<workspace_id>",
"agent:<agent_id>"). Each stream has its OWN persisted-in-process, monotonic,
gap-free ``seq`` (contract: seq is per stream resource, never per connection),
a bounded ring buffer for `Last-Event-ID` resume, and blocking subscription
for SSE handlers. Envelope (contract §5.2)::

    {"v": 1, "event": <name>, "workspace_id": …, "seq": <int>, "data": {…}}

Heartbeat interval is the consumer's job (server sends ``ping`` every 15 s
idle — OBSERVED, REFERENCE-PARAMETERS CONF-10). Standard library only.
"""

from __future__ import annotations

import threading
from collections import deque

__all__ = ["StreamHub", "RING_MIN_EVENTS"]

RING_MIN_EVENTS = 1000   # contract §5.2: ring ≥ 1000 events (or 15 min)


class _Stream:
    def __init__(self) -> None:
        self.seq = 0
        self.ring: deque[dict] = deque(maxlen=RING_MIN_EVENTS)
        self.cond = threading.Condition()
        self.closed = False


class StreamHub:
    """Named streams with per-resource seq, ring resume, and blocking reads."""

    def __init__(self) -> None:
        self._streams: dict[str, _Stream] = {}
        self._lock = threading.Lock()

    def _stream(self, name: str) -> _Stream:
        with self._lock:
            if name not in self._streams:
                self._streams[name] = _Stream()
            return self._streams[name]

    def publish(self, name: str, event: str, workspace_id: str, data: dict) -> dict:
        s = self._stream(name)
        with s.cond:
            if s.closed:
                raise RuntimeError("stream is retired")
            s.seq += 1
            env = {"v": 1, "event": event, "workspace_id": workspace_id,
                   "seq": s.seq, "data": data}
            s.ring.append(env)
            s.cond.notify_all()
        return env

    def discard(self, name: str) -> bool:
        """Retire one process-local stream and release its bounded ring.

        Existing blocking readers are awakened and observe an empty read. New
        reads would create a fresh resource, so lifecycle callers must also
        stop/refuse consumers for retired resource names. Keeping that policy
        outside the hub avoids an unbounded tombstone set.
        """
        with self._lock:
            stream = self._streams.pop(name, None)
        if stream is None:
            return False
        with stream.cond:
            stream.closed = True
            stream.ring.clear()
            stream.cond.notify_all()
        return True

    def discard_workspace(self, workspace_id: str) -> int:
        """Retire every process-local stream whose ring holds an envelope of this workspace (`agent:<agent_id>`
        citation streams are named by the agent). Returns how many were retired; an empty ring names nothing."""
        with self._lock:
            names = [name for name, stream in self._streams.items()
                     if any(event.get("workspace_id") == workspace_id for event in tuple(stream.ring))]
        return sum(self.discard(name) for name in names)

    def read(self, name: str, after_seq: int, *, timeout: float = 15.0
             ) -> tuple[list[dict], bool]:
        """Events with seq > after_seq.

        Returns ``(events, stale)``. ``stale=True`` means ``after_seq`` has
        aged out of the ring (contract: client must snapshot-refetch). Blocks
        up to ``timeout`` when nothing is pending (the SSE handler emits a
        ``ping`` on an empty return — the 15 s heartbeat, CONF-10).
        """
        s = self._stream(name)
        with s.cond:
            if s.closed:
                return [], False

            def stale() -> bool:
                # A cursor ahead of this process's sequence is from an older
                # StreamHub incarnation. It cannot become valid by waiting.
                if after_seq > s.seq:
                    return True
                oldest = s.ring[0]["seq"] if s.ring else s.seq + 1
                return bool(after_seq and after_seq + 1 < oldest)

            if stale():
                return [], True
            out = [e for e in s.ring if e["seq"] > after_seq]
            if out:
                return out, False
            s.cond.wait(timeout)
            if s.closed:
                return [], False
            if stale():
                return [], True
            return [e for e in s.ring if e["seq"] > after_seq], False
