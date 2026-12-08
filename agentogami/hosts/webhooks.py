"""An outside system starts a live internal agent's work by calling a webhook (the "way in" of PLAN rank 3).

| Route (platform app) | Who | What |
|---|---|---|
| `GET /api/workspaces/{ws}/webhooks` | the workspace's human owner | the triggers, each with its last deliveries, and whether they can fire |
| `POST /api/workspaces/{ws}/webhooks` | the same | a new trigger `{name, instruction, fields}`: 201 with its URL and its signing secret, shown once |
| `PATCH /api/workspaces/{ws}/webhooks/{id}` | the same | switch it on or off `{enabled}` |
| `DELETE /api/workspaces/{ws}/webhooks/{id}` | the same | delete it and its deliveries |
| `POST /api/workspaces/{ws}/webhooks/{id}/secret` | the same | a new signing secret, shown once; the old one stops at once |
| `POST /api/hooks/{id}` | the outside system, by signature | one delivery: 202 `{id, status: accepted}` |

**The signature: Standard Webhooks** (standardwebhooks.com; Svix's scheme, which Hermes also takes). The sender sends
`webhook-id` (its delivery id), `webhook-timestamp` (Unix seconds) and `webhook-signature: v1,<base64 HMAC-SHA256>` over
`<id>.<timestamp>.<raw body>`, keyed by the secret `whsec_<base64 of 32 random bytes>` decoded. Several space-separated
signatures are accepted (a sender's own rotation). The id is inside what is signed, so the replay guard keys on an id nobody can
change without the secret.

**The guards, in order** (each a test in tests/hosts/test_webhooks.py):
1. a body over `HOOK_BODY_BYTES` is 413 before it is read (by its length, or while it is read), whatever the path names;
2. the trigger is read; one that does not exist, is another client's, or whose id is malformed gets an HMAC computed with a fixed
   dummy key all the same;
3. a missing or wrong signature, a timestamp outside `SIGNATURE_WINDOW_S` (either way), a trigger that is off, an unknown
   trigger: ONE answer, 401 `refused`, byte for byte (no oracle: nothing says which; a known delivery id changes nothing); from
   `FAILED_AUTH_PER_MINUTE` failures a minute on, one address gets 429 instead, whatever it named;
4. a call that verified: at most `ACCEPTED_PER_MINUTE` a minute per trigger (counted only for calls that verified, so a stranger
   cannot use up a trigger's allowance: Hermes `test_invalid_signature_does_not_consume_rate_limit`; a duplicate counts), else 429;
   a delivery id this trigger already accepted is 200 `{id, delivery_id, duplicate: true}` and starts nothing; a body that is not
   JSON is 400; a trigger whose agent is not live now is 503 with `Retry-After` (nothing consumed: the sender retries);
5. the delivery id is claimed (`webhook_rows.claim_delivery`, a unique index: the same id never starts work twice) and handed to
   the served agent through the Go live deployer (`ReadRequest(op='hook')`, as the live Inbox's decisions go); the served
   agent admits the run (`hosts/hook_starts.py`) and the answer is 202 with the delivery's record id. An agent that could not be
   reached marks the delivery `failed` and answers 503: the sender's retry of the same id is a new try, and the agent's own
   request key still starts one run for it.

Every call that reached a known trigger is a row (accepted, failed, or refused and why: `signature`, `timestamp`, `off`,
`delivery_id`, `rate`, `invalid_json`, `not_live`), which the Studio lists. A refusal names no secret and keeps no body.

**The secret** is sealed with the credential vault's own key and AEAD (`sealed_pg.seal`, its associated data naming the vault
reference `webhook:<id>`, the workspace and the generation); its plain text is in the answer that shows it once and in this
process's memory while one signature is checked. It is never logged and is in no spec, prompt, event or export.

**Who may manage.** As the Connect panel's keys: the workspace's current human owner (`GoLive.human`); another owner's
workspace and a missing one are the same 404 before any body is read. Internal agents only (as schedules: ).

Benchmark: hermes-agent@0a374d16 gateway/platforms/webhook.py (`_validate_svix_signature`, `_timestamp_fresh`, `_hmac_str_equal`,
`_read_authenticated_body`, `_record_rate_limit_hit`, `_record_delivery_id`; tests/gateway/test_webhook_adapter.py and
test_webhook_signature_rate_limit.py) -> adopted: the Svix/Standard Webhooks check with its whsec_ key, a timestamp window both
ways, byte comparison of attacker-supplied headers, the body cap before the read, the per-route limit counted after the
signature, the delivery id scoped to its route, a duplicate answered 200; changed: the replay guard is a durable row (Hermes: an
in-memory hour), an unknown, a disabled and a mismatched route are one answer (Hermes: 404 / 403 / 401),
and the body is the agent's data, not a prompt template's.
"""

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from typing import Annotated, Any, Callable

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse, Response
from pydantic import Field, StringConstraints, field_validator
from starlette.exceptions import HTTPException

from agentogami.contracts import GuardViolation, NotFound, Principal, Scope, Secret
from agentogami.hosts import webhook_rows as rows
from agentogami.hosts.agent_gateway import UNAVAILABLE_RETRY_S
from agentogami.hosts.delivery_limits import RateLimiter, client_address, trust_proxy
from agentogami.hosts.developer_keys import FAILED_AUTH_PER_MINUTE, PUBLIC_URL_VAR
from agentogami.hosts.golive_spool import (HOOK_BODY_BYTES, HOOK_DELIVERY, HOOK_INSTRUCTION_CHARS, HOOK_NAME_CHARS, HOOK_TRIGGER,
                                         HookStart, ReadRequest, read_request_id, utc_now)

__all__ = ["ACCEPTED_PER_MINUTE", "DELIVERIES_SHOWN", "MAX_FIELDS", "MAX_TRIGGERS", "SECRET_BYTES", "SIGNATURE_WINDOW_S",
           "WebhookService", "check_signature", "make_secret", "sign", "webhooks_router"]

logger = logging.getLogger(__name__)

SIGNATURE_WINDOW_S = 300     # OBSERVED: hermes-agent@0a374d16 webhook.py `_V2_REPLAY_WINDOW_SECONDS`; Standard Webhooks' tolerance
ACCEPTED_PER_MINUTE = 30     # OBSERVED: hermes-agent@0a374d16 webhook.py `rate_limit` default (per route, a minute)
MAX_TRIGGERS = 10            # PROPOSED: webhook triggers per agent
MAX_FIELDS = 20              # PROPOSED: top-level body fields a trigger names
DELIVERIES_SHOWN = 10        # PROPOSED: the last deliveries the Studio lists per trigger
SECRET_BYTES = 32            # PROPOSED: 256 random bits, the size of an HMAC-SHA256 output
SECRET_PREFIX = "whsec_"
REF_PREFIX = "webhook:"
WINDOW_S = 60.0
_FIELD = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_DUMMY = b"\x00" * SECRET_BYTES      # an unknown trigger's HMAC is computed all the same (no timing difference worth reading)
REFUSED_BODY = {"error": {"code": "refused", "message": "This call was refused."}}


def make_secret() -> str:
    return SECRET_PREFIX + base64.b64encode(secrets.token_bytes(SECRET_BYTES)).decode("ascii")


def _key(secret: str) -> bytes | None:
    if not secret.startswith(SECRET_PREFIX):
        return None
    try:
        return base64.b64decode(secret.removeprefix(SECRET_PREFIX), validate=True)
    except (binascii.Error, ValueError):
        return None


def _mac(key: bytes, delivery_id: str, timestamp: str, body: bytes) -> str:
    content = delivery_id.encode("utf-8") + b"." + timestamp.encode("utf-8") + b"." + body
    return base64.b64encode(hmac.new(key, content, hashlib.sha256).digest()).decode("ascii")


def sign(secret: str, delivery_id: str, timestamp: int | str, body: bytes) -> str:
    """The `webhook-signature` value a sender puts on `body` (the Studio's example and the tests use it)."""
    key = _key(secret)
    if key is None:
        raise ValueError("not a whsec_ secret")
    return "v1," + _mac(key, delivery_id, str(timestamp), body)


# Ported from hermes-agent@0a374d16 gateway/platforms/webhook.py:_validate_svix_signature and _timestamp_fresh, with changes:
# the key is always a whsec_ secret (no raw-secret fallback), the answer names why a check failed (for the delivery's row, never
# for the caller), the timestamp must be plain digits, and the clock is the caller's.
def check_signature(key: bytes, delivery_id: str, timestamp: str, signature: str, body: bytes, now: float) -> str | None:
    """None when one `v1,<base64>` entry of `signature` is the HMAC of `<id>.<timestamp>.<body>` under `key` and the timestamp is
    within `SIGNATURE_WINDOW_S` of `now`; else `"signature"` or `"timestamp"`. Every header is compared as bytes, so a
    non-ASCII header refuses instead of raising (Hermes `_hmac_str_equal`)."""
    expected = _mac(key, delivery_id, timestamp, body).encode("ascii")
    matched = False
    for part in signature.split():
        version, comma, value = part.partition(",")
        if comma and version == "v1" and hmac.compare_digest(value.encode("utf-8", "replace"), expected):
            matched = True
    if not matched:
        return "signature"
    if not (timestamp.isascii() and timestamp.isdigit()) or abs(now - int(timestamp)) > SIGNATURE_WINDOW_S:
        return "timestamp"
    return None


def _refused() -> JSONResponse:
    return JSONResponse(REFUSED_BODY, status_code=401, headers={"Cache-Control": "no-store"})


def _limited(limiter: RateLimiter, key: str) -> JSONResponse:
    return JSONResponse({"error": {"code": "rate_limited", "message": "Too many calls: slow down."}}, status_code=429,
                        headers={"Cache-Control": "no-store", "Retry-After": str(limiter.retry_after(key))})


def _unavailable() -> JSONResponse:
    return JSONResponse({"error": {"code": "agent_unavailable", "message": "The agent is not available right now: try again."}},
                        status_code=503, headers={"Cache-Control": "no-store", "Retry-After": str(UNAVAILABLE_RETRY_S)})


class _TooLarge(Exception):
    pass


async def _body(request: Request) -> bytes:
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > HOOK_BODY_BYTES:
        raise _TooLarge
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > HOOK_BODY_BYTES:
            raise _TooLarge
        chunks.append(chunk)
    return b"".join(chunks)


class WebhookService:
    """The triggers' store and the accepting route's checks. One per platform app; the limits are this process's memory."""

    def __init__(self, kernel: Any, golive: Any, reader: Any, *, clock: Callable[[], float] | None = None,
                 trusted_proxy: bool | None = None) -> None:
        self.kernel, self.golive, self.reader = kernel, golive, reader
        self.clock = clock or time.time
        self.trusted_proxy = trust_proxy() if trusted_proxy is None else trusted_proxy
        self._failures = RateLimiter(window_seconds=WINDOW_S, max_requests=FAILED_AUTH_PER_MINUTE, clock=self.clock)
        self._accepted = RateLimiter(window_seconds=WINDOW_S, max_requests=ACCEPTED_PER_MINUTE, clock=self.clock)

    @property
    def client_id(self) -> str:
        """Read when a route runs, not when the app is built (a stand-in kernel without a host still mounts the routes)."""
        return self.kernel.host.settings.client_id

    def units(self):
        return self.kernel.host.units(Scope.system(self.client_id))

    # -- the sealed secret --

    def _vault(self):
        config = self.kernel.client.deploy.credentials
        if config is None:
            raise NotFound("no credential vault")
        return config

    @staticmethod
    def _sealed_row(client_id: str, trigger_id: str, workspace_id: str, key_id: str, generation: int) -> dict:
        return {"client_id": client_id, "tenant_id": "*", "ref": REF_PREFIX + trigger_id, "owner_subject_id": workspace_id,
                "key_id": key_id, "revision": generation, "kind": "webhook", "destination": None}

    async def seal(self, trigger_id: str, workspace_id: str, generation: int, secret: str) -> tuple[str, bytes, bytes]:
        from agentogami.adapters.secrets.sealed_pg import seal_from
        config = self._vault()
        row = self._sealed_row(self.client_id, trigger_id, workspace_id, config.active_key_id, generation)
        nonce, ciphertext = await seal_from(self.kernel.host.secrets, config.keys[config.active_key_id], secret, row)
        return config.active_key_id, nonce, ciphertext

    async def open(self, row: dict) -> bytes | None:
        from agentogami.adapters.secrets.sealed_pg import SealedSecretResolver
        try:
            config = self._vault()
            ref = config.keys.get(row["key_id"])
            if ref is None:
                return None
            key = await self.kernel.host.secrets.resolve(ref)
        except Exception:     # a vault that cannot be read refuses the call; never its text
            return None
        sealed = {**self._sealed_row(row["client_id"], row["trigger_id"], row["workspace_id"], row["key_id"],
                                     row["secret_generation"]), "nonce": row["nonce"], "ciphertext": row["ciphertext"]}
        value = SealedSecretResolver._decrypt(sealed, key)
        return _key(value.reveal()) if isinstance(value, Secret) else None

    # -- the delivery --

    async def _refuse(self, address: str, row: dict | None, reason: str, delivery_id: str | None) -> Response:
        if not self._failures.allow(address):
            logger.warning("webhook refused (too many failed calls from one address)")
            return _limited(self._failures, address)
        if row is not None:
            await self._record(row, reason, delivery_id)
        logger.info("webhook refused: %s", reason if row is not None else "unknown trigger")
        return _refused()

    async def _record(self, row: dict, reason: str, delivery_id: str | None) -> None:
        try:
            async with self.units() as uow:
                await rows.add_delivery(uow, self.client_id, row["trigger_id"], "whd_" + secrets.token_hex(16), outcome="refused",
                                        reason=reason, delivery_id=delivery_id, now=self.kernel.clock(),
                                        keep_s=2 * SIGNATURE_WINDOW_S)
        except Exception as error:     # a refusal that could not be written is still a refusal
            logger.warning("webhook: a refusal was not recorded: %s", type(error).__name__)

    async def _duplicate(self, trigger_id: str, delivery_id: str) -> Response | None:
        """A signed, in-window retry of an id this trigger already accepted (the sender's 202 was lost): 200 with the first
        acceptance's id and `duplicate: true`, and nothing starts. Standard Webhooks senders retry anything but a 2xx, so a refusal
        here would make an honest sender retry for days; only a caller holding the secret, inside the window, reaches this."""
        async with self.units() as uow:
            first = await rows.accepted_delivery(uow, self.client_id, trigger_id, delivery_id)
        if first is None:
            return None
        logger.info("webhook %s: delivery %s again, answered as a duplicate", trigger_id, first["record_id"])
        return JSONResponse({"id": first["record_id"], "delivery_id": delivery_id, "status": "accepted", "duplicate": True},
                            headers={"Cache-Control": "no-store"})

    def _live(self, workspace_id: str) -> bool:
        state = self.golive.state_of(workspace_id) if self.golive.configured else None
        return (state is not None and state.kind == "serve" and state.status == "live" and state.audience == "internal")

    async def accept(self, request: Request, trigger_id: str) -> Response:
        address = client_address(request, trusted_proxy=self.trusted_proxy)
        try:
            body = await _body(request)
        except _TooLarge:
            return JSONResponse({"error": {"code": "too_large", "message": f"A body is at most {HOOK_BODY_BYTES} bytes."}},
                                status_code=413, headers={"Cache-Control": "no-store"})
        headers = request.headers
        delivery_id, timestamp, signature = (headers.get(name, "") for name in ("webhook-id", "webhook-timestamp",
                                                                               "webhook-signature"))
        named = delivery_id if HOOK_DELIVERY.fullmatch(delivery_id) else None
        row = None
        if HOOK_TRIGGER.fullmatch(trigger_id):
            async with self.units() as uow:
                row = await rows.get_trigger(uow, self.client_id, trigger_id)
        key = await self.open(row) if row is not None else None
        why = check_signature(key or _DUMMY, delivery_id, timestamp, signature, body, self.clock())
        if row is None or key is None:
            return await self._refuse(address, None, "unknown", None)
        if why is not None or named is None:
            return await self._refuse(address, row, why or "delivery_id", named)
        if not row["enabled"]:
            return await self._refuse(address, row, "off", named)
        # The rest is answered only to a caller holding the secret: no longer an oracle.
        if not self._accepted.allow(trigger_id):
            await self._record(row, "rate", named)
            return _limited(self._accepted, trigger_id)
        duplicate = await self._duplicate(trigger_id, named)
        if duplicate is not None:
            return duplicate
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            await self._record(row, "invalid_json", named)
            return JSONResponse({"error": {"code": "invalid_json", "message": "The body is not JSON."}}, status_code=400,
                                headers={"Cache-Control": "no-store"})
        if row["fields"] and isinstance(data, dict):
            data = {name: data[name] for name in row["fields"] if name in data}
        elif row["fields"]:
            data = {}
        if not await asyncio.to_thread(self._live, row["workspace_id"]):
            await self._record(row, "not_live", named)
            return _unavailable()
        record_id = "whd_" + secrets.token_hex(16)
        async with self.units() as uow:
            claimed = await rows.claim_delivery(uow, self.client_id, trigger_id, record_id, delivery_id=named,
                                                now=self.kernel.clock(), keep_s=2 * SIGNATURE_WINDOW_S)
        if not claimed:     # another call with this id was accepted while this one was checked
            return await self._duplicate(trigger_id, named) or _unavailable()
        hook = HookStart(trigger_id=trigger_id, delivery_id=named, name=row["name"], instruction=row["instruction"], data=data)
        answer = await self.reader.read(ReadRequest(request_id=read_request_id(), client_id=self.client_id,
                                                    workspace_id=row["workspace_id"], op="hook", requested_at=utc_now(), hook=hook))
        run_id = answer.body.get("run_id") if answer.reason is None and answer.status == 202 and isinstance(answer.body, dict) else None
        async with self.units() as uow:
            await rows.finish_delivery(uow, self.client_id, record_id, run_id=run_id if isinstance(run_id, str) else None,
                                       reason=answer.reason or ("refused_by_agent" if answer.status == 409 else None))
        if not isinstance(run_id, str):
            logger.warning("webhook %s: the agent was not reached: %s", trigger_id, answer.reason or answer.status)
            return _unavailable()
        logger.info("webhook %s accepted delivery %s: run %s", trigger_id, record_id, run_id)
        return JSONResponse({"id": record_id, "status": "accepted"}, status_code=202, headers={"Cache-Control": "no-store"})


def _public_url(golive: Any) -> str | None:
    import os
    gateway = getattr(golive, "gateway", None)
    if gateway is not None:
        return gateway.public_url
    url = (os.environ.get(PUBLIC_URL_VAR) or "").strip().rstrip("/")
    return url if url.startswith(("https://", "http://")) else None


def webhooks_router(kernel: Any, products: Any, authenticator: Any, golive: Any, *, reader: Any = None,
                    service: WebhookService | None = None) -> APIRouter:
    """The Studio's routes and the public accepting route (the module docstring)."""
    from agentogami.hosts.api import bearer
    from agentogami.hosts.golive_reads import LiveReader
    from agentogami.hosts.product_routes import ProductBody, read_body
    service = service or WebhookService(kernel, golive, reader or LiveReader(golive.root))
    router = APIRouter(tags=["webhooks"])
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    Name = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=HOOK_NAME_CHARS)]
    Instruction = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1,
                                                   max_length=HOOK_INSTRUCTION_CHARS)]
    TriggerId = Annotated[str, Path(pattern=HOOK_TRIGGER.pattern)]

    class NewTrigger(ProductBody):
        name: Name
        instruction: Instruction
        fields: list[str] = Field(default_factory=list, max_length=MAX_FIELDS)

        @field_validator("name")
        @classmethod
        def _printable(cls, value: str) -> str:
            if not value.isprintable():
                raise ValueError("a name is printable text")
            return value

        @field_validator("fields")
        @classmethod
        def _fields(cls, value: list[str]) -> list[str]:
            if any(not isinstance(item, str) or not _FIELD.fullmatch(item) for item in value) or len(set(value)) != len(value):
                raise ValueError("each field is a distinct top-level name of letters, digits, '_', '.' or '-'")
            return value

    class Switch(ProductBody):
        enabled: bool

    async def owner(ws_id: str, principal: actor) -> Principal:
        from agentogami.hosts.committed_build import WorkspaceError   # the recorded adapter re-exports it (05.49 ratchet)
        try:
            await golive.human(principal, ws_id)
        except HTTPException:
            raise
        except (GuardViolation, NotFound, WorkspaceError):
            raise HTTPException(404, "The agent is unavailable.") from None
        return principal

    human = Annotated[Principal, Depends(owner)]

    async def new_body(request: Request, ws_id: str, principal: human) -> NewTrigger:
        return await read_body(request, NewTrigger)

    async def switch_body(request: Request, ws_id: str, principal: human) -> Switch:
        return await read_body(request, Switch)

    def state_of(principal: Principal, ws_id: str) -> str:
        """`ready` (the agent is live and internal), `not_live`, `customer_agent` (internal agents only), `no_build`, or
        `off` (this server serves no agents, or has no credential vault to seal a secret in)."""
        if not golive.configured or kernel.client.deploy.credentials is None:
            return "off"
        _, audience = golive._committed(principal, ws_id)
        served = golive.state_of(ws_id)
        if audience is None and served is None:
            return "no_build"
        if (served.audience if served is not None and served.audience is not None else audience) != "internal":
            return "customer_agent"
        live = served is not None and served.kind == "serve" and served.status == "live"
        return "ready" if live else "not_live"

    base = _public_url(golive)

    def view(row: dict, deliveries: list[dict]) -> dict:
        path = f"/api/hooks/{row['trigger_id']}"
        return {"trigger_id": row["trigger_id"], "name": row["name"], "instruction": row["instruction"],
                "fields": list(row["fields"]), "enabled": row["enabled"], "created_at": row["created_at"].isoformat(),
                "secret_rotated": row["secret_generation"] > 0, "path": path, "url": None if base is None else base + path,
                "deliveries": [{"id": item["record_id"], "at": item["created_at"].isoformat(), "outcome": item["outcome"],
                                "reason": item["reason"], "run_id": item["run_id"]} for item in deliveries]}

    async def owned(ws_id: str, trigger_id: str, *, lock: bool = False, uow=None) -> dict:
        row = await rows.get_trigger(uow, service.client_id, trigger_id, lock=lock)
        if row is None or row["workspace_id"] != ws_id:
            raise HTTPException(404, "No such webhook.")
        return row

    no_store = {"Cache-Control": "no-store"}

    @router.get("/api/workspaces/{ws_id}/webhooks", summary="The agent's webhook triggers")
    async def listing(ws_id: str, principal: human) -> JSONResponse:
        state = await asyncio.to_thread(state_of, principal, ws_id)
        async with service.units() as uow:
            found = await rows.list_triggers(uow, service.client_id, ws_id)
            items = [view(row, await rows.list_deliveries(uow, service.client_id, row["trigger_id"], DELIVERIES_SHOWN))
                     for row in found]
        return JSONResponse({"state": state, "triggers": items, "limits": {
            "triggers": MAX_TRIGGERS, "body_bytes": HOOK_BODY_BYTES, "window_s": SIGNATURE_WINDOW_S,
            "per_minute": ACCEPTED_PER_MINUTE}}, headers=no_store)

    @router.post("/api/workspaces/{ws_id}/webhooks", status_code=201, summary="A new webhook trigger")
    async def create(ws_id: str, principal: human, body: Annotated[NewTrigger, Depends(new_body)]) -> JSONResponse:
        state = await asyncio.to_thread(state_of, principal, ws_id)
        if state in ("off", "customer_agent", "no_build"):
            raise HTTPException(409, {"code": state})
        trigger_id, secret = "wh_" + secrets.token_hex(16), make_secret()
        key_id, nonce, ciphertext = await service.seal(trigger_id, ws_id, 0, secret)
        now = kernel.clock()
        async with service.units() as uow:
            if await rows.count_triggers(uow, service.client_id, ws_id) >= MAX_TRIGGERS:
                raise HTTPException(409, {"code": "trigger_limit"})
            await rows.insert_trigger(uow, {
                "client_id": service.client_id, "trigger_id": trigger_id, "workspace_id": ws_id, "name": body.name,
                "instruction": body.instruction, "fields": list(body.fields), "enabled": True, "key_id": key_id, "nonce": nonce,
                "ciphertext": ciphertext, "secret_generation": 0, "revision": 0, "created_by": principal.subject_id,
                "created_at": now, "updated_at": now})
            row = await rows.get_trigger(uow, service.client_id, trigger_id)
        logger.info("webhook %s created for %s by %s", trigger_id, ws_id, principal.subject_id)
        return JSONResponse({"trigger": view(row, []), "secret": secret}, status_code=201, headers=no_store)

    @router.patch("/api/workspaces/{ws_id}/webhooks/{trigger_id}", summary="Switch a webhook trigger on or off")
    async def switch(ws_id: str, trigger_id: TriggerId, principal: human,
                     body: Annotated[Switch, Depends(switch_body)]) -> JSONResponse:
        async with service.units() as uow:
            await owned(ws_id, trigger_id, lock=True, uow=uow)
            row = await rows.set_enabled(uow, service.client_id, trigger_id, body.enabled, kernel.clock())
            deliveries = await rows.list_deliveries(uow, service.client_id, trigger_id, DELIVERIES_SHOWN)
        return JSONResponse({"trigger": view(row, deliveries)}, headers=no_store)

    @router.delete("/api/workspaces/{ws_id}/webhooks/{trigger_id}", status_code=204, summary="Delete a webhook trigger")
    async def remove(ws_id: str, trigger_id: TriggerId, principal: human) -> Response:
        async with service.units() as uow:
            await owned(ws_id, trigger_id, lock=True, uow=uow)
            await rows.delete_trigger(uow, service.client_id, trigger_id)
        logger.info("webhook %s deleted by %s", trigger_id, principal.subject_id)
        return Response(status_code=204)

    @router.post("/api/workspaces/{ws_id}/webhooks/{trigger_id}/secret", summary="A new signing secret, shown once")
    async def rotate(ws_id: str, trigger_id: TriggerId, principal: human) -> JSONResponse:
        secret = make_secret()
        async with service.units() as uow:
            row = await owned(ws_id, trigger_id, lock=True, uow=uow)
            generation = row["secret_generation"] + 1
            key_id, nonce, ciphertext = await service.seal(trigger_id, ws_id, generation, secret)
            if not await rows.set_secret(uow, service.client_id, trigger_id, generation=generation, key_id=key_id, nonce=nonce,
                                         ciphertext=ciphertext, now=kernel.clock()):
                raise HTTPException(409, {"code": "conflict"})
            row = await rows.get_trigger(uow, service.client_id, trigger_id)
            deliveries = await rows.list_deliveries(uow, service.client_id, trigger_id, DELIVERIES_SHOWN)
        logger.info("webhook %s: new secret by %s", trigger_id, principal.subject_id)
        return JSONResponse({"trigger": view(row, deliveries), "secret": secret}, headers=no_store)

    @router.post("/api/hooks/{trigger_id}", include_in_schema=False)
    async def deliver(trigger_id: str, request: Request) -> Response:
        return await service.accept(request, trigger_id)

    return router
