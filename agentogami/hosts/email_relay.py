"""A served agent's email goes through the platform that served it (Go live), never through a password of its own.

A Go live agent has no mail account password: its export carries `deploy/<env>.email.yaml` saying `relay: platform`, and the
client's mail account card stays in the platform's vault (invariant 4). Its `send_email` still goes through its own dispatch
exactly as on the platform (the agent's rules of a call, authorisation, the card or a staff rule, budget, committed intent);
then, where the platform would connect to the mail server, the served host hands the admitted send to the platform:

1. `EmailRelay.send` puts it in this process's outbox under a key bound to the operation (`relay_key`: the operation's
   idempotency key and the digest of its exact arguments) and waits at most `RELAY_WAIT_S` for the platform's answer;
2. the platform asks for the outbox through the Go live spool (`ReadRequest` op `outbox`), which only the deployer answers,
   with this deployment's staff token: `GET /api/email-relay/outbox` (staff token only, like the staff desk);
3. the platform checks everything again with its own copy of the served spec and the card, sends once (its ledger is keyed
   by the same key) and answers through the spool (op `outbox_done`): `POST /api/email-relay/outbox/{key}`;
4. the answer is the tool's result. `sent` succeeds, `not_sent` is a failure with no effect, and anything else is `unknown`:
   no answer within the wait (the platform unreachable, or its answer lost after it sent) stops the run for reconciliation,
   and the send is withdrawn from the outbox, so it is never handed out again (never a blind resend).

The outbox is in memory: a served agent is one process (`python -m agentogami.hosts`), and a send outstanding when it stops
is an operation that recovery marks `unknown` like any other unsafe write whose answer was lost.

(No `from __future__ import annotations` here: the routes' `Annotated[Principal, Depends(...)]` must stay real annotations.)
"""
import asyncio
import hashlib
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

__all__ = ["EmailRelay", "MAX_OUTBOX", "RELAY_WAIT_S", "RelayAnswer", "RelayOutbox", "RelaySend", "email_relay_router",
           "relay_key", "staff_only"]

# Under the tool's 35 s timeout (capabilities/email/adapter.TOOL_TIMEOUT_S), with room for the platform's poll
# (`email_platform.POLL_S`), two spool round trips and one SMTP session.
RELAY_WAIT_S = 30.0   # NET-NEW (docs/REFERENCE-PARAMETERS.md, "Email from a Go live agent")
MAX_OUTBOX = 50       # NET-NEW (docs/REFERENCE-PARAMETERS.md): sends waiting at once in one served agent

_Key = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{32}$")]


class RelaySend(BaseModel):
    """One admitted send as the served agent hands it to the platform: the key, the run it belongs to and the exact checked
    arguments. Nothing else: no workspace, account, server or password (the platform takes those from its own records)."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    key: _Key
    run_id: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    to: Annotated[str, StringConstraints(min_length=3, max_length=254)]
    subject: Annotated[str, StringConstraints(min_length=1, max_length=998)]
    body: Annotated[str, StringConstraints(min_length=1, max_length=50_000)]


class RelayOutbox(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    sends: tuple[RelaySend, ...] = ()


class RelayAnswer(BaseModel):
    """The platform's answer for one key. `message` is the platform's own fixed text for the model (never the server's)."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    outcome: Literal["sent", "not_sent", "unknown"]
    message_id: Annotated[str, StringConstraints(max_length=300)] | None = None
    message: Annotated[str, StringConstraints(max_length=400, pattern=r"^[^\x00-\x1f\x7f]*$")] | None = None


def relay_key(action) -> str:
    """The key of one admitted send: its operation (`idempotency_key`, from `op_id`) and the digest of its exact arguments."""
    seed = f"email-relay|{action.idempotency_key}|{action.prepared.digest}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


class EmailRelay:
    """The served host's outbox of admitted sends, each waiting for the platform's answer."""

    def __init__(self, *, wait_s: float | None = None) -> None:
        self.wait_s = wait_s
        self._waiting: dict[str, tuple[RelaySend, asyncio.Future]] = {}

    async def send(self, item: RelaySend) -> RelayAnswer | None:
        """The platform's answer, or None when none came within the wait (the caller's outcome is then unknown)."""
        if item.key in self._waiting or len(self._waiting) >= MAX_OUTBOX:
            return None
        future = asyncio.get_running_loop().create_future()
        self._waiting[item.key] = (item, future)
        try:
            return await asyncio.wait_for(asyncio.shield(future), RELAY_WAIT_S if self.wait_s is None else self.wait_s)
        except asyncio.TimeoutError:
            return None
        finally:
            self._waiting.pop(item.key, None)    # withdrawn: never handed out again once the tool has stopped waiting

    def outbox(self) -> tuple[RelaySend, ...]:
        return tuple(item for item, future in self._waiting.values() if not future.done())

    def answer(self, key: str, answer: RelayAnswer) -> bool:
        """Whether a send was waiting on `key` (and now has its answer). A second answer for one key changes nothing."""
        found = self._waiting.get(key)
        if found is None or found[1].done():
            return False
        found[1].set_result(answer)
        return True


def staff_only(authenticator: Any, service: Any, refusal: str):
    """The dependency of a route only the deployer calls: this deployment's staff token, never a visitor's session."""
    from fastapi import Request
    from starlette.exceptions import HTTPException

    from agentogami.contracts import Principal, PrincipalKind
    from agentogami.hosts.api import bearer
    from agentogami.hosts.delivery_widget import SESSION_PREFIX
    token = bearer(authenticator)

    async def staff(request: Request) -> Principal:
        header = request.headers.get("authorization", "")
        if header.startswith("Bearer ") and header[7:].strip().startswith(SESSION_PREFIX):
            raise HTTPException(403, refusal)
        principal = await token(request)
        if principal.kind is not PrincipalKind.USER or not await service.is_staff(principal):
            raise HTTPException(403, refusal)
        return principal
    return staff


def email_relay_router(authenticator: Any, service: Any, relay: EmailRelay):
    """The two routes only the deployer calls, with this deployment's staff token (as the staff desk's)."""
    from fastapi import APIRouter, Depends, Path, Request
    from fastapi.responses import JSONResponse
    from pydantic import ValidationError
    from starlette.exceptions import HTTPException

    from agentogami.contracts import Principal
    router = APIRouter(prefix="/api/email-relay", tags=["email relay"])
    staff = staff_only(authenticator, service, "the outbox is the platform's, through the deployer")

    @router.get("/outbox", summary="The sends waiting for the platform")
    async def outbox(principal: Annotated[Principal, Depends(staff)]) -> JSONResponse:
        return JSONResponse(RelayOutbox(sends=relay.outbox()).model_dump(mode="json"))

    @router.post("/outbox/{key}", summary="The platform's answer for one send")
    async def answered(key: Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")], request: Request,
                       principal: Annotated[Principal, Depends(staff)]) -> JSONResponse:
        try:
            answer = RelayAnswer.model_validate_json(await request.body())
        except ValidationError:
            raise HTTPException(422, "invalid answer") from None
        if not relay.answer(key, answer):
            raise HTTPException(404, "no send waits on that key")
        return JSONResponse({"key": key, "outcome": answer.outcome})

    return router
