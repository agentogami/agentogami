"""A live agent's sign-in to an MCP server: the served side. The agent never holds the sign-in itself.

A sign-in's grant (its refresh token, the client secret the server registered) stays in the owner's credential custody on the
platform: a refresh token that rotates cannot live in two places. An agent served by this platform's Go live has
`deploy/<env>.mcp.yaml` saying `relay: platform` (the export writes it only for that Go live; `client_mcp.load_token_relay` reads
it), and when one of its tool calls needs
a signed-in server, its host asks the platform for the access token of that ONE server, through the channel the agent's email
already uses (`hosts/email_relay.py`):

1. `TokenRelay.token(module)` puts an ask (a random key, the server's module name, and the digest of a token the server refused)
   in this process's list and waits at most `RELAY_WAIT_S` for the answer;
2. the platform reads the list through the Go live spool (`ReadRequest` op `token_asks`), which only the deployer answers, with
   this deployment's staff token: `GET /api/mcp-token/asks`;
3. the platform checks the ask against ITS copy of the version this workspace serves and the workspace's owner, gets the token
   from the grant (refreshed through the grant's one refresh at a time), seals it to the deployer, and the deployer hands it to
   this agent over its own loopback: `POST /api/mcp-token/asks/{key}` (op `token_done`);
4. the token is kept in this process's memory only, for the life the platform gave it (`expires_in`). A 401 from the server drops
   it and the next ask names its digest, so the platform renews the grant once; no answer in time is a failure before anything is
   sent to the server, so a write is never sent with a token that did not come.

Which workspace asks is the deployer's (it called this agent), never a field of the ask. Nothing here writes a token to disk, an
event or a log line.

(No `from __future__ import annotations` here: the routes' `Annotated[Principal, Depends(...)]` must stay real annotations.)
"""
import asyncio
import hashlib
import secrets
import time
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from agentogami.contracts import Secret, SecretErrorKind, SecretUnavailable
from agentogami.hosts.email_relay import RELAY_WAIT_S

__all__ = ["NO_ANSWER", "TokenAnswer", "TokenAsk", "TokenAsks", "TokenRelay", "TokenUnavailable", "digest_of", "mcp_token_router"]

MAX_TOKEN_CHARS = 8 * 1024   # = mcp_oauth.MAX_TOKEN_CHARS (not imported: the served host does not load the sign-in code)
NO_ANSWER = ("the platform did not answer with the sign-in of this MCP server in time, so nothing was sent to it; "
             "try again in a moment")

_Key = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{32}$")]
_Module = Annotated[str, StringConstraints(strict=True, pattern=r"^agentogami_mcp_[0-9a-f]{64}$")]
_Digest = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]
_Line = Annotated[str, StringConstraints(max_length=400, pattern=r"^[^\x00-\x1f\x7f]*$")]


class TokenAsk(BaseModel):
    """One ask as the served agent hands it to the platform: a key, the server's module (its name is the hash of its
    declaration) and, after a 401, the sha256 of the token the server refused. Nothing else: no workspace, owner or address."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    key: _Key
    module: _Module
    rejected: _Digest | None = None


class TokenAsks(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    asks: tuple[TokenAsk, ...] = ()


class TokenAnswer(BaseModel):
    """The answer the deployer hands the agent: the token (opened from its seal) and how long it may be used, or a refusal with
    the platform's own one line."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    outcome: Literal["token", "refused"]
    token: Annotated[str, StringConstraints(min_length=1, max_length=MAX_TOKEN_CHARS)] | None = Field(None, repr=False)
    expires_in: Annotated[int, Field(ge=1)] | None = None
    message: _Line | None = None

    @model_validator(mode="after")
    def _shape(self) -> "TokenAnswer":
        if (self.outcome == "token") != (self.token is not None and self.expires_in is not None):
            raise ValueError("a token answer carries the token and its life, and only it does")
        if self.outcome == "refused" and (self.token is not None or self.expires_in is not None):
            raise ValueError("a refusal carries no token")
        return self


class TokenUnavailable(SecretUnavailable):
    """No token for this server now. `plain` is what the MCP adapter says to the model (never a token or a server's words)."""

    def __init__(self, ref: str, plain: str):
        super().__init__(ref, SecretErrorKind.NOT_CONFIGURED)
        self.plain = plain


def digest_of(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class TokenRelay:
    """The served host's asks for sign-in tokens, and the tokens it got, in memory only."""

    def __init__(self, *, wait_s: float | None = None, clock=time.monotonic) -> None:
        self.wait_s, self._clock = wait_s, clock
        self._waiting: dict[str, tuple[TokenAsk, asyncio.Future]] = {}
        self._leases: dict[str, tuple[Secret, float]] = {}     # module -> (token, monotonic time it may be used until)
        self._rejected: dict[str, str] = {}                     # module -> digest of the token its server refused
        self._locks: dict[str, asyncio.Lock] = {}

    def _held(self, module: str) -> Secret | None:
        lease = self._leases.get(module)
        return lease[0] if lease is not None and self._clock() < lease[1] else None

    async def token(self, module: str) -> Secret:
        """The access token for this server, from memory while it is usable, else asked of the platform once (calls at the same
        time share the one ask). `TokenUnavailable` when the platform refused or did not answer in time."""
        held = self._held(module)
        if held is not None:
            return held
        lock = self._locks.setdefault(module, asyncio.Lock())
        async with lock:
            held = self._held(module)
            if held is not None:
                return held
            self._leases.pop(module, None)
            rejected = self._rejected.pop(module, None)
            ask = TokenAsk(key=secrets.token_hex(16), module=module, rejected=rejected)
            answer = None
            try:
                answer = await self._ask(ask)
            finally:
                if answer is None and rejected is not None:      # no answer (a timeout, a cancel): the next ask still renews
                    self._rejected.setdefault(module, rejected)
            if answer is None:
                raise TokenUnavailable(module, NO_ANSWER)
            if answer.outcome != "token":
                raise TokenUnavailable(module, answer.message or NO_ANSWER)
            token = Secret(answer.token)
            self._leases[module] = (token, self._clock() + answer.expires_in)
            return token

    def rejected(self, module: str, secret: Secret) -> None:
        """The server answered 401 to `secret`: it is dropped, and the next ask tells the platform which token was refused (once:
        a token already replaced changes nothing)."""
        lease = self._leases.get(module)
        if lease is not None and secrets.compare_digest(lease[0].reveal().encode(), secret.reveal().encode()):
            del self._leases[module]
            self._rejected[module] = digest_of(secret.reveal())

    async def _ask(self, ask: TokenAsk) -> TokenAnswer | None:
        future = asyncio.get_running_loop().create_future()
        self._waiting[ask.key] = (ask, future)
        try:
            return await asyncio.wait_for(asyncio.shield(future), RELAY_WAIT_S if self.wait_s is None else self.wait_s)
        except asyncio.TimeoutError:
            return None
        finally:
            self._waiting.pop(ask.key, None)     # withdrawn: a late answer finds nobody waiting

    def asks(self) -> tuple[TokenAsk, ...]:
        return tuple(ask for ask, future in self._waiting.values() if not future.done())

    def answer(self, key: str, answer: TokenAnswer) -> bool:
        """Whether an ask was waiting on `key` (and now has its answer). A second answer for one key changes nothing."""
        found = self._waiting.get(key)
        if found is None or found[1].done():
            return False
        found[1].set_result(answer)
        return True


def mcp_token_router(authenticator: Any, service: Any, relay: TokenRelay):
    """The two routes only the deployer calls, with this deployment's staff token (as the email outbox's)."""
    from fastapi import APIRouter, Depends, Path, Request
    from fastapi.responses import JSONResponse
    from pydantic import ValidationError
    from starlette.exceptions import HTTPException

    from agentogami.contracts import Principal
    from agentogami.hosts.email_relay import staff_only
    router = APIRouter(prefix="/api/mcp-token", tags=["mcp sign-in relay"])
    staff = staff_only(authenticator, service, "the sign-in asks are the platform's, through the deployer")

    @router.get("/asks", summary="The sign-in tokens this agent waits for")
    async def asks(principal: Annotated[Principal, Depends(staff)]) -> JSONResponse:
        return JSONResponse(TokenAsks(asks=relay.asks()).model_dump(mode="json"))

    @router.post("/asks/{key}", summary="The platform's answer for one ask")
    async def answered(key: Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")], request: Request,
                       principal: Annotated[Principal, Depends(staff)]) -> JSONResponse:
        try:
            answer = TokenAnswer.model_validate_json(await request.body())
        except ValidationError:
            raise HTTPException(422, "invalid answer") from None     # never the body: it may hold a token
        if not relay.answer(key, answer):
            raise HTTPException(404, "no ask waits on that key")
        return JSONResponse({"key": key, "outcome": answer.outcome})

    return router
