"""05.56 / the routes of the "send to my developer" link. `/c/{token}` NEEDS SECURITY REVIEW (no account, no cookie).

Two routers, deliberately apart:

- `credential_invite_router`: under the client's `Principal` (a bearer token, the same authority as the credential card):
  `POST /api/credentials/{ref}/invite` makes a link, `GET /api/credentials/{ref}/invites` lists the client's links for a ref
  (never a token), `DELETE /api/credentials/invites/{invite_id}` withdraws an unused one, and `GET /api/credential-steps`
  gives the guided steps of a card (the same words the helper reads).
- `helper_router`: `GET /c/{token}` shows the card, `POST /c/{token}` saves the value (one form post, no JSON, no script),
  `POST /c/{token}/test` tests the connection of the value that link saved. Nothing else lives under `/c/`. Every answer is
  an HTML page with `Cache-Control: no-store`, `Referrer-Policy: no-referrer` and a Content-Security-Policy that forbids
  loading anything (`credential_invite_page.HEADERS`). A token that is not validly signed is one 404 whatever is wrong with
  it; a signed one that is spent, expired or withdrawn is 410. Requests are limited per client address (the package proxy's
  `X-Forwarded-For`, as 05.53's limits read it) and the test per link. The submitted value is never logged, echoed or put in
  an error, and the submit body is capped well under the host's own body cap.
"""

import logging
from datetime import timezone
from typing import Annotated, Literal
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from starlette.exceptions import HTTPException

from agentogami.contracts import Principal, SecretUnavailable
from agentogami.hosts import credential_invite_page as page
from agentogami.hosts.credential_invites import CredentialInvites, InviteInput, InviteRefused, InviteView
from agentogami.hosts.credentials import ReservedRef
from agentogami.hosts.credential_routes import check_destination
from agentogami.hosts.credential_steps import GUIDES, egress_ip, guide_for, steps_for
from agentogami.hosts.delivery_limits import RateLimiter, client_address, trust_proxy

logger = logging.getLogger(__name__)

MAX_FORM_BYTES = 40_000  # four fields of 8,192 characters at most, with encoding overhead
HELPER_LIMITS = {"open": 60, "save": 10, "test": 5, "bad": 20}  # per address per minute; the test also per link


class InviteRequest(BaseModel):
    """What the client says the card is: its kind and the fixed, non-secret description the helper will see."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    kind: Literal["postgresql", "mysql", "http", "ssh"]
    service: str = Field(strict=True, min_length=1, max_length=200)
    destination: dict | None = None
    label: str | None = Field(default=None, strict=True, min_length=1, max_length=80)
    language: Literal["en", "fa"] = "en"

    @field_validator("service", "label")
    @classmethod
    def printable(cls, value):
        if value is not None and (not value.strip() or any(ord(char) < 32 for char in value)):
            raise ValueError("text must be printable")
        return value

    @model_validator(mode="after")
    def fixed_destination(self):
        check_destination(self.kind, self.destination)
        return self


def credential_invite_router(authority, invites: CredentialInvites):
    from agentogami.hosts.api import _json_body, bearer
    actor = Annotated[Principal, Depends(bearer(authority))]
    ref_type = Annotated[str, Path(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
    id_type = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]
    router = APIRouter()

    async def body(request: Request, _actor: actor):
        parsed = None
        try:
            parsed = InviteRequest.model_validate(_json_body(await request.body(), request.headers.get("content-type")))
        except (ValueError, ValidationError):
            pass
        if parsed is None:  # outside except: no raw validation input remains attached
            raise HTTPException(422, "invalid invite body")
        return parsed

    @router.post("/api/credentials/{ref}/invite")
    async def make(ref: ref_type, principal: actor, payload: Annotated[InviteRequest, Depends(body)]):
        destination = payload.destination
        if destination is not None and "ssh" in destination and destination["ssh"]["credential"] == ref:
            raise HTTPException(422, "invalid invite body")
        need = {"service": payload.service, **({"destination": destination} if destination is not None else {})}
        try:
            made = await invites.create(principal, ref, kind=payload.kind, need=need, label=payload.label,
                                        language=payload.language)
        except InviteRefused:
            raise HTTPException(429, "too many open links; withdraw one first") from None
        except ReservedRef:
            raise HTTPException(422, "this reference is a sign-in") from None
        except SecretUnavailable:
            raise HTTPException(503, "credential key unavailable") from None
        return JSONResponse(made, status_code=201, headers={"Cache-Control": "no-store"})

    @router.get("/api/credentials/{ref}/invites")
    async def listing(ref: ref_type, principal: actor):
        return JSONResponse({"invites": await invites.listing(principal, ref)}, headers={"Cache-Control": "no-store"})

    @router.delete("/api/credentials/invites/{invite_id}")
    async def withdraw(invite_id: id_type, principal: actor):
        await invites.revoke(principal, invite_id)  # NotFound -> 404
        return Response(status_code=204)

    @router.get("/api/credential-steps")
    async def steps(_principal: actor, kind: Literal["postgresql", "mysql", "http", "ssh"], service: Annotated[str, Query(max_length=200)] = "",
                    database: Annotated[str | None, Query(max_length=128)] = None,
                    schema: Annotated[str | None, Query(max_length=128)] = None,
                    port: Annotated[int | None, Query(ge=1, le=65535)] = None):
        guide = guide_for(kind, service)
        assert guide in GUIDES
        return JSONResponse(steps_for(guide, egress=egress_ip(), database=database, schema=schema,
                                      **({} if port is None else {"port": port})), headers={"Cache-Control": "no-store"})
    return router


def helper_router(invites: CredentialInvites, *, clock=None):
    router = APIRouter()
    limiters = {name: RateLimiter(window_seconds=60.0, max_requests=cap) for name, cap in HELPER_LIMITS.items()}
    per_link = RateLimiter(window_seconds=60.0, max_requests=HELPER_LIMITS["test"])
    trusted = trust_proxy()

    def respond(html: str, status: int = 200, **headers) -> HTMLResponse:
        return HTMLResponse(html, status_code=status, headers={**page.HEADERS, **headers})

    def refuse(language: str, key: str, status: int) -> HTMLResponse:
        return respond(page.render_message(language, key), status)

    def throttled(request: Request, kind: str) -> HTMLResponse | None:
        address = client_address(request, trusted_proxy=trusted)
        if limiters[kind].allow(address):
            return None
        return respond(page.render_message("en", "busy"), 429, **{"Retry-After": str(limiters[kind].retry_after(address))})

    async def lookup(request: Request, token: str):
        """The link, or the answer to give for it. A token that is not validly signed is one 404."""
        view = await invites.view(token)
        if view is None:
            limited = throttled(request, "bad")
            return None, limited or refuse("en", "invalid", 404)
        return view, None

    def expires_text(view: InviteView) -> str:
        return view.expires_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    def card(view: InviteView, token: str, **kwargs) -> str:
        guide = view.guide
        destination = view.need.get("destination") or {}
        steps = steps_for(guide, egress=egress_ip(), database=destination.get("database"), schema=destination.get("schema"),
                          **({"port": destination["port"]} if "port" in destination else {}), language=view.language)
        return page.render(view, steps, token, expires_text=expires_text(view), **kwargs)

    def spent(view: InviteView, token: str) -> HTMLResponse:
        if view.state == "used":
            return respond(card(view, token, used=True), 410)
        return refuse(view.language, view.state, 410)

    @router.get("/c/{token}")
    async def show(token: str, request: Request):
        if (limited := throttled(request, "open")) is not None:
            return limited
        view, answer = await lookup(request, token)
        if answer is not None:
            return answer
        return respond(card(view, token)) if view.state == "live" else spent(view, token)

    @router.post("/c/{token}")
    async def save(token: str, request: Request):
        if (limited := throttled(request, "save")) is not None:
            return limited
        view, answer = await lookup(request, token)
        if answer is not None:
            return answer
        if view.state != "live":
            return spent(view, token)
        form = await _form(request)
        language = view.language
        try:
            await invites.submit(view, form)
        except InviteInput:
            return respond(card(view, token, banner=("bad", "input")), 422)
        except InviteRefused as refused:
            if refused.reason == "conflict":
                return respond(card(view, token, banner=("bad", "conflict")), 409)
            return refuse(language, refused.reason if refused.reason in {"used", "expired", "revoked"} else "error", 410)
        except SecretUnavailable:
            return respond(card(view, token, banner=("bad", "unavailable")), 503)
        except Exception:  # noqa: BLE001 - the value must not reach a log through any error text
            logger.error("a helper's credential save failed unexpectedly (no detail is logged)")
            return respond(card(view, token, banner=("bad", "error")), 500)
        return respond(card(view, token, saved=True))

    @router.post("/c/{token}/test")
    async def test(token: str, request: Request):
        if (limited := throttled(request, "test")) is not None:
            return limited
        view, answer = await lookup(request, token)
        if answer is not None:
            return answer
        if not per_link.allow(view.invite_id):
            return respond(page.render_message(view.language, "busy"), 429, **{"Retry-After": str(per_link.retry_after(view.invite_id))})
        if await request.body():
            return refuse(view.language, "error", 422)
        try:
            result = await invites.test(view)
        except InviteRefused as refused:
            key = refused.reason if refused.reason in {"expired", "revoked", "not_entered", "conflict"} else "error"
            return refuse(view.language, key, 409 if key in {"not_entered", "conflict"} else 410)
        except Exception:  # noqa: BLE001
            logger.error("a helper's connection test failed unexpectedly (no detail is logged)")
            return refuse(view.language, "error", 500)
        words = page.STRINGS.get(view.language, page.STRINGS["en"])
        banner = ("ok", words["test_ok"]) if result["ok"] else ("ok", words["test_unchecked"]) if result["error"] == "key_not_checked" else ("bad", words["test_fail"].format(code=result["error"]))
        return respond(card(view, token, banner=banner, used=True))
    return router


async def _form(request: Request) -> dict[str, str]:
    """The urlencoded form of a helper's save, bounded. A body that is not one form is an empty form (and so InviteInput)."""
    if not (request.headers.get("content-type", "").split(";")[0].strip().lower() == "application/x-www-form-urlencoded"):
        return {}
    raw = await request.body()
    if len(raw) > MAX_FORM_BYTES:
        return {}
    try:
        fields = parse_qs(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=8)
    except (ValueError, UnicodeDecodeError):
        return {}
    return {name: values[-1] for name, values in fields.items() if len(values) == 1}
