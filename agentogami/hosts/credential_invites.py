"""05.56 / the "send to my developer" link, as a service. NEEDS SECURITY REVIEW (an unauthenticated write path).

A client who cannot enter a database password or an API key themselves makes a link for a technical helper. The link opens
ONE write-only credential card, needs no account, and shows nothing else (`credential_invite_routes.py` is the HTTP side,
`/c/{token}`). This module is what the link means.

The token (`cit1.<claims>.<signature>`) follows 05.53's HMAC rules (`delivery_widget.mint_token`/`read_token`): claims
are canonical JSON, the signature is HMAC-SHA256 over a domain-separated context and the claims, compared in constant
time, and the token expires. The key is derived from the credential store's own sealing key (04.86's store) by a second
HMAC, so no new secret is configured and a token cannot be turned into a sealing key; the claims carry the sealing key's
id, so rotating the key keeps older links checkable. The claims hold ids only (client, tenant, invite, key id, expiry):
never a ref, a value or a person.

Everything that makes a link single use, revocable and narrow is the row (`cap_credentials.invites`), not the token:

- **Single use.** A link is spent in the SAME transaction that saves the helper's value (`CredentialService.put(entry=)`),
  by one guarded UPDATE (`used_at IS NULL AND revoked_at IS NULL AND expires_at > now`). Two helpers racing, or one
  double-click, save exactly one value; a failed save (wrong revision, authority lost) rolls the spend back too. Opening
  the page (GET) spends nothing, so a chat app that pre-fetches the link cannot burn it.
- **Expires** 24 hours after it was made (`expires_at` in the row, `exp` in the claims).
- **Revocable** by the client, any time before it is used.
- **Narrow.** The helper supplies a value and nothing else. The credential's ref, kind and typed destination come from the
  row, which the client wrote: the helper cannot point the credential at another host or write another ref. The page can
  test the connection only for a value that this very link saved (`entered_by = helper:<invite id>`). Nothing here reads a
  value, lists a credential or touches another page.
- **The client's authority is rechecked on every use.** The link writes AS the client who made it, through the same
  `CredentialService` (current USER, `credentials.write`, policy lock, owner row lock). Remove that person's access and
  every link they made stops working.
- **Recorded.** The saved credential belongs to the client (`owner_subject_id`), with `entered_by = helper:<invite id>` and
  `entered_at`: who entered it and when. The client's list shows the link by its label.

A token that fails any check (shape, signature, key, expiry, unknown id, wrong deployment) is one answer, `invalid`, so a
guesser learns nothing. Only a holder of a validly signed token learns whether it is used, expired or revoked.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from pydantic import ValidationError

from agentogami.contracts import GuardViolation, NotFound, PrincipalKind, Scope, SecretUnavailable
from agentogami.hosts import credential_invite_rows as rows
from agentogami.hosts import credential_rows
from agentogami.hosts.credential_routes import PutCredential
from agentogami.hosts.credentials import check_not_grant
from agentogami.hosts.credential_steps import guide_for
from agentogami.kernel.policy import scope_of

__all__ = ["InviteInput", "InviteRefused", "CredentialInvites", "InviteView", "LIFETIME", "TOKEN_PREFIX", "helper_value"]

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "cit1."
TOKEN_CONTEXT = b"agentogami-credential-invite-v1\n"
KEY_CONTEXT = b"agentogami-credential-invite-key-v1"
LIFETIME = timedelta(hours=24)
MAX_LIVE_PER_OWNER = 10
MAX_TOKEN_CHARS = 1024
MAX_FIELD_CHARS = 8192
HELPER_PREFIX = "helper:"


class InviteRefused(Exception):
    """The link cannot be used. `reason` is `invalid`, `used`, `expired`, `revoked`, `conflict`, `not_entered` or `too_many`.
    It carries no value and no secret."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class InviteInput(Exception):
    """The helper's form is not usable (a field is missing, blank or too long). Never carries the submitted text."""


@dataclass(frozen=True)
class InviteView:
    invite_id: str
    ref: str
    kind: str
    need: Mapping[str, Any]
    label: str | None
    language: str
    owner_subject_id: str
    client_id: str
    tenant_id: str
    state: str  # live | used | expired | revoked
    created_at: Any
    expires_at: Any
    guide: str


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def signing_key(sealing_secret: str) -> bytes:
    """A key for tokens only: HMAC of a fixed label under the sealing key, so it never doubles as the sealing key."""
    return hmac.new(sealing_secret.encode("utf-8"), KEY_CONTEXT, hashlib.sha256).digest()


def mint(key: bytes, claims: dict[str, Any]) -> str:
    # Pattern from hosts/delivery_widget.py:mint_token (05.53): canonical JSON claims, HMAC-SHA256 under a domain context.
    payload = _b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = hmac.new(key, TOKEN_CONTEXT + payload.encode("ascii"), hashlib.sha256).digest()
    return f"{TOKEN_PREFIX}{payload}.{_b64(signature)}"


def peek(token: str) -> dict[str, Any] | None:
    """The claims of a well-formed token WITHOUT checking its signature: only to find which key to check it with."""
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX) or len(token) > MAX_TOKEN_CHARS:
        return None
    try:
        payload, _signature = token[len(TOKEN_PREFIX):].split(".")
        claims = json.loads(_unb64(payload))
    except (ValueError, binascii.Error, UnicodeError):
        return None
    if (not isinstance(claims, dict) or claims.get("v") != 1 or type(claims.get("exp")) is not int
            or not all(isinstance(claims.get(name), str) and claims[name] for name in ("c", "t", "i", "k"))):
        return None
    return claims


def read(key: bytes, token: str, *, now: float) -> dict[str, Any] | None:
    """The claims of an intact, unexpired token, else None."""
    claims = peek(token)
    if claims is None:
        return None
    try:
        payload, signature = token[len(TOKEN_PREFIX):].split(".")
        expected = hmac.new(key, TOKEN_CONTEXT + payload.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _unb64(signature)):
            return None
    except (ValueError, binascii.Error, UnicodeError):
        return None
    return claims if claims["exp"] > now else None


def helper_value(kind: str, form: Mapping[str, str]) -> str:
    """The credential value the helper's form makes. A database credential is the JSON `{"user", "password"}` the SQL
    helper reads (`adapters/sql/results.py`); every other kind is one value. Raises InviteInput without echoing text."""
    def field(name: str) -> str:
        text = form.get(name)
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_FIELD_CHARS:
            raise InviteInput(name)
        return text
    if kind in {"postgresql", "mysql"}:
        return json.dumps({"user": field("user"), "password": field("password")}, separators=(",", ":"))
    return field("value")


class _Entry:
    """What `CredentialService.put(entry=)` calls: who entered the value, and the spend of the link in its transaction."""

    def __init__(self, invite_id: str) -> None:
        self.invite_id = invite_id
        self.by = HELPER_PREFIX + invite_id

    async def consume(self, uow, now) -> None:
        if not await rows.consume(uow, self.invite_id, now):
            raise InviteRefused("used")


class CredentialInvites:
    def __init__(self, kernel, authority, credentials) -> None:
        self._kernel, self._authority, self._credentials = kernel, authority, credentials

    # ---- the client's side: make, list, withdraw ---------------------------------------------------------------------

    async def _signing(self, key_id: str) -> bytes | None:
        config = self._credentials._config
        ref = None if config is None else config.keys.get(key_id)
        if ref is None:
            return None
        try:
            return signing_key((await self._kernel.host.secrets.resolve(ref)).reveal())
        except SecretUnavailable:
            return None

    async def create(self, actor, ref: str, *, kind: str, need: Mapping[str, Any], label: str | None, language: str) -> dict:
        """Make one link for the actor's own `ref`. Returns `{invite_id, path, expires_at}`: the only place the token is
        ever shown (it is not stored). Raises NotFound (no credential authority, or the ref is another person's),
        InviteRefused('too_many') and SecretUnavailable (no signing key)."""
        config = self._credentials._config
        if config is None:
            raise NotFound("no credential authority")
        key_id = config.active_key_id
        key = await self._signing(key_id)
        if key is None:
            raise SecretUnavailable(config.keys[key_id].secret, None)
        now = self._kernel.clock()
        invite_id = secrets.token_hex(16)
        expires = now + LIFETIME
        async with self._kernel.host.units(scope_of(actor)) as uow:
            await self._credentials._authorize(uow, actor)
            check_not_grant(ref, await credential_rows.owned(uow, ref, actor))  # NotFound when the ref is another person's
            if await rows.count_live(uow, actor.subject_id, now) >= MAX_LIVE_PER_OWNER:
                raise InviteRefused("too_many")
            await rows.insert_invite(uow, {"client_id": actor.client_id, "tenant_id": actor.tenant_id,
                "invite_id": invite_id, "ref": ref, "owner_subject_id": actor.subject_id, "kind": kind,
                "need": dict(need), "label": label, "language": language, "key_id": key_id,
                "created_at": now, "expires_at": expires})
        token = mint(key, {"v": 1, "c": actor.client_id, "t": actor.tenant_id, "i": invite_id, "k": key_id,
                           "exp": int(expires.timestamp())})
        return {"invite_id": invite_id, "path": "/c/" + token, "expires_at": expires.isoformat()}

    async def listing(self, actor, ref: str) -> list[dict]:
        now = self._kernel.clock()
        async with self._kernel.host.units(scope_of(actor)) as uow:
            await self._credentials._authorize(uow, actor)
            found = await rows.listing(uow, actor.subject_id, ref)
        return [{"invite_id": row["invite_id"], "label": row["label"], "language": row["language"],
                 "state": _state(row, now), "created_at": row["created_at"].isoformat(),
                 "expires_at": row["expires_at"].isoformat(),
                 "used_at": None if row["used_at"] is None else row["used_at"].isoformat()} for row in found]

    async def revoke(self, actor, invite_id: str) -> None:
        async with self._kernel.host.units(scope_of(actor)) as uow:
            await self._credentials._authorize(uow, actor)
            if not await rows.revoke(uow, actor.subject_id, invite_id, self._kernel.clock()):
                raise NotFound("no such unused link")

    # ---- the helper's side: open, save, test -------------------------------------------------------------------------

    async def view(self, token: str) -> InviteView | None:
        """The link a token names, or None for anything not validly signed, unknown or from another deployment."""
        claims = peek(token)
        if claims is None or claims["c"] != self._kernel.host.settings.client_id or claims["t"] == "*":
            return None
        key = await self._signing(claims["k"])
        now = self._kernel.clock()
        if key is None or read(key, token, now=0) is None:  # the signature only; expiry is judged from the row
            return None
        async with self._kernel.host.units(Scope(client_id=claims["c"], tenant_id=claims["t"])) as uow:
            row = await rows.get(uow, claims["i"])
        if row is None or row["key_id"] != claims["k"]:
            return None
        state = _state(row, now)
        if state == "live" and await self._authority.current(row["client_id"], row["tenant_id"], row["owner_subject_id"]) is None:
            state = "revoked"  # the person who made it no longer has access
        need = row["need"]
        return InviteView(invite_id=row["invite_id"], ref=row["ref"], kind=row["kind"], need=need, label=row["label"],
            language=row["language"], owner_subject_id=row["owner_subject_id"], client_id=row["client_id"],
            tenant_id=row["tenant_id"], state=state, created_at=row["created_at"], expires_at=row["expires_at"],
            guide=guide_for(row["kind"], str(need.get("service", ""))))

    async def _actor(self, view: InviteView):
        identity = await self._authority.current(view.client_id, view.tenant_id, view.owner_subject_id)
        if identity is None or identity.principal.kind != PrincipalKind.USER:
            raise InviteRefused("revoked")
        return identity.principal

    async def submit(self, view: InviteView, form: Mapping[str, str]) -> None:
        """Save the helper's value for the link's ref, spending the link in the same transaction. Raises InviteRefused
        (`used`/`expired`/`revoked`: not live; `conflict`: the credential changed meanwhile, nothing was spent),
        InviteInput (the form), SecretUnavailable (no sealing key)."""
        if view.state != "live":
            raise InviteRefused(view.state)
        value = helper_value(view.kind, form)
        actor = await self._actor(view)
        try:
            async with self._kernel.host.units(scope_of(actor)) as uow:
                await self._credentials._authorize(uow, actor)
                current = await credential_rows.owned(uow, view.ref, actor)
            body = PutCredential(value=value, kind=view.kind, expected_revision=None if current is None else current["revision"],
                                 destination=view.need.get("destination"))
        except NotFound:
            raise InviteRefused("revoked") from None
        except (ValueError, ValidationError):
            raise InviteInput("value") from None
        try:
            await self._credentials.put(actor, view.ref, body, entry=_Entry(view.invite_id))
        except InviteRefused:
            # Someone spent, withdrew or outlived the link between the page load and this save; say which.
            async with self._kernel.host.units(Scope(client_id=view.client_id, tenant_id=view.tenant_id)) as uow:
                row = await rows.get(uow, view.invite_id)
            state = "used" if row is None else _state(row, self._kernel.clock())
            raise InviteRefused("used" if state == "live" else state) from None
        except GuardViolation:
            raise InviteRefused("conflict") from None
        except NotFound:
            raise InviteRefused("revoked") from None

    async def test(self, view: InviteView) -> dict:
        """The credential's own trusted probe, for the value THIS link saved and no other."""
        if view.state not in {"live", "used"}:
            raise InviteRefused(view.state)
        if view.expires_at <= self._kernel.clock():
            raise InviteRefused("expired")  # review S3: a used link stops testing when it expires too
        actor = await self._actor(view)
        try:
            async with self._kernel.host.units(scope_of(actor)) as uow:
                await self._credentials._authorize(uow, actor)
                current = await credential_rows.owned(uow, view.ref, actor)
        except NotFound:
            raise InviteRefused("revoked") from None
        if current is None or current["entered_by"] != HELPER_PREFIX + view.invite_id:
            raise InviteRefused("not_entered")
        try:
            result = await self._credentials.probe(actor, view.ref, expected_revision=current["revision"])
        except NotFound:
            raise InviteRefused("conflict") from None
        return {"ok": bool(result.get("ok")), "error": None if result.get("ok") else str(result.get("error") or "failed")}


def _state(row, now) -> str:
    if row["used_at"] is not None:
        return "used"
    if row["revoked_at"] is not None:
        return "revoked"
    return "expired" if row["expires_at"] <= now else "live"
