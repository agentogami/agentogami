"""The host's API (work items 02.42 part 2 and 02.43; runtime-hosts.md section 4 "One host", the routes table,
"Request bodies" and "Auth"; state-events.md section 4 "Rules", the SSE frame; design section 4.4, section 7.7,
section 7.8 L751-760, I11, section 14 #9 and #12; row 3).

`create_app(kernel, authenticator, stop=...)` is the ASGI app `serve` runs under uvicorn, on the host's one loop
. Every handler calls the kernel's one `Runtime` (`kernel.runtime`), so a cancel reaches the task this process
executes (02.34's `_signal` lives on that instance); the app builds no runtime of its own.

| Route | Body | Answer |
|---|---|---|
| `POST /api/sessions/{session_id}/runs` | `{input, request_key, supersede?, mode?}` | 202 `{run_id}`, the same on a replay |
| `GET /api/runs/{run_id}` | | 200 `RunResult` |
| `GET /api/runs/{run_id}/events` | | 200 `text/event-stream`: the run's events, then its deltas too |
| `POST /api/runs/{run_id}/cancel` | | 202 `{run_id}`; 200 `{run_id, status}` for a run that had already ended |
| `POST /api/runs/{run_id}/resume` | | 202 `{run_id}` |
| `GET /api/runs/{run_id}/inspect` | | 200 `RunInspection`, for the operator scope only |
| `GET /api/runs/{run_id}/unknown`, `POST /api/operations/{op_id}/resolve` | | a person's unknown writes (`unknown_routes`) |
| `GET /api/healthz` | | 200 `{status: "ok"}`, or 503 `{status: "degraded"}`; no token (a container's health check) |

**05.53 surfaces.** Beside these routes the client's delivery file (`hosts/delivery.py`) can switch on the OpenAPI docs
(`/api/openapi.json`, `/api/docs`), the OpenAI-compatible endpoint (`/v1/models`, `/v1/chat/completions`) and the public chat
channel (`/widget/v1/...`: the chat page and the embeddable widget). Without that file none of them exists. Their
schema is `hosts/delivery_schema.py`; 's audience checks are in `hosts/delivery.py`.

**The health route** answers without a token and with no detail beyond `ok` or `degraded`: `ok` when the database
answers `SELECT 1` within `HEALTH_DB_TIMEOUT_S` and, once `serve` has started them (`app.state.loops_alive`), the
worker and the scanner loops are both still running. The cause of a `degraded` answer is never in the body.

**The events route** (02.43) relays a run to a viewer as SSE (`kernel/events/sse.py`), and only reads:
- **Each connect is checked**, a reconnect included: the token (from the header, or `?access_token=`, which only
  this route reads: a browser's `EventSource` cannot set a header) and then the run, as `GET /api/runs/{run_id}`
  checks it (`Runtime.result`: another tenant's run, or another subject's without the operator scope, is the same
  404, a store that is down is 503). Both answer before any byte of the stream, and nothing is cached
  between two connects, so a token taken out of the table is 401 on the next reconnect.
- **The cursor** is `Last-Event-ID`, else `?after_seq`, else 0; a malformed one is 0, so the run replays from its
  start (row 3; `sse.parse_cursor`).
- **The body** subscribes to the run's deltas (`kernel.deltas`) first, then reads the cursor stream
  (`kernel.events`), so no delta published between the replay and the live tail is lost. One body carries both:
  each durable event with its `id:`, each delta as `event: delta` with no `id:`, keep-alives when neither speaks,
  and `: stream closed` once the cursor stream ends: after the run's terminal event, unless the run still has an
  open operation (02.21), so a late operation outcome still arrives. The body follows the run's deltas across its
  segments: one following subscription stays attached while `execute` ends each owned segment's redactors,
  so a resumed run's deltas reach a viewer that stayed without a gap between subscriptions.
- **Deltas are a preview.** They have no `id:`, are never replayed, and the durable events replace them: a client
  renders the events as the truth. A viewer may see deltas the durable record never keeps: a response the gateway
  drops and retries (02.52b: cut at its output limit inside a tool call) streamed its deltas, the cut call's ID
  included, and the retry's whole call is only in the stored messages.
- **A viewer who leaves** ends only the relay: the response's generator is closed, which closes the cursor stream
  (its `finally` unsubscribes the wake) and leaves the delta subscription. The run is a task of the worker and goes
  on; its events are written whether anyone watches or not (design section 14 #9).
- **The body ends without `: stream closed`**, so the client reconnects from its last `id:`, when the store goes
  down mid-stream (a warning, no traceback; I12) and when the host stops (`stop` is set): an open stream never
  holds the API's fixed drain (`__main__.API_DRAIN_S`).

**Every route:**
- **The principal** comes from the bearer token only (`hosts/auth.py`), never from the path, the query or the body.
  The token is checked before the body is read, so a start without a valid token is 401 whatever its body. A body
  forbids unknown fields (`extra="forbid"`), so `history`, `messages` and `tool_results` (I11) and a principal's
  fields (`client_id`, `tenant_id`, `subject_id`, `scopes`) are 422 and start nothing.
- **Text** (`input`, `request_key`, the session and run ids) holds no NUL (Postgres text cannot) and no lone
  surrogate (not UTF-8). A request key or a session id is at most 255 characters (Hermes's `Idempotency-Key`
  limit, `gateway/platforms/api_server_runs.py` L638-642): each is a key of a btree index (`run_requests`'s
  primary key, `uq_runs_nonterminal_session`), which refuses a long enough key as a raw database error. A
  refusal names the field and the rule, never the value.
- **The body cap** is `HostSettings.max_body_bytes` (its docstring gives the number's reason): a `Content-Length`
  over it is 413 before the body is read, and a body without one (chunked) is 413 once its bytes pass the cap.
- **Errors.** `NotFound` is 404: another tenant's run, another subject's run without the operator scope
  and a run that does not exist are the same 404. `Conflict` is 409 `{kind, active_run_id?, status?}`;
  `IncompatibleContract` (a resume of a run written in a stored format this release does not read, or whose
  messages this release's SDK cannot read) is 409 `{kind: "incompatible_contract"}`, its versions in the log only; `StateUnavailable` is 503;
  a busy lock or workspace writer (`LockBusy`, `WorkspaceBusy`: a bounded wait ran out) is 503
  `{detail: "The workspace is busy; try again shortly."}`, with no claim about what changed;
  a refused request is 422; no token, an unknown one, or a token on the query string of a JSON route is 401.
  Anything else is 500 with a fixed body, logged once with its traceback on this module's logger and never echoed.
  No answer carries a token, a database URL, a secret or a stack trace.

This module does not use `from __future__ import annotations`: FastAPI reads the handlers' annotations at
runtime, and they name the dependency built in `create_app`.
"""

import asyncio
import email.message
import json
import secrets
import logging
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator
from sqlalchemy import text
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agentogami.contracts import (
    TERMINAL_RUN_STATUSES, Conflict, ConflictKind, GuardViolation, IncompatibleContract, NotFound, Principal, SpecRejected,
    StateUnavailable,
)
from agentogami.hosts.auth import DEVELOPER_SUBJECT_PREFIX, Authenticator, MemberRefused, OperatorOnly, OwnerOnly, Unauthorized
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import Kernel
from agentogami.kernel.budget.hooks import StartRefused
from agentogami.kernel.events.registry import SHOWN_FAILURE_REASONS
from agentogami.kernel.events.sse import parse_cursor, sse_frames
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.conversation import MAX_ATTACHMENTS_ELEVATED
from agentogami.kernel.state.advisory import LockBusy

__all__ = ["MAX_KEY_CHARS", "SSE_HEADERS", "StartBody", "TryOutBody", "bearer", "create_app"]

logger = logging.getLogger(__name__)

HEALTH_DB_TIMEOUT_S = 2.0  # the health check's bound on `SELECT 1`: a slow database is `degraded`, not a hung probe
MAX_KEY_CHARS = 255  # Hermes gateway/platforms/api_server_runs.py L638-642: an Idempotency-Key is 1-255 characters

# The events route's headers, beside its `text/event-stream` media type: no cache and no proxy buffering, so each
# frame reaches the viewer as it is written. reference-app backend/app/api/v1/chat.py:_SSE_HEADERS (L48-52), the
# governance baseline, with `no-transform` (a proxy may not recompress or rewrite the stream); Hermes sends
# `no-cache` and the same `X-Accel-Buffering` (hermes-agent@0a374d167 gateway/platforms/api_server.py:_sse_headers,
# L1512). reference's `Connection: keep-alive` is left out: it is HTTP/1.1's default and a hop-by-hop header, which
# HTTP/2 forbids, and Hermes does not send it.
SSE_HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"}


def _plain(value: str) -> str:
    """`value`, if Postgres text can hold it: no NUL and no lone surrogate."""
    if "\x00" in value:
        raise ValueError("must not contain a NUL character")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("must be UTF-8 text (a lone surrogate is not)") from None
    return value


_Key = Annotated[str, StringConstraints(pattern=r"\S", max_length=MAX_KEY_CHARS), AfterValidator(_plain)]
SessionId = Annotated[str, Path(pattern=r"\S", max_length=MAX_KEY_CHARS), AfterValidator(_plain)]
RunId = Annotated[str, Path(), AfterValidator(_plain)]


# Pattern from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:_handle_runs (L620-700: one input, the
# Idempotency-Key, a replay answered 202 with the same run), with changes: a FastAPI body that forbids unknown
# fields, so no caller history (I11) and no principal field; the key is in the body (runtime-hosts.md's routes).
class StartBody(BaseModel):
    """The body of `POST /api/sessions/{session_id}/runs`: one user input, the request key, and `supersede` (a strict
    bool: a loose `"yes"` never cancels a run). The same rules as the runtime's `RunRequest`, so a body this accepts
    is never a 500 there."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    input: Annotated[str, StringConstraints(min_length=1), AfterValidator(_plain)]
    request_key: _Key
    supersede: bool = Field(default=False, strict=True)
    mode: Literal["work", "chat"] = "work"
    attachment_refs: list[Annotated[str, Field(strict=True, min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$")]] = Field(
        default_factory=list, max_length=MAX_ATTACHMENTS_ELEVATED, strict=True)
    # The start or the end of `input` (or all of it) that Studio composed for the person (a hand-off after an upload, a page
    # choice or a finished self-test, or the brief the Brain wrote on a "Start building" card), never typed by them; "" when they
    # typed it all. Only typed words are a client's request.
    platform_text: Annotated[str, AfterValidator(_plain)] = ""

    @model_validator(mode="after")
    def _platform_text_ends_input(self) -> "StartBody":
        if self.platform_text and not (self.input.endswith(self.platform_text) or self.input.startswith(self.platform_text)):
            raise ValueError("platform_text must be the start or the end of input")
        return self


class TryOutBody(StartBody):
    """The body of `POST /api/workspaces/{id}/agent/runs`: a start, and which conversation of the try-out it belongs to. None is
    the workspace's first one, as before the field existed; "Reset chat" sends a new ID, so the agent starts with nothing of the
    conversation the person left. The ID names a conversation of the workspace in the path and gives no access to one."""

    conversation: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$", max_length=32)] | None = None


class FreshBody(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    input: Annotated[str, StringConstraints(min_length=1), AfterValidator(_plain)]
    request_key: _Key


# What a team member reads on a route that does not admit members (Studio shows it; the person is signed in, not refused).
MEMBER_REFUSED = "Your team's owner manages this. As a member of the team you can talk to its agents."


class MemberRefusedAnswer(HTTPException):
    """`bearer`'s 403 for a team member. `create_app` answers it `{"detail": <sentence>, "code": "member"}`
    (`member_refused_answer`); an app without that handler still answers 403 (the default handler), never 401."""

    def __init__(self) -> None:
        super().__init__(403, MEMBER_REFUSED)


async def member_refused_answer(request: Request, error: Exception) -> JSONResponse:
    return JSONResponse({"detail": MEMBER_REFUSED, "code": "member"}, status_code=403, headers={"Cache-Control": "no-store"})


# What a team builder reads on a route only the account's owner may use (`hosts/team_roles.py`), with its next step. Studio words the
# code `owner_only` in the person's language and names the owner when the session knows them (ui/src/App.tsx `useRefusalWords`).
OWNER_ONLY = "Only the account's owner can do this. Ask the account's owner to do it for you."
# The same refusal on an operator route (the admin area): the account's owner cannot use it either, so it names what is needed.
OPERATOR_ONLY = "Operator access is required. Sign in with an operator account to do this."


class OwnerOnlyAnswer(HTTPException):
    """`bearer`'s 403 for a team builder on an owner-only route. `create_app` answers it `{"detail": <sentence>, "code":
    "owner_only"}` (`owner_only_answer`); an app without that handler still answers 403, never 401. The sentence is `OWNER_ONLY`,
    or `OPERATOR_ONLY` on an operator route."""

    def __init__(self, sentence: str = OWNER_ONLY) -> None:
        super().__init__(403, sentence)


async def owner_only_answer(request: Request, error: Exception) -> JSONResponse:
    sentence = error.detail if isinstance(error, OwnerOnlyAnswer) else OWNER_ONLY
    return JSONResponse({"detail": sentence, "code": "owner_only"}, status_code=403, headers={"Cache-Control": "no-store"})


def bearer(authenticator: Authenticator, *, allow_query_token: bool = False,
           admin: bool = False, team: bool = False) -> Callable[[Request], Awaitable[Principal]]:
    """The FastAPI dependency that gives a route its `Principal`, or answers 401. Async, so it runs on the loop and
    not in a thread. The refusal is logged with the method and the path, never the query string (which may
    hold a token) or a header. 02.43's events route passes `allow_query_token=True`. `admin=True` is for the routes under
    `/api/admin` only (`admin_bearer`): there a Google admin is the deployment's operator.

    A team member is refused 403 `{"code": "member"}` (`MemberRefused`) unless `team=True`, which only the allow-listed team
    routes pass; a team builder is refused 403 `{"code": "owner_only"}` (`OwnerOnly`) on every route `hosts/team_roles.py` does not
    list for builders (`tests/hosts/test_team_builder_gate.py` sweeps every route of the app for both)."""

    async def principal(request: Request) -> Principal:
        try:
            # `admin` and `team` are passed only where they are true, so an authenticator written before them still works elsewhere.
            return authenticator.authenticate(request, allow_query_token=allow_query_token, **({"admin": True} if admin else {}),
                                              **({"team": True} if team else {}))
        except MemberRefused:
            logger.warning("API request refused (a team member): %s %s", request.method, request.url.path)
            raise MemberRefusedAnswer() from None
        except OwnerOnly as refused:   # logged by the authenticator, with the account, the person's id and the route template
            raise OwnerOnlyAnswer(OPERATOR_ONLY if isinstance(refused, OperatorOnly) else OWNER_ONLY) from None
        except Unauthorized as refused:
            logger.warning("API request refused (%s): %s %s", refused, request.method, request.url.path)
            raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"}) from None

    return principal


def admin_bearer(authenticator: Authenticator) -> Callable[[Request], Awaitable[Principal]]:
    """`bearer` for a route under `/api/admin`: a person signed in with Google whose entry is `admin` is the
    deployment's operator principal here, and nowhere else. The ONLY caller that passes `admin=True`; the admin routers
    (`admin_routes`, `product_admin`) and the billing admin routes under `/api/billing/admin/*` (`billing.billing_routers`, which
    answers a non-operator 404) use it and nothing else does, so the operator identity cannot reach another route."""
    return bearer(authenticator, admin=True)


async def host_is_healthy(request: Request, kernel: Kernel) -> bool:
    """What `GET /api/healthz` answers, as a boolean: the worker and scanner loops run and the database answers
    `SELECT 1` within `HEALTH_DB_TIMEOUT_S`. The admin panel's system card reads it too."""
    loops_alive = getattr(request.app.state, "loops_alive", None)
    if loops_alive is not None and not loops_alive():
        logger.warning("health check: the worker or the scanner is not running")
        return False
    try:
        async def select_one() -> None:
            async with kernel.host.engine.connect() as connection:
                await connection.execute(text("SELECT 1"))

        await asyncio.wait_for(select_one(), HEALTH_DB_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - any failure is "degraded"; the cause stays out of the body
        logger.warning("health check: the database did not answer")
        return False
    return True


_LOAD_DELIVERY = object()


def session_off_router(authenticator: Authenticator | None = None) -> APIRouter:
    """`GET /api/auth/session` of a host without `identity.google`: 200 and nobody signed in, never a 401. With
    Google on, `google_signin.auth_router` answers the same shape with the session in it. A request that carries a bearer
    token also gets `token_operator` (`auth.token_is_operator`), so Studio sends no admin read for a token that is not an
    operator's."""
    router = APIRouter(prefix="/api/auth")

    @router.get("/session")
    async def session(request: Request) -> JSONResponse:
        from agentogami.hosts.auth import token_is_operator

        body: dict[str, Any] = {"google": False, "signed_in": False, "email": None, "name": None, "team": False, "role": None,
                                "team_owner_email": None, "operator": False}
        if (token := token_is_operator(authenticator, request)) is not None:
            body["token_operator"] = token
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    return router


def create_app(kernel: Kernel, authenticator: Authenticator, *, stop: asyncio.Event | None = None,
               products: ProductServices | None = None, _credential_http_probes=(),
               _credential_http_client_factory=None, knowledge=None, delivery=_LOAD_DELIVERY, billing=None) -> FastAPI:
    """The API on `kernel`, its callers authenticated by `authenticator` (the module docstring). `stop` is the host's
    stop (`serve`'s): once it is set, every open events stream ends, without `: stream closed`; `serve` sets it before
    uvicorn's shutdown starts. `products` holds the retained workspace/vault stores (05.10); the default opens
    workspace files lazily, and serve supplies its configured stores from off-loop startup. No OpenAPI/docs routes
    unless the client's delivery file (`hosts/delivery.py`, 05.53) switches them on: `delivery` is that file's
    `DeliveryConfig` (loaded from the client's root by default; `None` is "none of the surfaces"). `billing` is the platform's
    billing object (`hosts/billing_port.py`): its routes are mounted by the host plugin that brought it (`services.billing_provider`);
    without it (the default) there is no billing route."""
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    viewer = Annotated[Principal, Depends(bearer(authenticator, allow_query_token=True))]
    configured_products = getattr(kernel, "_products", None)
    if configured_products is not None and products is not None and products is not configured_products:
        raise ValueError("API and kernel require the same trusted product services")
    router = APIRouter(prefix="/api")

    @router.get("/healthz")
    async def healthz(request: Request) -> JSONResponse:
        healthy = await host_is_healthy(request, kernel)
        return JSONResponse({"status": "ok" if healthy else "degraded"}, status_code=200 if healthy else 503)

    # Pattern from hermes-agent@0a374d167 gateway/platforms/api_server.py:_require_auth (L989-997: the auth check runs
    # first and its 401 is the answer, not the handler's), with changes: a FastAPI dependency on `bearer` (FastAPI
    # calls `bearer` once per request, for this and for the route), so a body is read and validated only for a caller
    # with a valid token. A body parameter would be read before any dependency, so invalid JSON was 422 without one.
    async def parsed_body(request: Request, model):
        raw = await request.body()
        try:
            data = _json_body(raw, request.headers.get("content-type"))
        except ValueError:  # `json.JSONDecodeError`, or bytes that are not UTF-8 (`UnicodeDecodeError`)
            invalid = {"type": "json_invalid", "loc": ("body",), "msg": "JSON decode error"}
            raise RequestValidationError([invalid]) from None
        try:
            return model.model_validate(data)
        except ValidationError as refused:
            errors = refused.errors(include_url=False, include_input=False, include_context=False)
            raise RequestValidationError([{**error, "loc": ("body", *error["loc"])} for error in errors]) from None

    async def start_body(request: Request, _principal: actor) -> StartBody:
        return await parsed_body(request, StartBody)

    async def try_out_body(request: Request, _principal: actor) -> TryOutBody:
        return await parsed_body(request, TryOutBody)

    async def fresh_body(request: Request, _principal: actor) -> FreshBody:
        return await parsed_body(request, FreshBody)

    async def vaulted(principal: Principal, words: str, request_key: str) -> str:
        """A person's own message with each key they pasted moved into their vault and a reference in its place
        (hosts/pasted_keys.py). A developer key's caller is no person at a Studio card: the kernel's admission drops theirs."""
        from agentogami.contracts import PrincipalKind
        from agentogami.kernel.events.pasted_keys import mask_pasted_keys
        if (principal.kind is not PrincipalKind.USER or principal.subject_id.startswith(DEVELOPER_SUBJECT_PREFIX)
                or mask_pasted_keys(words) == words):
            return words   # (a message with no key does not load the vault step: the served host's module list stays as it was)
        from agentogami.hosts.pasted_keys import vault_pasted_keys
        return await vault_pasted_keys(getattr(app.state, "credentials", None), principal, words, request_key)

    @router.post("/runs/{run_id}/continue-fresh")
    async def continue_fresh(run_id: RunId, body: Annotated[FreshBody, Depends(fresh_body)], principal: actor):
        body = body.model_copy(update={"input": await vaulted(principal, body.input, body.request_key)})
        fresh = await kernel.runtime._continue_fresh(run_id, principal, body.input, body.request_key)
        return JSONResponse({"run_id": fresh}, status_code=202)

    @router.post("/sessions/{session_id}/runs")
    async def start(
        session_id: SessionId, body: Annotated[StartBody, Depends(start_body)], principal: actor
    ) -> JSONResponse:
        from agentogami.hosts.attachments import refuse_too_many_attachments
        from agentogami.hosts.erased_replay import refuse_erased_start
        from agentogami.hosts.home_conversation import refuse_reserved_session
        from agentogami.hosts.workspace_sessions import owned_workspace
        # BF.1 (brain-first-studio §3.1): `home:` and `report:` are host-owned; a caller naming one gets the foreign 404.
        refuse_reserved_session(session_id)
        await refuse_too_many_attachments(kernel, principal, body.attachment_refs, body.request_key)   # 4 for most, 8 for an admin or a paid account
        body = body.model_copy(update={"input": await vaulted(principal, body.input, body.request_key)})   
        # S5: an erased request key is answered from its receipt before any workspace lookup.
        await refuse_erased_start(kernel.host.units, principal, session_id, body.input, body.request_key,
            body.supersede, mode=body.mode if "mode" in body.model_fields_set else None,
            attachment_refs=body.attachment_refs)
        # 05.49: with no product layer (hosts/services.py) a session names no workspace.
        workspace = (None if app.state.products is None
                     else await owned_workspace(app.state.products, kernel.host.units, principal, session_id))
        mode = body.mode
        selection = None
        if "mode" not in body.model_fields_set and workspace is not None:
            
            # advanced_tools_exposed (L204-218): snapshot the selection once per turn.
            # Explicit modes stay explicit; only kernel policy can grant authority.
            from agentogami.hosts.session_mode import selected_session_mode
            selection = await selected_session_mode(app.state.products, kernel.host.units, principal,
                workspace.workspace_id, session_id)
        selected_mode = selection is not None
        if selected_mode:
            mode = selection["selected_mode"]
        if workspace is not None and not session_id.startswith("agent:"):
            # W6 review (H3-01 stopgap): a workspace conversation stuck at its model's context limit continues in a
            # fresh one (03.17), which the Studio follows as the workspace's newest; the person is asked nothing.
            from agentogami.hosts.workspace_sessions import stuck_on_context
            stuck = await stuck_on_context(kernel.host.units, principal, session_id, body.request_key)
            if stuck is not None:
                if body.attachment_refs:
                    # Attachments belong to the conversation they were added to (attachment_sources.session_id).
                    raise HTTPException(409, "This conversation is full, so it continues in a new conversation. Send "
                                             "the message without the files first, then attach them there.")
                fresh = await kernel.runtime._continue_fresh(stuck, principal, body.input, body.request_key)
                await _mark_platform_text(principal, workspace, fresh, body.input, body.platform_text)
                return JSONResponse({"run_id": fresh}, status_code=202)
        try:
            run_id = await kernel.runtime._start_authenticated(
                principal, session_id, body.input, body.request_key, body.supersede, mode=mode,
                attachment_refs=body.attachment_refs,
                _workspace=workspace,
                _selected_mode=selected_mode,
            )
        except GuardViolation:
            raise HTTPException(403, "run start refused") from None
        except Conflict as conflict:
            if conflict.kind is ConflictKind.SESSION_BUSY and workspace is not None and conflict.active_run_id:
                # The client's turn wins over the platform's turn after a build: it is stopped, and the message Studio
                # queues on this answer is admitted once it ends (a conversation still runs one turn at a time)
                from agentogami.hosts.improve_after_build import stop_for_client
                await stop_for_client(kernel, principal, session_id, conflict.active_run_id)
            raise
        await _mark_platform_text(principal, workspace, run_id, body.input, body.platform_text)
        return JSONResponse({"run_id": run_id}, status_code=202)

    async def _mark_platform_text(principal, workspace, run_id, input_of, text) -> None:
        """Record, from this request, how much of the admitted run's input Studio composed (a replay records nothing more)."""
        if workspace is None or not text:
            return
        from agentogami.hosts.quality_client_requests import record_platform_text
        store = await asyncio.to_thread(app.state.products.owned, principal, workspace.workspace_id)
        end = input_of.endswith(text)
        await asyncio.to_thread(record_platform_text, store, workspace.workspace_id, run_id, 0 if end else len(text),
                                len(text) if end else 0)

    @router.get("/runs/{run_id}")
    async def result(run_id: RunId, principal: actor) -> JSONResponse:
        current = await kernel.runtime.result(run_id, principal)
        if principal.subject_id.startswith(DEVELOPER_SUBJECT_PREFIX):
            # A developer key (the platform's public `/v1/runs/<id>`) reads the run as `/v1/chat/completions` tells it
            # (hosts/developer_gateway.py:run_view): the waiting sentence, the refusal sentence, no half-written text, no cost.
            from agentogami.hosts.developer_gateway import run_view
            shown = getattr(app.state, "delivery", None)
            language = shown.widget.language if shown is not None and shown.widget is not None else "auto"
            return JSONResponse(await run_view(kernel, principal, current, language))
        return JSONResponse(current.model_dump(mode="json"))

    @router.post("/workspaces/{workspace_id}/agent/runs")
    async def start_designed(workspace_id: str, body: Annotated[TryOutBody, Depends(try_out_body)],
                             principal: actor) -> JSONResponse:
        from agentogami.hosts.attachments import refuse_too_many_attachments
        from agentogami.hosts.erased_replay import refuse_erased_start
        from agentogami.hosts.workspace_sessions import owned_workspace
        await refuse_too_many_attachments(kernel, principal, body.attachment_refs, body.request_key)
        body = body.model_copy(update={"input": await vaulted(principal, body.input, body.request_key)})   
        # ProductServices owns the association; no request field names a ref.
        session_id = f"agent:{workspace_id}" + (f":{body.conversation}" if body.conversation else "")
        if app.state.products is None:
            raise NotFound("no owned workspace")  # 05.49: no product layer, no workspaces
        await refuse_erased_start(kernel.host.units, principal, session_id, body.input, body.request_key,
            body.supersede, mode=body.mode if "mode" in body.model_fields_set else None,
            attachment_refs=body.attachment_refs)
        await asyncio.to_thread(app.state.products.owned, principal, workspace_id)
        workspace = await owned_workspace(app.state.products, kernel.host.units, principal, session_id)
        selection = None
        if "mode" not in body.model_fields_set:
            from agentogami.hosts.session_mode import selected_session_mode
            selection = await selected_session_mode(app.state.products, kernel.host.units, principal,
                workspace_id, session_id)
        mode = body.mode if selection is None else selection["selected_mode"]
        try:
            run_id = await kernel.runtime._start_authenticated(principal, session_id, body.input,
                body.request_key, body.supersede, mode=mode, attachment_refs=body.attachment_refs,
                _workspace=workspace, _selected_mode=selection is not None)
        except GuardViolation:
            raise HTTPException(403, "run start refused") from None
        return JSONResponse({"run_id": run_id}, status_code=202)

    @router.get("/workspaces/{workspace_id}/agent/runs/{run_id}")
    async def designed_result(workspace_id: str, run_id: RunId, principal: actor) -> JSONResponse:
        from agentogami.hosts.work_result import workspace_run_result
        from agentogami.kernel.policy import scope_of
        from agentogami.kernel.runtime.workspace_reads import verified_workspace
        from agentogami.kernel.state.erased import require_not_erased
        if app.state.products is None:
            raise NotFound("no owned workspace run")  # 05.49: no product layer, no workspaces
        await asyncio.to_thread(app.state.products.owned, principal, workspace_id)
        # Reuse the same canonical admission/request-chain verifier as starts
        # and fresh continuations; a session spelling alone grants no access.
        async with kernel.host.units(scope_of(principal)) as uow:
            # S5: after the owner check above (a receipt is tenant-scoped, so checking first would let
            # another subject tell an erased run id from a missing one), before any `runs` decode.
            await require_not_erased(uow, run_id)
            run = await uow.runs.get(run_id)
            if (run.principal.subject_id, run.principal.kind) != (principal.subject_id, principal.kind):
                raise NotFound("no owned workspace run")
            workspace = await verified_workspace(uow, run)
            if workspace is None or workspace.workspace_id != workspace_id:
                raise NotFound("no owned workspace run")
        # P39: with the sources of a finished answer, for a Try-it chat to show.
        return JSONResponse(await workspace_run_result(kernel, principal, workspace_id, run_id, cited=True))

    # Pattern from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:_handle_run_events (L1064-1153: the
    # auth check, then the owner check as a 404 (L1067-1072), before the response is prepared; the cursor from
    # `Last-Event-ID` or the query (L1084-1088); the subscriber attached before the replay is read (L1089); an error
    # once the response started is logged and ends the body without `: stream closed` (L1144-1148)) and
    # reference-app backend/app/api/v1/chat.py:stream_active_run (L439-467: the owner checked, then a
    # `StreamingResponse` over a relay that only reads; L59-72: "The run keeps executing in its own detached task
    # even if this relay is cancelled by a client disconnect"), with changes: the run is checked by
    # `Runtime.result`, the JSON route's own check (404 for another tenant's run or another subject's, where
    # reference answers 403); the cursor stream replays from the outbox, and the deltas are merged into the same body.
    @router.get("/runs/{run_id}/events")
    async def events(run_id: RunId, request: Request, principal: viewer) -> StreamingResponse:
        cursor = parse_cursor(request.headers.get("last-event-id"), request.query_params.get("after_seq"))
        await kernel.runtime.result(run_id, principal)  # NotFound (404) or StateUnavailable (503), before any byte
        from agentogami.hosts.auth import still_signed_in
        return StreamingResponse(
            _relay(kernel, principal, run_id, cursor, stop,
                   recheck=lambda: still_signed_in(authenticator, request, principal, allow_query_token=True)),
            media_type="text/event-stream", headers=SSE_HEADERS
        )

    @router.post("/runs/{run_id}/cancel")
    async def cancel(run_id: RunId, principal: actor) -> JSONResponse:
        # Pattern from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:_handle_stop_run (L1260-1261: a
        # stop of a run that already ended answers its status), with changes: the runtime's cancel stays idempotent and
        # still flags any live run under an ended one; only the answer differs (200 with the terminal status, not 202).
        before = await kernel.runtime.result(run_id, principal)  # NotFound (404) as for cancel
        await kernel.runtime.cancel(run_id, principal)
        if before.status in TERMINAL_RUN_STATUSES:
            return JSONResponse({"run_id": run_id, "status": before.status.value})
        return JSONResponse({"run_id": run_id}, status_code=202)

    @router.post("/runs/{run_id}/resume")
    async def resume(run_id: RunId, principal: actor) -> JSONResponse:
        await kernel.runtime.resume(run_id, principal)
        return JSONResponse({"run_id": run_id}, status_code=202)

    @router.get("/runs/{run_id}/inspect")
    async def inspect(run_id: RunId, principal: actor) -> JSONResponse:
        return JSONResponse((await kernel.runtime.inspect(run_id, principal)).model_dump(mode="json"))

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.state.loops_alive = None  # `serve` sets the worker and scanner liveness once they run
    app.include_router(router)
    from agentogami.hosts.approval_routes import approval_router
    requirements = getattr(kernel, "act_requirements", None)
    approval_factory = approval_router if requirements is None else requirements.approval_endpoint
    app.include_router(approval_factory(kernel, authenticator))
    from agentogami.hosts.policy_routes import policy_router
    app.include_router(policy_router(kernel, authenticator))
    from agentogami.hosts.task_control_routes import task_control_router   # A person's list, Pause, Resume and Stop of their tasks
    app.include_router(task_control_router(kernel, authenticator))
    from agentogami.hosts.product import product_services
    # 05.49: the product layer (Studio's routes on the workspace store) is a client's service (hosts/services.py): a
    # deployment where no client brought one has none, and the routes below that need it are not mounted.
    app.state.products = product_services(kernel) if products is None else products
    studio = app.state.products is not None
    if studio:
        # A person records what an unknown write of their own workspace's run did (Studio's; a deployment with no
        # product layer has no workspace, so a person there has nothing to answer: the operator's `agentogami reconcile` is its path)
        from agentogami.hosts.unknown_routes import unknown_router
        app.include_router(unknown_router(kernel, authenticator))
        from agentogami.hosts.product_routes import product_routers
        if getattr(kernel, "_spec_routes", None) is not None:
            kernel._spec_routes._products = app.state.products
        for product_router in product_routers(app.state.products, authenticator, kernel=kernel):
            app.include_router(product_router)
    from agentogami.hosts.admin_routes import admin_router
    app.include_router(admin_router(kernel, authenticator, studio=studio))
    # `GET /api/auth/session` is always there (Studio asks it before it shows a sign-in); the Google routes, and the
    # module that holds them, only with `identity.google`.
    google = getattr(authenticator, "google", None)
    if google is None:
        app.include_router(session_off_router(authenticator))
    else:
        from agentogami.hosts.google_signin import auth_router
        app.include_router(auth_router(google, authenticator))
    if getattr(authenticator, "owner", None) is not None:  # the agent appliance's owner (Docker feature step 3)
        from agentogami.hosts.owner_access import owner_router
        app.include_router(owner_router(authenticator.owner))
        overlay = getattr(kernel.host.settings, "model_overlay", None)
        provider_keys = getattr(kernel.host.secrets, "provider_keys", None)
        if overlay is not None and provider_keys is not None:  # its model screen (step 4)
            from agentogami.hosts.model_portal import model_router
            app.include_router(model_router(authenticator.owner, provider_keys, kernel.host.secrets,
                                            settings=kernel.host.settings, client_root=kernel.client.root,
                                            env=kernel.client.env,
                                            overlay_path=overlay, stop=stop))
    if studio:
        from agentogami.hosts.workspace_telemetry import workspace_telemetry_router
        app.include_router(workspace_telemetry_router(app.state.products, authenticator))
        from agentogami.hosts.agent_home import agent_home_router
        app.include_router(agent_home_router(kernel, app.state.products, authenticator))
        from agentogami.hosts.home_conversation import home_router   # BF.1: the person's Home conversation
        app.include_router(home_router(kernel, app.state.products, authenticator))
        from agentogami.hosts.account_day_limit import day_limit_router   # why a turn stopped on its budget, and what lifts it
        app.include_router(day_limit_router(kernel, authenticator))
        from agentogami.hosts.workspace_transcripts import workspace_transcripts_router
        app.include_router(workspace_transcripts_router(kernel, app.state.products, authenticator))
        from agentogami.hosts.session_mode import session_mode_router
        app.include_router(session_mode_router(app.state.products, authenticator, kernel.host.units))
        from agentogami.hosts.buildspec_validation import buildspec_validation_router
        app.include_router(buildspec_validation_router(kernel, app.state.products, authenticator))
        from agentogami.hosts.blueprint import blueprint_router
        app.include_router(blueprint_router(kernel, app.state.products, authenticator))
        from agentogami.hosts.rollback_routes import rollback_router
        app.include_router(rollback_router(kernel, app.state.products, authenticator))
        from agentogami.hosts.purpose_confirmation import purpose_confirmation_router
        app.include_router(purpose_confirmation_router(kernel, app.state.products, authenticator))
        from agentogami.hosts.project_record import project_record_router   # RF-22: PROJECT.md, derived on read
        app.include_router(project_record_router(kernel, app.state.products, authenticator))
        # 05.37/05.38: the owner's spec review, Deliver click, the page-choice card (05.59) and ingest reads (owner-only, engine records).
        # A kernel with no composer (a test's stand-in) has no spec to review: no designer routes. A real kernel always has one.
        if getattr(kernel, "composer", None) is not None:
            from agentogami.hosts.brain_designer_facts import designer_cards_router
            app.include_router(designer_cards_router(kernel, app.state.products, authenticator))
        from agentogami.hosts.client_export_routes import client_export_router
        # On a deployment that self-tests its builds, the client's export follows Go live's quality gate
        export_gate = None
        if getattr(kernel, "_quality_evaluation", None) is not None and getattr(kernel, "composer", None) is not None:
            from agentogami.hosts.brain_designer_facts import export_gate_for
            export_gate = export_gate_for(kernel, app.state.products, authenticator)
        app.include_router(client_export_router(kernel, app.state.products, authenticator, gate=export_gate))
        # Issue #111 / the owner's copy routes exist only behind the deployment switch; the carried-report click and the
        # readers stay, so a copy already published is not stranded. Switched off: a plain 404, like a route that is not there.
        from agentogami.hosts.agent_copy_origins import copy_enabled
        from agentogami.hosts.agent_copy_routes import copy_router
        if copy_enabled():
            app.include_router(copy_router(kernel, app.state.products, authenticator, retirement=lambda: app.state.workspace_retirement))
        # The Connect panel's routes, and the public proxy at /agents/<slug>/v1 (only on a server that serves agents and has
        # the developer platform's settings; without them the proxy mounts nothing).
        from agentogami.hosts.agent_gateway import mount_gateway
        from agentogami.hosts.developer_keys import developer_keys_router
        from agentogami.hosts.golive import golive_for
        live = golive_for(kernel, app.state.products, authenticator)
        app.include_router(developer_keys_router(kernel, app.state.products, authenticator, live, live.gateway))
        mount_gateway(app, kernel, live, live.gateway, authenticator=authenticator)
        from agentogami.hosts.identity_registry import team_invites_on
        if team_invites_on() and getattr(authenticator, "registry", None) is not None and authenticator.registry.team_enabled:
            # Team invites (hosts/team_routes.py); switched off, none of the routes exists (a plain 404)
            from agentogami.hosts.team_routes import team_router
            app.include_router(team_router(kernel, app.state.products, authenticator, live))
        app.state.golive = live   # the live agents, for a host plugin that serves or charges them (hosts/services.py)
        # The providers, BYOK egress and re-index routes are the deployment's own (one client id); a kernel without host settings
        # (a test's stand-in) has none of them, the way a kernel without a composer has no designer routes. A real kernel always has one.
        if getattr(getattr(getattr(kernel, "host", None), "settings", None), "client_id", None) is not None:
            # WP2/WP3: unified Studio model providers, BYOK egress proxy & zero-downtime knowledge re-index routes.
            from agentogami.hosts.byok_egress import byok_egress_router
            from agentogami.hosts.provider_api import provider_api_router
            from agentogami.hosts.tenant_providers import TenantProviderStore
            tenant_provider_store = TenantProviderStore()
            app.include_router(provider_api_router(
                kernel, app.state.products, authenticator, tenant_store=tenant_provider_store, billing=billing))
            gw_master = (
                live.gateway.secret.decode("utf-8")
                if getattr(live, "gateway", None) is not None
                else (os.environ.get("AGENTOGAMI_SECRET_DEVELOPER_GATEWAY") or None)
            )

            async def _byok_workspace_owner(ws_id: str) -> str | None:
                def _read_owner() -> str | None:
                    ws_store = None if app.state.products is None else app.state.products.store()
                    if ws_store is None:
                        return None
                    try:
                        ws_store.status_projection(ws_id)
                        binding = ws_store.status(ws_id).get("principal")
                    except (KeyError, OSError, UnicodeError, ValueError, TypeError, RecursionError):
                        return None
                    if (isinstance(binding, dict)
                            and binding.get("client_id") == kernel.host.settings.client_id
                            and isinstance(binding.get("tenant_id"), str)
                            and binding["tenant_id"]):
                        return binding["tenant_id"]
                    return None
                return await asyncio.to_thread(_read_owner)

            app.include_router(byok_egress_router(
                kernel, tenant_provider_store, gateway_master_secret=gw_master, workspace_owner_fn=_byok_workspace_owner))
            host_engine = getattr(getattr(kernel, "host", None), "engine", None)
            k_store = getattr(knowledge, "store", None)
            if k_store is None and host_engine is not None:
                from agentogami.capabilities.knowledge.store import KnowledgeStore
                k_store = KnowledgeStore(host_engine)
            if k_store is not None:
                from agentogami.hosts.knowledge_reindex import ReindexManager, build_reindex_embed_batch, knowledge_reindex_router
                reindex_mgr = ReindexManager(k_store, build_reindex_embed_batch(kernel, tenant_provider_store))
                app.include_router(knowledge_reindex_router(reindex_mgr, bearer(authenticator), app.state.products))
    from agentogami.hosts.question_context import question_context_router
    app.include_router(question_context_router(kernel, authenticator))
    from agentogami.hosts.approval_routes import approval_service
    app.state.approval_service = approval_service(kernel, authenticator)
    if studio:
        from agentogami.hosts.inbox import inbox_router
        app.include_router(inbox_router(kernel, authenticator))
    from agentogami.hosts.credentials import CredentialService
    from agentogami.hosts.credential_routes import credential_router
    # D5: the deployment's WooCommerce probe belongs to the credential routes too, so the key pair a person saves on the
    # card is tested (and its success recorded) against the exact probe the shop's host reads with.
    woo = getattr(kernel, "_woocommerce", None)
    woo_probes = () if woo is None else (woo._probe,)
    app.state.credentials = CredentialService(kernel, authenticator,
        _http_probes=(*_credential_http_probes, *(p for p in woo_probes if p not in _credential_http_probes)),
        _http_client_factory=_credential_http_client_factory)
    app.include_router(credential_router(authenticator, app.state.credentials))
    # item C2: "Sign in" to a client's MCP server (start, callback, status); the callback has no bearer by design
    from agentogami.hosts.mcp_oauth_routes import mount_for
    app.include_router(mount_for(kernel, authenticator, app.state.credentials, platform=studio))
    from agentogami.hosts.credential_introspection import CredentialIntrospection
    from agentogami.hosts.credential_action_routes import credential_action_router
    app.state.credential_introspection = CredentialIntrospection(app.state.credentials)
    app.include_router(credential_action_router(authenticator, app.state.credential_introspection))
    from agentogami.hosts.credential_invite_routes import credential_invite_router, helper_router
    from agentogami.hosts.credential_invites import CredentialInvites
    app.state.credential_invites = CredentialInvites(kernel, authenticator, app.state.credentials)
    app.include_router(credential_invite_router(authenticator, app.state.credential_invites))
    app.include_router(helper_router(app.state.credential_invites))  # 05.56: /c/{token}, the one unauthenticated card
    if kernel._brain_services is not None:
        kernel._brain_services.attach_credentials(app.state.credentials, app.state.credential_introspection)
    if studio:
        from agentogami.hosts.workspace_events import workspace_events_router
        app.include_router(workspace_events_router(app.state.products, authenticator, stop=stop))
        from agentogami.hosts.attachments import attachments_router
        attachments = attachments_router(kernel, app.state.products, authenticator)
        app.include_router(attachments)
        app.state.upload_slots = attachments.upload_slots   # the uploads in flight (hosts/attachments.py UploadSlots): a test reads it
        # S10: the owner's workspace deletion (preview + DELETE); it proves the very write ports mounted above.
        from agentogami.hosts.workspace_deletion import workspace_deletion_router, workspace_retirement
        app.state.workspace_retirement = workspace_retirement(
            kernel, app.state.products, authenticator, attachment_writes=(attachments.owned_writes,))
        app.include_router(workspace_deletion_router(app.state.workspace_retirement, authenticator))
    if knowledge is not None:
        from agentogami.hosts.knowledge_routes import knowledge_router
        app.include_router(knowledge_router(authenticator, knowledge))
    door_sandbox = getattr(kernel, "_code_sandbox", None)
    if (door_sandbox is not None and door_sandbox.door_connector is not None
            and "code_sandbox" in kernel.spec.capabilities):
        # S2 / a door's agent with the code sandbox takes a person's files into the sandbox and hands its own back.
        from agentogami.hosts.sandbox_files import SandboxFiles, sandbox_files_router
        app.include_router(sandbox_files_router(kernel, authenticator, SandboxFiles(door_sandbox.door_connector)))
    from agentogami.hosts.feedback import FeedbackService, staff_feedback_router
    app.state.feedback_service = FeedbackService(kernel, authenticator)
    if studio:
        # 05.58 / the Studio's read-through to an agent's conversations, and "Make this a test case". The review set's
        # read also settles imported live items the served agent has since erased (`LiveItems.reconcile`).
        from agentogami.hosts.studio_conversations import LiveItems, studio_conversations_router
        live_items = LiveItems(kernel, app.state.products, authenticator, app.state.feedback_service)
        app.include_router(staff_feedback_router(kernel, app.state.products, authenticator, app.state.feedback_service,
                                                 before_review=live_items.reconcile))
        app.include_router(studio_conversations_router(kernel, app.state.products, authenticator, app.state.feedback_service,
                                                       live=live_items, billing=billing))   # Costs in the client's credits
        # RF-53: the live Inbox, the cards the live agents wait on, decided by the client's staff through the deployer.
        from agentogami.hosts.live_inbox import live_inbox_router
        app.include_router(live_inbox_router(kernel, app.state.products, authenticator, app.state.feedback_service,
                                             golive=live_items.golive, reader=live_items.reader))
        # Studio redesign slice 12: Home's digest, the Conversations strip's numbers for every live agent in one call.
        from agentogami.hosts.home_digest import home_digest_router
        app.include_router(home_digest_router(kernel, app.state.products, authenticator, app.state.feedback_service, live_items,
                                              billing=billing))
        # A live internal agent's webhook triggers (the owner's routes) and the public door an outside system calls.
        from agentogami.hosts.webhooks import webhooks_router
        app.include_router(webhooks_router(kernel, app.state.products, authenticator, live_items.golive, reader=live_items.reader))
        # The staff's notices of a live agent that waits (the platform's relay sends them, hosts/live_notices.py)
        from agentogami.hosts.live_notices import NOTICES, Notices, live_notices_router
        platform_mail = getattr(kernel, "_platform_mail", None)
        notices = platform_mail.notices if platform_mail is not None else Notices(app.state.products.root / NOTICES)
        cards = getattr(kernel, "_email", None)
        authority = getattr(getattr(kernel, "composer", None), "_authority", None)
        if cards is None and authority is not None:   # the route only reads the person's own mail account cards (no password)
            from agentogami.hosts.email import EmailHost
            cards = EmailHost(app.state.credentials, authority=authority,
                              client_id=kernel.host.settings.client_id, spec_owner=lambda name: None)
        app.include_router(live_notices_router(app.state.products, authenticator, app.state.feedback_service, notices, cards))
    email_host = getattr(kernel, "_email", None)
    if email_host is not None and getattr(email_host, "relay", None) is not None:
        # A Go live agent's email outbox, which only the deployer reads and answers for the platform (staff token only)
        from agentogami.hosts.email_relay import email_relay_router
        app.include_router(email_relay_router(authenticator, app.state.feedback_service, email_host.relay))
    token_relay = getattr(getattr(kernel, "_client_mcp", None), "_token_relay", None)
    if token_relay is not None:
        # A Go live agent's asks for its signed-in MCP servers' tokens, which only the deployer reads and answers (staff token only)
        from agentogami.hosts.mcp_token_relay import mcp_token_router
        app.include_router(mcp_token_router(authenticator, app.state.feedback_service, token_relay))
    # One key for the conversation handles when the deployment has no widget secret or sealing key, shared by the staff
    # conversation reads and the appliance's console, so a handle one gives opens in the other.
    app.state.conversation_key_fallback = secrets.token_bytes(32)
    delivery_cors = _mount_delivery(app, kernel, authenticator, stop, delivery)
    if getattr(authenticator, "owner", None) is not None:  # the agent appliance's console reads (Docker feature step 5)
        from agentogami.hosts.console import console_router
        app.include_router(console_router(kernel, authenticator.owner, gate=getattr(app.state, "widget_gate", None),
                                          stop=stop, fallback=app.state.conversation_key_fallback))
    # Host plugins an operator installed (`host:` entries of `agentogami.services`, hosts/services.py): none unless installed.
    from agentogami.hosts.services import mount_host_plugins
    app.state.host_plugins = mount_host_plugins(app, kernel=kernel, authenticator=authenticator, billing=billing)
    if billing is not None:   # a builder reads the balance, whichever billing mounted it; every other billing route is the owner's
        from agentogami.hosts.team_roles import BILLING_BUILDER_ROUTES, allow_builders
        for method, template in BILLING_BUILDER_ROUTES:
            allow_builders(app, method, template)
    app.add_exception_handler(MemberRefusedAnswer, member_refused_answer)   # A team member, 403 {"code": "member"}
    app.add_exception_handler(OwnerOnlyAnswer, owner_only_answer)   # A team builder on an owner-only route, 403 {"code": "owner_only"}
    app.add_exception_handler(StartRefused, _start_refused)
    app.add_exception_handler(NotFound, _not_found)
    app.add_exception_handler(Conflict, _conflict)
    app.add_exception_handler(IncompatibleContract, _incompatible)
    app.add_exception_handler(SpecRejected, _spec_refused)
    app.add_exception_handler(StateUnavailable, _unavailable)
    app.add_exception_handler(RequestValidationError, _invalid)
    # Re-look I-3 of reference run 9's hang fix: a bounded wait that ran out is busy, not a fault (500) and not a bad
    # request (400): 503 with a short retry message. Starlette picks a handler by the exception's MRO, so WorkspaceBusy's
    # wins over WorkspaceError's 400 below whatever the order.
    app.add_exception_handler(LockBusy, _busy)
    if studio:
        # Only the product layer raises WorkspaceBusy, so only its app imports the brain package (05.49 / the core
        # runs without it; tests/fixtures/core_imports_brain.txt lists this file as "lazy").
        from brain.ext.workspace import AuthorityError, WorkspaceBusy, WorkspaceError
        app.add_exception_handler(WorkspaceBusy, _busy)
        app.add_exception_handler(AuthorityError, _product_authority)
        app.add_exception_handler(WorkspaceError, _product_refusal)
        from brain.ext.vault import VaultError
        from brain.ext.connections import ConnectionError_
        app.add_exception_handler(VaultError, _product_refusal)
        app.add_exception_handler(ConnectionError_, _product_refusal)
    app.add_middleware(_Guard, max_body_bytes=kernel.host.settings.max_body_bytes)
    if delivery_cors is not None:
        from agentogami.hosts.delivery_widget import widget_cors
        widget_cors(app, delivery_cors)  # added after the guard, so it is the outermost layer
    ui_dir = getattr(kernel.host.settings, "ui_dir", None)
    if ui_dir is not None:  # one port: the UI files and nginx's headers, outside everything, where nginx would be
        from agentogami.hosts.ui_files import OnePort
        app.add_middleware(OnePort, folder=ui_dir)
    return app


def _mount_delivery(app: FastAPI, kernel: Kernel, authenticator: Authenticator, stop, delivery):
    """05.53: the integration surfaces the client's delivery file switches on (`hosts/delivery.py`). Returns the
    widget's gate when the public chat channel is mounted (its CORS layer goes outermost), else `None`. A delivery that
    does not fit the agent raises `DeliveryRefused` here, so the host never starts with it."""
    from agentogami.hosts.delivery import DeliveryRefused, channel_problems, docs_router, load_delivery
    if delivery is _LOAD_DELIVERY:
        # A kernel with no client root (a test's stand-in) has no delivery file: delivery stays off. A real kernel always
        # has `client.root`, so the real host path loads, validates and refuses exactly as before.
        root = getattr(getattr(kernel, "client", None), "root", None)
        delivery = None if root is None else load_delivery(kernel.client)
    app.state.delivery = delivery  # the appliance console's channels screen reads it (hosts/console.py)
    if delivery is None:
        return None
    problems = channel_problems(kernel.spec, kernel.client.deploy, delivery)
    if problems:
        raise DeliveryRefused("delivery", problems[0])
    gate = None
    team_gate = None
    if delivery.widget is not None and delivery.widget.team:
        # A team chat serves only the members the platform names beside this agent's gateway secret; without its digest
        # nobody could ever be let in, so the host does not start half-configured
        from agentogami.hosts.developer_gateway import DIGEST_VAR
        from agentogami.hosts.delivery_widget import WidgetGate
        digest = (os.environ.get(DIGEST_VAR) or "").strip()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise DeliveryRefused("delivery", f"a team chat needs the platform gateway's digest in {DIGEST_VAR}")
        team_gate = WidgetGate(kernel, delivery.widget, team_digest=digest)
    from agentogami.hosts.delivery_limits import DeliveryLimiter, trust_proxy
    limiter = DeliveryLimiter(delivery.limits, trusted_proxy=trust_proxy(),
                              gateway=team_gate if team_gate is not None else getattr(authenticator, "gateway", None))
    app.state.delivery_limiter = limiter
    if delivery.openai:
        from agentogami.hosts.delivery_openai import OpenAIError, openai_error_handler, openai_router
        app.include_router(openai_router(kernel, authenticator, delivery, stop=stop, limiter=limiter))
        app.add_exception_handler(OpenAIError, openai_error_handler)
    if delivery.mcp:
        # phase 2: POST /mcp, the MCP server (hosts/delivery_mcp.py). The SDK is imported only now, so a host without `mcp: true`
        # never loads it. `serve` enters `app.state.mcp.run()` in its loop exit stack; a test harness does the same.
        from agentogami.hosts.delivery_mcp import McpEndpoint
        app.state.mcp = McpEndpoint(kernel, authenticator, delivery, limiter=limiter)
        app.add_route("/mcp", app.state.mcp, include_in_schema=False)
    developer_gateway = getattr(authenticator, "gateway", None)
    platform_gate = developer_gateway if developer_gateway is not None else team_gate
    if platform_gate is not None:
        # The usage report the platform pulls to charge this agent's owner; only the platform's gateway secret opens it
        # (hosts/usage_report.py), and it exists only on a served agent the deployer gave the gateway: a customer agent's
        # developer gateway, or a team agent's team chat (it runs on the platform's model keys too).
        from agentogami.hosts.usage_report import usage_report_router
        app.include_router(usage_report_router(kernel, platform_gate))
    if delivery.widget is not None:
        from agentogami.hosts.delivery_widget import WidgetGate, widget_router
        gate = team_gate if team_gate is not None else WidgetGate(kernel, delivery.widget)
        app.state.widget_gate = gate
        app.include_router(widget_router(kernel, delivery, gate, stop=stop, limiter=limiter,
                                         feedback=app.state.feedback_service))
        if delivery.widget.uploads != "off":
            # The visitors' files past their retention time are deleted (hosts/widget_uploads.py); `serve` runs it with the host
            from agentogami.hosts.widget_uploads import VisitorFileSweep
            app.state.visitor_files = VisitorFileSweep(kernel, delivery.widget)
    from agentogami.hosts.feedback import feedback_router
    if delivery.openai or gate is not None:  # 05.55: POST /v1/feedback with the API, POST /widget/v1/feedback with the widget
        app.include_router(feedback_router(kernel, authenticator, app.state.feedback_service, widget_gate=gate,
                                           limiter=limiter, api=delivery.openai))
        # 05.58 / the staff-only reads of the end users' conversations (the deployment's staff token only).
        from agentogami.hosts.conversations import conversations_router
        app.include_router(conversations_router(kernel, authenticator, app.state.feedback_service, gate=gate,
                                                fallback=app.state.conversation_key_fallback))
    # RF-53: the staff desk (the writes waiting on the client's staff), which the Studio's live Inbox reads through the
    # deployer; deciding stays POST /api/approvals/{id}.
    from agentogami.hosts.staff_desk import staff_desk_router
    app.include_router(staff_desk_router(kernel, authenticator, app.state.feedback_service, app.state.approval_service,
                                         gate=gate, fallback=app.state.conversation_key_fallback))
    # An accepted webhook delivery, handed here by the deployer with the staff token, starts the agent's work.
    from agentogami.hosts.hook_starts import hook_starts_router
    app.include_router(hook_starts_router(kernel, authenticator, app.state.feedback_service))
    if delivery.docs:
        app.include_router(docs_router(app, kernel))  # last: its schema reads the routes above
    return gate


async def _product_authority(request: Request, error: Exception) -> JSONResponse:
    return JSONResponse({"error": "workspace write authority refused"}, status_code=403)


async def _product_refusal(request: Request, error: Exception) -> JSONResponse:
    from brain.ext.connections import ConnectionError_
    from brain.ext.vault import VaultError

    # Service errors may quote unregistered credentials or arbitrary input.
    # Like host refusal_for, name what to check without returning raw values.
    if isinstance(error, VaultError):
        reason = "vault operation refused: check name, kind, scopes and destination"
    elif isinstance(error, ConnectionError_):
        reason = "connection refused: test the declared connection and check its configuration"
    else:
        reason = "workspace operation refused: check the path, content and current state"
    return JSONResponse({"error": reason}, status_code=400)


def _json_body(raw: bytes, content_type: str | None) -> Any:
    """`raw` as FastAPI reads a body parameter (fastapi 0.162.0 routing.py L458-475, a strict content type): ``None``
    when empty, `json.loads` of it under an `application/json` or `+json` type, the bytes themselves otherwise (which
    `StartBody` refuses). `json.loads`, not pydantic's parser: a lone surrogate (`\\ud800`) decodes, and `_plain`
    refuses it by its field's name."""
    if not raw:
        return None
    message = email.message.Message()
    message["content-type"] = content_type or ""
    subtype = message.get_content_subtype()
    is_json = message.get_content_maintype() == "application" and (subtype == "json" or subtype.endswith("+json"))
    return json.loads(raw) if content_type and is_json else raw


async def _relay(
    kernel: Kernel, principal: Principal, run_id: str, cursor: int, stop: asyncio.Event | None,
    recheck: Callable[[], bool] | None = None,
) -> AsyncIterator[bytes]:
    """The events route's body (the module docstring): subscribed to the run's deltas first, then the cursor stream
    read after `cursor` in the principal's scope, both framed by `sse_frames`. A store that goes down ends it
    quietly, without `: stream closed`; anything else propagates to `_Guard`, which logs it once. `recheck` (the viewer still
    signed in as `principal`, `auth.still_signed_in`) is asked at most every `STREAM_RECHECK_S`, a keep-alive at least that
    often: once it says no, the body ends without `: stream closed` (a removed or demoted person's open tab stops)."""
    from agentogami.hosts import auth
    from agentogami.kernel.events import sse
    loop = asyncio.get_running_loop()
    recheck_at = loop.time() + auth.STREAM_RECHECK_S
    # BEFORE snapshotting the buffer so no event slips through the replay->live boundary"), with changes: the
    # subscription is to the in-process deltas, and the durable events need none (the outbox is their buffer).
    async with kernel.deltas.subscribe(run_id, follow=True) as feed:
        frames = sse_frames(
            kernel.events.stream(scope_of(principal), run_id, cursor),
            deltas=feed,
            stop=stop,
            keepalive_s=min(sse.KEEPALIVE_S, auth.STREAM_RECHECK_S),
        )
        try:
            async for chunk in frames:
                if recheck is not None and loop.time() >= recheck_at:
                    if not recheck():
                        return
                    recheck_at = loop.time() + auth.STREAM_RECHECK_S
                yield chunk
        except StateUnavailable:
            # Hermes's choice (`_handle_run_events` L1144-1148: once the response started, an error ends the body
            # with a log line), with a warning: the store is down (I12), and the client reconnects from its last id.
            logger.warning("the events of run %s stopped: durable state is unavailable", run_id)
        finally:
            await frames.aclose()


async def _not_found(request: Request, error: Exception) -> JSONResponse:
    return JSONResponse({"detail": "not found"}, status_code=404)


async def _start_refused(request: Request, error: Exception) -> JSONResponse:
    """The host's gate refused a new run: 402 `{"detail": {"code", "message", ...}}`, a fixed sentence."""
    assert isinstance(error, StartRefused)
    logger.info("run start refused (%s): %s %s", error.code, request.method, request.url.path)
    return JSONResponse({"detail": error.body()}, status_code=error.status)


async def _conflict(request: Request, error: Exception) -> JSONResponse:
    """`{kind, active_run_id?, status?}`: a `session_busy` conflict names the run and its status (02.30)."""
    assert isinstance(error, Conflict)
    body: dict[str, Any] = {"kind": error.kind.value}
    if error.active_run_id is not None:
        body["active_run_id"] = error.active_run_id
    if error.status is not None:
        body["status"] = error.status.value
    return JSONResponse(body, status_code=409)


# Where an owner fixes a refusal named by `_spec_refused` (Studio's Models & Providers screen).
_MODELS_SETTINGS_URL = "/settings/models"


async def _spec_refused(request: Request, error: Exception) -> JSONResponse:
    """A spec this host would not assemble, raised by a route (a run start whose agent is assembled there): never a bare 500.

    - A refusal whose typed class names one of the registry's shown reasons (`byok_key_unavailable`, `model_settings_refused`:
      the owner's own key or model settings, see `kernel/events/registry.py`) is 409 `{"detail": {"code", "message",
      "settings_url"}}`, its fixed sentence, which names the provider and Models & Providers and never a value;
    - any other is 422 `{"detail": {"code": "spec_rejected", "message"}}` with a fixed sentence; its refusals go to the log only.
    Nothing was admitted or sent in either case."""
    assert isinstance(error, SpecRejected)
    reason = getattr(error, "run_failure_reason", None)
    refusals = error.report.get("refusals") if isinstance(error.report, dict) else None
    if isinstance(reason, str) and reason in SHOWN_FAILURE_REASONS and isinstance(refusals, list) and refusals:
        logger.info("%s %s refused: %s", request.method, request.url.path, reason)
        return JSONResponse({"detail": {"code": reason, "message": str(refusals[0])[:1000],
                                        "settings_url": getattr(error, "settings_url", _MODELS_SETTINGS_URL)}}, status_code=409)
    logger.warning("%s %s refused: the spec does not assemble: %s", request.method, request.url.path, refusals)
    return JSONResponse({"detail": {"code": "spec_rejected",
                                    "message": "This agent cannot start on this server as it was built. Rebuild it, or ask the "
                                               "administrator."}}, status_code=422)


async def _incompatible(request: Request, error: Exception) -> JSONResponse:
    """409 `{"kind": "incompatible_contract"}`: the run cannot go on under this release (design section 12.6 L1311).
    A host-side kind, not a `ConflictKind` (no contract change). `found` and `expected` name the server's release and
    SDK versions, which the caller cannot act on: they go to the host's log for the operator, not to the body."""
    assert isinstance(error, IncompatibleContract)
    logger.warning("%s %s refused: %s", request.method, request.url.path, error)
    return JSONResponse({"kind": "incompatible_contract"}, status_code=409)


async def _unavailable(request: Request, error: Exception) -> JSONResponse:
    return JSONResponse({"detail": "durable state is unavailable"}, status_code=503)


async def _busy(request: Request, error: Exception) -> JSONResponse:
    """503: a lock or the workspace writer stayed busy past 's bound. The body makes no claim about what was or was
    not changed: a route with two writer sections may have committed the first (review F6, 79158cdf)."""
    return JSONResponse({"detail": "The workspace is busy; try again shortly."}, status_code=503)


async def _invalid(request: Request, error: Exception) -> JSONResponse:
    """422 with each error's place, message and type: never pydantic's `input` or `ctx`, which repeat the value."""
    assert isinstance(error, RequestValidationError)
    detail = [{"loc": list(item["loc"]), "msg": item["msg"], "type": item["type"]} for item in error.errors()]
    return JSONResponse({"detail": detail}, status_code=422)


class _Guard:
    """The outermost layer of the app, inside Starlette's own error middleware: the body cap and the last error.

    - The body cap: a request whose `Content-Length` is over `max_body_bytes` is 413 before anything reads its
      body; a body without one is counted as it is received, and the read that passes the cap raises 413 (a
      Starlette `HTTPException`, which FastAPI's body read lets through and the app's handler answers).
    - The last error: an exception no handler maps is logged once, with its traceback, and answered 500 with a
      fixed body, never its text. Starlette's error middleware outside this never sees it, so nothing logs it twice.
    """

    def __init__(self, app: ASGIApp, max_body_bytes: int) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Pattern from hermes-agent@0a374d167 gateway/platforms/api_server.py:body_limit_middleware (L856-873: a
        # Content-Length over MAX_REQUEST_BYTES is 413; a chunked body that trips the cap mid-read is 413 too, not
        # the handler's 400), with changes: an ASGI receive wrapper counts the chunked body, and a Content-Length
        # that is not a number is left to the server's parser.
        length = dict(scope["headers"]).get(b"content-length", b"")
        from agentogami.hosts.attachments import is_attachment_upload, upload_body_cap
        # Only this exact POST gets the larger cap (`upload_body_cap`, derived from this instance's own cap: 's four files at 25 MiB
        # plus the JSON allowance for framing); receive still counts bytes before the multipart parser sees them, including chunked bodies.
        limit = upload_body_cap(self.max_body_bytes) if is_attachment_upload(scope) else self.max_body_bytes
        if length.isdigit() and int(length) > limit:
            await _too_large(scope, receive, send)
            return
        received = 0

        async def capped() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise HTTPException(413, "request body too large")
            return message

        started = False

        async def watched(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, capped, watched)
        except Exception:
            path = scope["path"]
            if path.startswith("/c/"):
                path = "/c/<redacted>"  # 05.56: the address of a helper's link is a bearer secret (review S2)
            logger.exception("unexpected error in %s %s", scope["method"], path)
            if not started:  # a JSON route sends its whole answer at once, so this is the case
                await JSONResponse({"detail": "internal error"}, status_code=500)(scope, receive, send)


async def _too_large(scope: Scope, receive: Receive, send: Send) -> None:
    await JSONResponse({"detail": "request body too large"}, status_code=413)(scope, receive, send)
