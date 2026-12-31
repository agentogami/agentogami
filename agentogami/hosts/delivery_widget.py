"""The public chat channel: the chat page and the embeddable widget (work item 05.53; T05.53b).

**Needs security review.** This is the one place where a stranger's browser becomes a `Principal`. The pieces, in the
order a request meets them:

1. `POST /widget/v1/session {public_key, user_id?, ts?, hmac?}` with the browser's `Origin`. The origin must be in the
   widget's `allowed_origins` (compared whole; no `Origin` is a refusal: a browser always sends one on a cross-origin
   call, so a request without one is not the widget). The public key names the widget and is not a secret.
2. A visitor is anonymous (`widget-visitor:<random>`) unless the page carries a signed identity: the client's *server*
   computes `HMAC-SHA256(identity_secret, "agentogami-widget-identity-v1" LF public_key LF ts LF user_id)` (hex) and
   puts `user_id`, `ts` and the digest on the page. Here the digest is recomputed and compared in constant time, the
   `ts` must be within `identity_max_age_s`, and the key is part of the signed text, so one widget's signature does not
   open another's. A signed id becomes the subject `widget-user:<user_id>`. A digest that does not verify is a 401, not
   a quiet downgrade to anonymous: the page is wrong and should say so.
3. **Only the id is an identity.** The session body forbids every other field (`extra="forbid"`): an email, a name or a
   role a page claims is a 422 and is read by nothing. What a tool such as `my_orders` may touch is decided from the
   subject server-side (`verified_customer_id`), never from a field the browser sent. A valid signature for user A
   sent together with the email of user B therefore carries B's email nowhere (the reference signed `user_id` only and
   let an unsigned email reach the shop lookup; the release.md note on 05.53).
4. The answer is a short-lived token (`wst1.<claims>.<signature>`, HMAC-SHA256 under `session_secret`): the subject,
   the public key, the origin and the expiry. Later calls carry it as a bearer token. A token whose key or signature
   or expiry is wrong, or whose origin differs from the request's `Origin` when one is sent, is the same 401.
5. A visitor's run is admitted with the origin `unclassified`, never `authenticated_human` (that label means a person this
   host authenticated; it would open session grants and task starts to a stranger).
6. The `Principal` is built here from the token's subject and the widget's `account`, `scopes` and `roles` through
   `principal_for` (the spec's roles still narrow); the operator scope is refused by the config. The subject
   belongs to no table of the deploy file, so the principal has no reviewer or staff authority (`widget_identity`
   returns a `CurrentIdentity` with `client_staff=False` and the widget's roles only): an approval is staff's alone.

What it does not do: it does not rate-limit (see `hosts/delivery_limits.py`: a sliding window per client address on session,
messages and completions), and it cannot stop a person who holds a valid signed blob from
replaying it inside `identity_max_age_s` (the blob is in the page the user is signed in to; keep the age short).

The routes below return only what a customer may see: the answer text, a coarse state (`working`, `waiting`, `done`,
`failed`), the sources of a finished answer (`citations`: a title and a link, never a passage; hosts/run_citations.py)
and, while it works, its progress steps: one word from a closed set (`search`, `read`, `web`, `work`) per tool
the run calls, picked from the tool's name, and whether that step `started` or is `done`. Never the tool's name, its
arguments, its result or its preview.

The model's text is streamed under a rule (which refines ): text it writes before a tool call is its own working
note (a live test showed "Let me search…" in English to a Persian visitor), and no stream can tell that text from the answer
until the model has finished. So `AnswerFilter` holds each response's text until it reaches a hold (`ANSWER_HOLD_CHARS` for the
page and the widget, which can withdraw text; `OPENAI_HOLD_CHARS` for `/v1`, which cannot) and only then lets it flow. A tool
call, an approval request or a lost delta that follows throws the held text away; text already sent is withdrawn with one
`retract`. A short note therefore never leaves, and an answer that fits under the hold is the saved result, read when the run
ends. A typed agent's answer is held whole (`answer_hold`). The page's frames are `answer {text}`, `retract {}` and
`source {title}` beside `activity` and `refresh`. Tool arguments, usage, approvals and internal events never leave through
this channel.
"""

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import secrets as _secrets
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agentogami.contracts import LimitReason, Principal, PrincipalKind, RunStatus, StateUnavailable, TERMINAL_RUN_STATUSES
from agentogami.hosts.delivery import DeliveryConfig, WidgetConfig, normalize_origin, readable_title
from agentogami.hosts.developer_gateway import GATEWAY_HEADER, SUBJECT_PREFIX as DEVELOPER_SUBJECT_PREFIX
from agentogami.hosts.run_citations import MAX_CITATIONS, citations_of, is_in_view, run_citations
from agentogami.hosts.run_refusal import (REFUSAL_MARK, UNAVAILABLE, close_unconfirmed, content_filter_refusal, shown_failure_reason,
                                          unconfirmed_answer, waiting_answer)
from agentogami.hosts.widget_uploads import VISITOR_FILES_PER_MESSAGE
from agentogami.kernel.compose.questions import QuestionAnswer
from agentogami.kernel.context.identity import claims_gateway_identity
from agentogami.kernel.policy import principal_for, scope_of
from agentogami.kernel.policy.authority import CurrentIdentity

__all__ = [
    "ANSWER_HOLD_CHARS", "AnswerFilter", "EVALUATION_WORLD_CUSTOMER", "WHOLE_ANSWER", "answer_hold", "answer_text", "question_text", "MAX_INPUT_CHARS", "OPENAI_HOLD_CHARS", "SPOKEN_PIECE_CHARS", "spoken_end", "SESSION_PREFIX", "VISITOR_PREFIX", "USER_PREFIX", "WidgetGate", "sign_identity",
    "MEMBER_HEADER", "PERSON_SCOPES", "SIGN_IN_NEEDED_MESSAGE", "TEAM_MEMBER_PREFIX", "member_subject", "asked_by_team", "bind_visitor", "website_visitor", "granted_scopes", "segment_binding", "verified_customer_id", "verify_identity", "widget_cors", "widget_identity", "widget_router",
]

logger = logging.getLogger(__name__)

SESSION_PREFIX = "wst1."
VISITOR_PREFIX = "widget-visitor:"
USER_PREFIX = "widget-user:"
# The Go live deployer's first chat. Its subject is an anonymous visitor's (every visitor rule holds), with
# a mark the session route never mints (it mints hex only); its conversation is named under CHECK_SESSION_PREFIX, not `widget:`, so
# Conversations, the numbers, the digest and the weekly card, which read only the public channels' sessions, never count it.
CHECK_SUBJECT = VISITOR_PREFIX + "golive-check."
CHECK_SESSION_PREFIX = "golive-check:"
CHECK_TTL_S = 600   # NET-NEW: the deployer's first chat waits at most SMOKE_WAIT_S (360 s) for its answer
# A team chat's member, named by the platform (`member_subject`) and checked here (`WidgetGate.team_member`)
TEAM_MEMBER_PREFIX = "team."
MEMBER_HEADER = "x-agentogami-member"
_MEMBER = re.compile(r"^team\.[0-9a-f]{24}$")
EVALUATION_WORLD_CUSTOMER = 17  # the customer of the 04.98 test world's demo fixture (hosts/test_world.py:demo_fixture)
# The made-up signed visitor a kept query bound to the visitor reads as, inside the evaluation world only
# (hosts/test_world.py:evaluation_arguments): the same invented customer, so it points at the demo fixture's own row.
EVALUATION_WORLD_VISITOR = EVALUATION_WORLD_CUSTOMER
MAX_INPUT_CHARS = 4000  # one customer message; a pasted document is not a chat message
IDENTITY_CONTEXT = "agentogami-widget-identity-v1"
SESSION_CONTEXT = b"agentogami-widget-session-v1\n"
CLOCK_SKEW_S = 300  # a signed `ts` this far ahead of the host's clock is still accepted
_USER_ID = re.compile(r"^[A-Za-z0-9._:@+-]{1,128}$")  # no newline: it is the last line of the signed text
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_CONVERSATION = re.compile(r"^[0-9a-f]{16,32}$")
_MIN_SECRET_CHARS = 32
_SSE_HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"}


# ---- the signed identity --------------------------------------------------------------------------------------------



# (L47) and verify (L52): HMAC-SHA256 under a secret shared with the site's server, compared in constant time, false for
# anything missing. Changes: the text signed is the widget's key, a timestamp and the id (not the id alone), so a
# signature opens one widget for a short while, not every widget of the secret's holder for ever.
def sign_identity(secret: str, public_key: str, user_id: str, ts: int) -> str:
    """What the client's server computes (the module docstring). `user_id` is 1 to 128 of `A-Za-z0-9._:@+-`."""
    if not _USER_ID.fullmatch(user_id):
        raise ValueError("a user id is 1 to 128 characters of A-Z a-z 0-9 . _ : @ + -")
    text = "\n".join((IDENTITY_CONTEXT, public_key, str(int(ts)), user_id)).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), text, hashlib.sha256).hexdigest()


def verify_identity(secret: str | None, public_key: str, user_id: str | None, ts: int | None, provided: str | None,
                    *, now: float, max_age_s: int) -> bool:
    """True only for a present, well-formed, fresh and matching signature. Every other case is False (no detail:
    the caller's answer is one 401)."""
    if not (secret and user_id and provided and type(ts) is int and _USER_ID.fullmatch(user_id)):
        return False
    if not _HEX64.fullmatch(provided) or ts < now - max_age_s or ts > now + CLOCK_SKEW_S:
        return False
    return hmac.compare_digest(sign_identity(secret, public_key, user_id, ts), provided)


def verified_customer_id(principal: Principal) -> int | None:
    """The shop's numeric customer id of a signed end user, or `None`. The id in `widget-user:<id>` was signed by the
    client's server; for a shop it is the shop's own customer id, so only a plain positive integer maps. This is the
    value a worker hands to the WooCommerce capability's admission seam (`_bind_verified_customer`) for the run: the
    capability never reads an email, a name or any other attribute a browser sent."""
    subject = principal.subject_id
    if principal.kind is not PrincipalKind.USER or not subject.startswith(USER_PREFIX):
        return None
    digits = subject[len(USER_PREFIX):]
    if not (digits.isascii() and digits.isdigit()) or digits.startswith("0") and digits != "0":
        return None
    value = int(digits)
    return value if value > 0 else None


_SIGNED_NUMBER = re.compile(r"0|[1-9][0-9]{0,18}")
# RF-27 / what the agent is told when a read tied to the visitor meets a visitor the platform has not verified (its one
# text lives beside the connector grammar, which the SQL kit and compose may import too).
from agentogami.connector_recipes import SIGN_IN_NEEDED_MESSAGE  # noqa: E402


def bind_visitor(name: str, kind: type, principal: Any, arguments: Mapping) -> tuple[dict | None, str | None]:
    """/ RF-27: `arguments` with `name` filled from the run's signed widget identity, the one rule for every
    read tied to the visitor (a kept query's `visitor`, a connector read's `visitor`). Only a `widget-user:<id>` USER
    principal is verified: the client's own server signed the id. Returns (arguments, None) or (None, the refusal):
    `parameters_refused` when the value arrives as an argument (the model never gives it), `sign_in_needed` for an
    anonymous visitor, staff, a service or any other subject, and for an `int` binding whose signed id is not a plain number.
    The value is the signed id itself, never a field a browser or the model sent."""
    if name in arguments:
        return None, "parameters_refused"
    subject = getattr(principal, "subject_id", "")
    if (getattr(principal, "kind", None) is not PrincipalKind.USER or not isinstance(subject, str)
            or not subject.startswith(USER_PREFIX) or len(subject) <= len(USER_PREFIX)
            or _MEMBER.fullmatch(subject[len(USER_PREFIX):])):   # a team chat's member: staff, never a customer's id
        return None, "sign_in_needed"
    signed: Any = subject[len(USER_PREFIX):]
    if kind is int:
        if not _SIGNED_NUMBER.fullmatch(signed):
            return None, "sign_in_needed"
        signed = int(signed)
    return {**arguments, name: signed}, None


# Per-person memory belongs to a signed-in person only. The widget's scopes are one list for every visitor, so the
# memory scopes are taken off an anonymous visitor's grant here, the one place both principal builders read, and the
# kernel then gives that visitor no memory tool at all (a run's tools are those whose scopes its principal holds, I4).
PERSON_SCOPES = frozenset({"memory.read", "memory.write"})


def website_visitor(principal: Any) -> bool:
    """Whether the run's person came through the public chat (signed in or not): not staff, and not a team chat's member."""
    subject = str(getattr(principal, "subject_id", ""))
    return subject.startswith((VISITOR_PREFIX, USER_PREFIX)) and not _MEMBER.fullmatch(subject.removeprefix(USER_PREFIX))


def asked_by_team(principal: Any, *, team_chat: bool = False) -> bool | None:
    """Whether the person of this run is of the client's own team (True) or of the public (False), by the door their verified principal
    came through; None for a run nobody asks (a schedule, a webhook). The public: a website visitor, signed in on the client's site or
    not, and a developer key. An id shaped as a team member's is one only on a team chat (`team_chat`: the served widget's `team`), where
    the platform names the members; anywhere else the client's website signed it. Everybody else signed in to the host itself."""
    if getattr(principal, "kind", None) is not PrincipalKind.USER:
        return None
    subject = str(principal.subject_id)
    if subject.startswith(USER_PREFIX):
        return team_chat and _MEMBER.fullmatch(subject.removeprefix(USER_PREFIX)) is not None
    return not subject.startswith((VISITOR_PREFIX, DEVELOPER_SUBJECT_PREFIX))


def member_subject(client_id: str, tenant_id: str, subject_id: str) -> str:
    """The opaque name a team chat knows a Studio person by, `team.<24 hex>` (the sha256 of their client, account and subject):
    the same person always the same member, another person or another account's person never; no raw identity reaches the agent."""
    digest = hashlib.sha256("\n".join((client_id, tenant_id, subject_id)).encode("utf-8")).hexdigest()
    return TEAM_MEMBER_PREFIX + digest[:24]


def granted_scopes(widget: WidgetConfig, subject_id: str) -> tuple[str, ...]:
    """The scopes the widget grants this subject: all of `widget.scopes` for a signed-in `widget-user:` id, and everything
    but the person-memory scopes for any other subject (an anonymous `widget-visitor:` id included: fail closed)."""
    if subject_id.startswith(USER_PREFIX):
        return widget.scopes
    return tuple(scope for scope in widget.scopes if scope not in PERSON_SCOPES)


def widget_identity(client_id: str, widget: WidgetConfig, spec_policy: Any, tenant_id: str, subject_id: str) -> CurrentIdentity | None:
    """The deployment record of a widget subject, derived from the config alone (no table, no state): customer
    authority only. `None` for a tenant or subject the widget does not mint. Never `client_staff`."""
    if tenant_id != widget.account or not (subject_id.startswith(VISITOR_PREFIX) or subject_id.startswith(USER_PREFIX)):
        return None
    principal = principal_for(client_id, widget.account, subject_id, granted=granted_scopes(widget, subject_id),
                              roles=widget.roles, spec=spec_policy, kind=PrincipalKind.USER)
    return CurrentIdentity(principal, frozenset(widget.roles), False)


def segment_binding(units: Any, woocommerce: Any, *, customer: int | None = None):
    """`bind(lease)`: an async context the worker enters around one segment of a run. For a run of a signed visitor
    (`widget-user:<shop customer id>`, a root run) it binds exactly `verified_customer_id(principal)` to the run's immutable
    identity in the WooCommerce capability for that segment, and retires it when the segment ends (completion, pause,
    cancellation or error); a resumed segment is bound again. Any other run (staff, an anonymous visitor, a child run, an id
    that is not a plain integer) is run with no customer: the customer tools answer `not_found`, except for a widget visitor
    who is not signed in (anonymous, or a signed id that is not a shop customer number), whose customer reads are offered and
    answer `sign_in_needed` before any request (`WooCommerceHost.sign_in_needed`, the kept queries' rule). A refused binding (the
    visitor's account is not the shop owner's) is logged and the run goes on unbound.

    `customer` is for an EVALUATION WORLD only (04.98, ladder): its target runs are made by the client's owner, not by a
    signed visitor, so a customer agent's customer tools (`my_orders`, `update_order_status`, ...) would never be offered and the
    pause case of an agent with a shop write could never produce its evidence. The world has one made-up customer
    (`EVALUATION_WORLD_CUSTOMER`, the demo fixture's own): every root run of the world is bound to it, against scratch data."""
    from contextlib import asynccontextmanager

    from agentogami.contracts import GuardViolation, RunIdentity

    @asynccontextmanager
    async def bind(lease):
        async with units(lease.scope) as uow:
            run = await uow.runs.get(lease.run_id)
        who = (customer if customer is not None else verified_customer_id(run.principal)) if run.parent_run_id is None else None
        if who is None:
            yield
            return
        identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id, run_id=run.run_id,
                               segment_id=lease.segment_id, root_run_id=run.root_run_id, parent_run_id=run.parent_run_id,
                               policy_revision=run.policy_revision, generation=lease.generation)
        try:
            binding = woocommerce._bind_verified_customer(identity, who)
            binding.__enter__()
        except GuardViolation:
            logger.warning("the visitor's customer could not be bound for run %s", run.run_id)
            yield
            return
        try:
            yield
        finally:
            binding.__exit__(None, None, None)

    return bind


# ---- the visitor token ----------------------------------------------------------------------------------------------


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def mint_token(key: bytes, claims: dict[str, Any]) -> str:
    payload = _b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = hmac.new(key, SESSION_CONTEXT + payload.encode("ascii"), hashlib.sha256).digest()
    return f"{SESSION_PREFIX}{payload}.{_b64(signature)}"


def check_token(session_secret: str, public_key: str, origin: str, *, now: float) -> str:
    """A visitor token for the Go live deployer's own first chat (`golive_deployer._smoke`), whose subject is `CHECK_SUBJECT`
    and a random part. Only a holder of the widget's session secret mints one (the agent and the deployer that generated it): the
    session route never does, so no visitor's conversation can be hidden as a check. It is an anonymous visitor in every other way."""
    return mint_token(session_secret.strip().encode("utf-8"), {
        "v": 1, "sub": CHECK_SUBJECT + _secrets.token_hex(12), "pk": public_key, "org": origin,
        "exp": int(now) + CHECK_TTL_S, "iat": int(now)})


def read_token(key: bytes, token: str, *, now: float) -> dict[str, Any] | None:
    """The claims of an intact, unexpired token, else `None`."""
    if not token.startswith(SESSION_PREFIX) or len(token) > 2048:
        return None
    try:
        payload, signature = token[len(SESSION_PREFIX):].split(".")
        expected = hmac.new(key, SESSION_CONTEXT + payload.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _unb64(signature)):
            return None
        claims = json.loads(_unb64(payload))
    except (ValueError, binascii.Error, UnicodeError):
        return None
    if (not isinstance(claims, dict) or claims.get("v") != 1 or type(claims.get("exp")) is not int
            or claims["exp"] <= now or not isinstance(claims.get("sub"), str) or not isinstance(claims.get("pk"), str)
            or not isinstance(claims.get("org"), str)):
        return None
    return claims


# ---- the gate: secrets, origin, token -------------------------------------------------------------------------------


class WidgetGate:
    """What the widget routes share: the config, the secrets resolved at first use (a rotated secret needs a restart,
    like the token table), the origin rule and the token check."""

    def __init__(self, kernel: Any, widget: WidgetConfig, *, clock: Callable[[], float] = time.time,
                 team_digest: str | None = None) -> None:
        self.kernel = kernel
        self.widget = widget
        self.clock = clock
        self._lock = asyncio.Lock()
        self._keys: tuple[bytes, str | None] | None = None
        # A team chat checks the platform's gateway secret against its sha256 (the deployer's `AGENTOGAMI_DEVELOPER_GATEWAY_SHA256`)
        self._team_digest = (team_digest or "").encode("ascii") if widget.team else b""

    @property
    def team(self) -> bool:
        return self.widget.team

    def platform_secret_ok(self, request: Request) -> bool:
        """Whether the request carries THIS team agent's gateway secret (its sha256 equals the configured digest, constant time).
        The platform's own calls that name no member use it alone: the usage report (`hosts/usage_report.py`)."""
        if not self.widget.team or not self._team_digest:
            return False
        presented = request.headers.get(GATEWAY_HEADER) or ""
        seen = hashlib.sha256(presented.encode("utf-8", "surrogatepass")).hexdigest().encode("ascii")
        return bool(presented) and hmac.compare_digest(seen, self._team_digest)

    def _member(self, request: Request) -> str | None:
        """The team member the platform names (`X-Agentogami-Member`, `team.<24 hex>`), when the request also carries THIS
        agent's gateway secret (`platform_secret_ok`); else None."""
        member = request.headers.get(MEMBER_HEADER) or ""
        if not self.platform_secret_ok(request) or not _MEMBER.fullmatch(member):
            return None
        return member

    def team_member(self, request: Request) -> str:
        """`_member`, or 401 (one body for every reason: no secret, a wrong one, no member, a malformed one)."""
        member = self._member(request)
        if member is None:
            logger.warning("team chat request refused: not the platform's member: %s %s", request.method, request.url.path)
            raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})
        return member

    def limiter_key(self, request: Request) -> str | None:
        """A team chat's calls all come from the platform's one address, so each member is limited under their own name."""
        member = self._member(request)
        return None if member is None else f"team:{member}"

    async def keys(self) -> tuple[bytes, str | None]:
        """(the session key, the identity secret or `None`). Raises `HTTPException(503)` when one cannot be read or is a
        placeholder or short; the cause is logged, never returned."""
        if self._keys is not None:
            return self._keys
        async with self._lock:
            if self._keys is None:
                from agentogami.hosts.auth import has_usable_secret
                secrets = self.kernel.host.secrets
                try:
                    if secrets is None:
                        raise RuntimeError("the host has no secret resolver")
                    session = (await secrets.resolve(self.widget.session_secret)).reveal().strip()
                    identity = None
                    if self.widget.identity_secret is not None:
                        identity = (await secrets.resolve(self.widget.identity_secret)).reveal().strip()
                    for value in (session, identity):
                        if value is not None and not has_usable_secret(value, min_length=_MIN_SECRET_CHARS):
                            raise RuntimeError("a widget secret is a placeholder or under 32 characters")
                except Exception as error:  # noqa: BLE001 - any failure: the widget is unavailable, no detail out
                    logger.error("the public chat channel cannot read its secrets: %s", type(error).__name__)
                    raise HTTPException(503, "unavailable") from None
                self._keys = (session.encode("utf-8"), identity)
        return self._keys

    def origin_allowed(self, origin: str | None) -> str | None:
        """The normalized origin when it is one of the widget's, else `None`."""
        if not origin:
            return None
        try:
            normal = normalize_origin(origin)
        except ValueError:
            return None
        return normal if normal in self.widget.allowed_origins else None

    def principal(self, subject: str) -> Principal:
        spec = self.kernel.spec
        return principal_for(self.kernel.host.settings.client_id, self.widget.account, subject,
                             granted=granted_scopes(self.widget, subject), roles=self.widget.roles, spec=spec.policy,
                             kind=PrincipalKind.USER)

    async def visitor(self, request: Request) -> Principal:
        """The `Principal` of the request's visitor token, or 401 (one body for every reason)."""
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.startswith("Bearer ") else ""
        key, _ = await self.keys()
        claims = read_token(key, token, now=self.clock()) if token else None
        origin = request.headers.get("origin")
        if (claims is None or claims["pk"] != self.widget.public_key
                or claims["org"] not in self.widget.allowed_origins
                or (origin is not None and origin != claims["org"])
                or not (claims["sub"].startswith(VISITOR_PREFIX) or claims["sub"].startswith(USER_PREFIX))):
            logger.warning("widget request refused: %s %s", request.method, request.url.path)
            raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})
        if self.widget.team and claims["sub"] != USER_PREFIX + self.team_member(request):
            # A team chat's token is good only beside the platform's word for the SAME member (a token another person's
            # browser kept, or one taken from a log, is refused)
            logger.warning("team chat request refused: another member's token: %s %s", request.method, request.url.path)
            raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})
        return self.principal(claims["sub"])


# ---- bodies ---------------------------------------------------------------------------------------------------------


def _plain(value: str) -> str:
    if "\x00" in value:
        raise ValueError("must not contain a NUL character")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("must be UTF-8 text (a lone surrogate is not)") from None
    return value


class SessionBody(BaseModel):
    """`user_id`, `ts` and `hmac` come together or not at all. Nothing else is read: an email or a name is a 422."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    public_key: Annotated[str, StringConstraints(max_length=64)]
    user_id: Annotated[str, StringConstraints(max_length=128)] | None = None
    ts: int | None = Field(default=None, strict=True)
    hmac: Annotated[str, StringConstraints(max_length=128)] | None = None


class MessageBody(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    input: Annotated[str, StringConstraints(min_length=1, max_length=MAX_INPUT_CHARS), AfterValidator(_plain)]
    request_key: Annotated[str, StringConstraints(pattern=r"\S", max_length=128), AfterValidator(_plain)]
    conversation_id: Annotated[str, StringConstraints(pattern=_CONVERSATION.pattern)] | None = None
    # The files this visitor attached to this conversation (`POST /widget/v1/files`, hosts/widget_uploads.py), by reference. Only
    # when the agent takes files; the runtime admits a reference only for this visitor and conversation.
    attachment_refs: Annotated[tuple[Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")], ...],
                               Field(max_length=VISITOR_FILES_PER_MESSAGE)] = ()


def visitor_session(principal: Principal, conversation: str) -> str:
    """The session a visitor's conversation runs in. The runtime owns the session: it belongs to the subject that started it, so
    another visitor who guessed the conversation id would meet the same 404 as a missing one. The subject is hashed into the name
    only to keep two visitors' conversations from ever sharing a name. The deployer's first chat (a subject only a token minted
    with the session secret carries) is named apart."""
    owner = hashlib.sha256(principal.subject_id.encode("utf-8")).hexdigest()[:24]
    channel = CHECK_SESSION_PREFIX if principal.subject_id.startswith(CHECK_SUBJECT) else "widget:"
    return f"{channel}{owner}:{conversation}"


def _state(status: RunStatus) -> Literal["working", "waiting", "done", "failed"]:
    if status is RunStatus.COMPLETED:
        return "done"
    if status in TERMINAL_RUN_STATUSES or status is RunStatus.NEEDS_RECONCILIATION:   # stopped for good unless a person looks at it
        return "failed"
    return "waiting" if status is RunStatus.WAITING_APPROVAL else "working"


def question_text(output: Any) -> str | None:
    """A question card's text for a reader who has no card: each question, then its choices as a numbered list,
    the questions a blank line apart; None for an output that is not a card (`QuestionAnswer`, dumped). The public chat
    page, the widget, `/v1` and MCP show text only, and showed a card as its JSON (owner, 2026-11-08: `{"questions":
    [{"choices": [...` on agent-aqt4aa's page); staff read the same text in the Conversations tab, the console and the
    transcript search (`conversations.py`). A choice's line breaks become spaces, so it stays one list item. Studio still
    draws the card from the stored answer (`workspace_transcripts.py`), which is unchanged."""
    if not isinstance(output, Mapping):
        return None
    try:
        card = QuestionAnswer.model_validate(dict(output))
    except ValidationError:
        return None
    blocks = []
    for item in card.questions:
        choices = "\n".join(f"{number}. {' '.join(choice.split())}" for number, choice in enumerate(item.choices or (), 1))
        blocks.append(item.question + ("\n\n" + choices if choices else ""))
    return "\n\n".join(blocks)


def answer_text(output: Any) -> str:
    """The answer text of a dumped output (`model_dump(mode="json")`): text as it is, a question card as its text
    (`question_text`), any other data as its JSON. A run's object output is read-only after validation and `json.dumps`
    cannot read the proxy (G4 run 5, X03 r1)."""
    if output is None:
        return ""
    if isinstance(output, str):
        return output
    card = question_text(output)
    return card if card is not None else json.dumps(output, ensure_ascii=False)


# Durable events that make the chat page re-read the run (the page decides from the saved result, as 02.24's page does).
# `segment.ended` too. A run starts waiting for a person (a hand-off, a write's approval) in its segment's end, whose only
# event is `segment.ended`; `approval.requested` comes earlier, while the run still reads `running`, so without it an open page
# never learned that the run waits (live check bc1: "Working on it" until a reload).
_REFRESH = frozenset({"run.completed", "run.failed", "run.limit_reached", "run.cancelled", "approval.requested",
                      "approval.decided", "run.claimed", "run.resume_requested", "run.interrupted", "segment.ended"})


# The closed set of progress steps a customer may see. NET-NEW: the words the owner asked for ("Searching the
# documents", "Reading a passage", otherwise "Working"), plus the web tools, which an agent may have.
ACTIVITY_STEPS = ("search", "read", "web", "work")
# How much of a response's text is held before any of it leaves (`AnswerFilter`). A working note is a sentence or two;
# an answer worth streaming is longer. NET-NEW: 200 for the page and the widget, which can withdraw sent text with `retract`.
ANSWER_HOLD_CHARS = 200
# NET-NEW: 600 for `/v1`, whose chunks only append, so text that leaves cannot be taken back; a longer hold loses fewer notes.
OPENAI_HOLD_CHARS = 600
# A typed agent's answer (`AgentSpec.output`) is held whole on both channels: the kernel checks it against its schema only once
# the response is complete, and a first attempt that failed the check must never be on the screen. The saved answer arrives
# as the run's result when it ends.
WHOLE_ANSWER = sys.maxsize


# An answer that is spoken (`X-Agentogami-Voice: on` on `/v1`) leaves by the sentence, which is how voice stacks feed their speech
# engine. OBSERVED: a piece has at least 20 characters, so "Yes." or "1." is not spoken alone (LiveKit Agents 6bc60ba29,
# livekit-agents/livekit/agents/tokenize/basic.py:SentenceTokenizer, `min_sentence_len`).
SPOKEN_PIECE_CHARS = 20
# Where a sentence ends: a mark with the closing quotes or emphasis after it, then white space ("7.50" and "example.com" go on); a
# mark no number or address uses, with or without white space; a line break. The pieces are one text, so an end found too early
# ("Dr. ") changes no word. The marks: Pipecat efd3772d3, src/pipecat/utils/string.py, `SENTENCE_ENDING_PUNCTUATION`.
_SENTENCE_END = re.compile(r"""[.!?…]["'”’»)\]*_]*\s+|[。！？｡؟۔।॥]["'”’»」』）)\]*_]*\s*|\n\s*""")
_THINK_CUT = re.compile(r"<(?:t(?:h(?:i(?:nk?)?)?)?)?$", re.IGNORECASE)   # the start of `<think` at the end of a text


def spoken_end(text: str) -> int:
    """How much of `text` can be spoken now: up to its last complete sentence, 0 when that is under `SPOKEN_PIECE_CHARS`."""
    end = 0
    for match in _SENTENCE_END.finditer(text):
        end = match.end()
    return end if end >= SPOKEN_PIECE_CHARS else 0


def answer_hold(spec: Any, hold: int) -> int:
    """The hold of a channel whose own hold is `hold`, for the agent `spec`: the whole answer for a typed agent."""
    return WHOLE_ANSWER if getattr(spec, "output", None) is not None else hold


# The opening of a reasoning tag, lower case (`AnswerFilter`): the one tag a local model's server leaves in the text; `<thinking`
# is its prefix. Hermes also names `<reasoning>`, `<thought>` and others, and only at the start of a line: not adopted. The
# substring match fails closed: the saved-answer split finds a closed `<think>` pair anywhere in a line, so a line-start rule here
# could show a preview that the saved answer then strips, and so reopen a leak.
_THINK_OPEN = "<think"
# NET-NEW: how much of a response's latest text the identity check reads with each new piece. The longest claim it
# matches ("I'm Anthropic's official CLI", "I am **Claude Code" with spacing) is under 40 characters; 80 leaves room for markdown.
_SAID_TAIL = 80
_TERMINAL_EVENTS = frozenset({"run.completed", "run.failed", "run.limit_reached", "run.cancelled"})
_STEP_WORDS = {
    "en": {"search": "Searching the documents", "read": "Reading a passage", "web": "Searching the web", "work": "Working"},
    "fa": {"search": "در حال جست‌وجو در اسناد", "read": "در حال خواندن یک بخش", "web": "در حال جست‌وجو در وب", "work": "در حال کار"},
}


def activity_step(tool: str) -> str:
    """The one word of `ACTIVITY_STEPS` a tool's name maps to. Only the name is read, and only to choose the word: the name
    itself, its arguments and its result never leave."""
    name = tool.lower() if isinstance(tool, str) else ""
    if name.startswith("web_"):
        return "web"
    if "search" in name or "mention" in name or name.startswith(("find_", "list_sources")):
        return "search"
    if "passage" in name or name.startswith(("read_", "fetch_", "get_source")):
        return "read"
    return "work"


def step_words(step: str, language: str = "auto") -> str:
    """A step in words, in the agent's language when there are words for it, else English."""
    words = _STEP_WORDS.get(language.split("-")[0], _STEP_WORDS["en"])
    return words.get(step, words["work"])


def customer_item(chunk: bytes) -> tuple[str, Any] | None:
    """One frame of the host's event stream as this channel shows it, or `None` to drop it: `("raw", bytes)` for a
    comment or the retry line, `("activity", {"step", "state"})` for a tool that started or finished (one word of
    `ACTIVITY_STEPS`, nothing else of the tool), `("refresh", None)` for a listed durable event. Everything else is
    dropped: the model's text deltas (its working notes look like the answer), tool arguments, previews, usage and
    internal events."""
    text = chunk.decode("utf-8", "replace")
    if text.startswith(":") or text.startswith("retry:"):
        return "raw", chunk
    event = data = None
    for line in text.split("\n"):
        if line.startswith("event: "):
            event = line[7:]
        elif line.startswith("data: "):
            data = line[6:]
    if event in {"tool.started", "tool.completed"} and data is not None:
        try:
            tool = json.loads(data).get("tool")
        except (ValueError, AttributeError):
            return None
        return "activity", {"step": activity_step(tool), "state": "started" if event == "tool.started" else "done"}
    if event in _REFRESH:
        return "refresh", None
    return None


def _fields(chunk: bytes) -> tuple[str | None, str | None]:
    """The `event:` and `data:` fields of one frame (the last of each), or `None`."""
    event = data = None
    for line in chunk.decode("utf-8", "replace").split("\n"):
        if line.startswith("event: "):
            event = line[7:]
        elif line.startswith("data: "):
            data = line[6:]
    return event, data


class AnswerFilter:
    """One connection's view of the model's text. `feed(frame)` takes one frame of the host's event stream and
    returns what a customer may see, as `customer_item` does, plus three more kinds: `("answer", text)`, `("retract", None)`
    and `("source", title)`. Everything else is `customer_item`'s, unchanged.

    For each model response: a `text` delta is held until the held text reaches `hold` characters, then all of it leaves as
    one piece and each later piece leaves at once. A *boundary* (a `tool_args` delta, `tool.started`, or a listed durable
    event that is not terminal) throws the held text away and, if text of this response has left, returns one `retract`; the
    next text is a new response with the hold applied again. A `delta.gap` means the preview is no longer true: retract when
    text has left, drop what is held and send no more text until the next boundary. A terminal event never retracts: the
    page reads the saved result. Short text that never reaches the hold never leaves; it arrives as the saved result.

    Reasoning is never text (Hermes `gateway/stream_consumer_think.py`, hermes-agent@0a374d16): a local model's server may send
    `<think>` inside the text, and the gateway's repair of it runs only at the end of the response. When the text of this response
    holds `<think` (any case, also when the tag is split over two pieces), the filter acts as for a gap: retract when text has
    left, drop what is held, send no more text until the next boundary. The saved answer arrives as the saved result.

    The gateway's identity is never text either: the kernel refuses a reply that says "I'm Claude Code"
    (`kernel/context/identity.py`) only once the response is complete, and the SDK's re-ask is no boundary here, so this
    filter does the same as for `<think`, on the last `_SAID_TAIL` characters with the new piece (a claim split over two
    pieces is seen). Found in the real-host browser journey: a 380-character claim streamed onto the page and stayed until the
    saved answer replaced it.

    A `citation.emitted` event becomes `("source", title)` through `run_citations.citations_of` (a structure tool's is skipped
    and the chunk range comes off) for a document only: the title, never the id or a passage, once per title, at most
    `MAX_CITATIONS` per connection. A web page is no source here: its title is its address, which for `web_fetch` is the tool's
    argument (the owner's limit: no arguments, no results); the saved result lists it. A document in view is no item either: the
    chat page says "Looking in: ..." for each, and nothing was looked up; the saved result lists it. Only `kind` and `text` of a delta are
    read.

    `spoken`: the text is read aloud, so what has left cannot be taken back. Complete sentences leave at once (`spoken_end`; a
    text of `hold` characters without one leaves up to its last white space), and what a sentence still lacks stays held, so a
    split `<think` or half a claim never leaves. A tool call ends a working note, which is spoken whole. `retract` then only
    says that the next text is a new piece, and a gap or reasoning takes nothing back: it ends the text that leaves. A typed
    answer (`WHOLE_ANSWER`) is held whole here too.

    One filter per connection; not thread-safe."""

    def __init__(self, hold: int, *, spoken: bool = False) -> None:
        self._hold = hold
        self._spoken = spoken and hold < WHOLE_ANSWER
        self._held = ""
        self._released = False   # this response's hold has been passed: its text flows
        self._sent = False       # text of this response has left
        self._muted = False      # a gap or reasoning in the text: no text until the next boundary
        self._tail = ""          # the last characters of this response's text, so a tag split over two pieces is seen
        self._said = ""          # the last `_SAID_TAIL` characters of this response's text, for the identity check
        self._titles: set[str] = set()

    def _boundary(self, *, tool: bool = False) -> list[tuple[str, Any]]:
        note = _THINK_CUT.sub("", self._held) if self._spoken and tool else ""
        said = [("answer", note)] if note.strip() else []
        retract = [*said, ("retract", None)] if self._sent or said else []
        self._held, self._tail, self._said, self._released, self._sent, self._muted = "", "", "", False, False, False
        return retract

    def _mute(self) -> list[tuple[str, Any]]:
        if self._spoken:   # what was said stays said: the saved answer goes on from it, or follows it
            self._held, self._tail, self._said, self._muted = "", "", "", True
            return []
        retract = [("retract", None)] if self._sent else []
        self._held, self._tail, self._said, self._sent, self._muted = "", "", "", False, True
        return retract

    def feed(self, chunk: bytes) -> list[tuple[str, Any]]:
        event, data = _fields(chunk)
        if event == "delta" and data is not None:
            return self._delta(data)
        if event == "delta.gap":
            return self._mute()
        if event == "citation.emitted" and data is not None:
            return self._source(data)
        item = customer_item(chunk)
        shown = [] if item is None else [item]
        if event == "tool.started":
            return [*self._boundary(tool=True), *shown]
        if event in _REFRESH and event not in _TERMINAL_EVENTS and event != "segment.ended":
            return [*self._boundary(), *shown]   # a boundary even when the frame itself shows nothing
        return shown

    def _delta(self, data: str) -> list[tuple[str, Any]]:
        try:
            wire = json.loads(data)
            kind, text = wire.get("kind"), wire.get("text")
        except (ValueError, AttributeError):
            return []
        if kind == "tool_args":
            return self._boundary(tool=True)
        if kind != "text" or not isinstance(text, str) or not text or self._muted:
            return []
        window = self._tail + text
        if _THINK_OPEN in window.lower():
            return self._mute()   # reasoning in the text: what is held never leaves, what left is withdrawn
        said = self._said + text
        if claims_gateway_identity(said):
            return self._mute()   # The gateway's identity: what is held never leaves, what left is withdrawn
        self._tail = window[-(len(_THINK_OPEN) - 1):]
        # A cut window starts with a word character, so the cut is never read as the start of a sentence or a word (review
        # round 2: "Tools such as Claude Code, ..." in small pieces was muted at the cut 129 times in 300).
        self._said = ("x" if len(said) > _SAID_TAIL else "") + said[-_SAID_TAIL:]
        if self._released:
            self._sent = True
            return [("answer", text)]
        self._held += text
        if self._spoken:
            cut = spoken_end(self._held)
            if not cut and len(self._held) >= self._hold:
                cut = len(self._held) - len(re.split(r"\s", self._held)[-1])
            if not cut:
                return []
            piece, self._held, self._sent = self._held[:cut], self._held[cut:], True
            return [("answer", piece)]
        if len(self._held) < self._hold:
            return []
        piece, self._held, self._released, self._sent = self._held, "", True, True
        return [("answer", piece)]

    def _source(self, data: str) -> list[tuple[str, Any]]:
        try:
            payload = json.loads(data).get("payload")
        except (ValueError, AttributeError):
            return []
        if is_in_view(payload) or len(self._titles) >= MAX_CITATIONS:
            return []
        out: list[tuple[str, Any]] = []
        for citation in citations_of([payload]):
            if citation.url is None and citation.title not in self._titles and len(self._titles) < MAX_CITATIONS:
                self._titles.add(citation.title)
                out.append(("source", citation.title))
        return out


def customer_frame(chunk: bytes) -> bytes | None:
    """`customer_item` as a frame of this channel: `event: activity {step, state}`, `event: refresh {}`, or the comment
    itself."""
    item = customer_item(chunk)
    return None if item is None else item_frame(item)


def item_frame(item: tuple[str, Any]) -> bytes:
    """One item of `customer_item` or `AnswerFilter.feed` as a frame of this channel. The JSON is one line (`json.dumps`
    escapes a newline inside a string, so nothing in the model's text can start a field or end the frame)."""
    kind, value = item
    if kind == "raw":
        return value
    if kind == "activity":
        return f"event: activity\ndata: {json.dumps(value)}\n\n".encode()
    if kind == "answer":
        return f"event: answer\ndata: {json.dumps({'text': value})}\n\n".encode()
    if kind == "retract":
        return b"event: retract\ndata: {}\n\n"
    if kind == "source":
        return f"event: source\ndata: {json.dumps({'title': value})}\n\n".encode()
    return b"event: refresh\ndata: {}\n\n"


async def _customer_stream(frames: AsyncIterator[bytes], hold: int = ANSWER_HOLD_CHARS) -> AsyncIterator[bytes]:
    shown = AnswerFilter(hold)
    try:
        async for chunk in frames:
            for item in shown.feed(chunk):
                yield item_frame(item)
    finally:
        await frames.aclose()  # type: ignore[attr-defined]


# ---- CORS -----------------------------------------------------------------------------------------------------------


class _WidgetCors:
    """CORS for `/widget/v1/` only, for the widget's allowed origins only (a browser on another site reads nothing).
    A preflight from an allowed origin is answered here (204); one from any other origin is 403. A response to an
    allowed origin carries `Access-Control-Allow-Origin: <that origin>` and `Vary: Origin`; no credentials mode."""

    def __init__(self, app: ASGIApp, gate: WidgetGate) -> None:
        self.app = app
        self.gate = gate

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/widget/v1/"):
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        origin = headers.get(b"origin", b"").decode("latin-1") or None
        allowed = self.gate.origin_allowed(origin)
        if scope["method"] == "OPTIONS" and b"access-control-request-method" in headers:
            if allowed is None:
                await JSONResponse({"detail": "origin not allowed"}, status_code=403)(scope, receive, send)
                return
            await Response(status_code=204, headers={
                "Access-Control-Allow-Origin": allowed, "Vary": "Origin",
                "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "authorization, content-type, last-event-id",
                # A host on a private address (an on-site deployment) is reached from the client's public site only
                # when it says so; the origin was checked above, so only an allowed site hears it.
                "Access-Control-Allow-Private-Network": "true",
                "Access-Control-Max-Age": "600"})(scope, receive, send)
            return

        async def with_cors(message: Message) -> None:
            if message["type"] == "http.response.start":
                extra = [(b"vary", b"Origin")]
                if allowed is not None:
                    extra.append((b"access-control-allow-origin", allowed.encode("ascii")))
                message = {**message, "headers": [*message.get("headers", []), *extra]}
            await send(message)

        await self.app(scope, receive, with_cors)


def widget_cors(app: Any, gate: WidgetGate) -> None:
    app.add_middleware(_WidgetCors, gate=gate)


# ---- the routes -----------------------------------------------------------------------------------------------------


def widget_router(kernel: Any, delivery: DeliveryConfig, gate: WidgetGate, *, stop: asyncio.Event | None = None,
                  limiter: Any = None, feedback: Any = None) -> APIRouter:
    """`/widget/v1/`: config, session, messages, run result and run events (the module docstring)."""
    from agentogami.hosts.api import _json_body
    from agentogami.hosts.erased_replay import refuse_erased_start
    from agentogami.hosts.widget_uploads import SIGN_IN_FIRST, add_upload_routes, files_config, may_upload
    from agentogami.kernel.events.sse import sse_frames

    widget = delivery.widget
    assert widget is not None
    router = APIRouter(prefix="/widget/v1", tags=["widget"])

    def rate(kind: str):
        """The per-address limit (hosts/delivery_limits.py), checked before the token or the body is looked at."""
        async def check(request: Request) -> None:
            if limiter is None:
                return
            allowed, wait = limiter.check(request, kind)
            if not allowed:
                logger.warning("widget request limited: %s %s", request.method, request.url.path)
                raise HTTPException(429, "too many requests", headers={"Retry-After": str(wait)})
        return check

    async def visitor(request: Request) -> Principal:
        return await gate.visitor(request)

    visitor_dep = Annotated[Principal, Depends(visitor)]
    run_id_path = Annotated[str, Path(max_length=128)]

    async def parsed(request: Request, model: type[BaseModel]) -> Any:
        try:
            data = _json_body(await request.body(), request.headers.get("content-type"))
        except ValueError:
            raise RequestValidationError([{"type": "json_invalid", "loc": ("body",), "msg": "JSON decode error"}]) from None
        try:
            return model.model_validate(data)
        except ValidationError as refused:
            errors = refused.errors(include_url=False, include_input=False, include_context=False)
            raise RequestValidationError([{**error, "loc": ("body", *error["loc"])} for error in errors]) from None

    async def message_body(request: Request, _visitor: visitor_dep) -> MessageBody:
        return await parsed(request, MessageBody)

    async def session_body(request: Request) -> SessionBody:
        return await parsed(request, SessionBody)

    @router.get("/config", summary="The chat page's public settings")
    async def config() -> JSONResponse:
        """What the page needs before it has a session: its public key, title and language. Public by design."""
        # 05.55: feedback is on unless the client switched it off (the page hides the thumbs when it is off).
        feedback_on = False if feedback is None else await feedback.enabled((kernel.host.settings.client_id, widget.account))
        files = files_config(widget.uploads)
        return JSONResponse({
            "feedback": feedback_on,
            "public_key": widget.public_key,
            # M8: not the internal agent id, nor `agent`, the project name a served export of an unnamed agent carries
            "title": widget.title or ("Assistant" if kernel.spec.name == "agent" else readable_title(kernel.spec.name, "Assistant")),
            "language": widget.language,
            "direction": widget.direction,
            "signed_identity": widget.identity_secret is not None,
            "max_input_chars": MAX_INPUT_CHARS,
            "starters": None if widget.starters is None else list(widget.starters),
            # Only when the agent takes files (hosts/widget_uploads.py): an agent without them answers exactly as before
            **({} if files is None else {"files": files}),
        })

    @router.post("/session", status_code=201, summary="Start a visitor session", dependencies=[Depends(rate("session"))])
    async def session(request: Request, body: Annotated[SessionBody, Depends(session_body)]) -> JSONResponse:
        origin = gate.origin_allowed(request.headers.get("origin"))
        if origin is None or not hmac.compare_digest(body.public_key.encode(), widget.public_key.encode()):
            # One answer for a wrong origin and a wrong key: a probe learns neither.
            logger.warning("widget session refused: origin or key")
            raise HTTPException(403, "forbidden")
        key, identity_secret = await gate.keys()
        now = gate.clock()
        presented = (body.user_id, body.ts, body.hmac)
        if gate.team:
            # A team chat's session is the member the platform names, and nothing a page signs or leaves out
            member = gate.team_member(request)
            if any(item is not None for item in presented):
                logger.warning("team chat session refused: a client-signed identity")
                raise HTTPException(403, "forbidden")
            subject = f"{USER_PREFIX}{member}"
        elif any(item is not None for item in presented):
            if not all(item is not None for item in presented):
                raise RequestValidationError([{"type": "missing", "loc": ("body", "hmac"),
                                               "msg": "user_id, ts and hmac come together"}])
            if not verify_identity(identity_secret, widget.public_key, body.user_id, body.ts, body.hmac,
                                   now=now, max_age_s=widget.identity_max_age_s):
                logger.warning("widget session refused: identity")
                raise HTTPException(401, "identity not verified", headers={"WWW-Authenticate": "Bearer"})
            subject = f"{USER_PREFIX}{body.user_id}"
        else:
            subject = f"{VISITOR_PREFIX}{_secrets.token_hex(12)}"
        expires = int(now) + widget.session_ttl_s
        token = mint_token(key, {"v": 1, "sub": subject, "pk": widget.public_key, "org": origin, "exp": expires,
                                 "iat": int(now)})
        return JSONResponse({"token": token, "expires_at": expires,
                             "identified": subject.startswith(USER_PREFIX)}, status_code=201)

    @router.post("/messages", status_code=202, summary="Send one message", dependencies=[Depends(rate("messages"))])
    async def messages(request: Request, body: Annotated[MessageBody, Depends(message_body)], principal: visitor_dep) -> JSONResponse:
        conversation = body.conversation_id or _secrets.token_hex(12)
        session_id = visitor_session(principal, conversation)
        refs = body.attachment_refs
        if refs and widget.uploads == "off":
            # An agent that takes no files reads no file reference (there is no upload route to have made one)
            logger.warning("widget message refused (files are off): %s %s", request.method, request.url.path)
            raise HTTPException(422, "This assistant takes no files.")
        if refs and not may_upload(widget.uploads, principal):
            logger.warning("widget message refused (files need a signed-in visitor): %s %s", request.method, request.url.path)
            raise HTTPException(403, SIGN_IN_FIRST)
        await refuse_erased_start(kernel.host.units, principal, session_id, body.input, body.request_key, False,
                                  attachment_refs=refs)
        from agentogami.contracts import Conflict, GuardViolation, NotFound

        async def start() -> str:
            # Not `_start_authenticated`: that labels every USER principal's input `authenticated_human`, which the
            # runtime reads as "a person our own host authenticated" (session grants, task starts). A visitor, signed
            # or not, was vouched for by the client's site, not by this host: the honest origin is `unclassified`.
            return await kernel.runtime._start_with_origin(
                principal, session_id, body.input, body.request_key, False, mode="work", origin="unclassified",
                attachment_refs=refs)
        try:
            try:
                run_id = await start()
            except Conflict as busy:
                if not await close_unconfirmed(kernel, principal, busy):
                    raise
                run_id = await start()
        except GuardViolation:
            raise HTTPException(403, "run start refused") from None
        except NotFound:
            if not refs:
                raise
            # A file reference that is not this visitor's in this conversation (another visitor's, another conversation's,
            # another agent's, or none): the same 404 as a missing one, and nothing starts
            logger.warning("widget message refused (a file reference that is not this visitor's): %s %s",
                           request.method, request.url.path)
            raise HTTPException(404, "not found") from None
        return JSONResponse({"run_id": run_id, "conversation_id": conversation}, status_code=202)

    if widget.uploads != "off":
        # Only an agent whose owner chose to take files has these routes (hosts/widget_uploads.py); for every other agent they
        # do not exist
        add_upload_routes(router, kernel, widget, visitor_dep=visitor_dep, rate=rate, clock=gate.clock)

    @router.get("/runs/{run_id}", summary="The state of one message")
    async def run(run_id: run_id_path, principal: visitor_dep) -> JSONResponse:
        result = await kernel.runtime.result(run_id, principal)
        # H1 X01: a run the provider's content filter refused is answered with the platform's fixed sentence, not an empty `failed`.
        refusal = await content_filter_refusal(kernel, principal, result, widget.language)
        if refusal is not None:
            return JSONResponse({"run_id": result.run_id, "state": "done", "answer": refusal, "citations": [],
                                 "x_agentogami": {"refused": REFUSAL_MARK}})
        # An action was sent and nobody can say whether it went through: the wait ends with that sentence, never "working" for good
        unconfirmed = await unconfirmed_answer(kernel, principal, result, widget.language)
        if unconfirmed is not None:
            return JSONResponse({"run_id": result.run_id, "state": "done", "answer": unconfirmed, "citations": []})
        state = _state(result.status)
        # P39: the sources of a finished answer (hosts/run_citations.py), a title and a link and never a passage.
        cited = await run_citations(kernel, principal, run_id) if state == "done" else []
        # A run waiting for the client's team (a hand-off, a write's approval) answers the fixed waiting sentence, never nothing
        waiting = await waiting_answer(kernel, principal, result, widget.language) if state == "waiting" else None
        body = {"run_id": result.run_id, "state": state,
                "answer": answer_text(result.model_dump(mode="json", include={"output"})["output"]) if state == "done"
                else waiting or "",
                "citations": [citation.model_dump(mode="json") for citation in cited]}
        # A run that handed the visitor to a person says whether someone took it and whether the team can reach them
        from agentogami.hosts.handoff_contacts import door_view
        if state == "failed" and (reason := await shown_failure_reason(kernel, principal, result.run_id)) is not None:
            # A reason only the agent's owner can fix (their own key is missing...): the agent's own team reads its code (Studio
            # shows its sentence); a public visitor reads one neutral word, never that the owner's key or provider failed
            body["failure"] = reason if gate.team else UNAVAILABLE
        elif result.status is RunStatus.LIMIT_REACHED and result.limit_reason is LimitReason.BUDGET:
            # A run the brake stopped at the agent's day limit (hosts/day_limit.py, the engine's records only): the page says the
            # assistant is done for today, in its own neutral words; the word carries no amount
            from agentogami.hosts.day_limit import DAY_LIMIT, stopped_at_day_limit
            if await stopped_at_day_limit(kernel, principal, result.run_id):
                body["failure"] = DAY_LIMIT
        handoff = await door_view(kernel, principal, result.run_id, widget.language)
        if handoff is not None:
            body["handoff"] = handoff
        return JSONResponse(body)

    @router.post("/runs/{run_id}/contact", status_code=201, summary="Leave a way to reach the visitor for a hand-off",
                 dependencies=[Depends(rate("messages"))])
    async def contact(run_id: run_id_path, request: Request, principal: visitor_dep) -> JSONResponse:
        """The contact the visitor typed into the page's form (`hosts/handoff_contacts.py`), stored with their run's
        hand-off. Another visitor's run is the same 404 as a missing one (the runtime reads it as this visitor first)."""
        from agentogami.hosts.handoff_contacts import CONTACT_REFUSED, ContactBody, ContactRefused, leave_contact
        await kernel.runtime.result(run_id, principal)
        try:
            data = _json_body(await request.body(), request.headers.get("content-type"))
            body = ContactBody.model_validate(data)
        except (ValueError, ValidationError):
            return JSONResponse({"detail": CONTACT_REFUSED, "code": "invalid_contact"}, status_code=422)
        try:
            return JSONResponse(await leave_contact(kernel, principal, run_id, body), status_code=201)
        except ContactRefused as refused:
            return JSONResponse({"detail": refused.sentence, "code": refused.code}, status_code=refused.status)

    @router.post("/runs/{run_id}/checkin", status_code=201, summary="Did you get your answer?",
                 dependencies=[Depends(rate("feedback"))])
    async def checkin(run_id: run_id_path, request: Request, principal: visitor_dep) -> JSONResponse:
        """The visitor's Yes or No under the newest answer (`hosts/checkins.py`). Another visitor's run is the same 404 as a
        missing one (the runtime reads it as this visitor first); the feedback switch off is 403, as for the thumbs."""
        from agentogami.hosts.checkins import CheckinBody, CheckinRefused, check_in
        await kernel.runtime.result(run_id, principal)
        body = await parsed(request, CheckinBody)
        if feedback is None or not await feedback.enabled((principal.client_id, principal.tenant_id)):
            raise HTTPException(403, "feedback is off")
        try:
            return JSONResponse(await check_in(kernel, principal, run_id, body.answer), status_code=201)
        except CheckinRefused as refused:
            return JSONResponse({"detail": refused.sentence, "code": refused.code}, status_code=refused.status)

    @router.post("/runs/{run_id}/cancel", status_code=202, summary="Stop one message", dependencies=[Depends(rate("messages"))])
    async def cancel(run_id: run_id_path, principal: visitor_dep) -> JSONResponse:
        """The visitor's Stop. The runtime cancels the run only for its own subject (another visitor's run is the same
        404 as a missing one), so a stopped answer stops spending; a run that has ended is left as it is."""
        await kernel.runtime.cancel(run_id, principal)
        return JSONResponse({"run_id": run_id}, status_code=202)

    @router.get("/runs/{run_id}/events", summary="The progress of one message")
    async def events(run_id: run_id_path, request: Request,
                     principal: visitor_dep) -> StreamingResponse:
        from agentogami.kernel.events.sse import parse_cursor
        cursor = parse_cursor(request.headers.get("last-event-id"), request.query_params.get("after_seq"))
        await kernel.runtime.result(run_id, principal)  # 404 before any byte, as the host's own events route

        async def relay() -> AsyncIterator[bytes]:
            async with kernel.deltas.subscribe(run_id, follow=True) as feed:
                frames = sse_frames(kernel.events.stream(scope_of(principal), run_id, cursor), deltas=feed, stop=stop)
                try:
                    async for chunk in _customer_stream(frames, answer_hold(kernel.spec, ANSWER_HOLD_CHARS)):
                        yield chunk
                except StateUnavailable:
                    # As the host's own events route: the store is down, the body ends, the page reads again.
                    logger.warning("the events of run %s stopped: durable state is unavailable", run_id)

        return StreamingResponse(relay(), media_type="text/event-stream", headers=_SSE_HEADERS)

    return router
