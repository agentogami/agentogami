"""05.58 / the app's side of a conversation read of a live agent (the deployer's side is `Deployer.serve_reads`).

The Studio never holds a live agent's staff token and cannot dial the agent (design/go-live-d353.md): it writes a `ReadRequest`
into the spool, waits a short while for the deployer's `ReadResult`, says it has read it (so the deployer deletes it at once),
and answers a clear state, never an exception, when nothing comes:

| Reason | When |
|---|---|
| `not_live` | this server does not serve agents, or the workspace's state is not `live` (the deployer says the same) |
| `deployer_down` | the deployer's heartbeat is stale (`golive_spool.deployer_alive`): nothing would answer, so nothing is written |
| `timeout` | the deployer did not answer within `wait_s` (it is busy, or the agent is slow); the request is withdrawn |
| `permission` | the result is there but this process may not open it: the app's container is not in the deployer's group (`group_add`, design §7) |
| `not_supported` | the served agent has no conversations route: it was served before 05.58 (its list answers 404); serve it again |
| `too_large`, `unavailable`, `other_client`, `bad_request` | the deployer's named refusals |

A request holds ids and filters only. The result is read with a size bound and as a `ReadResult`; anything else is
`unavailable`. Customer text is in the result only until it is read (the app's ack) or `RESULT_TTL_S`.

The wait is Hermes's polling shape for a file another process writes (`gateway/status.py` reads `gateway_state.json` the same
way); the bounds are NET-NEW (docs/REFERENCE-PARAMETERS.md, "Conversations").
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from agentogami.hosts.golive_spool import (ACK, MAX_RESULT_BYTES, REQUESTS, STATE, ReadRequest, ReadResult, atomic_write,
                                         deployer_alive, read_reply)

__all__ = ["LiveAnswer", "LiveReader", "READ_POLL_S", "READ_WAIT_S"]

READ_WAIT_S = 8.0     # NET-NEW: a person waits for a list; the deployer answers in well under a second unless it is mid-deploy
READ_POLL_S = 0.1     # NET-NEW: ten looks a second at one small file

Reason = Literal["not_live", "deployer_down", "timeout", "permission", "other_client", "bad_request", "too_large", "unavailable",
                 "not_supported"]


@dataclass(frozen=True)
class LiveAnswer:
    """`reason` is None for an answer. `status` is the served route's (200, or 404 for no such conversation)."""
    reason: Reason | None = None
    status: int | None = None
    body: dict[str, Any] | None = None


class LiveReader:
    """`root` is the spool (`AGENTOGAMI_GOLIVE_DIR`), None when this server does not serve agents."""

    def __init__(self, root: Path | None, *, wait_s: float | None = None, poll_s: float | None = None,
                 sleep=asyncio.sleep, clock=time.monotonic) -> None:
        self.root = None if root is None else Path(root)
        self.wait_s = READ_WAIT_S if wait_s is None else wait_s     # read at construction, so a test sets the module's value
        self.poll_s = READ_POLL_S if poll_s is None else poll_s
        self._sleep, self._clock = sleep, clock

    async def read(self, request: ReadRequest) -> LiveAnswer:
        if self.root is None:
            return LiveAnswer("not_live")
        if not await asyncio.to_thread(deployer_alive, self.root / STATE):
            return LiveAnswer("deployer_down")
        mine = self.root / REQUESTS / f"{request.request_id}.json"
        result = self.root / STATE / f"{request.request_id}.json"
        ack = self.root / REQUESTS / f"{request.request_id}{ACK}"
        try:
            (self.root / REQUESTS).mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(atomic_write, mine, json.dumps(request.dump()))
        except OSError:
            return LiveAnswer("unavailable")
        deadline = self._clock() + self.wait_s
        try:
            while True:
                found = await asyncio.to_thread(self._look, result, request.request_id)
                if found is not None:
                    return found
                if self._clock() >= deadline:
                    return LiveAnswer("timeout")
                await self._sleep(self.poll_s)
        finally:
            # Read or given up on, the customer's text must not wait for the sweep: withdraw the request and say so.
            self._finish(mine, ack)    # two tiny files: done in place so that a cancelled request still cleans up

    @staticmethod
    def _look(result: Path, request_id: str) -> LiveAnswer | None:
        if not result.exists():
            return None
        try:
            if result.is_symlink() or result.stat().st_size > MAX_RESULT_BYTES + 4096:
                return LiveAnswer("unavailable")
            raw = json.loads(result.read_text(encoding="utf-8"))
        except PermissionError:
            return LiveAnswer("permission")      # the deployer wrote it, this process is not in its group: said, never a 500
        except (OSError, ValueError):
            return LiveAnswer("unavailable")
        try:
            found = read_reply(ReadResult, raw if isinstance(raw, dict) else {})
        except ValidationError:
            return LiveAnswer("unavailable")
        if found.request_id != request_id:
            return LiveAnswer("unavailable")
        if found.outcome == "refused":
            return LiveAnswer(found.reason or "unavailable")
        return LiveAnswer(None, found.http_status, found.body)

    @staticmethod
    def _finish(mine: Path, ack: Path) -> None:
        try:
            mine.unlink()
        except OSError:
            pass
        try:
            atomic_write(ack, b"")
        except OSError:
            pass    # the deployer's TTL sweep is the backstop
