"""The app's half of erasing a workspace on this server: its served agent and its downloads.

The app never holds the Docker socket and never sees the deployer's home, so it asks through the spool, as every Go
live click does (`golive_spool.py`): one `EraseRequest` (`requests/er-<id>.json`, the id derived from the workspace id). The
deployer takes the agent down with its volumes (its own database: conversations, approvals, approval rules, memory, knowledge)
and removes its folder, route, state and requests; the download builder removes the workspace's downloads and build files. Each
answers `state/er-<id>.<by>.json`, and this side waits for the answers it needs, then removes the request.

Which answers are needed is read from what the app can see: the deployer's state or route of the workspace, or a serve request
of it in `requests/`, `done/` or `refused/` (it was asked to serve it); a download build of it in `requests/`, `done/` or `state/`
(the builder keeps a state per download folder it keeps). A workspace that never went live asks nothing.

The retirement's `golive` step calls `erase` after the COMMIT (`workspace_retirement.py`). It is replay-safe: the request id
is fixed, an answered eraser is not asked again, and once everything is gone nothing is needed. An eraser that is not running,
or has not answered within `ERASE_WAIT_S`, raises: the step stays unfinished (the owner's DELETE answers 503
`deletion_incomplete`) and the next DELETE resumes it. The workspace is never reported erased while its agent may still serve.

Pattern: the durable intent and its read-back are the Go live spool's own (reference's deletion outbox, reference-app@bc909070
backend/app/services/stored_content_service.py:drain_deletion_outbox L810), as `golive.py` describes.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from pydantic import ValidationError

from agentogami.contracts import GuardViolation
from agentogami.hosts.golive_spool import (BUILDER_FILE, DEPLOYER_FILE, DONE, REQUESTS, STATE, EraseAnswer, EraseRequest, alive,
                                         atomic_write, erase_answer_name, erase_request_id, files_of, read_reply, utc_now)

__all__ = ["ERASE_POLL_S", "ERASE_WAIT_S", "LiveAgentErasure"]

ERASE_WAIT_S = 30.0   # NET-NEW (docs/REFERENCE-PARAMETERS.md): the owner's DELETE waits this long for the erasers' answers
ERASE_POLL_S = 0.5    # NET-NEW: as the conversation reads' poll (golive_deployer.READ_POLL_S); a small folder is read

_BEATS = {"deployer": DEPLOYER_FILE, "builder": BUILDER_FILE}
_NAMES = {"deployer": "Go live deployer", "builder": "download builder"}


class LiveAgentErasure:
    """`root` is the spool (`AGENTOGAMI_GOLIVE_DIR`), or None on a server that serves no agents."""

    def __init__(self, root: Path | None, *, wait_s: float = ERASE_WAIT_S, poll_s: float = ERASE_POLL_S) -> None:
        self.root = None if root is None else Path(root)
        self.wait_s, self.poll_s = wait_s, poll_s

    def needed(self, workspace_id: str) -> tuple[str, ...]:
        """The erasers that still hold something of the workspace, as far as the app can see."""
        requests, state = self.root / REQUESTS, self.root / STATE
        asked = (requests, requests / DONE, requests / "refused")
        served = ((state / f"{workspace_id}.json").exists() or (state / f"{workspace_id}.route.json").exists()
                  or any(files_of(folder, "gl-", workspace_id) for folder in asked))
        built = any(files_of(folder, "dl-", workspace_id) for folder in (requests, requests / DONE, state))
        return tuple(by for by, holds in (("deployer", served), ("builder", built)) if holds)

    def _answer(self, rid: str, by: str) -> EraseAnswer | None:
        path = self.root / STATE / erase_answer_name(rid, by)
        try:
            return read_reply(EraseAnswer, json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValidationError, ValueError):
            return None

    def _ask(self, rid: str, workspace_id: str) -> None:
        path = self.root / REQUESTS / f"{rid}.json"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            request = EraseRequest(request_id=rid, workspace_id=workspace_id, requested_at=utc_now())
            atomic_write(path, json.dumps(request.dump()))

    async def erase(self, workspace_id: str) -> dict:
        """Ask, wait for the needed answers, remove the request; the receipt holds counts only."""
        if self.root is None:
            return {"configured": False, "asked": False}
        rid = erase_request_id(workspace_id)
        request = self.root / REQUESTS / f"{rid}.json"
        needed = await asyncio.to_thread(self.needed, workspace_id)
        if request.exists():   # asked before: an eraser that answered since has removed the files `needed` reads
            needed = tuple(by for by in ("deployer", "builder") if by in needed or self._answer(rid, by) is not None)
        if not needed:
            request.unlink(missing_ok=True)
            return {"configured": True, "asked": False}
        await asyncio.to_thread(self._ask, rid, workspace_id)
        deadline = time.monotonic() + self.wait_s
        while True:
            answers = {by: self._answer(rid, by) for by in needed}
            waiting = [by for by, found in answers.items() if found is None or found.workspace_id != workspace_id]
            if not waiting:
                break
            for by in waiting:
                if not alive(self.root / STATE, _BEATS[by]):
                    raise GuardViolation(f"the {_NAMES[by]} is not running, so the workspace's agent files on this server "
                                         f"cannot be removed yet; delete again once it runs")
            if time.monotonic() >= deadline:
                raise GuardViolation(f"the {_NAMES[waiting[0]]} has not answered the erase yet; delete again to resume")
            await asyncio.sleep(self.poll_s)
        request.unlink(missing_ok=True)
        return {"configured": True, "asked": True, "answers": {by: dict(answers[by].removed) for by in needed}}
