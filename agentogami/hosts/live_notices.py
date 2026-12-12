"""Staff are told by email when a live agent waits for them (the hand-off's and the live cards' open question).

The client's staff switch notices on in the Studio's Inbox for one live agent: a notification address and the mail account
card it is sent from. Then, when a card or a hand-off of that agent starts waiting, the platform sends ONE plain-text email
to that address, from that card:

| Route (Studio) | Who | What |
|---|---|---|
| `GET /api/workspaces/{ws}/live-notices` | the workspace's owner, a person | the setting, and the owner's mail account cards to pick from |
| `PUT /api/workspaces/{ws}/live-notices` | the same | switch notices on (an address and a card) or off |

- **Who sets it.** Only these routes, handling the signed-in owner's own request (staff or not): another owner's
  workspace is the same 404 as a missing one (checked before the body is read), a service principal is 403. Off by default, except that an
  agent's first Go live switches them on when the owner's cards name one address unambiguously (`first_default`). No model, tool,
  spec or export has a path to it. The address must be a plain address on the card's own list of allowed recipients (the
  route checks it, and every send checks it again).
- **A stop at the day limit.** When the desk says the agent stopped at its day spending limit today (`day_limit`,
  hosts/day_limit.py: the served agent's own records), one notice for that UTC day says so in the Studio's words, with the limit,
  the time and the agent's page (`day_limit_text`), under the same switch, card, window and day count (`Notices.day_limit_due`).
- **What a notice says.** Which agent waits, how many requests, and the Inbox's address. Never the visitor's message, the
  action, its arguments or any customer data (`notice_text` takes only the agent's name and a count).
- **How often.** Every `CHECK_S` the platform reads the desk of each live agent whose notices are on (the live Inbox's spool
  read, `desk`). A card it has not seen before marks the agent as having news; a notice is sent when there is news, the agent
  still has cards waiting, no notice went for it in the last `EVERY_S` and fewer than `PER_DAY` went in the last 24 hours. The
  window is stamped before the send (Hermes's lobby-reminder debounce, `gateway/run_topics.py:_telegram_cooldown_elapsed`), so
  a failed send is not retried before the window ends.
- **What it is.** The platform's own message, not an agent's tool call: no card, no approval, no operation. It is recorded in
  the agent's notice record (when, the outcome) and the platform's log; it carries no customer data, so neither does the
  record. A failed notice never blocks the agent, its cards or the Inbox.

The setting is `<products root>/.platform/live-notices/<ws>.setting.json` (written by the route only); the record is
`<ws>.record.json` (written by the platform's relay only).
"""
import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator

from agentogami.hosts.golive_spool import atomic_write, read_json, utc_now

__all__ = ["CHECK_S", "DEFAULT_SET_BY", "EVERY_S", "NOTICES", "NoticeSetting", "Notices", "PER_DAY", "day_limit_text", "first_default",
           "live_notices_router", "mail_cards", "notice_text"]

logger = logging.getLogger(__name__)
NOTICES = Path(".platform") / "live-notices"
CHECK_S = 60.0          # NET-NEW (docs/REFERENCE-PARAMETERS.md, "Staff notices"): one desk read a minute per agent with notices on
EVERY_S = 30 * 60.0     # NET-NEW (docs/REFERENCE-PARAMETERS.md): at most one notice per agent per 30 minutes while cards wait
PER_DAY = 10            # NET-NEW (docs/REFERENCE-PARAMETERS.md): at most 10 notices per agent in 24 hours
DEFAULT_SET_BY = "default at the first Go live"   # Who `first_default` names as the setter
_Ref = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]


class NoticeSetting(BaseModel):
    """What the staff chose. `on` with an `address` and the mail account card `account` it goes from."""
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    on: bool = Field(strict=True)
    account: _Ref | None = None
    address: Annotated[str, StringConstraints(strict=True, max_length=254)] | None = None

    @field_validator("address")
    @classmethod
    def _plain(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from agentogami.capabilities.email.adapter import EmailRefused, address_of
        try:
            return address_of(value)
        except EmailRefused:
            raise ValueError("one plain email address") from None

    def complete(self) -> bool:
        return self.on and self.account is not None and self.address is not None


class NoticeView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on: bool = False
    account: str | None = None
    address: str | None = None
    accounts: list[dict[str, Any]] = Field(default_factory=list)    # the owner's mail account cards: ref and allowed recipients
    set_by: str | None = None
    set_at: str | None = None


def notice_text(agent: str, waiting: int, origin: str | None) -> tuple[str, str]:
    """(subject, body) of one notice: the agent's name, a count and where to look. Nothing else is ever put in it."""
    name = "".join(char for char in agent if ord(char) >= 32 and ord(char) != 127)[:80] or "Your live agent"
    where = f"{origin.rstrip('/')}/inbox" if origin else "the Inbox in Studio"
    subject = f"{name} is waiting for your team"
    body = (f"{name} has {waiting} request{'s' if waiting != 1 else ''} waiting for your team.\n\n"
            f"Open {where} to see and decide {'them' if waiting != 1 else 'it'}.\n\n"
            "This notice does not include the conversation or what the agent wants to do. You get at most one notice per "
            f"agent every {int(EVERY_S // 60)} minutes. To stop them, switch notices off in the Inbox.\n")
    return subject, body


def day_limit_text(agent: str, display: str, at: str, origin: str | None, wid: str) -> tuple[str, str]:
    """(subject, body) of the notice that the agent stopped at its day limit (hosts/day_limit.py): the agent's name, the limit, the
    time it stopped and its page; the Studio's own words. No customer data and no other amount."""
    name = "".join(char for char in agent if ord(char) >= 32 and ord(char) != 127)[:80] or "Your live agent"
    where = f"{origin.rstrip('/')}/workspaces/{wid}/agent/" if origin else "the agent's page in Studio"
    subject = f"{name} has stopped answering for today"
    body = (f"{name} reached its daily spending limit of {display} at {at} UTC and has stopped answering until 00:00 UTC. "
            "To raise the limit, tell the designer the amount; the new limit applies as soon as the new version is live.\n\n"
            f"Open {where} to tell the designer.\n\n"
            "You get this notice once a day at most for each agent. To stop these notices, switch notices off in the Inbox.\n")
    return subject, body


class Notices:
    """The settings and records of one platform (`root` is `<products root>/.platform/live-notices`)."""

    def __init__(self, root: Path, *, clock=time.time) -> None:
        self.root, self.clock = Path(root), clock
        self._checked: dict[str, float] = {}

    def erase(self, wid: str) -> int:
        """Batch 4 ('s `live_mail` step): remove workspace `wid`'s notice setting and record; how many files were removed.
        Replay-safe: a missing file counts nothing."""
        self._checked.pop(wid, None)
        removed = 0
        for kind in ("setting", "record"):
            path = self.root / f"{wid}.{kind}.json"
            if path.is_file():
                path.unlink()
                removed += 1
        return removed

    def setting(self, wid: str) -> tuple[NoticeSetting, dict]:
        found = read_json(self.root / f"{wid}.setting.json") or {}
        try:
            return NoticeSetting.model_validate(found.get("setting") or {"on": False}), found
        except ValidationError:
            return NoticeSetting(on=False), {}

    def put_setting(self, wid: str, setting: NoticeSetting, *, by: str) -> None:
        """The route's write (the only one)."""
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write(self.root / f"{wid}.setting.json", json.dumps({"setting": setting.model_dump(mode="json"),
                                                                     "set_by": by[:200], "set_at": utc_now()}), mode=0o600)

    def record(self, wid: str) -> dict:
        found = read_json(self.root / f"{wid}.record.json") or {}
        return {"seen": [item for item in found.get("seen", []) if isinstance(item, str)][:500],
                "news": bool(found.get("news")),
                "sent": [item for item in found.get("sent", []) if isinstance(item, (int, float))][-100:],
                "last": found.get("last") if isinstance(found.get("last"), dict) else None,
                "day_limit": found.get("day_limit") if isinstance(found.get("day_limit"), str) else None}

    def _keep(self, wid: str, record: dict) -> None:
        """The relay's write (the only one)."""
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write(self.root / f"{wid}.record.json", json.dumps(record), mode=0o600)

    def due(self, wid: str) -> bool:
        """Whether this agent's desk is read in this pass (every `CHECK_S`)."""
        setting, _ = self.setting(wid)
        if not setting.complete():
            return False
        now = self.clock()
        if now - self._checked.get(wid, float("-inf")) < CHECK_S:
            return False
        self._checked[wid] = now
        return True

    def should_send(self, wid: str, waiting: set[str]) -> bool:
        """Note what waits now; True (and the window stamped) when a notice goes now."""
        record = self.record(wid)
        now = self.clock()
        news = record["news"] or bool(waiting - set(record["seen"]))
        sent = [stamp for stamp in record["sent"] if now - stamp < 24 * 3600]
        go = bool(news and waiting and (not sent or now - sent[-1] >= EVERY_S) and len(sent) < PER_DAY)
        if go:
            sent.append(now)
        self._keep(wid, {**record, "seen": sorted(waiting)[:500], "news": news and not go, "sent": sent})
        return go

    def day_limit_due(self, wid: str, day: str) -> bool:
        """True (and the day and the window stamped) when the stop at the day limit of UTC `day` is told now: not told for that day
        yet, and within the same window and day count as the waiting cards' notices (a stop the window holds back goes at a later
        pass of the same day, the desk still says it)."""
        record = self.record(wid)
        if record["day_limit"] == day:
            return False
        now = self.clock()
        sent = [stamp for stamp in record["sent"] if now - stamp < 24 * 3600]
        if (sent and now - sent[-1] < EVERY_S) or len(sent) >= PER_DAY:
            return False
        self._keep(wid, {**record, "sent": [*sent, now], "day_limit": day})
        return True

    def sent(self, wid: str, outcome: str) -> None:
        record = self.record(wid)
        self._keep(wid, {**record, "last": {"at": utc_now(), "outcome": outcome}})


def first_default(notices: Notices, wid: str, cards: list[dict], *, served_before: bool) -> bool:
    """Notices are on by default for an agent that goes live for the first time. Called by Go live's start (the
    signed-in owner's own request) with the owner's mail account cards (`mail_cards`). It writes the setting only when the
    workspace was never served (`served_before` False: an agent that was live before keeps its setting, off when never set),
    no setting was ever written (the staff's own choice is never replaced) and the cards name one address unambiguously:
    exactly one card, listing exactly one plain address. Otherwise nothing is written and the Studio says notices are off.
    True when it switched them on."""
    if served_before or (notices.root / f"{wid}.setting.json").exists() or len(cards) != 1:
        return False
    listed = [item for item in cards[0].get("allowed_recipients") or [] if isinstance(item, str)]
    if len(listed) != 1 or not isinstance(cards[0].get("ref"), str):
        return False
    try:
        setting = NoticeSetting(on=True, account=cards[0]["ref"], address=listed[0])
    except ValidationError:     # a domain rule (`@client.example`) or anything else that is not one plain address
        return False
    notices.put_setting(wid, setting, by=DEFAULT_SET_BY)
    logger.info("staff notices of %s switched on by default at its first Go live", wid)
    return True


async def mail_cards(credentials: Any, principal) -> list[dict]:
    """The person's own mail account cards (kind `smtp`): each one's ref and allowed recipients; never a password."""
    listed = await credentials.list(principal) if credentials is not None else []
    rows = listed.get("credentials", []) if isinstance(listed, dict) else listed
    found = []
    for row in rows or []:
        row = row if isinstance(row, dict) else getattr(row, "model_dump", lambda **_: {})(mode="json")
        destination = row.get("destination") if isinstance(row, dict) else None
        if row.get("kind") == "smtp" and isinstance(destination, dict):
            found.append({"ref": row.get("ref"), "allowed_recipients": list(destination.get("allowed_recipients") or [])})
    return found


async def send_notice(mail: Any, notices: Notices, wid: str, owner, waiting: int, *, agent: str, origin: str | None,
                      text: tuple[str, str] | None = None) -> str:
    """One notice from the owner's card `account` to the setting's address. The same checks as any send on the platform
    (`EmailHost.send_checked`: the owner's access, the card of kind `smtp`, the address on its own list); its failure is
    recorded and never raised."""
    from agentogami.capabilities.email.descriptor import EmailConfig
    setting, _ = notices.setting(wid)
    if not setting.complete() or owner is None:
        return "off"
    subject, body = text if text is not None else notice_text(agent, waiting, origin)
    try:
        config = EmailConfig(account=setting.account, allowed_recipients=(setting.address,), max_per_run=1,
                             max_body_chars=2000)
        delivery = await mail.send_checked(owner, config, f"notice:{wid}:{time.time_ns()}",
                                           {"to": setting.address, "subject": subject, "body": body})
        outcome = delivery.outcome
    except Exception as error:   # noqa: BLE001 - a notice never blocks the agent, its cards or the Inbox
        outcome = f"error:{type(error).__name__}"
    await asyncio.to_thread(notices.sent, wid, outcome)
    logger.info("staff notice for %s: %s", wid, outcome)
    return outcome


def live_notices_router(products: Any, authenticator: Any, service: Any, notices: Notices, email: Any):
    """`service` is the feedback service (`is_person`); `email` the platform's `EmailHost` (it reads the card's list)."""
    from fastapi import APIRouter, Depends, Path as PathParam, Request
    from fastapi.responses import JSONResponse
    from starlette.exceptions import HTTPException

    from agentogami.contracts import Principal
    from agentogami.hosts.api import bearer
    from agentogami.hosts.studio_conversations import _WORKSPACE
    router = APIRouter(prefix="/api/workspaces/{workspace_id}/live-notices", tags=["live inbox"])
    actor = Annotated[Principal, Depends(bearer(authenticator))]

    async def staff_of(principal: Principal, workspace_id: str) -> None:
        await asyncio.to_thread(products.owned, principal, workspace_id)    # another owner's: the same 404 as none
        if not await service.is_person(principal):
            raise HTTPException(403, "notices are set by the agent's owner")

    async def body_of(request: Request, workspace_id: Annotated[str, PathParam(pattern=_WORKSPACE)],
                      principal: actor) -> NoticeSetting:
        await staff_of(principal, workspace_id)      # before the body is read (the tenancy sweep)
        try:
            return NoticeSetting.model_validate_json(await request.body())
        except ValidationError:
            raise HTTPException(422, "notices are on with one plain address and a mail account card, or off") from None

    async def cards(principal: Principal) -> list[dict]:
        return await mail_cards(email._credentials if email is not None else None, principal)

    @router.get("", summary="Whether staff are emailed when this live agent waits")
    async def read(workspace_id: Annotated[str, PathParam(pattern=_WORKSPACE)], principal: actor) -> JSONResponse:
        await staff_of(principal, workspace_id)
        setting, stored = await asyncio.to_thread(notices.setting, workspace_id)
        try:
            accounts = await cards(principal)
        except Exception:   # noqa: BLE001 - the list is a help; the setting still reads
            accounts = []
        return JSONResponse(NoticeView(**setting.model_dump(), accounts=accounts, set_by=stored.get("set_by"),
                                       set_at=stored.get("set_at")).model_dump(mode="json"))

    @router.put("", summary="Switch the staff notices of this live agent on or off")
    async def write(workspace_id: Annotated[str, PathParam(pattern=_WORKSPACE)], principal: actor,
                    body: Annotated[NoticeSetting, Depends(body_of)]) -> JSONResponse:
        if body.on:
            if not body.complete():
                return JSONResponse({"detail": "an address and a mail account card", "code": "incomplete"}, status_code=422)
            from agentogami.capabilities.email.adapter import allowed
            from agentogami.contracts import ToolOutcome
            found = None if email is None else await email._card(
                (principal.client_id, principal.tenant_id, principal.subject_id), body.account)
            if found is None or isinstance(found, ToolOutcome):
                return JSONResponse({"detail": "no such mail account card", "code": "no_account"}, status_code=422)
            if not allowed(found[1], body.address):
                return JSONResponse({"detail": "the address is not on the card's allowed recipients", "code": "not_allowed"},
                                    status_code=422)
        await asyncio.to_thread(notices.put_setting, workspace_id, body, by=principal.subject_id)
        logger.info("staff notices of %s switched %s by %s", workspace_id, "on" if body.on else "off", principal.subject_id)
        return JSONResponse(NoticeView(**body.model_dump()).model_dump(mode="json"))

    return router
