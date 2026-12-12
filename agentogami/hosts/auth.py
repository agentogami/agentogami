"""The host's authenticator: a bearer token to a `Principal` (work item 02.42; runtime-hosts.md section 4 "Auth" and
section 5 row 02.42; P-DP1).

v1's identity is a token table in the deploy file, `identity.tokens`: each entry is a token's secret
reference, the account and the user it names (`tenant_id` and `subject_id`, through `policy.principal_for`), the
scopes the deployment grants it and the roles it names (narrowed by the spec's roles), and its kind. The
identity provider is design section 16's open question; `identity.oidc_issuer` and `identity.audience` are refused
until then.

- `Authenticator.resolve` reads each token's value once, at start, through the host's `SecretResolver`, and keeps
  only its sha256 digest beside the entry's `Principal`. No value is held after that, and none is logged or shown
  (the `repr` is a count). A token under 16 characters or a placeholder (Hermes `has_usable_secret`: `changeme`,
  `your_..._here`, `sk-xxxx...`, x's only), or one value under two entries, refuses the start
  (`TokenRefused`, a `SettingsError`: one line and exit 2), naming the entries by account and user. A table with no
  entry starts, with one warning: every request is then 401.
- `authenticate` reads a request's `Authorization: Bearer <token>` header, digests the token, and compares that
  digest with every entry's through `hmac.compare_digest`, a match or not, so the time taken does not say which
  entry, if any, came close (Hermes `_check_auth`, over a table). A missing header, another scheme, an empty token
  and an unknown token are the same `Unauthorized`; the host answers each with the same 401.
- `?access_token=` is the events route's (02.43: a browser's `EventSource` cannot set a header). It is read only
  when the route passes `allow_query_token=True`. On any other route its presence alone is `Unauthorized`, so a
  token in a URL is never accepted where a header is the rule.

- The agent appliance (Docker feature step 3) adds its owner's access record (`hosts/owner_access.py`, only with
  `AGENTOGAMI_OWNER_ACCESS`): with no `Authorization` header, the owner's session cookie; a bearer the table does not hold,
  one of the owner's `ak_` keys. The table is always consulted first, and the query-token rule above holds for both.

- Studio's "Continue with Google" (`hosts/google_signin.py`, only with `identity.google`): with no `Authorization`
  header, after the owner's cookie, a valid Google session cookie authenticates as its allow entry's `Principal`, built by
  `principal_for` exactly as a token's; each entry's `CurrentIdentity` is registered, so reviewer authority and
  `client_staff` work for a person signed in with Google as for the same person's token. The table stays first. With
  neither the client id nor the client secret set (unset or empty: the self-hosting compose file's default) Google sign-in
  is off, as without `identity.google`, and the start logs one line (`GOOGLE_OFF`); a start is refused (`GoogleRefused`)
  for one of the two without the other, for a placeholder or short client id or secret, and for a person under the
  self-test's actor prefix; the deploy schema refuses the rest (an email twice, a grant that differs from the same person's token).
  Since the Google people are an `IdentityRegistry` (`hosts/identity_registry.py`: the file's allow entries and the admin
  panel's invites), shared with the kernel's authority; `current` reads it live, so a person the panel removes is unknown to
  both at once. `authenticate(..., admin=True)` (only `/api/admin` routes, through `api.admin_bearer`) gives a Google admin the
  deployment's operator principal (`operator_identity_of`) instead of their own; a token is never changed by it.

- Team roles (`hosts/team_roles.py`): a Google session's person has a role, read with the principal from one snapshot of the list
  (`GoogleSignIn.who`). A member reaches only the routes that pass `team=True` (`MemberRefused`, 403 `member`); a builder, who
  holds the account owner's principal, reaches only the routes `team_roles.builder_may` lists (`OwnerOnly`, 403 `owner_only`);
  every other role value is refused too (fail closed). A token, a developer key, the platform's gateway and the appliance owner are
  not a Google session and count as the owner. Every write of a Google session in an account with a team is logged with the
  person's id and the route template (`team: request ...`), and every refusal with the same (`team: owner-only route refused ...`):
  the kernel's records name the account, so this log is v1's record of which person did it. Never an email.

- The developer gateway (`hosts/developer_gateway.py`, only with `AGENTOGAMI_DEVELOPER_GATEWAY_SHA256` on a customer agent): a
  request that carries the platform's `X-Agentogami-Gateway` header is judged by the gateway alone, before the token table: a verified
  assertion for one of the four calls the platform forwards is the principal `developer-key:<key_id>` (the public visitor's grant,
  no roles, never staff); anything else is `Unauthorized`. The same source's `identity` is chained into `dynamic`, which the kernel's
  authority reads too, so `current` answers the same for a key in both places.

A rotated token needs a restart in v1: the table is read once, when the host starts. To rotate one, give its secret
the new value and restart the host; the old value stops working then.

Free of FastAPI and Starlette: `authenticate` takes anything with `headers` and `query_params` mappings (a
Starlette `Request` has both), so the events route (02.43) calls it the same way the JSON routes do.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol
from types import MappingProxyType

from agentogami.contracts import PolicySpec, Principal, Secret, SecretErrorKind, SecretRef, SecretResolver, SecretUnavailable
from agentogami.hosts.settings import SettingsError
from agentogami.kernel.compose import GoogleAllowSpec, GoogleSpec, IdentitySpec, TokenSpec
from agentogami.kernel.policy import principal_for
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.policy.consume import SELF_TEST_ACTOR_PREFIX

if TYPE_CHECKING:
    import httpx

    from agentogami.hosts.google_signin import GoogleSignIn
    from agentogami.hosts.identity_registry import IdentityRegistry
    from agentogami.hosts.developer_gateway import DeveloperGateway
    from agentogami.hosts.owner_access import OwnerAccess
    from agentogami.hosts.wiring import Kernel

__all__ = ["DEVELOPER_SUBJECT_PREFIX", "MIN_TOKEN_CHARS", "QUERY_TOKEN", "STREAM_RECHECK_S", "Authenticator", "GoogleRefused",
           "MemberRefused", "OwnerOnly", "SessionPerson", "TokenRefused", "Unauthorized", "still_signed_in", "token_is_operator",
           "authenticator_for", "authority_for", "identity_of", "operator_identity_of", "token_identities"]

logger = logging.getLogger(__name__)

# Hermes refuses to start on a key shorter than this (gateway/platforms/api_server.py:_api_key_passes_startup_guard,
# L4467, `has_usable_secret(..., min_length=16)`): a guessable token is anyone's.
MIN_TOKEN_CHARS = 16
# A QA secret (identity.google.qa_people) signs in as a person with no second factor: longer than a token, and not a pattern
# (PROPOSED, docs/REFERENCE-PARAMETERS.md "QA sign-in"; review of the QA sign-in, fix 6)
QA_SECRET_MIN_CHARS = 32
QA_SECRET_MIN_DISTINCT = 8
QUERY_TOKEN = "access_token"  # the events route's query parameter (runtime-hosts.md "Auth"; 02.43)
DEVELOPER_SUBJECT_PREFIX = "developer-key:"  # The subjects of developer keys (hosts/developer_gateway.py); no token or person has one


# Ported from hermes-agent@0a374d167 hermes_cli/auth.py:has_usable_secret (L284-318, with `_PLACEHOLDER_SECRET_VALUES`,
# `_PLACEHOLDER_KEY_PREFIXES` and `_is_placeholder_shape`), verbatim; `Authenticator.resolve` calls it as Hermes's API
# server's start-up guard does (gateway/platforms/api_server.py L4467, `min_length=16`).

# ── Secret validation ───────────────────────────────────────────────────────────────────────────────

_PLACEHOLDER_SECRET_VALUES = {
    "*", "**", "***", "changeme", "your_api_key", "your_api_key_here", "your-api-key",
    "placeholder", "example", "dummy", "null", "none"}


# The two placeholder shapes this repo ships itself, in ``.env.example`` (four providers) and in
# the quickstart / MCP / skill references (``ghp_xxx``, ``hf_xxx``, ``sk-xxxxxxxx``). Both are
# copied verbatim by users, so both must read as "not configured" rather than as a credential.
_PLACEHOLDER_KEY_PREFIXES = ("sk-", "ghp_", "hf_")


def _is_placeholder_shape(value: str) -> bool:
    """True for the placeholder shapes shipped in .env.example and the docs."""
    lowered = value.lower()
    if lowered.startswith("your_") and lowered.endswith("_here"):
        return True
    for prefix in _PLACEHOLDER_KEY_PREFIXES:
        if lowered.startswith(prefix):
            tail = lowered[len(prefix):]
            if tail and all(c == "x" for c in tail):
                return True
    stripped = lowered.replace(" ", "").replace("-", "").replace("_", "")
    return bool(stripped) and all(c == "x" for c in stripped)


GOOGLE_OFF = "Google sign-in is off: no Google client id and secret are set; the access token is the only sign-in"


async def _set(secrets: SecretResolver, ref: SecretRef) -> bool:
    """Whether `ref` holds a value: False when the resolver says it is not set or empty, or it is only white space."""
    try:
        return bool((await secrets.resolve(ref)).reveal().strip())
    except SecretUnavailable as unavailable:
        if unavailable.kind in (SecretErrorKind.NOT_CONFIGURED, SecretErrorKind.EMPTY_VALUE):
            return False
        raise


def has_usable_secret(value: Any, *, min_length: int = 4) -> bool:
    """Return True when a configured secret looks usable, not empty/placeholder."""
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    return (len(cleaned) >= min_length
            and cleaned.lower() not in _PLACEHOLDER_SECRET_VALUES
            and not _is_placeholder_shape(cleaned))


def strong_qa_secret(value: str) -> bool:
    """Whether `value` may be a QA secret: usable (`has_usable_secret`), at least `QA_SECRET_MIN_CHARS` characters, at least
    `QA_SECRET_MIN_DISTINCT` different characters, and not one piece repeated (`passwordpassword`, `1234567890` four times).
    `openssl rand -hex 32` passes; a name or a word typed to fill the length does not."""
    return (has_usable_secret(value, min_length=QA_SECRET_MIN_CHARS) and len(set(value)) >= QA_SECRET_MIN_DISTINCT
            and value not in (value + value)[1:-1])


class Unauthorized(Exception):
    """No usable bearer token, or one the table does not hold. The message says which, for the host's log; it never
    holds the token, and the caller's answer is the same 401 either way."""


class MemberRefused(Unauthorized):
    """A team member (a person invited into another account) on a route that does not admit members. A kind of
    `Unauthorized`, so every caller that refuses an `Unauthorized` refuses it too; `api.bearer` answers it 403 `{"code": "member"}`,
    never 401 (Studio would send the person to sign in, in a loop)."""


class OwnerOnly(Unauthorized):
    """A team builder on a route that only the account's owner may use (`hosts/team_roles.py`: every route a builder is not
    listed for). A kind of `Unauthorized`, so every caller that refuses an `Unauthorized` refuses it too; `api.bearer` answers it
    403 `{"code": "owner_only"}`, never 401."""


class OperatorOnly(OwnerOnly):
    """`OwnerOnly` on an operator route (`/api/admin`, the routes that pass `admin=True`): the account's owner cannot use it either,
    so `api.bearer` answers it with the same 403 and code, and a sentence that says operator access is required."""


@dataclass(frozen=True)
class SessionPerson:
    """The person behind a request's Google session: their email (never logged), their role in the account they act in, and that
    account. `Authenticator.authenticate` leaves it on `request.state.team_person` for the route (`None` for every other source)."""

    email: str
    role: str
    account: str

    @property
    def id(self) -> str:
        from agentogami.hosts.identity_registry import person_id
        return person_id(self.email)


_UNSAFE = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_ROLES = frozenset({"owner", "builder", "member"})   # the roles a Google entry may carry (identity_registry.Role); any other is refused


class TokenRefused(SettingsError):
    """The token table cannot start: a token too short or a placeholder, or one value under two entries. `variable`
    names the entry (`identity.tokens[<account>/<user>].token`), never its value."""


class GoogleRefused(TokenRefused):
    """`identity.google` cannot start: a client id or secret that is a placeholder or too short, or a person under the
    self-test's actor prefix. `variable` names the field (`identity.google.client_secret`), never its value."""


class _Request(Protocol):
    @property
    def headers(self) -> Mapping[str, str]: ...

    @property
    def query_params(self) -> Mapping[str, str]: ...


def identity_of(entry: TokenSpec | GoogleAllowSpec, *, client_id: str, policy: PolicySpec) -> CurrentIdentity:
    """The `CurrentIdentity` of one identity entry of the deploy file, a token's or a Google allow entry's: `principal_for`
    on the entry's account, user, scopes, roles and kind (the spec's `policy` roles as the ceiling), its roles, and its
    `client_staff`. The ONE place that builds it, for `Authenticator.resolve` and for the kernel's authority
    (`hosts/wiring.py`), so the two cannot drift (review of the merged batch, finding 1)."""
    principal = principal_for(client_id, entry.account, entry.user, granted=entry.scopes, roles=entry.roles, spec=policy,
                              kind=entry.kind)
    return CurrentIdentity(principal, frozenset(entry.roles), entry.client_staff)


def operator_identity_of(user: str, *, client_id: str, policy: PolicySpec) -> CurrentIdentity:
    """The operator identity an admin acts as on `/api/admin/*` only: `principal_for` on the deployment's own
    account (`account == client_id`, 's tenancy rule for the caps), the person's `user`, the `operator` scope and role (the
    spec's `policy` roles still the ceiling), never client staff. The ONE place that builds it: the registry's admins and
    `IdentityRegistry` calls it, so the API and the kernel's authority cannot drift."""
    principal = principal_for(client_id, client_id, user, granted=("operator",), roles=("operator",), spec=policy)
    return CurrentIdentity(principal, frozenset({"operator"}), False)


def token_identities(identity: IdentitySpec, *, client_id: str, policy: PolicySpec) -> list[CurrentIdentity]:
    """The token table's identities, as `identity_of` builds them (the API's `Authenticator.resolve` builds each token's the same
    way). With `identity.google` the Google people are NOT in this list: they are the live `IdentityRegistry`, and BOTH the API's
    authenticator and the kernel's authority read it through `Authenticator.current`, so there is one source and one precedence
    (a token first, then the registry; the review of the admin batch, finding 1)."""
    return [identity_of(token, client_id=client_id, policy=policy) for token in identity.tokens]


def authority_for(identity: IdentitySpec, *, client_id: str, policy: PolicySpec, registry: IdentityRegistry | None,
                  dynamic: Callable[[str, str, str], CurrentIdentity | None] | None = None,
                  owner: OwnerAccess | None = None) -> Authenticator:
    """The kernel's authority (dispatch admission, approvals, memory, skills, triggers, tasks, credentials, recovery): the same
    `Authenticator.current` the API uses, over the token table and the SAME registry object the API's authenticator was given,
    and on the appliance the SAME owner record (`owner`). `hosts/wiring.py` builds it here, and the drift tests build it here,
    so they test the code that serves."""
    return Authenticator((), identities=token_identities(identity, client_id=client_id, policy=policy), dynamic=dynamic,
                         registry=registry, owner=owner)


def _entry(token: TokenSpec) -> str:
    return f"identity.tokens[{token.account}/{token.user}]"


class Authenticator:
    """The token table, resolved: the sha256 digest of each token beside the `Principal` it names (the module
    docstring). Build it with `resolve` (or `authenticator_for`, from a kernel)."""

    def __init__(self, entries: Sequence[tuple[bytes, Principal]], *, identities: Sequence[CurrentIdentity] = (),
                 dynamic: Callable[[str, str, str], CurrentIdentity | None] | None = None,
                 owner: OwnerAccess | None = None, google: GoogleSignIn | None = None,
                 registry: IdentityRegistry | None = None, gateway: DeveloperGateway | None = None) -> None:
        self._entries = tuple(entries)
        # The platform's developer-key assertion (hosts/developer_gateway.py), before every other source
        self.gateway = gateway
        # The live list of the people who sign in with Google (the deploy file's and the panel's), the ONE identity
        # source: the API's authenticator and the kernel's authority are both given the same object (`hosts/wiring.py`).
        self.registry = registry
        # Studio's invite-only Google sign-in (hosts/google_signin.py), after the owner's cookie.
        self.google = google
        # Docker feature step 3: the appliance owner's sessions and API keys (hosts/owner_access.py), after the table.
        self.owner = owner
        # 05.53: a derived, stateless source of customer identities (the public widget's visitors); never staff.
        self._dynamic = dynamic
        self._identities = MappingProxyType({
            (item.principal.client_id, item.principal.tenant_id, item.principal.subject_id): item
            for item in identities
        })

    async def current(self, client_id: str, tenant_id: str, subject_id: str) -> CurrentIdentity | None:
        """The token table's immutable deployment record (revocation/rotation takes a restart), else the Google
        people's live record (`IdentityRegistry`).

        Direct construction with digests alone supplies no reviewer authority.
        """
        found = self._identities.get((client_id, tenant_id, subject_id))
        if found is None and self.registry is not None:
            found = self.registry.current(client_id, tenant_id, subject_id)   # Live, a removed person is gone at once
        if found is None and self.owner is not None:
            found = self.owner.current(client_id, tenant_id, subject_id)
        if found is None and self._dynamic is not None:
            found = self._dynamic(client_id, tenant_id, subject_id)
            if found is not None and found.client_staff:
                return None  # a derived identity is never client staff
        return found

    def __repr__(self) -> str:
        return f"Authenticator({len(self._entries)} tokens{', google' if self.google is not None else ''})"

    @classmethod
    async def resolve(
        cls,
        tokens: Sequence[TokenSpec],
        *,
        secrets: SecretResolver | None,
        client_id: str,
        policy: PolicySpec,
        google: GoogleSpec | None = None,
        google_transport: httpx.AsyncBaseTransport | None = None,
        google_clock: Callable[[], float] | None = None,
        registry: IdentityRegistry | None = None,
        dynamic: Callable[[str, str, str], CurrentIdentity | None] | None = None,
        gateway: DeveloperGateway | None = None,
        environment: str | None = None,
    ) -> Authenticator:
        """Resolve each token of `tokens` once and keep its digest and its `Principal` (`principal_for`: the
        deployment's `client_id`, the entry's account, user, scopes, roles and kind, the spec's `policy` roles as the
        ceiling). Raises `TokenRefused` for a token under `MIN_TOKEN_CHARS` characters or a placeholder
        (`has_usable_secret`), for one value under two entries, and for a table with no resolver to read it; the
        resolver's `SecretUnavailable` for a reference that does not resolve. `google` is the deploy file's
        `identity.google`, `google_transport` the token endpoint's transport and
        `google_clock` the sign-in's clock (a test's). `registry` is the host's live list of Google people, shared with
        the kernel's authority; absent, one is made from `google` (the deploy file's entries, no panel invites)."""
        entries: list[tuple[bytes, Principal]] = []
        identities: list[CurrentIdentity] = []
        seen: dict[bytes, str] = {}
        for token in tokens:
            where = _entry(token)
            if token.user.startswith(DEVELOPER_SUBJECT_PREFIX):
                raise TokenRefused(f"{where}.user", f"starts with `{DEVELOPER_SUBJECT_PREFIX}`, which the platform keeps for developer "
                                   "keys: give this person another user id")
            if token.user.startswith(SELF_TEST_ACTOR_PREFIX):
                # WR1 review (A1): the actor a self-test's decision records. A person under that id would have every
                # approval accepted at the card and refused when the call runs, with no reason shown.
                raise TokenRefused(
                    f"{where}.user",
                    f"starts with `{SELF_TEST_ACTOR_PREFIX}`, which the platform keeps for the build's self-test: give "
                    "this person another user id",
                )
            if secrets is None:
                raise TokenRefused(
                    f"{where}.token", "is a secret reference, but this process was started without a secret resolver"
                )
            value = (await secrets.resolve(token.token)).reveal().strip()
            if not has_usable_secret(value, min_length=MIN_TOKEN_CHARS):  # Hermes's start-up guard, its words
                raise TokenRefused(
                    f"{where}.token",
                    f"is a placeholder or too short (<{MIN_TOKEN_CHARS} chars): give it a long random value (for "
                    "example `openssl rand -hex 32`)",
                )
            digest = hashlib.sha256(value.encode("utf-8")).digest()
            if digest in seen:
                raise TokenRefused(
                    f"{where}.token", f"has the value of {seen[digest]}.token: give each entry a token of its own"
                )
            seen[digest] = where
            current = identity_of(token, client_id=client_id, policy=policy)
            entries.append((digest, current.principal))
            identities.append(current)
        signin = None
        if google is not None and secrets is not None and not await cls._google_client_given(google, secrets):
            # The self-hosting compose file's default install: identity.google is in the deploy file, no Google client is
            # set. Off, as on a host without identity.google: no Google route, the token is the only sign-in.
            logger.warning(GOOGLE_OFF)
            google = None
        if google is not None:
            from agentogami.hosts.identity_registry import IdentityRegistry

            registry = registry if registry is not None else IdentityRegistry(google, client_id=client_id, policy=policy,
                                                                              tokens=tokens)
            signin = await cls._google(google, secrets=secrets, client_id=client_id, policy=policy,
                                       transport=google_transport, clock=google_clock, registry=registry,
                                       taken={digest: where for digest, where in seen.items()}, environment=environment)
        else:
            registry = None
        if not entries and signin is None:
            logger.warning("identity.tokens is empty: every API request will be refused (401)")
        return cls(entries, identities=identities, google=signin, registry=registry, dynamic=dynamic, gateway=gateway)

    @staticmethod
    async def _google_client_given(spec: GoogleSpec, secrets: SecretResolver) -> bool:
        """Whether the deployment gives a Google client: True when both the client id and the client secret are set, False
        when neither is (unset or empty), and `GoogleRefused` for one without the other. Only "not set" counts as absent: any
        other failure of the resolver (a vault out of reach) is raised as it is, never read as "Google is off"."""
        given = {}
        for field, ref in (("client_id", spec.client_id), ("client_secret", spec.client_secret)):
            given[field] = await _set(secrets, ref)
        if given["client_id"] == given["client_secret"]:
            return given["client_id"]
        missing, other = ("client_id", "client_secret") if not given["client_id"] else ("client_secret", "client_id")
        raise GoogleRefused(f"identity.google.{missing}",
                            f"is not set while identity.google.{other} is: set both from the Google Cloud console, or neither "
                            "to sign in with the access token only")

    @staticmethod
    async def _google(spec: GoogleSpec, *, secrets: SecretResolver | None, client_id: str, policy: PolicySpec,
                      transport: httpx.AsyncBaseTransport | None, clock: Callable[[], float] | None,
                      registry: IdentityRegistry, taken: Mapping[bytes, str] | None = None,
                      environment: str | None = None) -> GoogleSignIn:
        """`identity.google` resolved: the client id and secret read once, each allow entry's `Principal` built
        by `principal_for` as a token's is."""
        from agentogami.hosts.google_signin import GoogleSignIn

        where = "identity.google"
        if secrets is None:
            raise GoogleRefused(f"{where}.client_secret",
                                "is a secret reference, but this process was started without a secret resolver")
        values = {}
        for field, ref in (("client_id", spec.client_id), ("client_secret", spec.client_secret)):
            value = (await secrets.resolve(ref)).reveal().strip()
            if not has_usable_secret(value, min_length=MIN_TOKEN_CHARS):
                raise GoogleRefused(
                    f"{where}.{field}",
                    f"is a placeholder or too short (<{MIN_TOKEN_CHARS} chars): copy it from the Google Cloud console")
            values[field] = value
        for index, entry in enumerate(spec.allow):
            if entry.user.startswith(DEVELOPER_SUBJECT_PREFIX):
                raise GoogleRefused(f"{where}.allow[{index}] ({entry.account}/{entry.user}).user",
                                    f"starts with `{DEVELOPER_SUBJECT_PREFIX}`, which the platform keeps for developer keys: give "
                                    "this person another user id")
            if entry.user.startswith(SELF_TEST_ACTOR_PREFIX):
                raise GoogleRefused(
                    f"{where}.allow[{index}] ({entry.account}/{entry.user}).user",
                    f"starts with `{SELF_TEST_ACTOR_PREFIX}`, which the platform keeps for the build's self-test: give "
                    "this person another user id")
        if not len(registry) and spec.invite_grant is None:
            logger.warning("identity.google.allow is empty: nobody can sign in with Google")
        # identity.google.qa_people: each secret read once, held as its sha256 only; never a value in an error or the log
        used = {**(taken or {}), hashlib.sha256(values["client_secret"].encode("utf-8")).digest(): f"{where}.client_secret"}
        qa: dict[str, str] = {}
        for index, entry in enumerate(spec.qa_people):
            label = f"{where}.qa_people[{index}].token"
            value = (await secrets.resolve(entry.token)).reveal().strip()
            digest = hashlib.sha256(value.encode("utf-8")).digest()
            if digest in used:
                raise GoogleRefused(label, f"has the value of {used[digest]}: give each QA address a secret of its own")
            if not strong_qa_secret(value):
                raise GoogleRefused(label, f"is too weak: a QA secret is at least {QA_SECRET_MIN_CHARS} characters with at least "
                                           f"{QA_SECRET_MIN_DISTINCT} different ones and no repeated piece; give it a random value "
                                           "(for example `openssl rand -hex 32`)")
            used[digest] = label
            qa[digest.hex()] = entry.email
        if qa:
            logger.warning("identity.google.qa_people is on (environment %s): %d QA address(es) can sign in with the operator's "
                           "secret at POST /api/auth/qa (automated checks of team roles); leave it out of a deployment that does not "
                           "need it", environment or "unknown", len(qa))
        return GoogleSignIn(client_id=values["client_id"], client_secret=Secret(values["client_secret"]),
                            public_origin=spec.public_origin, allow=registry, transport=transport,
                            **({} if clock is None else {"clock": clock}), qa=qa)

    def authenticate(self, request: _Request, *, allow_query_token: bool = False, admin: bool = False, team: bool = False) -> Principal:
        """The `Principal` of the request's bearer token, or `Unauthorized` (the module docstring). Only the events
        route passes `allow_query_token=True`; there a header still comes first. Only a route under `/api/admin`
        (`api.admin_bearer`) passes `admin=True`: a person signed in with Google whose entry is an admin is then
        the deployment's operator principal; a token, the owner's cookie and every other route are unchanged.

        deny by default: a team member's principal (a person invited into another account, `IdentityRegistry.is_member`) is
        `MemberRefused` unless the route passes `team=True` (`api.bearer(..., team=True)`, only the allow-listed team routes). The
        check is here, after every source, so no caller of this method can get a member's principal by forgetting a rule."""
        found, person = self._authenticate(request, allow_query_token=allow_query_token, admin=admin)
        if not team and ((self.registry is not None and self.registry.is_member(found))
                         or (person is not None and person.role == "member")):
            raise MemberRefused("a team member on a route that does not admit members")
        if person is not None and person.role != "owner" and not (person.role == "member" and team):
            from agentogami.hosts.team_roles import builder_may, route_of
            if person.role != "builder" or not builder_may(request):   # fail closed: an unknown role is refused too
                where = route_of(request)
                logger.warning("team: owner-only route refused account=%s person=%s role=%s %s %s", person.account, person.id,
                               person.role, *(where or (getattr(request, "method", "?"), "<unknown route>")))
                raise (OperatorOnly if admin else OwnerOnly)("a team builder on a route only the account's owner may use")
        if person is not None:
            state = getattr(request, "state", None)
            if state is not None:
                state.team_person = person
            if getattr(request, "method", None) in _UNSAFE and (
                    person.role != "owner" or (self.registry is not None and self.registry.has_team(person.account))):
                from agentogami.hosts.team_roles import route_of
                where = route_of(request)
                logger.info("team: request account=%s person=%s role=%s %s %s", person.account, person.id, person.role,
                            *(where or (request.method, "<unknown route>")))
        return found

    def _authenticate(self, request: _Request, *, allow_query_token: bool,
                      admin: bool) -> tuple[Principal, SessionPerson | None]:
        query_token = request.query_params.get(QUERY_TOKEN)
        if query_token is not None and not allow_query_token:
            raise Unauthorized("a token on the query string, which only the events route reads")
        # Ported from hermes-agent@0a374d167 gateway/platforms/api_server.py:_check_auth (L1586-1607: the
        # `Bearer ` prefix, the token stripped, a bytes compare so a non-ASCII token is a 401 and not a 500), with
        # changes: a table of digests instead of one key, every entry compared (no early exit), and the query
        # token of the events route.
        if self.gateway is not None and self.gateway.present(request):
            return self.gateway.authenticate(request), None  # Judged by the gateway alone; a forged assertion never falls through
        header = request.headers.get("authorization", "")
        if header.startswith("Bearer "):
            token = header[7:].strip()
        elif allow_query_token and not header:
            token = (query_token or "").strip()
        else:
            token = ""
        if not token:
            owner = self.owner.authenticate(request) if self.owner is not None and not header else None
            if owner is not None:
                return owner, None  # the appliance owner's session cookie
            who = self.google.who(request, admin=admin) if self.google is not None and not header else None
            if who is not None:   # a person signed in with Google: the allow entry's principal, and their role from the same entry
                principal, allowed, email = who
                role = getattr(allowed, "role", None)
                if role not in _ROLES:   # fail closed: an entry without a role, or with one this host does not know, is no one
                    logger.warning("team: a Google sign-in whose entry has no known role was refused")
                    raise Unauthorized("a Google entry without a known role")
                return principal, SessionPerson(email, role, allowed.principal.tenant_id)
            raise Unauthorized("no bearer token")
        presented = hashlib.sha256(token.encode("utf-8", "surrogatepass")).digest()
        found: Principal | None = None
        for digest, principal in self._entries:
            if hmac.compare_digest(presented, digest):
                found = principal
        if found is None and self.owner is not None:
            found = self.owner.authenticate(request)  # one of the appliance owner's API keys
        if found is None:
            raise Unauthorized("a token the table does not hold")
        return found, None


# A stream re-checks its viewer at most this often (the workspace events' heartbeat, `workspace_events.HEARTBEAT_S`): an open stream
# of a person removed, demoted or signed out ends within one interval (PROPOSED, docs/REFERENCE-PARAMETERS.md "Team invites").
STREAM_RECHECK_S = 15.0


def token_is_operator(authenticator: Any, request: Any) -> bool | None:
    """Whether the request's bearer token is an operator's, by the rule of the admin reads (`OPERATOR_SCOPE`, `admin_routes`): what
    `GET /api/auth/session` tells Studio, so Studio asks no admin route for a token that is not an operator's. The caller's own fact,
    nothing about anyone else. None with no bearer token, with no authenticator, or with a token the host refuses (Studio then asks
    as before, and the admin route answers as before: a non-operator still gets its 404)."""
    if authenticator is None or not request.headers.get("authorization", "").startswith("Bearer "):
        return None
    from agentogami.kernel.runtime.inspection import OPERATOR_SCOPE

    try:
        principal = authenticator.authenticate(request, admin=True)
    except (MemberRefused, OwnerOnly):
        return False
    except Unauthorized:
        return None
    return OPERATOR_SCOPE in principal.scopes


def still_signed_in(authenticator: Any, request: Any, principal: Principal, **kwargs: Any) -> bool:
    """Whether `request` still authenticates as `principal` (an open stream asks at each heartbeat): `False` once the person's
    session ended, their role no longer admits the route, or they now sign in as someone else. Takes what the route's `bearer`
    passed (`allow_query_token`, `team`)."""
    try:
        return authenticator.authenticate(request, **kwargs) == principal
    except Unauthorized:
        return False


async def authenticator_for(kernel: Kernel) -> Authenticator:
    """The authenticator of the deployment `kernel` serves: its deploy file's `identity.tokens`, read through the
    host's secret resolver, for the host's client and the spec's policy."""
    authenticator = await Authenticator.resolve(
        kernel.client.deploy.identity.tokens,
        secrets=kernel.host.secrets,
        client_id=kernel.host.settings.client_id,
        policy=kernel.spec.policy,
        google=kernel.client.deploy.identity.google,
        registry=kernel.identity,   # The same live list the kernel's authority reads
        dynamic=kernel.dynamic_identity,   # And the same derived source (the widget's visitors, a developer key), chained once
        gateway=kernel.developer_gateway,
        environment=kernel.client.deploy.environment,   # named in the QA sign-in's start-up warning
    )
    if os.environ.get("AGENTOGAMI_GOOGLE_OPEN_SIGNUP", "").strip() == "1" and authenticator.google is not None \
            and authenticator.google.registry is not None:   # The module loads only where it is switched on
        from agentogami.hosts.open_signup import open_signup_for
        authenticator.google.open_signup = open_signup_for(kernel, authenticator.google.registry)
    registry = authenticator.registry
    if registry is not None and registry.team_enabled and authenticator.google is not None:   # Signing in counts as joining
        from agentogami.hosts.team_routes import team_signin_for
        authenticator.google.team_signin = team_signin_for(kernel, registry)
    path = getattr(kernel.host.settings, "owner_access", None)
    shared = getattr(kernel, "_owner_access", None)
    if shared is not None:  # the record the kernel's authority reads (`hosts/wiring.py`): one owner for both
        authenticator.owner = shared
    elif path is not None:  # the agent appliance (Docker feature step 3)
        import asyncio

        from agentogami.hosts.owner_access import OwnerAccess
        from agentogami.hosts.settings import owner_identity_from_env
        authenticator.owner = await asyncio.to_thread(OwnerAccess.open, path, client_id=kernel.host.settings.client_id,
                                                      policy=kernel.spec.policy,
                                                      identity=owner_identity_from_env())
    return authenticator
