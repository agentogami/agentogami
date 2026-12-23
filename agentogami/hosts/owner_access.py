"""Owner access for the agent appliance (Docker feature step 3; proposed): a setup code, a passphrase, owner
sessions and the owner's API keys, kept in one file on the appliance's volume. On only when `AGENTOGAMI_OWNER_ACCESS`
names that file (the appliance sets it); every other deployment keeps the deploy file's token table alone.

- **First start.** While no passphrase is set, each host start makes a one-time setup code, keeps only its sha256 and
  writes the code once to the container log. `POST /api/owner/setup {code, passphrase}` sets the passphrase, spends the
  code and signs the owner in; a second use of the code, or an old start's code, is refused.
- **The passphrase** is at least `PASSPHRASE_MIN_CHARS` characters, stored as scrypt (`SCRYPT_N`, `SCRYPT_R`,
  `SCRYPT_P`), hashed in a worker thread (the event loop never waits on it). `POST /api/owner/login` and the setup
  route allow `LOGIN_ATTEMPTS` tries per `LOGIN_WINDOW_S` and connection address; past it, 429 before any hash. At most
  `MAX_HASH_WAITERS` requests wait for a hash; more are 429 too, so many addresses cannot queue the owner out. A refusal
  never says which part was wrong.
- **A session** is a random token in an HttpOnly, SameSite=Strict cookie (`__Host-` and Secure over HTTPS), held as its
  sha256 for `SESSION_TTL_S`. A request that the cookie authenticates and that changes something must carry an `Origin`
  whose host is the request's own: a cross-site POST is 403 even with the cookie. Changing the passphrase or signing out
  ends sessions at once.
- **API keys** (`ak_` and 32 random bytes) are for the owner's own systems (the OpenAI-compatible `/v1/` of a customer
  agent, the run API). The owner makes and revokes them; a key is shown once, kept as its sha256, and a revoked key is
  refused on its next request. A key is never staff and holds no reviewer role: it cannot decide an approval, manage keys
  or change the passphrase, and an internal agent's `/v1/` answers only staff, so not a key.

The owner is the client's staff (approvals are theirs) with Go live's staff grant (`golive_deployer.STAFF_SCOPES`)
and its role rule; a key has that grant without `credentials.write`, narrowed by the spec's roles, and no
reviewer role. The record is read once at start, strictly: a record that does not read refuses the start in one line
that says how to reset it. Every change holds one lock from the check to the write (two requests never interleave, and a
sign-in with the old passphrase cannot outlive its change); the text is taken on the event loop and written whole in a
worker thread (a temporary file of its own, fsync, rename).

The session cookie is read under both names, `__Host-` and bare: the scheme the host sees can differ from the browser's
(a TLS proxy without `AGENTOGAMI_TRUST_PROXY`), and a browser sends a `__Host-` cookie only over HTTPS.

Benchmark: hermes-agent@0a374d16 hermes_cli/dashboard_auth (cookies.py: HttpOnly, `__Host-` on HTTPS, Secure only over
HTTPS, every name variant cleared; routes.py: `_password_rate_limited`, 10 tries a minute per address, generic
failures). Numbers: docs/REFERENCE-PARAMETERS.md, "Agent appliance".
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from starlette.exceptions import HTTPException

from agentogami.contracts import PolicySpec, Principal
from agentogami.hosts.delivery_limits import RateLimiter, client_address, trust_proxy
from agentogami.hosts.settings import SettingsError
from agentogami.kernel.policy import principal_for
from agentogami.kernel.policy.authority import CurrentIdentity

__all__ = ["OWNER_ACCESS_VAR", "Busy", "OwnerAccess", "RecordUnreadable", "owner_router"]

logger = logging.getLogger(__name__)

OWNER_ACCESS_VAR = "AGENTOGAMI_OWNER_ACCESS"
SESSION_COOKIE = "agentogami_owner"
# docs/REFERENCE-PARAMETERS.md, "Agent appliance".
PASSPHRASE_MIN_CHARS = 12
PASSPHRASE_MAX_CHARS = 1024
SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_BYTES = 2 ** 17, 8, 1, 32
SCRYPT_MAXMEM = 256 * 1024 * 1024
SESSION_TTL_S = 12 * 3600
MAX_SESSIONS = 20
MAX_KEYS = 50
MAX_REVOKED_KEPT = 20  # revoked keys listed for the owner; older ones are dropped from the record
MAX_HASH_WAITERS = 4
SESSION_TOKEN_BYTES = 32
KEY_ID_BYTES = 6
LOGIN_ATTEMPTS = 10
LOGIN_WINDOW_S = 60.0
SETUP_CODE_GROUPS = 3
# Crockford's base32 without I, L, O and U: nothing to misread when it is typed from a log.
_CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
KEY_PREFIX = "ak_"
OWNER_USER = "owner"
# hosts/golive_deployer.py STAFF_SCOPES, the staff grant of a delivered agent (a test keeps them equal).
STAFF_SCOPES = ("tools.read", "visitor.read", "tools.execute", "tasks.read", "tasks.write", "credentials.write", "memory.read",
                "memory.write", "text.read", "knowledge.read", "schedules.read", "schedules.write",
                "connectors.write")
KEY_SCOPES = tuple(scope for scope in STAFF_SCOPES if scope != "credentials.write")
VISITOR_ROLE = "visitor"
_UNSAFE = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class RecordUnreadable(SettingsError):
    """The owner's access record does not read: the host refuses to start, in one line."""


class Busy(Exception):
    """More requests wait for a passphrase hash than `MAX_HASH_WAITERS`: answered 429."""


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def _now() -> float:
    return time.time()


def _iso(when: float) -> str:
    return datetime.fromtimestamp(when, timezone.utc).isoformat(timespec="seconds")


def _scrypt(passphrase: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    # surrogatepass: a passphrase with a lone surrogate (valid JSON) hashes instead of failing the request
    return hashlib.scrypt(passphrase.encode("utf-8", "surrogatepass"), salt=salt, n=n, r=r, p=p, dklen=SCRYPT_BYTES,
                          maxmem=SCRYPT_MAXMEM)


def _setup_code() -> str:
    groups = ["".join(secrets.choice(_CODE_ALPHABET) for _ in range(4)) for _ in range(SETUP_CODE_GROUPS)]
    return "-".join(groups)


def _normal_code(text: str) -> str:
    """The code as typed: case, spaces and dashes do not matter; the look-alike letters read as the digits they mean."""
    cleaned = "".join(text.upper().split()).replace("-", "")
    return cleaned.translate(str.maketrans({"O": "0", "I": "1", "L": "1"}))


def _write_whole(path: Path, text: str) -> None:
    """A kill or a power loss leaves the old record or the new one; each write has a temporary file of its own."""
    descriptor, partial = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(partial, path)
    except BaseException:
        Path(partial).unlink(missing_ok=True)
        raise
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


_RESET = ("delete it and restart the container to set the owner up again with a new setup code (the owner's API keys "
          "are lost)")


def _read_record(path: Path) -> _State:
    """The record, strictly: any other shape refuses the start (RecordUnreadable)."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("version") != 1:
            raise ValueError
        passphrase = raw.get("passphrase")
        if passphrase is not None:
            if (not isinstance(passphrase, dict) or set(passphrase) != {"salt", "n", "r", "p", "hash"}
                    or not all(type(passphrase[k]) is int and passphrase[k] > 0 for k in ("n", "r", "p"))
                    or passphrase["n"] < 2 or passphrase["n"] & (passphrase["n"] - 1)  # scrypt's N is a power of two
                    or 128 * passphrase["r"] * passphrase["n"] > SCRYPT_MAXMEM):
                raise ValueError
            bytes.fromhex(passphrase["salt"]), bytes.fromhex(passphrase["hash"])
        setup_code = raw.get("setup_code")
        if setup_code is not None and not isinstance(setup_code, str):
            raise ValueError
        sessions = {str(token): float(expiry) for token, expiry in (raw.get("sessions") or {}).items()}
        if not all(math.isfinite(expiry) for expiry in sessions.values()):
            raise ValueError
        keys = []
        for item in raw.get("keys") or ():
            if (not isinstance(item, dict) or set(item) - {"id", "name", "digest", "hint", "created_at", "revoked_at"}
                    or not all(isinstance(item.get(k), str) for k in ("id", "name", "digest", "hint", "created_at"))
                    or not isinstance(item.get("revoked_at"), (str, type(None)))):
                raise ValueError
            keys.append(_Key(**item))
        return _State(passphrase=passphrase, setup_code=setup_code, sessions=sessions, keys=keys)
    except (OSError, ValueError, TypeError, AttributeError):
        raise RecordUnreadable("AGENTOGAMI_OWNER_ACCESS", f"names an owner record that cannot be read: {_RESET}") from None


@dataclass
class _Key:
    id: str
    name: str
    digest: str
    hint: str
    created_at: str
    revoked_at: str | None = None



@dataclass
class _State:
    passphrase: dict | None = None
    setup_code: str | None = None  # its sha256
    sessions: dict[str, float] = field(default_factory=dict)  # sha256 of the token -> expiry (epoch seconds)
    keys: list[_Key] = field(default_factory=list)


class OwnerAccess:
    """The owner's access record of one appliance (the module docstring). Build it with `open`."""

    def __init__(self, path: Path, state: _State, *, client_id: str, policy: PolicySpec,
                 clock: Callable[[], float] = _now, identity: tuple[str, str] | None = None) -> None:
        self.path = path
        self._state = state
        self._clock = clock
        self._lock = asyncio.Lock()  # every change, from its check to its write
        self._waiting = 0
        self._limiter = RateLimiter(window_seconds=LOGIN_WINDOW_S, max_requests=LOGIN_ATTEMPTS)
        declared = list((policy.roles or {}).keys())
        roles = [role for role in declared if role != VISITOR_ROLE][:1] or ["client"]  # Go live's staff role rule
        # The owner's (account, user); by default the client's own account and `owner`. The appliance gives the identity
        # that approved the agent's connectors, so the keys the owner enters are the ones they read.
        self._account, user = identity if identity is not None else (client_id, OWNER_USER)
        self._owner = principal_for(client_id, self._account, user, granted=STAFF_SCOPES, roles=roles, spec=policy)
        self._owner_identity = CurrentIdentity(self._owner, frozenset(roles), True)
        self._client_id, self._policy, self._roles, self._user = client_id, policy, roles, user

    @classmethod
    def open(cls, path: Path, *, client_id: str, policy: PolicySpec, clock: Callable[[], float] = _now,
             identity: tuple[str, str] | None = None) -> OwnerAccess:
        """Read the record (a new one when the file does not exist yet). With no passphrase set, a new setup code is
        made, kept as its digest and logged once: the code of an earlier start no longer works."""
        state = _read_record(path) if path.exists() else _State()
        access = cls(path, state, client_id=client_id, policy=policy, clock=clock, identity=identity)
        if state.passphrase is None:
            code = _setup_code()
            state.setup_code = _digest(_normal_code(code))
            _write_whole(path, access._snapshot())
            logger.warning("owner setup code: %s (open this agent's address and enter it to set the owner's passphrase;"
                           " it works once, and a restart makes a new one)", code)
        else:
            access._expire()
        return access

    # --- the record -------------------------------------------------------------------------------------------------

    def _snapshot(self) -> str:
        state = self._state
        return json.dumps({"version": 1, "passphrase": state.passphrase, "setup_code": state.setup_code,
                           "sessions": state.sessions, "keys": [dict(key.__dict__) for key in state.keys]},
                          indent=1) + "\n"

    async def _persist(self) -> None:
        """Called with the lock held: the text is taken here, on the event loop, and written in a worker thread."""
        await asyncio.to_thread(_write_whole, self.path, self._snapshot())

    def _expire(self) -> bool:
        now = self._clock()
        live = {token: expiry for token, expiry in self._state.sessions.items() if expiry > now}
        changed = len(live) != len(self._state.sessions)
        self._state.sessions = live
        return changed

    @property
    def set_up(self) -> bool:
        return self._state.passphrase is not None

    # --- what a request authenticates as ---------------------------------------------------------------------------

    def authenticate(self, request: Any) -> Principal | None:
        """The owner (a session cookie) or one of the owner's keys (a bearer `ak_...`), or `None`. A cookie on a
        request that changes something counts only with a same-host `Origin`."""
        header = request.headers.get("authorization", "")
        if header:
            token = header[7:].strip() if header.startswith("Bearer ") else ""
            return self._key_principal(token) if token.startswith(KEY_PREFIX) else None
        session = self._session_of(request)
        if session is None:
            return None
        if request.method in _UNSAFE and not same_origin(request):
            return None
        return self._owner

    def owner_signed_in(self, request: Any) -> bool:
        return self._session_of(request) is not None

    def _session_of(self, request: Any) -> str | None:
        for name in (f"__Host-{SESSION_COOKIE}", SESSION_COOKIE):
            token = request.cookies.get(name)
            if token:
                digest = _digest(token)
                expiry = self._state.sessions.get(digest)
                if expiry is not None and expiry > self._clock():
                    return digest
        return None

    def _key_principal(self, token: str) -> Principal | None:
        presented = _digest(token)
        found = None
        for key in self._state.keys:  # every key compared, a match or not (auth.py's rule)
            if hmac.compare_digest(presented, key.digest) and key.revoked_at is None:
                found = key
        if found is None:
            return None
        return principal_for(self._client_id, self._account, f"key-{found.id}", granted=KEY_SCOPES,
                             roles=self._roles, spec=self._policy)

    def current(self, client_id: str, tenant_id: str, subject_id: str) -> CurrentIdentity | None:
        """The current identity of the owner or a live key, for the kernel's staff checks."""
        if (client_id, tenant_id) != (self._client_id, self._account):
            return None
        if subject_id == self._user:
            return self._owner_identity
        if subject_id.startswith("key-"):
            key = next((k for k in self._state.keys if f"key-{k.id}" == subject_id and k.revoked_at is None), None)
            if key is not None:
                principal = principal_for(self._client_id, self._account, subject_id, granted=KEY_SCOPES,
                                          roles=self._roles, spec=self._policy)
                # No reviewer role: a key can never decide an approval (policy/decisions.py matches rule roles here).
                return CurrentIdentity(principal, frozenset(), False)
        return None

    # --- the passphrase and sessions -------------------------------------------------------------------------------

    def limited(self, request: Any) -> bool:
        return not self._limiter.allow(client_address(request, trusted_proxy=trust_proxy()))

    async def _hashing(self):
        """Enter the lock for a change that hashes; `Busy` when `MAX_HASH_WAITERS` already wait."""
        if self._waiting >= MAX_HASH_WAITERS:
            raise Busy()
        self._waiting += 1
        try:
            await self._lock.acquire()
        finally:
            self._waiting -= 1

    @staticmethod
    async def _hash(passphrase: str, salt: bytes, n: int, r: int, p: int) -> bytes:
        return await asyncio.to_thread(_scrypt, passphrase, salt, n, r, p)

    async def _new_hash(self, passphrase: str) -> dict:
        salt = secrets.token_bytes(16)
        hashed = await self._hash(passphrase, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
        return {"salt": salt.hex(), "n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P, "hash": hashed.hex()}

    async def _matches(self, passphrase: str) -> bool:
        stored = self._state.passphrase
        if stored is None:
            return False
        hashed = await self._hash(passphrase, bytes.fromhex(stored["salt"]), stored["n"], stored["r"], stored["p"])
        return hmac.compare_digest(hashed.hex(), stored["hash"])

    async def setup(self, code: str, passphrase: str) -> str | None:
        """Spend the setup code and set the passphrase; a new session token, or `None` (wrong code, or already set)."""
        await self._hashing()
        try:
            presented = _digest(_normal_code(code))
            expected = self._state.setup_code or ""
            if self.set_up or not expected or not hmac.compare_digest(presented, expected):
                return None
            self._state.passphrase = await self._new_hash(passphrase)
            self._state.setup_code = None
            token = self._new_session()
            await self._persist()
        finally:
            self._lock.release()
        logger.info("owner passphrase set; the setup code is spent")
        return token

    async def login(self, passphrase: str) -> str | None:
        await self._hashing()
        try:  # checked and signed in under the lock: a change in between cannot be outlived
            if not await self._matches(passphrase):
                return None
            token = self._new_session()
            await self._persist()
            return token
        finally:
            self._lock.release()

    async def change(self, current: str, new: str) -> str | None:
        """A new passphrase ends every session, this one included, and starts one new session."""
        await self._hashing()
        try:
            if not await self._matches(current):
                return None
            self._state.passphrase = await self._new_hash(new)
            self._state.sessions = {}
            token = self._new_session()
            await self._persist()
            return token
        finally:
            self._lock.release()

    def _new_session(self) -> str:
        self._expire()
        token = secrets.token_urlsafe(SESSION_TOKEN_BYTES)
        sessions = self._state.sessions
        sessions[_digest(token)] = self._clock() + SESSION_TTL_S
        while len(sessions) > MAX_SESSIONS:  # the oldest session goes first
            sessions.pop(min(sessions, key=sessions.get))
        return token

    async def logout(self, request: Any) -> None:
        async with self._lock:
            digest = self._session_of(request)
            if digest is not None:
                self._state.sessions.pop(digest, None)
                await self._persist()

    # --- the owner's API keys --------------------------------------------------------------------------------------

    def keys(self) -> list[dict]:
        return [{"id": k.id, "name": k.name, "hint": k.hint, "created_at": k.created_at, "revoked_at": k.revoked_at}
                for k in self._state.keys]

    async def create_key(self, name: str) -> dict | None:
        async with self._lock:
            if sum(1 for k in self._state.keys if k.revoked_at is None) >= MAX_KEYS:
                return None
            token = KEY_PREFIX + secrets.token_urlsafe(32)
            key = _Key(id=secrets.token_hex(KEY_ID_BYTES), name=name, digest=_digest(token), hint=token[-4:],
                       created_at=_iso(self._clock()))
            self._state.keys.append(key)
            await self._persist()
            return {"id": key.id, "name": key.name, "key": token, "hint": key.hint, "created_at": key.created_at}

    async def revoke_key(self, key_id: str) -> bool:
        async with self._lock:
            key = next((k for k in self._state.keys if k.id == key_id), None)
            if key is None:
                return False
            if key.revoked_at is None:
                key.revoked_at = _iso(self._clock())
                revoked = [k for k in self._state.keys if k.revoked_at is not None]
                for old in sorted(revoked, key=lambda k: k.revoked_at)[:-MAX_REVOKED_KEPT or None]:
                    self._state.keys.remove(old)  # the record does not grow with every create-and-revoke
                await self._persist()
            return True


def same_origin(request: Any) -> bool:
    """The request's `Origin` names this host (host and port; a TLS proxy in front changes only the scheme)."""
    origin = request.headers.get("origin")
    host = request.headers.get("host")
    if not origin or not host or origin == "null":
        return False
    return urlsplit(origin).netloc.lower() == host.lower()


def _https(request: Any) -> bool:
    if request.url.scheme == "https":
        return True
    return trust_proxy() and request.headers.get("x-forwarded-proto", "").lower() == "https"


def _set_session(response: Response, request: Any, token: str) -> None:
    secure = _https(request)
    name = f"__Host-{SESSION_COOKIE}" if secure else SESSION_COOKIE
    response.set_cookie(name, token, max_age=SESSION_TTL_S, path="/", httponly=True, samesite="strict", secure=secure)


def _clear_session(response: Response) -> None:
    # Pattern from hermes-agent@0a374d16 hermes_cli/dashboard_auth/cookies.py:_clear_cookie_variants: every name variant.
    response.set_cookie(f"__Host-{SESSION_COOKIE}", "", max_age=0, path="/", httponly=True, samesite="strict",
                        secure=True)
    response.set_cookie(SESSION_COOKIE, "", max_age=0, path="/", httponly=True, samesite="strict")


_Passphrase = Annotated[str, StringConstraints(min_length=PASSPHRASE_MIN_CHARS, max_length=PASSPHRASE_MAX_CHARS)]


class _SetupBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    code: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    passphrase: _Passphrase


class _LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    passphrase: Annotated[str, StringConstraints(min_length=1, max_length=PASSPHRASE_MAX_CHARS)]


class _ChangeBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    current: Annotated[str, StringConstraints(min_length=1, max_length=PASSPHRASE_MAX_CHARS)]
    new: _Passphrase


class _KeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")]


PRODUCT_VAR = "APPLIANCE_PRODUCT_NAME"  # the image's build argument (deploy/appliance/Dockerfile), so a rename is one setting
DEFAULT_PRODUCT = "agentogami"


def product_name(environ: Any = None) -> str:
    """The name the console's pages show beside the logo: `APPLIANCE_PRODUCT_NAME`, else the default."""
    environ = os.environ if environ is None else environ
    return (environ.get(PRODUCT_VAR) or "").strip() or DEFAULT_PRODUCT


def owner_router(access: OwnerAccess, *, environ: Any = None) -> APIRouter:
    """`/api/owner/...`: the setup, sign-in and key routes (the module docstring). The state also names the product, which
    the sign-in page shows before there is a session."""
    router = APIRouter(prefix="/api/owner")

    def refuse_cross_site(request: Request) -> None:
        if not same_origin(request):
            raise HTTPException(403, "cross-site request refused")

    async def busy_is_429(call):
        try:
            return await call
        except Busy:
            raise HTTPException(429, "too many attempts; wait a minute") from None

    def require_owner(request: Request) -> None:
        if request.method in _UNSAFE:  # a read is SameSite's; a change must also come from this host's page
            refuse_cross_site(request)
        if not access.owner_signed_in(request):
            raise HTTPException(401, "sign in as the owner first")

    @router.get("/state")
    async def state(request: Request) -> JSONResponse:
        return JSONResponse({"set_up": access.set_up, "signed_in": access.owner_signed_in(request),
                             "product": product_name(environ)}, headers={"Cache-Control": "no-store"})

    @router.post("/setup")
    async def setup(request: Request, body: _SetupBody) -> JSONResponse:
        refuse_cross_site(request)
        if access.limited(request):
            raise HTTPException(429, "too many attempts; wait a minute")
        token = await busy_is_429(access.setup(body.code, body.passphrase))
        if token is None:
            logger.warning("owner setup refused (a wrong or spent code)")
            raise HTTPException(401, "the setup code is wrong or already used")
        response = JSONResponse({"set_up": True, "signed_in": True}, status_code=201)
        _set_session(response, request, token)
        return response

    @router.post("/login")
    async def login(request: Request, body: _LoginBody) -> JSONResponse:
        refuse_cross_site(request)
        if access.limited(request):
            raise HTTPException(429, "too many attempts; wait a minute")
        token = await busy_is_429(access.login(body.passphrase)) if access.set_up else None
        if token is None:
            logger.warning("owner sign-in refused")
            raise HTTPException(401, "wrong passphrase")
        response = JSONResponse({"signed_in": True})
        _set_session(response, request, token)
        return response

    @router.post("/logout")
    async def logout(request: Request) -> Response:
        refuse_cross_site(request)
        await access.logout(request)
        response = Response(status_code=204)
        _clear_session(response)
        return response

    @router.post("/passphrase")
    async def change(request: Request, body: _ChangeBody) -> JSONResponse:
        require_owner(request)
        if access.limited(request):
            raise HTTPException(429, "too many attempts; wait a minute")
        token = await busy_is_429(access.change(body.current, body.new))
        if token is None:
            raise HTTPException(401, "wrong passphrase")
        response = JSONResponse({"signed_in": True})
        _set_session(response, request, token)
        return response

    @router.get("/keys")
    async def keys(request: Request) -> JSONResponse:
        require_owner(request)
        return JSONResponse({"keys": access.keys()}, headers={"Cache-Control": "no-store"})

    @router.post("/keys")
    async def create_key(request: Request, body: _KeyBody) -> JSONResponse:
        require_owner(request)
        made = await access.create_key(body.name)
        if made is None:
            raise HTTPException(409, f"at most {MAX_KEYS} live keys; revoke one first")
        return JSONResponse(made, status_code=201, headers={"Cache-Control": "no-store"})

    @router.delete("/keys/{key_id}")
    async def revoke_key(request: Request, key_id: str) -> Response:
        require_owner(request)
        if not await access.revoke_key(key_id):
            raise HTTPException(404, "no such key")
        return Response(status_code=204)

    return router
