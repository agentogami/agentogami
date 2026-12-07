"""How a visitor handed to a person can be reached. The ONE writer of
`handoff_contacts` (migration 0061, `PRIVATE_TABLE_WRITERS`).

The rule: no hand-off may leave the visitor unreachable. When a live agent hands a conversation to a person (the `handoff`
capability's card), the public chat page and the widget ask the visitor how to reach them: one email address or one
phone number, and a name if they like. The visitor types it into a form the page renders; `POST /widget/v1/runs/{run_id}/contact`
(the visitor's own token, their own run, a run with a hand-off card) validates it (`ContactBody`) and stores it here, keyed
by the card. Nothing else writes it:

- **Never the model.** No tool, prompt or model output reaches this table. A contact the model writes in its answer is text
  of the answer and nothing more; the tool's result never carries a contact; the contact is never put in a prompt.
- **A signed visitor** (the client's signed identity, `widget-user:<id>`, `delivery_widget.bind_visitor`'s rule) is not asked:
  the staff desk names their signed id, and the route refuses a contact for them (`identified`).
- **When.** While the hand-off waits, or after nobody took it in time; once the team took or closed it, a contact is refused
  (`decided`). The name is visible characters only: no control, bidi or zero-width character (the Persian half-space stays).
- **Optional.** A hand-off without a contact and without a signed identity is still a hand-off; the staff desk marks it
  "no way to reach the visitor" (`DeskReach(kind='none')`).
- **Personal data.** Read only by the staff desk (staff token); never logged in full (`masked`); an end user's erasure
  (`agentogami memory forget SUBJECT`, `forget_subject`, in the same transaction as the person's memory) deletes the
  subject's rows (an agent database from before 0061 has none: zero, not an error), and a served agent's rows go with its database.
  It also marks each of the person's hand-off cards in `handoff_erasures` (0063, this module its one writer), so the staff
  desk shows nothing of them on it, signed or not, waiting or missed.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator
from sqlalchemy import Column, DateTime, MetaData, Table, Text, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

__all__ = ["CONTACT_REFUSED", "ContactBody", "MAX_NAME_CHARS", "contacts_of", "erased_of", "forget_subject", "handoff_contacts",
           "handoff_erasures", "masked", "put_contact"]

MAX_NAME_CHARS = 80     # NET-NEW (docs/REFERENCE-PARAMETERS.md, "Hand-off contact"): a person's name on a staff card, not a text
_PHONE = re.compile(r"^\+?[0-9]{7,15}$")    # E.164: at most 15 digits; 7 is the shortest national number in use
_PHONE_SPACING = str.maketrans({" ": None, "-": None, ".": None, "(": None, ")": None, " ": None, "‌": None})
# Persian (U+06F0..) and Arabic-Indic (U+0660..) digits read as the ASCII digits a staff member dials
_DIGITS = str.maketrans({**{chr(0x06F0 + n): str(n) for n in range(10)}, **{chr(0x0660 + n): str(n) for n in range(10)}})
_HIDDEN = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
_ZWNJ = "\u200c"
CONTACT_REFUSED = ("Please give one email address (like name@example.com) or one phone number (digits, with + and the "
                   "country code if you like).")

_metadata = MetaData()
handoff_contacts = Table(
    "handoff_contacts", _metadata,
    Column("client_id", Text, primary_key=True), Column("approval_id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False), Column("run_id", Text, nullable=False),
    Column("subject_id", Text, nullable=False), Column("kind", Text, nullable=False),
    Column("contact", Text, nullable=False), Column("name", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()))
# The hand-off cards whose visitor an end user's erasure removed; a card id only, no text, no identity
handoff_erasures = Table(
    "handoff_erasures", _metadata,
    Column("client_id", Text, primary_key=True), Column("approval_id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()))


def _plain(text: str) -> str:
    return " ".join(text.split())


class ContactBody(BaseModel):
    """What the visitor typed: exactly one of `email` or `phone`, and an optional `name`. Anything else is refused."""
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    email: Annotated[str, StringConstraints(strict=True, max_length=254)] | None = None
    phone: Annotated[str, StringConstraints(strict=True, max_length=40)] | None = None
    name: Annotated[str, StringConstraints(strict=True, max_length=200)] | None = None

    @model_validator(mode="after")
    def _one_way(self) -> "ContactBody":
        email = (self.email or "").strip() or None
        phone = (self.phone or "").strip() or None
        if (email is None) == (phone is None):
            raise ValueError("one email address or one phone number")
        if email is not None:
            from agentogami.capabilities.email.adapter import EmailRefused, address_of
            try:
                email = address_of(email)
            except EmailRefused:
                raise ValueError("not one plain email address") from None
        if phone is not None:
            phone = phone.translate(_DIGITS).translate(_PHONE_SPACING)
            if phone.startswith("00"):
                phone = "+" + phone[2:]
            if not _PHONE.fullmatch(phone):
                raise ValueError("not a phone number")
        # Staff read the name on a card, so nothing in it may draw differently from what it holds: no control,
        # format (bidi overrides, zero-width), private-use or line-separator character. The Persian half-space (ZWNJ) stays.
        if any(unicodedata.category(char) in _HIDDEN and char != _ZWNJ for char in self.name or ""):
            raise ValueError("a name of visible characters")
        name = _plain(self.name or "")
        if len(name) > MAX_NAME_CHARS:
            raise ValueError("a name of at most 80 characters")
        object.__setattr__(self, "email", email)
        object.__setattr__(self, "phone", phone)
        object.__setattr__(self, "name", name or None)
        return self

    @property
    def kind(self) -> Literal["email", "phone"]:
        return "email" if self.email is not None else "phone"

    @property
    def contact(self) -> str:
        return self.email if self.email is not None else self.phone   # type: ignore[return-value]


def masked(kind: str, contact: str) -> str:
    """The contact as a log line or an export may show it: `a***@example.com`, `***12`."""
    if kind == "email" and "@" in contact:
        local, _, domain = contact.rpartition("@")
        return f"{local[:1]}***@{domain}"
    return "***" + contact[-2:]


async def put_contact(uow, *, client_id: str, tenant_id: str, approval_id: str, run_id: str, subject_id: str,
                      body: ContactBody, now: datetime) -> None:
    """The visitor's contact for the hand-off card `approval_id`; a second one replaces the first (the visitor corrected it)."""
    values = dict(client_id=client_id, tenant_id=tenant_id, approval_id=approval_id, run_id=run_id, subject_id=subject_id,
                  kind=body.kind, contact=body.contact, name=body.name, created_at=now, updated_at=now)
    statement = pg_insert(handoff_contacts).values(**values)  # writer-check: handoff_contacts
    await uow.session.execute(statement.on_conflict_do_update(
        index_elements=[handoff_contacts.c.client_id, handoff_contacts.c.approval_id],
        set_=dict(kind=body.kind, contact=body.contact, name=body.name, updated_at=now),
        where=(handoff_contacts.c.tenant_id == tenant_id) & (handoff_contacts.c.subject_id == subject_id)))


async def contacts_of(session, client_id: str, tenant_id: str, approval_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """The contacts of these cards in this client's tenant, by card id."""
    if not approval_ids:
        return {}
    rows = (await session.execute(select(handoff_contacts).where(
        handoff_contacts.c.client_id == client_id, handoff_contacts.c.tenant_id == tenant_id,
        handoff_contacts.c.approval_id.in_(list(approval_ids))))).mappings().all()
    return {row["approval_id"]: dict(row) for row in rows}


async def erased_of(session, client_id: str, tenant_id: str, approval_ids: Sequence[str]) -> set[str]:
    """Which of these hand-off cards in this client's tenant lost their visitor to an end user's erasure."""
    if not approval_ids:
        return set()
    return set((await session.execute(select(handoff_erasures.c.approval_id).where(
        handoff_erasures.c.client_id == client_id, handoff_erasures.c.tenant_id == tenant_id,
        handoff_erasures.c.approval_id.in_(list(approval_ids))))).scalars())


async def forget_subject(session, client_id: str, tenant_id: str, subject_id: str) -> int:
    """An end user's erasure: delete every contact this person left in this client's tenant, named by their subject or by the
    address or number itself (an anonymous visitor is known to the client by what they typed); how many rows went.

    Every hand-off card of theirs is marked erased too (`handoff_erasures`): the cards whose contact went, and the cards
    of runs this subject asked (a signed visitor has no contact row), so the staff desk shows nothing of them on it."""
    from sqlalchemy import text
    from agentogami.capabilities.handoff.descriptor import HANDOFF_TOOL
    from agentogami.kernel.state import tables
    if (await session.execute(text("SELECT to_regclass('handoff_contacts')"))).scalar_one() is None:
        return 0     # An agent database from before migration 0061 holds no contact: nothing to erase, not an error
    named = subject_id.strip()
    same = [handoff_contacts.c.subject_id == named, handoff_contacts.c.contact == named.lower()]
    try:
        same.append(handoff_contacts.c.contact == ContactBody(phone=named).contact)
    except ValueError:
        pass
    gone = list((await session.execute(delete(handoff_contacts).where(  # writer-check: handoff_contacts
        handoff_contacts.c.client_id == client_id, handoff_contacts.c.tenant_id == tenant_id, or_(*same))
        .returning(handoff_contacts.c.approval_id))).scalars())
    if (await session.execute(text("SELECT to_regclass('handoff_erasures')"))).scalar_one() is None:
        return len(gone)   # an agent database from before 0063: its older desk reads no mark, so there is none to write
    cards, runs = tables.approvals, tables.runs
    asked = list((await session.execute(select(cards.c.approval_id).select_from(cards.join(runs, (runs.c.run_id == cards.c.run_id)
        & (runs.c.client_id == cards.c.client_id) & (runs.c.tenant_id == cards.c.tenant_id))).where(
        cards.c.client_id == client_id, cards.c.tenant_id == tenant_id, cards.c.tool == HANDOFF_TOOL,
        runs.c.principal["subject_id"].astext == named))).scalars())
    marks = [dict(client_id=client_id, tenant_id=tenant_id, approval_id=card) for card in dict.fromkeys([*gone, *asked])]
    if marks:
        await session.execute(pg_insert(handoff_erasures).values(marks)  # writer-check: handoff_erasures
                              .on_conflict_do_nothing(index_elements=[handoff_erasures.c.client_id, handoff_erasures.c.approval_id]))
    return len(gone)


# ---- the visitor's door (`/widget/v1`, hosts/delivery_widget.py) ------------------------------------------------------

DoorState = Literal["waiting", "taken", "closed", "not_picked_up"]


def door_state(status: str, expires_at: datetime, now: datetime) -> DoorState:
    """What a hand-off card's row means to the visitor. A pending card past its expiry is not picked up, swept or not."""
    if status == "pending":
        return "waiting" if expires_at > now else "not_picked_up"
    if status in ("approved", "consumed"):
        return "taken"
    return "not_picked_up" if status == "expired" else "closed"


async def latest_handoff(session, scope, run_id: str) -> dict[str, Any] | None:
    """The newest hand-off card of `run_id` in `scope` (approval id, status, expiry, requester), or None."""
    from agentogami.capabilities.handoff.descriptor import HANDOFF_TOOL
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    approvals = tables.approvals
    row = (await session.execute(select(
        approvals.c.approval_id, approvals.c.status, approvals.c.expires_at, approvals.c.requested_by).where(
        *in_scope(approvals, scope), approvals.c.run_id == run_id, approvals.c.tool == HANDOFF_TOOL)
        .order_by(approvals.c.created_at.desc(), approvals.c.approval_id.desc()).limit(1))).mappings().first()
    return None if row is None else dict(row)


def _signed(principal) -> bool:
    from agentogami.hosts.delivery_widget import USER_PREFIX
    return principal.subject_id.startswith(USER_PREFIX) and len(principal.subject_id) > len(USER_PREFIX)


async def door_view(kernel, principal, run_id: str, language: str) -> dict[str, Any] | None:
    """The `handoff` block of a visitor's run (None: the run handed nothing to a person). `contact` is `signed` (the client's
    signed identity: never asked), `given` or `none`; `notice` is the platform's own sentence when nobody took it in time."""
    from agentogami.hosts.run_refusal import not_picked_up_sentence
    from agentogami.kernel.policy import scope_of
    scope = scope_of(principal)
    async with kernel.host.units(scope) as uow:
        card = await latest_handoff(uow.session, uow.scope, run_id)
        if card is None:
            return None
        found = await contacts_of(uow.session, scope.client_id, scope.tenant_id, [card["approval_id"]])
        state = door_state(card["status"], card["expires_at"], kernel.clock())
        question = ""
        if state == "not_picked_up" and (not language or language == "auto"):
            from agentogami.kernel.state import tables
            from agentogami.kernel.state.repositories import in_scope
            runs = tables.runs
            question = (await uow.session.execute(select(runs.c.input).where(
                *in_scope(runs, uow.scope), runs.c.run_id == run_id))).scalar_one_or_none() or ""
    contact = "signed" if _signed(principal) else "given" if card["approval_id"] in found else "none"
    view: dict[str, Any] = {"state": state, "contact": contact}
    if state == "not_picked_up":
        view["notice"] = not_picked_up_sentence(language, question if isinstance(question, str) else "",
                                                reachable=contact != "none")
    return view


class ContactRefused(Exception):
    """The route's refusal: an HTTP status, a code the page words in the visitor's language, and an English sentence."""

    def __init__(self, status: int, code: str, sentence: str) -> None:
        super().__init__(code)
        self.status, self.code, self.sentence = status, code, sentence


async def leave_contact(kernel, principal, run_id: str, body: ContactBody) -> dict[str, Any]:
    """Store the visitor's contact for their run's hand-off. The caller read the run as this visitor first (another visitor's
    run is the same 404 as a missing one). Refuses a signed visitor (`identified`) and a run with no hand-off (`no_handoff`)."""
    import logging
    from agentogami.kernel.policy import scope_of
    if _signed(principal):
        raise ContactRefused(409, "identified", "You are signed in, so the team already knows how to reach you.")
    scope = scope_of(principal)
    async with kernel.host.units(scope) as uow:
        card = await latest_handoff(uow.session, uow.scope, run_id)
        if card is None or card["requested_by"] != principal.subject_id:
            raise ContactRefused(404, "no_handoff", "This message was not handed to a person.")
        # While the hand-off waits, or after nobody took it; never once the team took or closed it
        if door_state(card["status"], card["expires_at"], kernel.clock()) not in ("waiting", "not_picked_up"):
            raise ContactRefused(409, "decided", "The team has already answered this request.")
        await put_contact(uow, client_id=scope.client_id, tenant_id=scope.tenant_id, approval_id=card["approval_id"],
                          run_id=run_id, subject_id=principal.subject_id, body=body, now=kernel.clock())
    logging.getLogger(__name__).info("hand-off %s: the visitor left a contact (%s)", card["approval_id"],
                                     masked(body.kind, body.contact))
    return {"stored": True, "kind": body.kind, "shown": masked(body.kind, body.contact)}
