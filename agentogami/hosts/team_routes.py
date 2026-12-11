"""Team invites, the routes and the sign-in hook (slice 4; only with `AGENTOGAMI_TEAM_INVITES=1`).

An account's **owner** (a person who signs in with Google as their own account) invites colleagues by email, each as a **member** or a
**builder**; an invited person joins by signing in (no account of their own yet) or by a click (they have one); a **member** talks to
the account's live team agents, a **builder** builds and runs the account's agents with the owner (they act as the account,
`hosts/identity_registry.py`; what only the owner does is refused by `hosts/team_roles.py`), and either leaves when they like; the
owner changes a role, cancels an invitation or removes a person. Nothing here sends an email or a link: an invitation is a
row for an address, and only the person Google verified as that address can accept it (`account_members`, written only here).

| Route | Who | What |
|---|---|---|
| `GET /api/account/team` | owner, builder, member (a team route) | the owner: the people and pending invitations and the roles the account can give; a builder: the same list read-only; a member: their own row and the owner's email |
| `POST /api/account/team/invites` `{email, request_id, role?}` | owner | a pending invitation (14 days) as `member` (the default) or `builder`; inviting again renews it with the new role |
| `PATCH /api/account/team/{person_id}` `{role, request_id}` | owner | the role of a pending invitation or a live person; a builder made a member loses their sessions |
| `DELETE /api/account/team/{person_id}` | owner | cancel the invitation or remove the person: their sessions end |
| `POST /api/account/team/leave` | member, builder (a team route) | leave; the person's own account, if any, comes back |
| `GET /api/account/invitations` | a signed-in person who is not a member | the invitations for the session's own address |
| `POST /api/account/invitations/{account_ref}/join` | that person | accept one |
| `GET /api/team/agents` | owner, member (a team route) | the account's live team (internal) agents |

Every route needs a Google sign-in (the person's own session cookie, no `Authorization` header) of a person on the list whose
principal is the request's: a token, a developer key, the platform's gateway and the appliance owner are all `404` here, as is an
owner route to a member or a builder and a member route to an owner. A member reaches the three team routes only
(`bearer(..., team=True)`); every other route of the app refuses them 403 `member` (`Authenticator.authenticate`, slice 3). Writes need the same-site `Origin`
(`GoogleSignIn.authenticate`). People are addressed by `person_id(email)` and accounts by `team_ref(account)`, never by an address.

Who may invite: an owner whose account the host's team-join rule allows (`hosts/team_join.py`; every account when no rule is
registered). Who may join (`IdentityRegistry.check_join`): not the deploy file's people, not an admin, not the owner. A builder only
into an account whose owners sign in as ONE principal (`several_owners`, 409 at the invitation); the deployment's own account has
builders but no members (`builders_only`). A role in a body other than `member` or `builder` is 422. Inviting such an address
answers like any invitation, so the owner learns nothing about it; the person is refused at Join. Joining is also refused while the person is a member elsewhere, while
any of their own agents is live, while their own account has a task in progress or an active schedule (their own principal is off the
list while they are a member, so those would fail), and while their own account has members or pending invitations of its own (one
account at a time, both ways).

The rows change first (`kernel/policy/account_members.py`), the registry after the unit COMMITS, under the registry's one write lock
(`IdentityRegistry.writes`, which the admin's People writes, open sign-up and the sign-in hook hold too), so the API and the kernel's
authority learn of a change together. A removal ends the access of whoever the registry holds as the account's member, whatever the
row says; a Join the registry refuses after its commit is undone. Logs name accounts, never an address.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from agentogami.contracts import Principal, PrincipalKind, Scope
from agentogami.hosts.admin_people import normal_email
from agentogami.hosts.identity_registry import RegistryRefused, invite_account, person_id
from agentogami.hosts.team_join import may_add_members
from agentogami.kernel.compose.deploy import plain_email
from agentogami.kernel.policy import account_members
from agentogami.kernel.policy.account_members import MAX_MEMBERS, INVITES_PER_DAY, ROLES, Membership, MembershipRefused

if TYPE_CHECKING:
    from agentogami.hosts.identity_registry import IdentityRegistry, Member

__all__ = ["TEAM_ROUTE_PATHS", "end_membership", "end_team", "team_ref", "team_router", "team_signin_for"]

logger = logging.getLogger(__name__)

# The routes a member may reach (the gate's allow-list beside the team chat door, `team_roles.MEMBER_ROUTES`;
# `tests/hosts/test_team_builder_gate.py` sweeps every route of the app for a member and a builder)
TEAM_ROUTE_PATHS = ("/api/account/team", "/api/account/team/leave", "/api/team/agents")
_IN_TEAM = ("member", "builder")   # the roles a person in someone else's account has
_PERSON_ID = re.compile(r"[0-9a-f]{16}")
_REQUEST_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def team_ref(account: str) -> str:
    """The opaque id of a team account in a path (`/api/account/invitations/{ref}/join`): 16 hex of the sha256 of `team:<account>`.
    It carries no authority: the Join looks only at the session's own address's invitations."""
    return hashlib.sha256(f"team:{account}".encode("utf-8")).hexdigest()[:16]


def refusal(status: int, code: str, sentence: str) -> JSONResponse:
    return JSONResponse({"detail": sentence, "code": code}, status_code=status, headers={"Cache-Control": "no-store"})


GOOGLE_SIGNIN_NEEDED = "Teams need a Google sign-in: each person in a team signs in with Google as themselves. Continue with Google to see your team."


def _not_found() -> JSONResponse:
    return refusal(404, "not_found", "There is no such invitation or person.")


def _when(value) -> str | None:
    return None if value is None else value.isoformat()


async def end_membership(uow: Any, *, client_id: str, account: str, email: str, by: str, now) -> bool:
    """The admin's removal of a member (People, slice 6): their membership row ends in the caller's unit. Whether it was live."""
    gone = await account_members.remove(uow, client_id=client_id, account=account, email=email, by=by, now=now)
    return gone is not None and gone.accepted_at is not None


async def end_team(uow: Any, *, client_id: str, account: str, by: str, now) -> list[str]:
    """The admin's removal of an owner (People): every member and pending invitation of their account ends in the caller's unit, so
    inviting the owner back brings nobody back. The emails of the members whose membership was live (their sessions end after the
    commit)."""
    ended = []
    for row in await account_members.team_of(uow, client_id=client_id, account=account, now=now):
        gone = await account_members.remove(uow, client_id=client_id, account=account, email=row.email, by=by, now=now)
        if gone is not None and gone.accepted_at is not None:
            ended.append(row.email)
    return ended


# A task in one of these states is work in progress: it would run on the person's own principal, which is off the list while they
# are a member. A paused task and a paused schedule rest (they need the person's own click to go on), so they do not stop a Join.
_BUSY_TASK_STATES = ("open", "active", "waiting", "verifying")


async def own_work(uow: Any, principal: Principal) -> bool:
    """Whether the person's own account has a task in progress or an active schedule (their own principal's). A deployment without
    the tasks or the schedules capability has no such table (SQLSTATE 42P01 in a savepoint): none of that kind."""
    from sqlalchemy import select
    from sqlalchemy.exc import ProgrammingError

    from agentogami.hosts.task_schema import tasks
    from agentogami.hosts.trigger_schema import schedules
    probes = (select(tasks.c.task_id).where(tasks.c.client_id == principal.client_id, tasks.c.tenant_id == principal.tenant_id,
                                             tasks.c.owner_subject_id == principal.subject_id, tasks.c.state.in_(_BUSY_TASK_STATES)),
              select(schedules.c.schedule_id).where(schedules.c.client_id == principal.client_id,
                                                    schedules.c.tenant_id == principal.tenant_id,
                                                    schedules.c.subject_id == principal.subject_id, schedules.c.state == "active"))
    for probe in probes:
        try:
            async with uow.session.begin_nested():
                if (await uow.session.execute(probe.limit(1))).first() is not None:
                    return True
        except ProgrammingError as error:
            if getattr(getattr(error, "orig", None), "sqlstate", None) != "42P01":
                raise
    return False


async def _hold(kernel: Any, registry: "IdentityRegistry", joined: Membership) -> bool:
    """`registry.join` after the Join's commit; if the registry refuses it now (its view changed since the check), the row is removed
    again so no accepted membership is left that nobody holds (review of #288, finding 1 (d)). Whether the person is a member."""
    try:
        registry.join(joined)
        return True
    except RegistryRefused as refused:
        logger.warning("team: a committed join was refused by the registry (%s), account=%s: undone", refused.code, joined.account)
        async with kernel.host.units(Scope.system(joined.client_id)) as uow:
            await account_members.remove(uow, client_id=joined.client_id, account=joined.account, email=joined.email,
                                         by=joined.member, now=kernel.clock())
        return False


def team_signin_for(kernel: Any, registry: "IdentityRegistry") -> Any:
    """The sign-in hook (`GoogleSignIn.team_signin`): a person Google verified who is NOT on the list and holds a pending invitation
    joins the oldest one they can, so signing in counts as joining. Returns whether they joined. A person on the list joins by a click."""
    async def join_on_signin(user: Any) -> bool:
        try:
            email = plain_email(user.email)
        except ValueError:
            return False
        async with registry.writes:   # the one write lock (the routes' and the admin's too): no renewal or removal interleaves
            if email in registry:
                return False
            client_id, now = kernel.host.settings.client_id, kernel.clock()
            async with kernel.host.units(Scope.system(client_id)) as uow:
                offers = await account_members.invitations_for(uow, client_id=client_id, email=email, now=now)
            for offer in offers:
                try:
                    registry.check_join(offer.account, email, offer.role)
                    async with kernel.host.units(Scope.system(client_id)) as uow:
                        joined = await account_members.accept(uow, client_id=client_id, account=offer.account, email=email, now=now)
                except (RegistryRefused, MembershipRefused):
                    continue
                if joined is None or not await _hold(kernel, registry, joined):
                    continue
                logger.info("team: a newcomer joined at sign-in, account=%s role=%s", offer.account, joined.role)
                return True
        return False

    return join_on_signin


def team_router(kernel: Any, products: Any, authenticator: Any, golive: Any) -> APIRouter:
    """The routes of the module docstring; `golive` is the app's `GoLive` (the live agents)."""
    from agentogami.hosts.api import bearer

    router = APIRouter(tags=["team"])
    signed_in = Depends(bearer(authenticator))
    on_team = Depends(bearer(authenticator, team=True))

    def registry() -> "IdentityRegistry":
        return authenticator.registry

    def person(request: Request, principal: Principal) -> "Member | None":
        """The person this request is: a Google session (no `Authorization` header) of someone on the list whose principal is the
        request's. Anyone else (a token, a key, the gateway, the appliance owner) is None, which every route answers 404."""
        google, reg = getattr(authenticator, "google", None), getattr(authenticator, "registry", None)
        if (google is None or reg is None or principal.kind is not PrincipalKind.USER or request.headers.get("authorization")):
            return None
        session = google.session_of(request)
        member = None if session is None else reg.member(session.email)
        return member if member is not None and member.allowed.principal == principal else None

    def nobody(request: Request, principal: Principal) -> JSONResponse:
        """The answer when the request is no person of the list (see `person`). A user signed in with a token while this server
        offers Google sign-in is told the true reason, that a team is people signed in with Google (who may do what is unchanged:
        still refused); everyone else gets the same 404 as before."""
        if (getattr(authenticator, "google", None) is not None and principal.kind is PrincipalKind.USER
                and request.headers.get("authorization")):
            return refusal(403, "google_signin_needed", GOOGLE_SIGNIN_NEEDED)
        return _not_found()

    def owner_of(request: Request, principal: Principal) -> "Member | None":
        found = person(request, principal)
        return found if found is not None and found.role == "owner" else None

    def owner_email(account: str) -> str | None:
        owners = registry().owners_of(account)
        return owners[0].email if owners else None

    def unit(principal: Principal):
        return kernel.host.units(Scope.system(principal.client_id))

    def row_of(row: Membership, now) -> dict[str, Any]:
        # A name only for this account's member: the name Google gave an address at a sign-in elsewhere is not this owner's to read
        # (re-review of #288: it would show another account's customer, or the deploy file's admin, to whoever invites the address)
        return {"id": person_id(row.email), "email": row.email, "name": registry().name_of(row.email) if row.accepted else None,
                "state": "member" if row.accepted else "pending", "role": row.role, "invited_at": _when(row.invited_at),
                "accepted_at": _when(row.accepted_at), "expires_at": None if row.accepted else _when(row.expires_at)}

    def role_of(raw: dict[str, Any], default: str | None) -> str | JSONResponse:
        role = raw.get("role", default)
        if not isinstance(role, str) or role not in ROLES:
            return refusal(422, "invalid", "role must be member or builder.")
        return role

    def refused_role(code: str) -> JSONResponse | None:
        """The answer to a registry refusal that is about the role the account can give, else `None`."""
        if code == "several_owners":
            return refusal(409, "several_owners", "This account's owners sign in as more than one person, so it cannot have builders.")
        if code == "builders_only":
            return refusal(409, "builders_only", "This account can have builders only.")
        return None

    async def body_of(request: Request, allowed: tuple[str, ...]) -> dict[str, Any] | JSONResponse:
        try:
            raw = await request.json()
        except ValueError:
            return refusal(422, "invalid", "The body must be a JSON object.")
        if not isinstance(raw, dict) or any(key not in allowed for key in raw):
            return refusal(422, "invalid", "The body must be a JSON object with " + ", ".join(allowed) + " only.")
        return raw

    # --- the owner's and the member's view ---------------------------------------------------------------------------------

    @router.get("/api/account/team")
    async def team(request: Request, principal: Principal = on_team) -> JSONResponse:
        me = person(request, principal)
        if me is None:
            return nobody(request, principal)
        now = kernel.clock()
        account = principal.tenant_id
        async with unit(principal) as uow:
            rows = await account_members.team_of(uow, client_id=principal.client_id, account=account, now=now)
        if me.role == "member":
            mine = [row_of(row, now) for row in rows if row.email == me.email]
            return JSONResponse({"role": "member", "owner_email": owner_email(account), "you": mine[0] if mine else None},
                                headers={"Cache-Control": "no-store"})
        if me.role == "builder":   # the colleague's view: who is in the team, read-only; nothing to invite or change
            mine = [row_of(row, now) for row in rows if row.email == me.email]
            return JSONResponse({"role": "builder", "owner_email": owner_email(account), "can_invite": False,
                                 "you": mine[0] if mine else None, "people": [row_of(row, now) for row in rows]},
                                headers={"Cache-Control": "no-store"})
        if me.role != "owner":
            return _not_found()
        refused = await may_add_members(kernel, account)   # the host's team-join rule; its sentence is shown as it is
        return JSONResponse({"role": "owner", "can_invite": refused is None,
                             "invite_refused": None if refused is None else {"code": refused.code, "message": refused.message},
                             "roles": registry().roles_for(account),
                             "limits": {"people": MAX_MEMBERS, "invites_per_day": INVITES_PER_DAY},
                             "people": [row_of(row, now) for row in rows]}, headers={"Cache-Control": "no-store"})

    @router.post("/api/account/team/invites")
    async def invite(request: Request, principal: Principal = signed_in) -> JSONResponse:
        me = owner_of(request, principal)
        if me is None:
            return nobody(request, principal)
        raw = await body_of(request, ("email", "request_id", "role"))
        if isinstance(raw, JSONResponse):
            return raw
        if not isinstance(raw.get("request_id"), str) or not _REQUEST_ID.fullmatch(raw["request_id"]):
            return refusal(422, "invalid", "request_id must be a short id of letters, digits and . _ : -")
        email = normal_email(raw.get("email"))
        if email is None:
            return refusal(422, "invalid", "That is not an email address: use one plain address with one @.")
        role = role_of(raw, ROLES[0])
        if isinstance(role, JSONResponse):
            return role
        account = principal.tenant_id
        if (refused := await may_add_members(kernel, account)) is not None:   # the host's team-join rule (hosts/team_join.py)
            logger.info("team: an invitation was refused by the account rule (%s), account=%s", refused.code, account)
            return refusal(refused.status, refused.code, refused.message)
        reg = registry()
        async with registry().writes:   # the one write lock (hosts/identity_registry.py)
            if (found := reg.member(email)) is not None and found.team == account:
                return refusal(409, "member", "That person is already in your team.")
            try:
                reg.check_join(account, email, role)
            except RegistryRefused as refused:
                if refused.code == "self":
                    return refusal(409, "self", "That is your own address.")
                if refused.code in ("team_off", "no_owner"):
                    return _not_found()
                if (answer := refused_role(refused.code)) is not None:
                    return answer
                if refused.code == "exists" and (found := reg.member(email)) is not None and found.team == account:
                    return refusal(409, "member", "That person is already in your team.")
                # a deploy-file person, an admin or a key clash: invited like anyone (the owner learns nothing about the address);
                # the person is refused at Join (review of #288, finding 3)
            try:
                async with unit(principal) as uow:
                    row = await account_members.invite(uow, client_id=principal.client_id, account=account, email=email,
                                                       member=invite_account(email), invited_by=principal.subject_id,
                                                       now=kernel.clock(), role=role)
            except MembershipRefused as refused:
                sentences = {"member": "That person is already in your team.",
                             "cap": f"Your team has {MAX_MEMBERS} people with the invitations waiting: remove someone first.",
                             "day_limit": f"You invited {INVITES_PER_DAY} people today: try again tomorrow."}
                return refusal(409, refused.code, sentences.get(refused.code, "That address cannot be invited now."))
        logger.info("team: invited, account=%s role=%s revision=%d", account, row.role, row.revision)
        return JSONResponse(row_of(row, kernel.clock()), status_code=201, headers={"Cache-Control": "no-store"})

    @router.patch("/api/account/team/{person}")
    async def change_role(person: str, request: Request, principal: Principal = signed_in) -> JSONResponse:
        me = owner_of(request, principal)
        if me is None:
            return nobody(request, principal)
        if not _PERSON_ID.fullmatch(person):
            return _not_found()
        raw = await body_of(request, ("role", "request_id"))
        if isinstance(raw, JSONResponse):
            return raw
        if not isinstance(raw.get("request_id"), str) or not _REQUEST_ID.fullmatch(raw["request_id"]):
            return refusal(422, "invalid", "request_id must be a short id of letters, digits and . _ : -")
        role = role_of(raw, None)
        if isinstance(role, JSONResponse):
            return role
        account, reg = principal.tenant_id, registry()
        async with reg.writes:   # the one write lock (hosts/identity_registry.py): rows first, the registry after the commit
            now = kernel.clock()
            async with unit(principal) as uow:
                rows = await account_members.team_of(uow, client_id=principal.client_id, account=account, now=now)
            found = next((row for row in rows if person_id(row.email) == person), None)
            if found is None:
                return _not_found()
            if found.role == role:
                return JSONResponse(row_of(found, now), headers={"Cache-Control": "no-store"})
            try:
                reg.check_join(account, found.email, role)
            except RegistryRefused as refused:
                answer = refused_role(refused.code)
                if answer is not None:
                    return answer
                if refused.code in ("team_off", "no_owner"):
                    return _not_found()
                # `exists`, `file_person`, `admin`: the person cannot hold that role now; the row is left as it is
                return refusal(409, "not_invitable", "This person cannot have that role now.")
            async with unit(principal) as uow:
                changed = await account_members.set_role(uow, client_id=principal.client_id, account=account, email=found.email,
                                                         role=role, now=now)
            if changed is None:
                return _not_found()
            held = reg.member(found.email)
            if changed.accepted and held is not None and held.team == account:
                try:
                    reg.set_role(changed)
                except RegistryRefused as refused:   # its view changed since the check: undo the row, as a refused Join is undone
                    logger.warning("team: a committed role change was refused by the registry (%s), account=%s: undone",
                                   refused.code, account)
                    async with unit(principal) as uow:
                        await account_members.set_role(uow, client_id=principal.client_id, account=account, email=found.email,
                                                       role=found.role, now=now)
                    return refusal(409, "not_invitable", "This person cannot have that role now.")
                if found.role == "builder":   # less access: no page left open keeps the owner's principal
                    google = getattr(authenticator, "google", None)
                    if google is not None:
                        google.drop_sessions_of(found.email)
        logger.info("team: role changed, account=%s role=%s revision=%d", account, changed.role, changed.revision)
        return JSONResponse(row_of(changed, kernel.clock()), headers={"Cache-Control": "no-store"})

    @router.delete("/api/account/team/{person}")
    async def remove_person(person: str, request: Request, principal: Principal = signed_in) -> Response:
        me = owner_of(request, principal)
        if me is None:
            return nobody(request, principal)
        if not _PERSON_ID.fullmatch(person):
            return _not_found()
        account, reg = principal.tenant_id, registry()
        async with reg.writes:   # the one write lock (hosts/identity_registry.py)
            now = kernel.clock()
            held = next((member for member in reg.team_members(account) if member.id == person), None)
            # a membership the registry holds for this account but does not count now (an admin flag, a clash) goes too
            stale = next((email for email in reg.joined_in(account) if person_id(email) == person), None)
            async with unit(principal) as uow:
                rows = await account_members.team_of(uow, client_id=principal.client_id, account=account, now=now)
                found = next((row for row in rows if person_id(row.email) == person), None)
                gone = None if found is None else await account_members.remove(
                    uow, client_id=principal.client_id, account=account, email=found.email, by=principal.subject_id, now=now)
            if gone is None and held is None and stale is None:
                return _not_found()
            if stale is not None and held is None:
                try:
                    reg.leave(stale)
                except RegistryRefused:
                    pass
            # Whatever the row said, a person the registry holds as this account's member is out now (review of #288, finding 1 (c))
            if held is not None:
                try:
                    reg.leave(held.email)
                except RegistryRefused:
                    pass
                google = getattr(authenticator, "google", None)
                if google is not None:
                    google.drop_sessions_of(held.email)   # their next request is a 401
        logger.info("team: removed, account=%s was_in_team=%s", account, held is not None)
        return Response(status_code=204)

    @router.post("/api/account/team/leave")
    async def leave(request: Request, principal: Principal = on_team) -> Response:
        me = person(request, principal)
        if me is None:
            return nobody(request, principal)
        if me.role not in _IN_TEAM or me.team is None:
            return _not_found()
        async with registry().writes:   # the one write lock (hosts/identity_registry.py)
            async with unit(principal) as uow:
                gone = await account_members.remove(uow, client_id=principal.client_id, account=me.team, email=me.email,
                                                    by=me.user, now=kernel.clock())
            try:
                registry().leave(me.email)
            except RegistryRefused:
                pass
        logger.info("team: a %s left, account=%s", me.role, me.team)
        return Response(status_code=204) if gone is not None else _not_found()

    # --- the invited person's side -------------------------------------------------------------------------------------------

    @router.get("/api/account/invitations")
    async def invitations(request: Request, principal: Principal = signed_in) -> JSONResponse:
        me = person(request, principal)
        if me is None:
            return nobody(request, principal)
        async with unit(principal) as uow:
            rows = await account_members.invitations_for(uow, client_id=principal.client_id, email=me.email, now=kernel.clock())
        shown = [{"account_ref": team_ref(row.account), "owner_email": owner_email(row.account), "role": row.role,
                  "invited_at": _when(row.invited_at), "expires_at": _when(row.expires_at)}
                 for row in rows if registry().owners_of(row.account)]
        return JSONResponse({"invitations": shown}, headers={"Cache-Control": "no-store"})

    @router.post("/api/account/invitations/{account_ref}/join")
    async def join(account_ref: str, request: Request, principal: Principal = signed_in) -> JSONResponse:
        me = person(request, principal)
        if me is None:
            return nobody(request, principal)
        if not _PERSON_ID.fullmatch(account_ref):
            return _not_found()
        reg, client_id = registry(), principal.client_id
        async with registry().writes:   # the one write lock (hosts/identity_registry.py)
            now = kernel.clock()
            async with unit(principal) as uow:
                offers = await account_members.invitations_for(uow, client_id=client_id, email=me.email, now=now)
                own_team = await account_members.team_of(uow, client_id=client_id, account=me.account, now=now)
            offer = next((row for row in offers if team_ref(row.account) == account_ref), None)
            if offer is None:
                return _not_found()
            if own_team:
                return refusal(409, "has_team", "Your own account has a team: remove its people and invitations first.")
            if golive is not None and getattr(golive, "configured", False) and \
                    await asyncio.to_thread(golive._live_others, principal, None) > 0:
                return refusal(409, "live_agents", "Stop your own live agents first: they wait while you are in a team.")
            async with unit(principal) as uow:
                busy = await own_work(uow, principal)
            if busy:   # while a member, the own principal is off the list: its tasks and schedules would fail (review, finding 5)
                return refusal(409, "own_work", "Pause your own tasks and schedules first: they cannot run while you are in a team.")
            try:
                reg.check_join(offer.account, me.email, offer.role)
            except RegistryRefused as refused:
                return _not_found() if refused.code in ("team_off", "no_owner") else refusal(
                    409, "not_invitable", "This invitation cannot be accepted with this address.")
            try:
                async with unit(principal) as uow:
                    joined = await account_members.accept(uow, client_id=client_id, account=offer.account, email=me.email, now=now)
            except MembershipRefused:
                return refusal(409, "elsewhere", "You are in another team: leave it first.")
            if joined is None:
                return _not_found()
            if not await _hold(kernel, reg, joined):   # after the commit; a refusal now undoes the row
                return refusal(409, "not_invitable", "This invitation cannot be accepted with this address.")
        logger.info("team: joined by a click, account=%s role=%s", offer.account, joined.role)
        return JSONResponse({"role": joined.role, "team_owner_email": owner_email(offer.account)}, headers={"Cache-Control": "no-store"})

    # --- the team's agents ---------------------------------------------------------------------------------------------------

    @router.get("/api/team/agents")
    async def agents(request: Request, principal: Principal = on_team) -> JSONResponse:
        if person(request, principal) is None:
            return nobody(request, principal)
        from agentogami.hosts.agent_home import _display_name
        found: list[dict[str, str]] = []
        if products is not None and golive is not None and getattr(golive, "configured", False):
            for owner in registry().owners_of(principal.tenant_id):
                mine = owner.allowed.principal
                for row in await asyncio.to_thread(products.list, mine):
                    wid = row["workspace_id"]
                    state = await asyncio.to_thread(golive.state_of, wid)
                    if state is None or state.audience != "internal" or state.kind != "serve" or state.serving is None:
                        continue
                    name = await asyncio.to_thread(_display_name, products, mine, wid)
                    found.append({"workspace_id": wid, "name": name})
        return JSONResponse({"agents": found}, headers={"Cache-Control": "no-store"})

    return router
