"""The ONE live list of the people who may sign in with Google (the review's drift guard, finding 1).

Two readers must always agree on who a person is: the API's `Authenticator` (who may sign in, with what principal) and the
kernel's authority (`CurrentIdentity`: dispatch admission, approvals, memory, skills, triggers, tasks, credentials, recovery,
`hosts/wiring.py`). They are given THE SAME `IdentityRegistry` object, so a person the admin invites, removes or makes an admin
from the panel is known to both at once, with no restart. This host is ONE process in v1: the registry is process memory,
loaded at start from the deploy file's `identity.google.allow` and the `google_invites` rows, and updated in-process after each
committed write (`hosts/admin_people.py`). A second process would not see the change until it restarts; running several hosts on
one database needs a shared signal first (an open item, recorded in the handoff).

- A **file** person (`source: deployment`) comes from `identity.google.allow`: read-only here, and the file wins over a panel
  invite of the same email.
- A **panel** person (`source: panel`) comes from a `google_invites` row. Their account is `invite_account(email)`, a
  deterministic id made from the email (`u-` and the first 16 hex characters of its sha256), never the email itself: so the
  email is not in budget keys, run rows or logs, and the same email always gets the same account and workspaces back. Their
  principal is `principal_for` with `identity.google.invite_grant` (built by `auth.identity_of`, as every other entry is).
- The **customer journey** (Issue #112): a panel person whose deployment grant lets them build (`workspace.build` is in `invite_grant`)
  also holds `CUSTOMER_JOURNEY_SCOPES`, because a sign-up or invited person must be able to finish their own agent and the grant in
  the deploy file (owner, `al-farhad-agents-result`) stays as it is. It is a product rule of this module, in code, not a setting.
  The spec's `client` role is still the ceiling (`scopes_for`), `client_staff` stays the grant's (false for customers), and
  the set is exactly `workspace.notes` (the designer's notes) and `workspace.evaluate` (the self-test of their own build): never
  `tasks.write`, `tools.execute` or a staff capability, which unlock tools a customer does not need (I4). `credentials.write`
  (connecting their own API, MCP server or database) is not in it either: it is the operator's choice, so it stands in the deploy
  file's `invite_grant` (the shipped files grant it), and an operator who leaves it out keeps connections closed.
- An **admin** (either source) also has the operator identity (`auth.operator_identity_of`) the authenticator gives on
  `/api/admin/*` only. It is registered here so the authority knows it too.

- A **shadowed** panel row is a `google_invites` row for an email the deploy file also names. The file wins, so the row grants nothing
  now, but it is kept and LISTED (`shadowed()`, the People page marks it) and logged once at start (the account, never the email):
  if the file entry is later removed to revoke the person, the old row would otherwise come back, with its admin flag, at the next
  restart. The admin can delete it from the page.
- **Precedence** is one rule for the API and the kernel's authority (the review of the admin batch, finding 1): the token table
  first (`Authenticator._identities`), then this registry. At start the registry refuses (`GoogleRefused`) an admin whose operator
  key `(client_id, client_id, user)` is also the key of a token or another allow entry with a different grant, and `check_add`
  refuses an invite whose principal meets a token's, so no key ever has two answers.
- A person's **id** is `person_id(email)`: the first 16 hex characters of the sha256 of the ASCII lowercase email, for every source.
  The admin routes address a person by it (`/api/admin/people/{id}`), so an email is never in a URL, an access log or a 401 log line.

- A **member** (only with `AGENTOGAMI_TEAM_INVITES=1`) comes from a live accepted `account_members` row: the person signs in
  as `(client, <team account>, invite_account(email))` with `TEAM_MEMBER_SCOPES` (none), role `client`, never client staff, never
  an admin or the operator (members get less than customers). Precedence, one rule for both readers: the deploy file's
  person, then a panel admin, then an accepted membership, then the person's own panel row. While a member, the own panel row is
  kept but hidden: its principal key is NOT on the list, so the person's own schedules and triggers fail closed, and it returns
  when they leave. A membership counts only while its account has a live **owner**: a file person of that account, or the panel
  person whose own account it is and who holds no membership row themselves (non-recursive, so two people cannot make each other
  owners), so the admin removing an owner removes their members at once. A row whose member key would meet a token's or another
  person's is ignored (never two answers for one key). A pending invitation grants nothing here: the sign-in hook and the Join
  route accept it in the database first, then `join` it (slice 4).
- A **builder** (also only with team invites on) comes from a live accepted `account_members` row whose `role` is `builder`
  (migration 0067): a colleague who builds with the owner. They sign in with their own Google account and their own session, and
  are given **exactly the account owner's `_Allowed`**: the same principal and the same `CurrentIdentity` (one key never has two
  answers, so a staff owner's builder is staff too), never an operator identity (`operator` is `None` also when the owner is an
  admin). What a builder may not do is refused at the host by the role (`hosts/team_roles.py`, read by `Authenticator.authenticate`
  from the same `_Allowed`). Nothing is added to the identities (the key is the owner's) and nothing to the member keys (the member
  gate does not stop a builder); the builder's own panel principal is off the list while they build, as a member's. A builder needs
  exactly ONE owner key: an account whose live owners sign in as more than one principal has no builders (`several_owners`; a row
  that meets that later is inert and logged once by account). Unlike members, the deployment's own account (the client id) may have
  builders, so a self-hoster whose owner keeps the shared token's account and grant can invite colleagues to the agents built with
  it; that account has no members (`builders_only`). The kernel's records name the account; the person is in the host's log only.

The registry is a read-only `Mapping[email, _Allowed]`, which is what `GoogleSignIn` reads on every request; it keeps one
immutable snapshot and swaps it whole on a change, so a reader never sees half of one.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from agentogami.contracts import PolicySpec, Scope
from agentogami.hosts.auth import GoogleRefused, identity_of, operator_identity_of
from agentogami.hosts.google_signin import NAME_CHARS, _Allowed
from agentogami.kernel.compose import GoogleAllowSpec, GoogleSpec, IdentitySpec, TokenSpec
from agentogami.kernel.policy.account_members import ROLES, Membership, list_memberships
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.policy.google_invites import Invite, list_invites

__all__ = ["CUSTOMER_JOURNEY_SCOPES", "TEAM_INVITES_VAR", "TEAM_MEMBER_SCOPES", "IdentityRegistry", "Member", "RegistryRefused",
           "Role", "customer_scopes", "invite_account", "open_registry", "person_id", "team_invites_on"]

ACCOUNT_PREFIX = "u-"
# Issue #112, code-defined, never a deploy setting: what a person who may build also needs to finish their own workspace's agent.
CUSTOMER_JOURNEY_SCOPES = ("workspace.notes", "workspace.evaluate")
# code-defined, never a deploy setting: a member's own grant. The team door and the served agent carry the team chat's scopes
#, so a member's principal needs none (NET-NEW, docs/REFERENCE-PARAMETERS.md "Team invites").
TEAM_MEMBER_SCOPES: tuple[str, ...] = ()
TEAM_MEMBER_ROLES = ("client",)
TEAM_INVITES_VAR = "AGENTOGAMI_TEAM_INVITES"   # exactly "1" turns team invites on; unset, no membership is read
ACCOUNT_HEX_CHARS = 16   # NET-NEW (docs/REFERENCE-PARAMETERS.md, "Admin panel"): 64 bits of the sha256; a collision is checked
logger = logging.getLogger(__name__)
Role = Literal["owner", "builder", "member"]


def person_id(email: str) -> str:
    """The opaque id of a person on the People page, for every source: the first 16 hex characters of the sha256 of the ASCII
    lowercase email. It is what the admin routes take in the path, so an address never appears in a URL."""
    return hashlib.sha256(email.encode("ascii")).hexdigest()[:ACCOUNT_HEX_CHARS]


def invite_account(email: str) -> str:
    """The account (and user) id of a person invited from the panel: `u-` and the person's id (`person_id`). Deterministic (the
    same email is always the same account, so a person removed and invited again gets their workspaces back), and not the email."""
    return ACCOUNT_PREFIX + person_id(email)


def team_invites_on() -> bool:
    """Whether `AGENTOGAMI_TEAM_INVITES` is exactly "1": the start-up read, the routes and the sign-in hook ask this."""
    return os.environ.get(TEAM_INVITES_VAR, "").strip() == "1"


def customer_scopes(granted: Iterable[str]) -> tuple[str, ...]:
    """The scopes a panel person holds: the deployment's `invite_grant`, plus `CUSTOMER_JOURNEY_SCOPES` when the grant lets them
    build (`workspace.build`); a read-only grant stays read-only. Issue #112: the fixed set a customer needs for their own agent."""
    scopes = tuple(granted)
    return tuple(dict.fromkeys((*scopes, *CUSTOMER_JOURNEY_SCOPES))) if "workspace.build" in scopes else scopes


class RegistryRefused(ValueError):
    """A change the registry refuses; `code` is one of `exists`, `invites_off`, `not_found`, and for a membership `team_off`,
    `file_person`, `admin`, `self`, `no_owner`, `role` (not a role a row gives), `qa_outsider` (`IdentityRegistry._qa_may_join`),
    and for a builder `several_owners`; a member of the deployment's own account is `builders_only`."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Member:
    """One person on the list. `invited_by` and `invited_at` are `None` for a person the deploy file names.

    `account` and `user` are the person's OWN record (their own account, kept while they are a member elsewhere); `allowed` is what
    they sign in as now. `role` is `member` for a person in another account (`team` is that account, `allowed` its member
    principal), `builder` for a colleague in another account (`team` is that account, `allowed` its owner's exactly) and `owner` for
    everyone else; `source` is `team` for a member or builder with no own panel row."""

    id: str
    email: str
    account: str
    user: str
    admin: bool
    source: Literal["deployment", "panel", "team"]
    invited_by: str | None
    invited_at: datetime | None
    allowed: _Allowed
    role: Role = field(kw_only=True)   # required: a missing role never means owner
    team: str | None = None


@dataclass(frozen=True)
class _Snapshot:
    members: Mapping[str, Member]
    by_id: Mapping[str, Member]
    identities: Mapping[tuple[str, str, str], CurrentIdentity]
    member_keys: frozenset[tuple[str, str, str]] = frozenset()
    teams: frozenset[str] = frozenset()   # The accounts with at least one counted member or builder now


def _key(identity: CurrentIdentity) -> tuple[str, str, str]:
    principal = identity.principal
    return (principal.client_id, principal.tenant_id, principal.subject_id)


class IdentityRegistry(Mapping[str, _Allowed]):
    """The people who may sign in with Google (the module docstring), as a read-only mapping of email to what the entry grants."""

    def __init__(self, spec: GoogleSpec, *, client_id: str, policy: PolicySpec, tokens: Iterable[TokenSpec] = (),
                 team: bool = False, production: bool = False) -> None:
        self._client_id = client_id
        # identity.google.qa_people's addresses: on a production deployment (`production`) never an admin (`qa_admin_refused`)
        self._qa = frozenset(entry.email for entry in spec.qa_people)
        self._production = production
        self._team = team   # Team invites on (`open_registry` reads AGENTOGAMI_TEAM_INVITES); off, no membership is held
        self._policy = policy
        self._grant = spec.invite_grant
        self._file = tuple(self._file_member(entry) for entry in spec.allow)
        # The token table's identities by key: they take precedence over the registry in `Authenticator.current`, so a panel
        # invite must never meet one, and an admin's operator identity must never be a different answer for a token's key.
        self._tokens = {_key(identity): identity
                        for identity in (identity_of(token, client_id=client_id, policy=policy) for token in tokens)}
        self._refuse_clashes(spec)
        self._panel: dict[str, Member] = {}
        self._shadowed: dict[str, Invite] = {}
        self._joined: dict[str, Membership] = {}   # Live accepted memberships by email (counted only by `_snapshot`'s rule)
        self._names: dict[str, str] = {}   # the Google name last seen at a sign-in, by email; memory only, never stored
        self._inert: set[str] = set()   # the accounts whose builder rows were logged as inert (once each)
        self._inert_qa: set[str] = set()   # the accounts whose QA rows were logged as inert (once each)
        # The ONE lock of every write that changes who someone is (review of #288, finding 1): the admin's People writes, open sign-up,
        # the team routes and the sign-in hook each hold it from the database unit's start to the registry's change, so their rows and
        # this registry change in one order (this host is one process).
        self.writes = asyncio.Lock()
        self._state = self._snapshot()

    # --- building ---------------------------------------------------------------------------------------------------

    def _refuse_clashes(self, spec: GoogleSpec) -> None:
        """`GoogleRefused` when one key `(client_id, tenant, subject)` would have two different answers: an admin's operator
        identity (account = the client id, the person's user) against a token's or another allow entry's identity with a
        different grant. Equal identities are fine (the same person written twice)."""
        seen: dict[tuple[str, str, str], tuple[str, CurrentIdentity]] = {
            key: (f"identity.tokens[{key[1]}/{key[2]}]", identity) for key, identity in self._tokens.items()}
        for index, (entry, member) in enumerate(zip(spec.allow, self._file)):
            where = f"identity.google.allow[{index}] ({entry.account}/{entry.user})"
            for label, identity in ((where, member.allowed.identity), (where + " admin", member.allowed.operator)):
                if identity is None:
                    continue
                prior = seen.setdefault(_key(identity), (label, identity))
                if prior[1] != identity:
                    raise GoogleRefused(
                        label, f"would be the same person as {prior[0]} ({_key(identity)[1]}/{_key(identity)[2]}) with another "
                        "grant: an admin acts in the deployment's own account, so give the admin a user id that no token or "
                        "other entry uses, or give them the same grant")

    def _file_member(self, entry: GoogleAllowSpec) -> Member:
        current = identity_of(entry, client_id=self._client_id, policy=self._policy)
        operator = operator_identity_of(entry.user, client_id=self._client_id, policy=self._policy) if entry.admin else None
        return Member(person_id(entry.email), entry.email, entry.account, entry.user, entry.admin, "deployment", None, None,
                      _Allowed(current.principal, current, operator, role="owner"), role="owner")

    def _panel_member(self, invite: Invite) -> Member:
        grant = self._grant
        if grant is None:
            raise RegistryRefused("invites_off")
        account = invite_account(invite.email)
        # A QA address on production holds no operator power, whatever its row says: the write paths refuse the admin flag
        # (`qa_admin_refused`), and this read covers a row from before the address was a QA one, or a restored database
        qa = self.qa_admin_refused(invite.email)
        admin = invite.admin and not qa
        if qa and (invite.admin or grant.client_staff):
            logger.warning("identity: the People row of account %s is a qa_people address on a production deployment: its %s "
                           "grants nothing", account, "admin flag" if invite.admin else "client staff")
        entry = GoogleAllowSpec(email=invite.email, account=account, user=account, scopes=customer_scopes(grant.scopes), roles=grant.roles,
                                client_staff=grant.client_staff and not qa)
        current = identity_of(entry, client_id=self._client_id, policy=self._policy)
        operator = operator_identity_of(account, client_id=self._client_id, policy=self._policy) if admin else None
        return Member(person_id(invite.email), invite.email, account, account, admin, "panel", invite.invited_by,
                      invite.invited_at, _Allowed(current.principal, current, operator, role="owner"), role="owner")

    def _qa_may_join(self, account: str, email: str) -> bool:
        """Whether `email` may join `account`: any address may, but a QA address only an account whose owners are all QA addresses
        (deploy-file entries or People-page people). A QA secret signs in without Google, and a builder acts as the account's owner
        exactly (their principal, client staff and any operator scope): an invitation from any other account, a deploy-file
        customer's or the operator's included, must never take one in (review of the QA sign-in, fix 1 and A1)."""
        if email not in self._qa:
            return True
        owners = [member.email for member in self._file if member.account == account] + [
            member.email for member in self._panel.values() if member.account == account and member.email not in self._joined]
        return bool(owners) and all(owner in self._qa for owner in owners)

    def _team_member(self, membership: Membership, own: Member | None) -> Member:
        """The member `membership` makes: `(client, <team account>, invite_account(email))`, no scopes, never staff or an
        admin, built by `identity_of` as every other entry is. `own` is the person's own panel row, kept for the People page."""
        user = invite_account(membership.email)
        entry = GoogleAllowSpec(email=membership.email, account=membership.account, user=user, scopes=TEAM_MEMBER_SCOPES,
                                roles=TEAM_MEMBER_ROLES, client_staff=False)
        current = identity_of(entry, client_id=self._client_id, policy=self._policy)
        return Member(person_id(membership.email), membership.email, user if own is None else own.account,
                      user if own is None else own.user, False, "team" if own is None else own.source, membership.invited_by,
                      membership.invited_at, _Allowed(current.principal, current, None, role="member"), role="member",
                      team=membership.account)

    def _team_builder(self, membership: Membership, own: Member | None, owner: Member) -> Member:
        """The builder `membership` makes: exactly `owner`'s principal and identity, never an operator identity. `own` is the
        person's own panel row, kept for the People page."""
        user = invite_account(membership.email)
        return Member(person_id(membership.email), membership.email, user if own is None else own.account,
                      user if own is None else own.user, False, "team" if own is None else own.source, membership.invited_by,
                      membership.invited_at, _Allowed(owner.allowed.principal, owner.allowed.identity, None, role="builder"),
                      role="builder", team=membership.account)

    def _owners(self, *, builders: bool = False) -> set[str]:
        """The accounts with a live owner: a file person's account, or a panel person's own account when that person holds no
        membership row. Non-recursive on purpose: two people can never make each other owners. The deployment's own account counts
        only for builders (`builders=True`): it never has members."""
        owners = {member.account for member in self._file} | {
            member.account for member in self._panel.values() if member.email not in self._joined}
        return owners if builders else owners - {self._client_id}

    def _owner_keys(self, account: str) -> dict[tuple[str, str, str], Member]:
        """The principal keys the account's live owners sign in as (a builder needs exactly one), each with one owner holding it."""
        found: dict[tuple[str, str, str], Member] = {}
        for member in (*self._file, *(m for m in self._panel.values() if m.email not in self._joined)):
            if member.allowed.principal.tenant_id == account:
                found.setdefault(_key(member.allowed.identity), member)
        return found

    def _snapshot(self) -> _Snapshot:
        members: dict[str, Member] = {}
        identities: dict[tuple[str, str, str], CurrentIdentity] = {}
        for member in (*self._file, *self._panel.values()):
            members[member.email] = member
            for identity in (member.allowed.identity, member.allowed.operator):
                if identity is not None:
                    identities.setdefault(_key(identity), identity)
        member_keys: set[tuple[str, str, str]] = set()
        teams: set[str] = set()
        if self._team and self._joined:
            file_emails = {member.email for member in self._file}
            owners, builder_owners = self._owners(), self._owners(builders=True)
            for email, membership in self._joined.items():
                own = self._panel.get(email)
                builder = membership.role == "builder"
                if email in file_emails or (own is not None and own.admin) or \
                        membership.account not in (builder_owners if builder else owners):
                    continue   # the file and an admin win; an account without a live owner has no members or builders
                if not self._qa_may_join(membership.account, email):
                    if membership.account not in self._inert_qa:
                        self._inert_qa.add(membership.account)
                        logger.warning("team: a qa_people address's row in account %s counts for nothing: a QA address joins only "
                                       "an account owned by another QA address", membership.account)
                    continue
                if builder:
                    keys = self._owner_keys(membership.account)
                    if len(keys) != 1:   # several owner keys: no single identity to act as (checked at join; later, inert)
                        if membership.account not in self._inert:
                            self._inert.add(membership.account)
                            logger.warning("team: a builder of account %s is inert: the account's owners sign in as more than one "
                                           "principal, so a builder has no one identity to act as", membership.account)
                        continue
                    member = self._team_builder(membership, own, next(iter(keys.values())))
                else:
                    member = self._team_member(membership, own)
                    member_key = _key(member.allowed.identity)
                    if member_key in self._tokens or member_key in identities:
                        continue   # never two answers for one key (checked at join; a row from before is ignored here)
                    identities[member_key] = member.allowed.identity
                    member_keys.add(member_key)
                if own is not None:
                    identities.pop(_key(own.allowed.identity), None)   # while in a team, the own principal is off the list
                members[email] = member
                teams.add(membership.account)
        return _Snapshot(members, {member.id: member for member in members.values()}, identities, frozenset(member_keys),
                         frozenset(teams))

    def _swap(self) -> None:
        self._state = self._snapshot()   # one assignment: a reader holds the old snapshot or the new one, never a mix

    # --- the mapping GoogleSignIn reads ----------------------------------------------------------------------------

    def __getitem__(self, email: str) -> _Allowed:
        return self._state.members[email].allowed

    def __iter__(self) -> Iterator[str]:
        return iter(self._state.members)

    def __len__(self) -> int:
        return len(self._state.members)

    def __repr__(self) -> str:
        return f"IdentityRegistry({len(self)} people, invites {'on' if self.invites_enabled else 'off'})"

    # --- the authority's view ---------------------------------------------------------------------------------------

    def current(self, client_id: str, tenant_id: str, subject_id: str) -> CurrentIdentity | None:
        """The `CurrentIdentity` of a person (or an admin's operator identity) on the list now, else `None`."""
        return self._state.identities.get((client_id, tenant_id, subject_id))

    # --- the panel's view -------------------------------------------------------------------------------------------

    @property
    def invites_enabled(self) -> bool:
        return self._grant is not None

    def member(self, email: str) -> Member | None:
        return self._state.members.get(email)

    def email_of(self, client_id: str, tenant_id: str, subject_id: str) -> str | None:
        """The one email this exact person signs in with, or `None` (phase 2: a copy offer's recipient and sender are matched against this, never a
        field a browser sent). Two entries for one key is `None`: the answer must be certain to count. A builder acts as the owner's
        key but is not that person: builders are not counted, so an account with builders keeps its owner's one email."""
        if client_id != self._client_id:
            return None
        found = [member.email for member in self._state.members.values() if member.role != "builder"
                 and (member.allowed.principal.tenant_id, member.allowed.principal.subject_id) == (tenant_id, subject_id)]
        return found[0] if len(found) == 1 else None

    def member_by_id(self, person: str) -> Member | None:
        return self._state.by_id.get(person)

    def shadowed(self) -> list[Invite]:
        """Panel rows for people the deploy file also names: they grant nothing (the file wins) but are kept and listed."""
        return list(self._shadowed.values())

    def shadowed_by_id(self, person: str) -> Invite | None:
        return next((row for row in self._shadowed.values() if person_id(row.email) == person), None)

    def drop_shadowed(self, email: str) -> None:
        self._shadowed.pop(email, None)

    def people(self) -> list[Member]:
        """The file's people in file order, then the panel's, oldest invite first."""
        return list(self._state.members.values())

    def name_of(self, email: str) -> str | None:
        return self._names.get(email)

    def note_name(self, email: str, name: str) -> None:
        """Remember the name Google gave at a sign-in, for the People page (memory only; bounded by the list's size)."""
        if email in self._state.members:
            self._names[email] = name[:NAME_CHARS]

    # --- changes (called after the database write COMMITTED; `hosts/admin_people.py`) ---------------------------------

    def load(self, invites: Iterable[Invite], memberships: Iterable[Membership] = ()) -> None:
        """Replace the panel's people with `invites` and the live memberships with `memberships` (the start-up read). A row for an
        email the file names is skipped: the file wins. With invites off (no `invite_grant`), the rows are not loaded: those people
        cannot sign in. With team invites off, no membership is held."""
        panel: dict[str, Member] = {}
        shadowed: dict[str, Invite] = {}
        taken = {member.email for member in self._file}
        if self._grant is not None:
            for invite in sorted(invites, key=lambda item: (item.invited_at, item.email)):
                if invite.email in taken:
                    shadowed[invite.email] = invite
                    # the account, never the email (the log is read by more people than the list)
                    logger.warning("google invites: the panel row of account %s is shadowed by the deploy file's entry for the "
                                   "same person; it grants nothing now and comes back if that entry is removed: delete it on "
                                   "the People page if the person should not return", invite_account(invite.email))
                else:
                    panel[invite.email] = self._panel_member(invite)
        self._panel = panel
        self._shadowed = shadowed
        self._joined = {row.email: row for row in memberships if row.accepted} if self._team else {}
        self._swap()

    def qa_admin_refused(self, email: str) -> bool:
        """Whether `email` is a QA address on a production deployment, which is never an admin (`QaPersonSpec`)."""
        return self._production and email in self._qa

    def check_add(self, invite: Invite) -> Member:
        """The member `invite` would make, or `RegistryRefused` (`invites_off`, or `exists` for an email already on the list
        or an account that meets another person's principal). Changes nothing: the admin route asks it BEFORE the database
        write, then `add`s after the commit."""
        if self._grant is None:
            raise RegistryRefused("invites_off")
        if invite.email in self._state.members:
            raise RegistryRefused("exists")
        if invite.admin and self.qa_admin_refused(invite.email):
            raise RegistryRefused("qa_admin")
        member = self._panel_member(invite)
        taken = {**self._state.identities, **self._tokens}   # the token table too: it answers first for its keys
        if _key(member.allowed.identity) in taken or (
                member.allowed.operator is not None and _key(member.allowed.operator) in taken):
            raise RegistryRefused("exists")   # the derived account meets another person's principal (2**-64): refuse
        return member

    def add(self, invite: Invite) -> Member:
        member = self.check_add(invite)
        self._panel[invite.email] = member
        self._shadowed.pop(invite.email, None)
        self._swap()
        return member

    def set_admin(self, email: str, admin: bool) -> Member:
        current = self._panel.get(email)
        if current is None:
            raise RegistryRefused("not_found")
        if admin and self.qa_admin_refused(email):
            raise RegistryRefused("qa_admin")
        member = self._panel_member(Invite(email, current.account, admin, current.invited_by or "", current.invited_at))
        self._panel[email] = member
        self._swap()
        return member

    def remove(self, email: str) -> None:
        if self._panel.pop(email, None) is None:
            raise RegistryRefused("not_found")
        self._names.pop(email, None)
        self._swap()

    # --- teams (called after the `account_members` write COMMITTED, by the team routes) ---------------------------------

    @property
    def team_enabled(self) -> bool:
        return self._team

    def is_member(self, principal) -> bool:
        """Whether `principal` is a member's (the member gate in `Authenticator.authenticate` asks this on every request)."""
        return (principal.client_id, principal.tenant_id, principal.subject_id) in self._state.member_keys

    def team_members(self, account: str) -> list[Member]:
        """The live members and builders of `account` now, oldest Join first (whose sessions end when the account's owner goes)."""
        return [member for member in self._state.members.values() if member.role in ("member", "builder") and member.team == account]

    def has_team(self, account: str) -> bool:
        """Whether `account` has a counted member or builder now (the host logs every write in such an account with the person)."""
        return account in self._state.teams

    def joined_in(self, account: str) -> list[str]:
        """The emails whose held membership row is `account`'s, counted now or not (an admin flag, a clash or an absent owner makes
        one inert): a removal drops each, so none comes back to life later."""
        return sorted(email for email, row in self._joined.items() if row.account == account)

    def owners_of(self, account: str) -> list[Member]:
        """The live owners of `account` now: the people who sign in as that account and are not members elsewhere; empty for
        an account without one (its members then count for nothing)."""
        if account not in self._owners(builders=True):
            return []
        return [member for member in self._state.members.values()
                if member.role == "owner" and member.allowed.principal.tenant_id == account]

    def roles_for(self, account: str) -> list[str]:
        """The roles `account` can give now, in `ROLES` order: `member` unless it is the deployment's own account, `builder` when
        its live owners sign in as exactly one principal. Empty for an account without a live owner, or with team invites off."""
        if not self._team or account not in self._owners(builders=True):
            return []
        return [role for role in ROLES if (role == "member" and account != self._client_id)
                or (role == "builder" and len(self._owner_keys(account)) == 1)]

    def check_join(self, account: str, email: str, role: str = "member") -> Member:
        """The member or builder (`role`) `email` would be in `account`, or `RegistryRefused`: `team_off`; `role` (not a role a row
        gives); `file_person` and `admin` (never in a team); `self` (the account's own owner); `qa_outsider` (`_qa_may_join`); `no_owner` (an account without a live
        owner); for a member `builders_only` (the deployment's own account) and `exists` (the member key meets a token's or another
        person's); for a builder `several_owners` (no one owner identity). A builder's key is the owner's by design, so it is not
        tested. Changes nothing: a route asks it BEFORE the database write, then `join`s after the commit."""
        if not self._team:
            raise RegistryRefused("team_off")
        if role not in ROLES:
            raise RegistryRefused("role")
        if any(member.email == email for member in self._file):
            raise RegistryRefused("file_person")
        own = self._panel.get(email)
        if own is not None and own.admin:
            raise RegistryRefused("admin")
        if invite_account(email) == account:
            raise RegistryRefused("self")
        if not self._qa_may_join(account, email):
            raise RegistryRefused("qa_outsider")
        probe = Membership(client_id=self._client_id, account=account, email=email, member=invite_account(email), invited_by="",
                           invited_at=datetime.min, expires_at=datetime.max, accepted_at=datetime.min, removed_at=None,
                           removed_by=None, revision=1, role=role)
        if role == "builder":
            if account not in self._owners(builders=True):
                raise RegistryRefused("no_owner")
            keys = self._owner_keys(account)
            if len(keys) != 1:
                raise RegistryRefused("several_owners")
            return self._team_builder(probe, own, next(iter(keys.values())))
        if account == self._client_id and account in self._owners(builders=True):
            raise RegistryRefused("builders_only")
        if account not in self._owners():
            raise RegistryRefused("no_owner")
        member = self._team_member(probe, own)
        if _key(member.allowed.identity) in self._tokens or _key(member.allowed.identity) in self._state.identities:
            raise RegistryRefused("exists")
        return member

    def join(self, membership: Membership) -> Member:
        """Hold `membership` (the person's Join, committed); the person is the account's member or builder (the row's role) from
        their next request."""
        self.check_join(membership.account, membership.email, membership.role)
        self._joined[membership.email] = membership
        self._swap()
        member = self._state.members.get(membership.email)
        if member is None or member.role != membership.role or member.team != membership.account:   # not reachable after check_join
            self._joined.pop(membership.email, None)
            self._swap()
            raise RegistryRefused("exists")
        return member

    def set_role(self, membership: Membership) -> Member:
        """Replace the held row of `membership.email` with `membership` (the owner's role change, committed); the person has the
        new role from their next request. `not_found` when no row is held for that person in that account; a role the registry
        cannot give now (`several_owners`, a member key that meets another's) is refused and the held row stays."""
        held = self._joined.get(membership.email)
        if held is None or held.account != membership.account:
            raise RegistryRefused("not_found")
        if membership.role == "builder":
            self.check_join(membership.account, membership.email, "builder")
        self._joined[membership.email] = membership
        self._swap()
        member = self._state.members.get(membership.email)
        if member is None or member.role != membership.role or member.team != membership.account:
            self._joined[membership.email] = held
            self._swap()
            raise RegistryRefused("exists")
        return member

    def leave(self, email: str) -> None:
        """Drop the person's membership (the owner's removal or their own leave, committed): their own record, if any, returns."""
        if self._joined.pop(email, None) is None:
            raise RegistryRefused("not_found")
        self._swap()


async def open_registry(units, identity: IdentitySpec, *, client_id: str, policy: PolicySpec,
                        production: bool = False) -> IdentityRegistry | None:
    """The host's registry, or `None` without `identity.google`: the deploy file's people, (with `invite_grant`) the panel's people
    read from `google_invites`, and (with AGENTOGAMI_TEAM_INVITES=1) the live memberships read from `account_members`, once,
    here, at start. `units` is the host's unit-of-work factory."""
    if identity.google is None:
        return None
    registry = IdentityRegistry(identity.google, client_id=client_id, policy=policy, tokens=identity.tokens, team=team_invites_on(),
                                production=production)
    if registry.invites_enabled or registry.team_enabled:
        async with units(Scope.system(client_id)) as uow:
            invites = await list_invites(uow, client_id) if registry.invites_enabled else []
            memberships = await list_memberships(uow, client_id) if registry.team_enabled else []   # Only when switched on
        registry.load(invites, memberships)
    return registry
