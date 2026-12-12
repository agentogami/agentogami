"""The admin panel's People page, server side: `GET` and `POST /api/admin/people`, `PATCH` and `DELETE
/api/admin/people/{id}` ((2) and (3); builds on 's caps and 's Google sign-in).

Who is on the list: the deploy file's `identity.google.allow` (read-only here, `source: "deployment"`) and the people the admin
invited from the panel (`source: "panel"`, rows of `google_invites`, written only by `kernel/policy/google_invites.py`). Both
live in the host's one `IdentityRegistry` (`hosts/identity_registry.py`), which the API's authenticator AND the kernel's authority
read, so every change here applies at once with no restart: a removed person's next request is a 401, an admin flag works on
the next `/api/admin` request. This host is one process; the registry is changed in this process only, AFTER the database
unit of work committed (a failed write changes nothing the registry shows), and every write holds one lock from the unit's start
to the registry's change, so two admins' concurrent changes to one person leave the registry equal to the database.

**The id.** A person is addressed by `id`, the first 16 hex characters of the sha256 of the lowercase email (`person_id`), the same
for every source, never by the address: an email in a path would be in the access log and in the 401 log line, and an address with a
`/` could never be removed. An id outside `[0-9a-f]{16}` is `not_found`.

**Shadowed rows.** A panel row for an email the deploy file also names grants nothing (the file wins) but would come back, with its
admin flag, if the file entry were later removed to revoke the person. So it is listed as its own row (`"shadowed": true`, same id as
the file person, `source: "panel"`, the stored `admin`), logged once at start (the account, never the email), and `DELETE` on that
id removes the shadowed row (the file person stays: the file's people cannot be removed here). `PATCH` on that id still addresses the
file person.

**Open event streams** (`GET /api/runs/{id}/events`, `/api/workspaces/.../events`) authenticate once, when they connect. A person
the admin removes (or demotes) loses every NEW request at once, but an stream already open ends at its next reconnect, which is the
"next request" of (2) for a long-lived connection; the stream ends by itself at the host's stream limits and a browser
reconnects through `GET /api/auth/session` first.

A **plan** is the paid-accounts list of the caps row: `paid` when the person's account is in it, else `trial`. A plan
change is a caps save (`kernel/budget/caps.py`) made from the revision it read in the same unit of work, or from the `revision`
the request carries (optional, and only with a `plan`; a stale one is 409 `stale`, nothing written). An invite that is also `paid`,
and a removal of a paid person, do the caps save and the invite row in ONE unit, so they commit together or not at all (lock
order: `state/lock_order.py`).

**Errors** are JSON `{"detail": "<plain sentence>", "code": "<code>"}`: `invites_off` (409; no `invite_grant` in the deploy file),
`exists` (409), `invalid` (422), `not_found` (404), `set_by_deployment` (409; a file person's admin flag and removal), `self`
(409; you cannot remove yourself or your own admin flag), `stale` (409). A caller who is not the deployment's own operator never
gets here: the admin area's 404 (`admin_routes.py`).

Each write logs its action and the ACCOUNT and the operator's subject (`admin people: invited account=u-... by=...`), never the
email. `invited_by` is the operator's `subject_id`.

Benchmark: People -> reference-app `backend/app/api/v1/org_console.py:update_member` (L178-196), `remove_member` (L199-211),
`_assert_can_touch` (L160-165), `list_members` + `services/organization_service.py:member_with_spend` (L456-), and
`services/organization_service.py:remove_member` (L431-454) -> an admin edits a member's plan and cap and removes a member; the
member is addressed by an opaque UUID, an admin cannot change their own role or remove themselves, only the owner touches owner
rows, a removal revokes the member's sessions and writes an audit row -> adopted, mapped: the opaque id -> `id` in the path (this
module); "cannot change your own role" -> `self` on the admin flag; "cannot remove yourself" -> `self` on DELETE; owner protection
(`_assert_can_touch`) -> `set_by_deployment` (the file's people, who include the owners, are read-only here); the per-member spend
(`member_with_spend`) -> `today_spent_usd` / `day_cap_usd`; session revocation -> `GoogleSignIn.drop_sessions_of` plus the registry
removal, so the next request is a 401; the audit row -> OUT of v1 ("not in v1: an audit history page"): the action, the account
and the operator's subject are logged instead. Differences: reference's member row is soft-deleted (`status removed`, a repeat DELETE is a
silent success); ours is deleted and a repeat is 404 `not_found`; reference's cap is per member, ours is the plan. The plan edit is
's caps save (`kernel/budget/caps.py`). Checks: tests/hosts/test_admin_people.py. Numbers: docs/REFERENCE-PARAMETERS.md,
"Admin panel v1".
"""
import logging
import re
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import func, select

from agentogami.contracts import BudgetScopeKind, Principal
from agentogami.kernel.budget.caps import CapsConflict, CapsInvalid, caps_view, save_caps
from agentogami.kernel.budget.scopes import period_for
from agentogami.kernel.compose.deploy import plain_email
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.google_invites import Invite, add_invite, remove_invite, set_invite_admin
from agentogami.kernel.state import tables

if TYPE_CHECKING:
    from agentogami.hosts.auth import Authenticator
    from agentogami.hosts.identity_registry import IdentityRegistry, Member
    from agentogami.hosts.wiring import Kernel

# `hosts/identity_registry.py` (and the Google module it imports) is imported inside the handlers that need it, which run only
# when the registry exists, i.e. with `identity.google`: a host without it never loads either (tests/fixtures/served_host_modules.txt).

__all__ = ["mount_people"]

logger = logging.getLogger(__name__)

# The longest address SMTP allows (RFC 5321 section 4.5.3.1.3); a bound on what the table stores, not a tuned value.
MAX_EMAIL_CHARS: Final = 254
PLANS: Final = ("trial", "paid")
_MICRO: Final = 1_000_000


def refusal(status: int, code: str, sentence: str) -> JSONResponse:
    return JSONResponse({"detail": sentence, "code": code}, status_code=status)


class _Refused(Exception):
    """A refusal raised inside the unit of work (so it rolls back) and answered after it."""

    def __init__(self, status: int, code: str, sentence: str) -> None:
        super().__init__(code)
        self.answer = refusal(status, code, sentence)


# A conservative address for the panel's invites: letters, digits and `. _ % + -` in the local part, a dotted domain. No `/`, `?`,
# `#`, space, quote or other character that could cut a URL, a log line or a header (the file's `plain_email` is looser).
_INVITE_EMAIL = re.compile(r"[a-z0-9._%+-]+@[a-z0-9-]+(\.[a-z0-9-]+)+")
_PERSON_ID = re.compile(r"[0-9a-f]{16}")


def normal_email(raw: Any) -> str | None:
    """The ASCII lowercase address `raw` names, or `None` when it is not one: not text, empty, longer than
    `MAX_EMAIL_CHARS`, not ASCII (checked before the lowercasing, as `identity.google.allow` does: the Kelvin sign U+212A
    lowercases to `k`), without exactly one `@`, or outside the conservative charset (`/`, whitespace, quotes, ...)."""
    if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_EMAIL_CHARS:
        return None
    try:
        cleaned = plain_email(raw)
    except ValueError:
        return None
    return cleaned if _INVITE_EMAIL.fullmatch(cleaned) else None


def _usd(amount: int | None, currency: str | None) -> float | None:
    return None if amount is None or currency != "USD" else amount / _MICRO


async def _spend(uow: Any, client_id: str, accounts: set[str], now: datetime) -> dict[str, tuple[int, int, str]]:
    """Today's (UTC) spend and day cap of each account, from the principal day rows that exist: account -> (settled,
    allowance, currency). An account with no row today is missing (the page shows null)."""
    if not accounts:
        return {}
    scopes = tables.budget_scopes
    rows = (await uow.session.execute(
        select(scopes.c.tenant_id, scopes.c.currency, func.sum(scopes.c.settled), func.max(scopes.c.allowance))
        .where(scopes.c.client_id == client_id, scopes.c.kind == BudgetScopeKind.PRINCIPAL.value,
               scopes.c.period == period_for(BudgetScopeKind.DEPLOYMENT, now), scopes.c.tenant_id.in_(accounts))
        .group_by(scopes.c.tenant_id, scopes.c.currency))).all()
    return {tenant: (int(settled), int(allowance), currency) for tenant, currency, settled, allowance in rows}


def _person(member: "Member", registry: "IdentityRegistry", paid: set[str], spend: dict[str, tuple[int, int, str]]) -> dict[str, Any]:
    settled, allowance, currency = spend.get(member.account, (None, None, None))
    return {
        "id": member.id, "email": member.email, "name": registry.name_of(member.email), "account": member.account,
        "plan": "paid" if member.account in paid else "trial", "admin": member.admin, "source": member.source,
        "shadowed": False, "invited_by": member.invited_by,
        # `member` or `builder` for a person in another account's team (read-only here; `team` is that account), `owner` for everyone else
        "role": member.role, "team": member.team,
        "invited_at": None if member.invited_at is None else member.invited_at.isoformat(),
        "today_spent_usd": _usd(settled, currency), "day_cap_usd": _usd(allowance, currency),
    }


def _shadowed_person(row: "Invite", paid: set[str], spend: dict[str, tuple[int, int, str]]) -> dict[str, Any]:
    """A panel row the deploy file shadows (the module docstring): listed so it can be seen and deleted, granting nothing."""
    from agentogami.hosts.identity_registry import person_id

    settled, allowance, currency = spend.get(row.account, (None, None, None))
    return {
        "id": person_id(row.email), "email": row.email, "name": None, "account": row.account,
        "plan": "paid" if row.account in paid else "trial", "admin": row.admin, "source": "panel", "shadowed": True, "role": "owner", "team": None,
        "invited_by": row.invited_by, "invited_at": row.invited_at.isoformat(),
        "today_spent_usd": _usd(settled, currency), "day_cap_usd": _usd(allowance, currency),
    }


async def _set_plan(kernel: "Kernel", uow: Any, principal: Principal, account: str, paid: bool, revision: int | None,
                    now: datetime) -> None:
    """Put `account` on the paid plan or take it off, as a caps save from the revision just read (or `revision`, which makes
    a stale one `CapsConflict`). No save when the account is already where it should be, so a file-only deployment is not
    switched to saved caps by a no-op. `CapsInvalid` when the deployment has no paid plan."""
    view = await caps_view(uow, kernel.budget.allowances, client_id=principal.client_id, currency=kernel.spec.budget.currency,
                           now=now)
    accounts = list(view["paid_accounts"])
    if revision is not None and revision != view["revision"]:
        raise CapsConflict("the budget caps were changed by someone else since they were read: reload them and save again.")
    if (account in accounts) == paid:
        return
    if paid and view["paid_day"] is None:
        raise _Refused(422, "invalid", "This deployment has no paid plan in its files, so nobody can be put on it.")
    if paid and account not in accounts:
        accounts.append(account)
    if not paid and account in accounts:
        accounts.remove(account)
    raw = {"platform_day": view["platform_day"], "trial_day": view["trial_day"], "paid_day": view["paid_day"],
           "paid_accounts": accounts, "revision": view["revision"]}
    await save_caps(uow, kernel.budget.allowances, raw, client_id=principal.client_id, updated_by=principal.subject_id,
                    now=now)


async def _with_billing(kernel: "Kernel", rows: list[dict[str, Any]], paid: set[str]) -> list[dict[str, Any]]:
    """With billing on, each person also carries `billing_plan` (the plan key of the account's subscription, as the billing
    provider names it) and `billing_comped` (the operator put the account on the paid plan by hand). Read in ONE batch by the billing
    object (`billing_port.BillingPort.plans_of`). Billing off, or a read that failed: the fields are absent and the page looks as it
    did before."""
    billing = getattr(kernel, "_billing", None)
    if billing is None or not rows:
        return rows
    try:
        plans = await billing.plans_of(row["account"] for row in rows)
    except Exception as error:  # noqa: BLE001 - the People list never fails because the plan column could not be read
        logger.warning("people: the billing plan column could not be read (%s); the list is sent without it", type(error).__name__)
        return rows
    return [{**row, "billing_plan": plans[row["account"]], "billing_comped": row["account"] in paid} for row in rows]


def _stale() -> JSONResponse:
    return refusal(409, "stale", "The caps were changed by someone else since you loaded them: reload and try again.")


def mount_people(router: APIRouter, kernel: "Kernel", authenticator: "Authenticator", owner: Any) -> None:
    """Add the four People routes to the admin `router`; `owner` is its dependency for the deployment's own operator."""
    # One lock for every write, held from the unit of work's start to the registry's change: two admins' concurrent changes to one
    # person cannot commit in one order and reach the registry in the other (this host is one process). It is the registry's own
    # lock (`IdentityRegistry.writes`), which open sign-up, the team routes and the team sign-in hook hold too (review).

    def registry() -> "IdentityRegistry | None":
        return getattr(authenticator, "registry", None)

    async def listing(principal: Principal, members: list["Member"], reg: "IdentityRegistry",
                      shadowed: list["Invite"] = ()) -> list[dict[str, Any]]:  # type: ignore[assignment]
        now = kernel.clock()
        async with kernel.host.units(scope_of(principal)) as uow:
            view = await caps_view(uow, kernel.budget.allowances, client_id=principal.client_id,
                                   currency=kernel.spec.budget.currency, now=now)
            spend = await _spend(uow, principal.client_id, {m.account for m in members} | {r.account for r in shadowed}, now)
        paid = set(view["paid_accounts"])
        rows = [*(_person(member, reg, paid, spend) for member in members), *(_shadowed_person(row, paid, spend) for row in shadowed)]
        return await _with_billing(kernel, rows, paid)

    async def body_of(request: Request, allowed: tuple[str, ...]) -> dict[str, Any] | JSONResponse:
        try:
            raw = await request.json()
        except ValueError:
            return refusal(422, "invalid", "The body must be a JSON object.")
        if not isinstance(raw, dict):
            return refusal(422, "invalid", "The body must be a JSON object.")
        for key in raw:
            if key not in allowed:
                return refusal(422, "invalid", f"{key!r} is not a field of this request.")
        return raw

    def checked_plan(raw: dict[str, Any]) -> JSONResponse | None:
        if "plan" in raw and raw["plan"] not in PLANS:
            return refusal(422, "invalid", "plan must be \"trial\" or \"paid\".")
        if "admin" in raw and not isinstance(raw["admin"], bool):
            return refusal(422, "invalid", "admin must be true or false.")
        if "revision" in raw and (isinstance(raw["revision"], bool) or not isinstance(raw["revision"], int)
                                  or raw["revision"] < 0):
            return refusal(422, "invalid", "revision must be the whole number the caps were read with.")
        if "revision" in raw and "plan" not in raw:
            return refusal(422, "invalid", "revision belongs to a plan change: send it with plan.")
        return None

    @router.get("/people")
    async def people(principal: owner) -> JSONResponse:
        reg = registry()
        if reg is None:
            return JSONResponse({"invites_enabled": False, "people": []})
        return JSONResponse({"invites_enabled": reg.invites_enabled,
                             "people": await listing(principal, reg.people(), reg, reg.shadowed())})

    @router.post("/people")
    async def invite(principal: owner, request: Request) -> JSONResponse:
        reg = registry()
        if reg is None or not reg.invites_enabled:
            return refusal(409, "invites_off", "Inviting people is off: the deploy file has no identity.google.invite_grant.")
        from agentogami.hosts.identity_registry import RegistryRefused, invite_account
        raw = await body_of(request, ("email", "plan", "admin"))
        if isinstance(raw, JSONResponse):
            return raw
        email = normal_email(raw.get("email"))
        if email is None:
            return refusal(422, "invalid", "That is not an email address: use one ASCII address with one @, letters, digits "
                                           "and . _ % + - only.")
        if (bad := checked_plan(raw)) is not None:
            return bad
        plan, admin = raw.get("plan", "trial"), raw.get("admin", False)
        if admin and reg.qa_admin_refused(email):
            return refusal(409, "qa_admin", "This is a QA sign-in address (identity.google.qa_people): on a production deployment it is never an admin, so the operator's secret can never act as the operator.")
        async with reg.writes:
            if reg.member(email) is not None:
                return refusal(409, "exists", "That person is already on the list.")
            account, now = invite_account(email), kernel.clock()
            try:
                reg.check_add(Invite(email, account, admin, principal.subject_id, now))
                async with kernel.host.units(scope_of(principal)) as uow:
                    if plan == "paid":   # the caps save first, then the invite row: the lock order in state/lock_order.py
                        await _set_plan(kernel, uow, principal, account, True, None, now)
                    row = await add_invite(uow, client_id=principal.client_id, email=email, account=account, admin=admin,
                                           invited_by=principal.subject_id, invited_at=now)
                    if row is None:
                        raise _Refused(409, "exists", "That person is already on the list.")
            except RegistryRefused as refused:
                return refusal(409, refused.code, "That person is already on the list." if refused.code == "exists"
                               else "Inviting people is off: the deploy file has no identity.google.invite_grant.")
            except _Refused as refused:
                return refused.answer
            except CapsConflict:
                return _stale()
            except CapsInvalid as invalid:
                return refusal(422, "invalid", str(invalid))
            member = reg.add(row)   # after the commit; the lock keeps every other write out until here
        logger.info("admin people: invited account=%s admin=%s plan=%s by=%s", account, admin, plan, principal.subject_id)
        [shown] = await listing(principal, [member], reg)
        return JSONResponse(shown, status_code=201)

    def target(person: str) -> "tuple[IdentityRegistry, Member] | JSONResponse":
        reg = registry()
        member = None if reg is None or not _PERSON_ID.fullmatch(person) else reg.member_by_id(person)
        if reg is None or member is None:
            return refusal(404, "not_found", "There is no such person on the list.")
        return reg, member

    @router.patch("/people/{person}")
    async def change(person: str, principal: owner, request: Request) -> JSONResponse:
        found = target(person)
        if isinstance(found, JSONResponse):
            return found
        reg, member = found
        from agentogami.hosts.identity_registry import RegistryRefused
        raw = await body_of(request, ("plan", "admin", "revision"))
        if isinstance(raw, JSONResponse):
            return raw
        if (bad := checked_plan(raw)) is not None:
            return bad
        if "admin" in raw:
            if member.role != "owner":   # An admin is never in a team (a member or a builder); the flag would silently suspend it
                return refusal(409, "team_member", "This person is in another account's team: remove them from it first.")
            if member.user == principal.subject_id and raw["admin"] is False:
                return refusal(409, "self", "You cannot take away your own admin access.")
            if member.source == "deployment":
                return refusal(409, "set_by_deployment", "This person is set by the deployment file: change it there.")
            if raw["admin"] and reg.qa_admin_refused(member.email):
                return refusal(409, "qa_admin", "This is a QA sign-in address (identity.google.qa_people): on a production deployment it is never an admin, so the operator's secret can never act as the operator.")
        now = kernel.clock()
        async with reg.writes:
            member = reg.member_by_id(person)   # the person may have been removed while this request waited
            if member is None:
                return refusal(404, "not_found", "There is no such person on the list.")
            try:
                async with kernel.host.units(scope_of(principal)) as uow:
                    if "plan" in raw:
                        await _set_plan(kernel, uow, principal, member.account, raw["plan"] == "paid", raw.get("revision"), now)
                    if "admin" in raw and raw["admin"] != member.admin:
                        if await set_invite_admin(uow, client_id=principal.client_id, email=member.email,
                                                  admin=raw["admin"]) is None:
                            raise _Refused(404, "not_found", "There is no such person on the list.")
            except _Refused as refused:
                return refused.answer
            except CapsConflict:
                return _stale()
            except CapsInvalid as invalid:
                return refusal(422, "invalid", str(invalid))
            if "admin" in raw and raw["admin"] != member.admin:
                try:
                    member = reg.set_admin(member.email, raw["admin"])
                except RegistryRefused:
                    return refusal(404, "not_found", "There is no such person on the list.")
        logger.info("admin people: changed account=%s fields=%s by=%s", member.account, sorted(raw), principal.subject_id)
        [shown] = await listing(principal, [member], reg)
        return JSONResponse(shown)

    @router.delete("/people/{person}")
    async def remove(person: str, principal: owner) -> Response:
        reg = registry()
        if reg is None or not _PERSON_ID.fullmatch(person):
            return refusal(404, "not_found", "There is no such person on the list.")
        from agentogami.hosts.identity_registry import RegistryRefused
        now = kernel.clock()
        stale_row = reg.shadowed_by_id(person)
        if stale_row is not None:   # a panel row the file shadows: delete the row; the file's person stays
            async with reg.writes:
                row = reg.shadowed_by_id(person)
                if row is None:
                    return refusal(404, "not_found", "There is no such person on the list.")
                try:
                    async with kernel.host.units(scope_of(principal)) as uow:
                        await _set_plan(kernel, uow, principal, row.account, False, None, now)
                        if not await remove_invite(uow, client_id=principal.client_id, email=row.email, now=now):
                            raise _Refused(404, "not_found", "There is no such person on the list.")
                except _Refused as refused:
                    return refused.answer
                except CapsConflict:
                    return _stale()
                except CapsInvalid as invalid:
                    return refusal(422, "invalid", str(invalid))
                reg.drop_shadowed(row.email)   # their sessions are the file person's own: untouched
            logger.info("admin people: removed shadowed row account=%s by=%s", row.account, principal.subject_id)
            return Response(status_code=204)
        found = target(person)
        if isinstance(found, JSONResponse):
            return found
        _, member = found
        if member.user == principal.subject_id:
            return refusal(409, "self", "You cannot remove yourself.")
        if member.source == "deployment":
            return refusal(409, "set_by_deployment", "This person is set by the deployment file: remove them there.")
        ended: list[str] = []
        async with reg.writes:
            member = reg.member_by_id(person)
            if member is None:
                return refusal(404, "not_found", "There is no such person on the list.")
            # what the registry holds for the owner's account, counted or not (re-review: a clash or an admin flag makes one inert)
            in_team = member.role != "owner"   # a member or a builder: their membership ends, never their own account's team
            held = [] if in_team else sorted({*(m.email for m in reg.team_members(member.account)),
                                                               *reg.joined_in(member.account)})
            try:
                async with kernel.host.units(scope_of(principal)) as uow:
                    # A member's membership ends with them; an owner's whole team ends with the owner (nobody comes back
                    # if the owner is invited again). Only the team module writes those rows (hosts/team_routes.py).
                    from agentogami.hosts.team_routes import end_membership, end_team
                    if in_team and member.team is not None:
                        await end_membership(uow, client_id=principal.client_id, account=member.team, email=member.email,
                                             by=principal.subject_id, now=now)
                    else:
                        ended = await end_team(uow, client_id=principal.client_id, account=member.account,
                                               by=principal.subject_id, now=now)
                    if member.source != "team":   # a member with no account of their own has no panel row
                        await _set_plan(kernel, uow, principal, member.account, False, None, now)   # off the paid list, if on it
                        if not await remove_invite(uow, client_id=principal.client_id, email=member.email, now=now):
                            raise _Refused(404, "not_found", "There is no such person on the list.")
            except _Refused as refused:
                return refused.answer
            except CapsConflict:
                return _stale()
            except CapsInvalid as invalid:
                return refusal(422, "invalid", str(invalid))
            ended = sorted({*ended, *held})   # whatever the rows said, everyone the registry held in the owner's team goes too
            for email in (*ended, *((member.email,) if in_team else ())):
                try:
                    reg.leave(email)   # after the commit
                except RegistryRefused:
                    pass
            if member.source != "team":
                try:
                    reg.remove(member.email)   # after the commit: from the next request the person authenticates nothing
                except RegistryRefused:
                    pass   # not reachable under the lock; kept so a removal never fails after the commit
            if authenticator.google is not None:
                for email in (member.email, *ended):
                    authenticator.google.drop_sessions_of(email)
        logger.info("admin people: removed account=%s by=%s", member.account, principal.subject_id)
        return Response(status_code=204)
