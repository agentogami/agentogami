"""The platform sends the email of the agents its Go live serves (the served side is `hosts/email_relay.py`).

Every `POLL_S` the platform host looks at the deployer's states (`state/ws_*.json`, which only the deployer writes and this
container mounts read-only). For each workspace live for this platform's client whose serving version selects `email` (the
platform's own snapshot of that version, never what the agent says), it asks the served agent's outbox through the spool
(`ReadRequest` op `outbox`: the deployer calls the agent with its staff token) and, for each send:

1. its ledger (`<products root>/.platform/email-relay/<workspace>/<key>.json`): a key seen before is never sent again; its
   recorded answer is given again (`unknown` while a send was claimed and never finished, e.g. a crash mid-send);
2. the SAME checks as a send on the platform (`EmailHost.send_checked`): the agent's rules of a call from the platform's copy
   of the serving spec (recipient on the spec's list, header and size rules), the run's `max_per_run` (counted here per
   workspace and run), the owner of THAT workspace still has access, their card `account` is of kind `smtp`, and the
   recipient is on the card's own list;
3. the ledger is claimed (`O_EXCL`) after the checks and before the connection, then one message is sent with the password
   read from the owner's vault inside that call only, and the outcome recorded;
4. the answer goes back through the spool (op `outbox_done`). If that answer is lost, the agent's wait ends `unknown` and its
   run stops for reconciliation; the next outbox read no longer holds the send, and a replay of the key finds the ledger.

Which workspace a send is for is the deployer's (it called that agent), never a field of the send (`RelaySend` has none), so
a served agent of another workspace can only ever send from its own owner's card. The password is in no spool message, event,
ledger file, operation row or log line. A send the outbox holds is customer text: it is only in the deployer's short-lived
result file (deleted once read) and in this process's memory; the ledger keeps the outcome and the message id, not the text.

The same pass reads the desk of each live agent whose staff switched notices on (`hosts/live_notices.py`) and sends
the staff one notice when a card starts waiting; a notice's failure never touches the outbox or the agent.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Awaitable, Callable

from pydantic import ValidationError

from agentogami.hosts.email_relay import RelayAnswer, RelayOutbox, RelaySend
from agentogami.hosts.golive_reads import LiveAnswer, LiveReader
from agentogami.hosts.golive_spool import (STATE, ReadRequest, ServeState, atomic_write, read_json, read_reply, read_request_id,
                                         utc_now)

__all__ = ["LEDGER", "LEDGER_KEEP_S", "POLL_S", "PRUNE_EVERY_S", "PlatformMail", "erase_workspace_ledger", "live_states",
           "platform_mail_for", "prune_ledger"]

logger = logging.getLogger(__name__)
POLL_S = 2.0     # NET-NEW (docs/REFERENCE-PARAMETERS.md, "Email from a Go live agent"): one outbox read per agent every 2 s
LEDGER = Path(".platform") / "email-relay"
# PROPOSED (batch 4, docs/REFERENCE-PARAMETERS.md "Email from a Go live agent"): a send's ledger answer is kept a week, far beyond
# the spool exchange in which a key can come back (an answer the agent did not receive leaves its run `unknown`, and the next
# outbox read no longer holds the send); older files are pruned at most once an hour, so the ledger stays bounded
LEDGER_KEEP_S = 7 * 24 * 3600
PRUNE_EVERY_S = 3600.0
_NOT_CONNECTED = "The person who owns this agent has no access here any more, so nothing was sent."


def erase_workspace_ledger(products_root, wid: str) -> int:
    """Batch 4 ('s `live_mail` step): remove workspace `wid`'s relay ledger (`<products root>/.platform/email-relay/<wid>/`,
    one outcome per send key, no text) and return how many files it held. Blocking. A missing folder is 0, so it is replay-safe;
    a name that is not one plain path segment removes nothing."""
    import shutil
    if not isinstance(wid, str) or not wid or wid in ('.', '..') or '/' in wid or '\\' in wid:
        return 0
    folder = Path(products_root) / LEDGER / wid
    if not folder.is_dir() or folder.is_symlink():
        return 0
    count = sum(1 for item in folder.rglob('*') if item.is_file())
    shutil.rmtree(folder)
    return count


def prune_ledger(ledger_root, *, now: float | None = None, keep_s: float = LEDGER_KEEP_S) -> int:
    """Remove the ledger files (`<ledger root>/<ws>/<key>.json`) last written more than `keep_s` ago and the folders left empty;
    how many files were removed. Blocking. Never follows a link."""
    import time
    root, cutoff, removed = Path(ledger_root), (time.time() if now is None else now) - keep_s, 0
    if not root.is_dir() or root.is_symlink():
        return 0
    for folder in sorted(root.iterdir()):
        if not folder.is_dir() or folder.is_symlink():
            continue
        for path in sorted(folder.glob('*.json')):
            try:
                if not path.is_symlink() and path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except FileNotFoundError:
                continue
        try:
            folder.rmdir()   # only when it is empty now
        except OSError:
            pass
    return removed


class _Ledger:
    """One file per (workspace, key). Created exclusively, so two passes (or two processes) can never both send one key."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _path(self, wid: str, key: str) -> Path:
        return self.root / wid / f"{key}.json"

    def read(self, wid: str, key: str) -> RelayAnswer | None | bool:
        """The recorded answer, True when the key is claimed with no answer yet, None when it was never seen."""
        path = self._path(wid, key)
        if not path.exists():
            return None
        found = read_json(path)
        try:
            return RelayAnswer.model_validate(found["answer"]) if found and found.get("answer") else True
        except (ValidationError, TypeError):
            return True

    def claim(self, wid: str, key: str) -> bool:
        path = self._path(wid, key)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return False
        try:
            os.write(fd, json.dumps({"state": "sending", "at": utc_now()}).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        return True

    def record(self, wid: str, key: str, answer: RelayAnswer) -> None:
        atomic_write(self._path(wid, key), json.dumps({"state": "done", "at": utc_now(),
                                                       "answer": answer.model_dump(mode="json")}), mode=0o600)


def live_states(root: Path, client_id: str) -> list[ServeState]:
    """The deployer's states of workspaces live for this client (regular files of `state/` only). Blocking."""
    found = []
    for path in sorted((Path(root) / STATE).glob("ws_*.json")):
        try:
            state = read_reply(ServeState, read_json(path) or {})
        except ValidationError:
            continue
        if (path.stem == state.workspace_id and state.kind == "serve" and state.status == "live"
                and (state.serving or state.spec_ref).client_id == client_id):
            found.append(state)
    return found


class PlatformMail:
    """`email` is the platform's `EmailHost` (it holds the vault); `owner_of(wid)` the (client, tenant, subject) who owns a
    workspace; `config_of(state)` the email config of the version a state serves (None: it does not email); `reader` the
    spool's `LiveReader`."""

    def __init__(self, *, root: Path, reader: LiveReader, email: Any, client_id: str,
                 owner_of: Callable[[str], tuple[str, str, str] | None],
                 config_of: Callable[[ServeState], Awaitable[Any]], ledger: Path, notices: Any = None,
                 name_of: Callable[[str], str] | None = None, origin: str | None = None) -> None:
        self.root, self.reader, self.email, self.client_id = Path(root), reader, email, client_id
        self.owner_of, self.config_of = owner_of, config_of
        self.ledger = _Ledger(ledger)
        self.notices, self.origin = notices, origin      # Staff notices (None: none on this platform)
        self.name_of = name_of or (lambda wid: "Your live agent")
        self._pruned_at = float("-inf")

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.pass_once()
            except Exception as error:   # noqa: BLE001 - one bad pass never ends the loop; only the kind is logged
                logger.warning("platform email: a pass failed (%s)", type(error).__name__)
            try:
                await asyncio.wait_for(stop.wait(), POLL_S)
            except asyncio.TimeoutError:
                pass

    def live(self) -> list[ServeState]:
        return live_states(self.root, self.client_id)

    async def pass_once(self) -> int:
        """One look at every live emailing agent's outbox. Returns how many sends were answered."""
        import time
        now = time.time()
        if now - self._pruned_at >= PRUNE_EVERY_S:
            self._pruned_at = now
            removed = await asyncio.to_thread(prune_ledger, self.ledger.root, now=now)
            if removed:
                logger.info("platform email: %d ledger answers older than the keep were pruned", removed)
        states = await asyncio.to_thread(self.live)
        counts = await asyncio.gather(*(self._agent(state) for state in states))
        return sum(counts)

    async def _agent(self, state: ServeState) -> int:
        if self.notices is not None:
            await self._notice(state.workspace_id)
        try:
            config = await self.config_of(state)
        except Exception:   # noqa: BLE001 - a version this platform cannot read sends nothing
            config = None
        if config is None:
            return 0
        wid = state.workspace_id
        answer = await self.ask(wid, "outbox")
        if answer.reason is not None or answer.status != 200:
            return 0
        try:
            outbox = RelayOutbox.model_validate(answer.body or {})
        except ValidationError:
            # a send with any other field (a workspace, an account, a server) is refused whole, and nothing is sent
            logger.warning("platform email: the outbox of %s is not a list of sends; nothing was sent", wid)
            return 0
        handled = 0
        for item in outbox.sends:
            reply = await self.handle(wid, config, item)
            done = await self.ask(wid, "outbox_done", relay_key=item.key, relay=reply)
            logger.info("platform email for %s, send %s: %s (answer %s)", wid, item.key, reply.outcome,
                        done.reason or done.status)
            handled += 1
        return handled

    async def _notice(self, wid: str) -> None:
        """One desk read every `live_notices.CHECK_S`; a notice once a UTC day when the agent stopped at its day limit (the desk's
        `day_limit`, the served agent's own records), and a notice when a card started waiting. Never raises."""
        from agentogami.hosts.live_notices import day_limit_text, send_notice
        from agentogami.hosts.staff_desk import StaffDesk
        try:
            if not await asyncio.to_thread(self.notices.due, wid):
                return
            answer = await self.ask(wid, "desk")
            if answer.reason is not None or answer.status != 200:
                return
            desk = read_reply(StaffDesk, answer.body or {})
            stop = desk.day_limit
            if stop is not None and await asyncio.to_thread(self.notices.day_limit_due, wid, stop.stopped_at[:10]):
                text = day_limit_text(self.name_of(wid), stop.display, stop.stopped_at[11:16], self.origin, wid)
                await send_notice(self.email, self.notices, wid, self.owner_of(wid), 0, agent=self.name_of(wid),
                                  origin=self.origin, text=text)
            waiting = {item.approval_id for item in desk.approvals} | {item.op_id for item in desk.unknown}
            if await asyncio.to_thread(self.notices.should_send, wid, waiting):
                await send_notice(self.email, self.notices, wid, self.owner_of(wid), len(waiting), agent=self.name_of(wid),
                                  origin=self.origin)
        except Exception as error:   # noqa: BLE001 - a notice never blocks the agent, its cards or its email
            logger.warning("staff notice for %s: not sent (%s)", wid, type(error).__name__)

    async def ask(self, wid: str, op: str, **fields) -> LiveAnswer:
        request = ReadRequest(request_id=read_request_id(), client_id=self.client_id, workspace_id=wid, op=op,
                              requested_at=utc_now(), **fields)
        return await self.reader.read(request)

    async def handle(self, wid: str, config: Any, item: RelaySend) -> RelayAnswer:
        """One send of workspace `wid`'s agent: sent at most once whatever is replayed."""
        seen = await asyncio.to_thread(self.ledger.read, wid, item.key)
        if seen is not None:
            return seen if isinstance(seen, RelayAnswer) else RelayAnswer(outcome="unknown")
        owner = self.owner_of(wid)
        if owner is None:
            return RelayAnswer(outcome="not_sent", message=_NOT_CONNECTED)
        claimed = False

        async def claim() -> bool:
            nonlocal claimed
            claimed = await asyncio.to_thread(self.ledger.claim, wid, item.key)
            return claimed
        delivery = await self.email.send_checked(owner, config, f"{wid}:{item.run_id}",
                                                 {"to": item.to, "subject": item.subject, "body": item.body}, claim=claim)
        if delivery.outcome == "sent":
            answer = RelayAnswer(outcome="sent", message_id=(delivery.message_id or "")[:300] or None)
        elif delivery.outcome in ("refused", "not_sent"):
            answer = RelayAnswer(outcome="not_sent", message=_one_line(delivery.message))
        elif not claimed:    # another pass claimed this key first: its answer, or unknown while it is still sending
            seen = await asyncio.to_thread(self.ledger.read, wid, item.key)
            return seen if isinstance(seen, RelayAnswer) else RelayAnswer(outcome="unknown")
        else:
            answer = RelayAnswer(outcome="unknown")
        if claimed:
            await asyncio.to_thread(self.ledger.record, wid, item.key, answer)
        return answer


def _one_line(text: str | None) -> str | None:
    if text is None:
        return None
    return "".join(char for char in text if ord(char) >= 32 and ord(char) != 127)[:400]


def platform_mail_for(*, email, products, composer, client_id: str, environ=None, origin: str | None = None
                      ) -> PlatformMail | None:
    """The platform's relay, or None on a server that serves no agents (no `AGENTOGAMI_GOLIVE_DIR`)."""
    from agentogami.capabilities.email.descriptor import EmailConfig
    from agentogami.hosts.client_mcp import workspace_owner
    from agentogami.hosts.golive import GOLIVE_VAR
    value = (os.environ if environ is None else environ).get(GOLIVE_VAR) or None
    if not value:
        return None
    configs: dict[str, Any] = {}

    async def config_of(state: ServeState):
        ref = state.serving or state.spec_ref
        if ref.spec_hash not in configs:
            try:
                spec = await composer._snapshot(ref)
                raw = spec.capabilities.get("email")
                configs[ref.spec_hash] = None if raw is None else EmailConfig.model_validate(dict(raw))
            except Exception:   # noqa: BLE001 - not a version of this platform: nothing to send for it
                configs[ref.spec_hash] = None
        return configs[ref.spec_hash]

    def owner_of(wid: str):
        who = workspace_owner(products, wid)
        return None if who is None else (client_id, *who)
    def name_of(wid: str) -> str:
        try:
            return products.store().status(wid).get("agent_name") or "Your live agent"
        except Exception:   # noqa: BLE001 - a notice still says an agent waits
            return "Your live agent"
    from agentogami.hosts.live_notices import NOTICES, Notices
    return PlatformMail(root=Path(value), reader=LiveReader(Path(value)), email=email, client_id=client_id,
                        owner_of=owner_of, config_of=config_of, ledger=Path(products.root) / LEDGER,
                        notices=Notices(Path(products.root) / NOTICES), name_of=name_of, origin=origin)
