"""brain.ext.vault — the secrets vault (VAULT-AND-CONNECTORS §§1–4).

The custody layer of the turnkey platform. What it enforces, MECHANICALLY:

* **Refs, not values** (§1): ``secret_ref://<workspace_id>/<name>`` handles are
  opaque and stable across rotation; possessing a ref grants nothing. Values
  exist only inside the vault backend and inside a resolving tool's process at
  call time.
* **Custody** (§2): metadata is readable; the value is write-only through
  :meth:`Vault.store_secret` and readable by NO API — only :meth:`Vault.resolve`
  (the server-side resolver) touches it. The SQLite file lives under a platform
  data dir, never inside any workspace tree (constructor-refused).
* **Permissioned resolution** (§3): a tool resolves only refs it declared at
  registration; an undeclared ref is refused AND audited. Revocation is
  immediate and the typed error carries the fix. Every store/rotate/revoke/
  test/resolve emits an audit event that never contains a value.
* **Sanitized errors** (§4): ``last_test.error`` stores only the
  ``ext.mcp.sanitize_error`` redacted form.
* **Declared destination** (research conformance pass 3, G2-sbx-C2; pack r18
  sandboxing_guardrails C2; INTERNAL-TEAM-VALIDATION-DECISION §3 rule 8): a
  REST-style secret may carry the exact ``http(s)`` URL it is for, declared by
  the person who enters it through the direct-to-vault surface. The connection
  tester probes that URL and nothing else; the model never supplies one.

Crypto posture (§2 founder sign-off): the backend-agnostic layer above is
normative; crypto swaps behind the :class:`Sealer` seam. :class:`DevSealer` is
the stdlib prototype sealer (offline tests, dev); :class:`LocalSealer` is the
``local`` backend's real sealer (``pip install agentogami[vault]``). The ``kms``
backend is P3 — named, not designed here.

Group-3/platform rule: nothing in the core imports this module. Stdlib only;
``cryptography``/``keyring`` are lazy optional extras.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets as _secrets
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Callable, Iterable, Protocol

from agentogami.api import register_secret_value

_log = logging.getLogger(__name__)

# scheme://user:PASSWORD@host — a DB DSN embeds the credential inline; a leak
# of just the password component would bypass a whole-string fingerprint.
_DSN_PW_RE = re.compile(r"://[^:/@\s]+:([^@/\s]+)@")
# ?password=… / &pw=… query-string credential forms.
_QS_PW_RE = re.compile(r"[?&](?:password|passwd|pwd?|token|secret|api[_-]?key)"
                       r"=([^&\s#]+)", re.IGNORECASE)


def _register_value_and_components(value: str) -> None:
    """Register a secret value AND any credential COMPONENTS embedded in it
    (VAULT §4 defense-in-depth): the whole DSN, plus its userinfo password and
    any ``password=``/``pw=`` query values — so a leak of just the password
    substring is still scrubbed on the stream (adversarial review 2026-07-10)."""
    register_secret_value(value)
    for m in _DSN_PW_RE.finditer(value):
        register_secret_value(m.group(1))
    for m in _QS_PW_RE.finditer(value):
        register_secret_value(m.group(1))

__all__ = [
    "Vault", "Sealer", "DevSealer", "LocalSealer", "open_vault",
    "VaultError", "SecretPermissionError", "SecretRevokedError",
    "SealIntegrityError", "make_ref", "parse_ref", "audit_to_store",
    "check_destination",
]

SCHEMA_VERSION = 1

# §1 grammar — contract-fixed, not dials.
_NAME_RE = re.compile(r"^[a-z0-9._-]{1,64}$")
_WS_RE = re.compile(r"^ws_[0-9a-f]{12}$")           # PLATFORM-CONTRACTS §1
_KINDS = ("api_key", "token", "basic", "oauth", "db_dsn")   # §2 schema
_REF_PREFIX = "secret_ref://"
_SCHEMA_LOCK = threading.Lock()


class VaultError(ValueError):
    """A vault operation that cannot proceed — reason + fix in the text.

    NEVER constructed with a secret value in the message (V3 asserts this)."""


class SecretPermissionError(VaultError):
    """Resolution of a ref the tool did not declare (§3.3). Audited first."""


class SecretRevokedError(VaultError):
    """Resolution of a revoked ref (§3.5). Immediate; fix in the text."""


class SealIntegrityError(VaultError):
    """A sealed box failed authentication — tampered, corrupted, or sealed
    under a different master key. Fails closed; no plaintext escapes."""


def make_ref(workspace_id: str, name: str) -> str:
    _check_ws(workspace_id)
    _check_name(name)
    return f"{_REF_PREFIX}{workspace_id}/{name}"


def parse_ref(ref: str) -> tuple[str, str]:
    if not ref.startswith(_REF_PREFIX):
        raise VaultError(
            f"bad secret_ref {ref!r}: must start with {_REF_PREFIX}")
    rest = ref[len(_REF_PREFIX):]
    ws_id, sep, name = rest.partition("/")
    if not sep:
        raise VaultError(f"bad secret_ref {ref!r}: missing /<name>")
    _check_ws(ws_id)
    _check_name(name)
    return ws_id, name


def _check_ws(workspace_id: str) -> None:
    if not _WS_RE.match(workspace_id):
        raise VaultError(
            f"bad workspace_id {workspace_id!r}: must be ws_ + 12 hex "
            "(PLATFORM-CONTRACTS §1)")


def check_destination(destination: str) -> str:
    """Validate a declared connector destination: an absolute ``http``/``https``
    URL with a host, no credentials in it, no whitespace (G2-sbx-C2). Returns
    it unchanged; raises :class:`VaultError` naming the shape otherwise."""
    from urllib.parse import urlsplit
    shape = ("a destination must be an absolute http(s) URL with a host and no "
             "user:password part, e.g. https://staging.example.com/api")
    if not isinstance(destination, str) or not destination \
            or any(c.isspace() for c in destination):
        raise VaultError(shape)
    try:
        parts = urlsplit(destination)
        host = parts.hostname
    except ValueError:
        raise VaultError(shape) from None
    if parts.scheme not in ("http", "https") or not host \
            or parts.username is not None or parts.password is not None:
        raise VaultError(shape)
    if _QS_PW_RE.search(destination):
        raise VaultError(shape + "; a credential goes in the secret value, "
                         "never in the destination URL")
    return destination


def _check_name(name: str) -> None:
    if not _NAME_RE.match(name):
        raise VaultError(
            f"bad secret name {name!r}: must match [a-z0-9._-]{{1,64}} "
            "(VAULT-AND-CONNECTORS §1)")


# --------------------------------------------------------------------------- #
# Sealers — crypto behind the seam (§2 founder sign-off)
# --------------------------------------------------------------------------- #

class Sealer(Protocol):
    """Seal/unseal a secret value. ``mode`` is pinned in the DB (a vault
    opened under a different sealer fails fast); ``key_mode`` records where
    the master key came from (audited, §2)."""

    mode: str
    key_mode: str

    def seal(self, plaintext: bytes) -> bytes: ...
    def unseal(self, token: bytes) -> bytes: ...


def _key_bytes(master_key: str | bytes) -> bytes:
    return master_key.encode("utf-8") if isinstance(master_key, str) \
        else bytes(master_key)


class DevSealer:
    """Stdlib sealer: HMAC-SHA256 keystream (CTR construction) with an
    encrypt-then-MAC tag over the whole token.

    PROTOTYPE/DEV ONLY — hand-assembled from stdlib primitives so the entire
    normative layer (refs, resolution, audit, redaction, the V-series attack
    tests) runs offline with zero dependencies. Production ``local`` backend
    uses :class:`LocalSealer`."""

    mode = "dev-hmac"
    _PREFIX = b"dv1"

    def __init__(self, master_key: str | bytes, *,
                 key_mode: str = "explicit") -> None:
        raw = _key_bytes(master_key)
        self._enc = hmac.new(raw, b"agentogami-vault-enc", hashlib.sha256).digest()
        self._mac = hmac.new(raw, b"agentogami-vault-mac", hashlib.sha256).digest()
        self.key_mode = key_mode

    def _keystream(self, nonce: bytes, n: int) -> bytes:
        out = b""
        counter = 0
        while len(out) < n:
            out += hmac.new(self._enc,
                            nonce + counter.to_bytes(8, "big"),
                            hashlib.sha256).digest()
            counter += 1
        return out[:n]

    def seal(self, plaintext: bytes) -> bytes:
        nonce = _secrets.token_bytes(16)
        ct = bytes(a ^ b for a, b in
                   zip(plaintext, self._keystream(nonce, len(plaintext))))
        tag = hmac.new(self._mac, self._PREFIX + nonce + ct,
                       hashlib.sha256).digest()
        return self._PREFIX + nonce + tag + ct

    def unseal(self, token: bytes) -> bytes:
        if len(token) < 3 + 16 + 32 or token[:3] != self._PREFIX:
            raise SealIntegrityError("sealed box malformed — fails closed")
        nonce, tag, ct = token[3:19], token[19:51], token[51:]
        want = hmac.new(self._mac, self._PREFIX + nonce + ct,
                        hashlib.sha256).digest()
        if not hmac.compare_digest(tag, want):
            raise SealIntegrityError(
                "sealed box failed authentication (tampered, corrupted, or "
                "wrong master key) — fails closed")
        return bytes(a ^ b for a, b in
                     zip(ct, self._keystream(nonce, len(ct))))


class LocalSealer:
    """The ``local`` backend's sealer (§2): authenticated encryption via
    ``cryptography`` (lazy import; ``pip install agentogami[vault]``).

    The contract says "libsodium-style secretbox" (XSalsa20-Poly1305);
    ``cryptography`` does not expose XSalsa20, so this uses ChaCha20-Poly1305
    (RFC 8439) — the same cipher family and Poly1305 AEAD construction, with
    equivalent guarantees behind the Sealer seam."""

    mode = "local-chacha20poly1305"
    _PREFIX = b"lc1"

    def __init__(self, master_key: str | bytes, *,
                 key_mode: str = "explicit") -> None:
        try:
            from cryptography.hazmat.primitives.ciphers.aead import (
                ChaCha20Poly1305,
            )
        except ImportError as exc:                    # pragma: no cover
            raise VaultError(
                "LocalSealer needs the 'cryptography' package — "
                "pip install agentogami[vault], or use DevSealer for dev"
            ) from exc
        self._aead = ChaCha20Poly1305(
            hashlib.sha256(_key_bytes(master_key)).digest())
        self.key_mode = key_mode

    def seal(self, plaintext: bytes) -> bytes:
        nonce = _secrets.token_bytes(12)
        return self._PREFIX + nonce + self._aead.encrypt(
            nonce, plaintext, self._PREFIX)

    def unseal(self, token: bytes) -> bytes:
        from cryptography.exceptions import InvalidTag
        if len(token) < 3 + 12 + 16 or token[:3] != self._PREFIX:
            raise SealIntegrityError("sealed box malformed — fails closed")
        try:
            return self._aead.decrypt(token[3:15], token[15:], self._PREFIX)
        except InvalidTag as exc:
            raise SealIntegrityError(
                "sealed box failed authentication (tampered, corrupted, or "
                "wrong master key) — fails closed") from exc


# --------------------------------------------------------------------------- #
# The vault
# --------------------------------------------------------------------------- #

class Vault:
    """One SQLite file, all workspaces' secrets, values sealed at rest.

    ``audit`` (optional) forwards every audit event ``(event, payload)`` to
    the platform recorder — payloads are sanitized summaries and NEVER carry
    a value (§3.4: the workspace SSE stream carries only sanitized summaries).
    The vault's own ``audit`` table is the authoritative log either way."""

    def __init__(self, path: str | Path, sealer: Sealer, *,
                 workspaces_root: str | Path | None = None,
                 audit: Callable[[str, dict], None] | None = None) -> None:
        self.path = Path(path)
        if workspaces_root is not None:
            ws_root = Path(workspaces_root).resolve()
            target = self.path.resolve()
            if ws_root == target or ws_root in target.parents:
                raise VaultError(
                    f"vault DB {self.path} is inside the workspace tree "
                    f"{ws_root} — the vault lives under the PLATFORM data "
                    "dir, never in any workspace (VAULT-AND-CONNECTORS §2)")
        self.sealer = sealer
        self._forward = audit
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
        self._audit("vault_opened", detail={
            "key_mode": sealer.key_mode, "sealer": sealer.mode})

    # ------------------------------------------------------------------ #
    # write-only value surface (§2)
    # ------------------------------------------------------------------ #
    def store_secret(self, workspace_id: str, name: str, value: str, *,
                     kind: str, scopes: Iterable[str] = (),
                     destination: str | None = None) -> str:
        """Store a value; return the ref. The ONLY way a value enters.

        Re-entering a REVOKED secret is allowed (that is V3's fix path);
        overwriting a live one requires :meth:`rotate_secret` — accidental
        clobbering of a working credential should not be one call away.

        ``destination``: the exact URL a REST-style credential is for (see the
        module docstring; :func:`check_destination` sets the shape)."""
        _check_ws(workspace_id)
        _check_name(name)
        if kind not in _KINDS:
            raise VaultError(f"kind {kind!r} not one of {_KINDS} (§2)")
        if not isinstance(value, str) or not value:
            raise VaultError("secret value must be a non-empty string")
        if destination is not None:
            check_destination(destination)
        scopes_l = list(scopes)
        with self._lock, closing(self._conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT revoked FROM secrets WHERE workspace_id=? AND name=?",
                (workspace_id, name)).fetchone()
            if row is not None and not row[0]:
                raise VaultError(
                    f"secret {name!r} already exists — use rotate_secret to "
                    "change its value (the ref stays the same)")
            _register_value_and_components(value)   # §4 defense-in-depth
            sealed = self.sealer.seal(value.encode("utf-8"))
            if row is None:
                conn.execute(
                    "INSERT INTO secrets (workspace_id, name, kind, scopes,"
                    " sealed, created_at, revoked, backend, destination)"
                    " VALUES (?,?,?,?,?,?,0,'local',?)",
                    (workspace_id, name, kind, json.dumps(scopes_l), sealed,
                     _now(), destination))
            else:                                   # re-enter after revoke
                conn.execute(
                    "UPDATE secrets SET sealed=?, kind=?, scopes=?,"
                    " rotated_at=?, revoked=0, destination=?"
                    " WHERE workspace_id=? AND name=?",
                    (sealed, kind, json.dumps(scopes_l), _now(), destination,
                     workspace_id, name))
            payload = self._insert_audit(
                conn, "secret_stored", workspace_id=workspace_id, name=name,
                detail={"kind": kind, "scopes": scopes_l,
                        "destination": destination,
                        "reentered": row is not None})
            conn.commit()
        self._forward_audit("secret_stored", payload)
        return make_ref(workspace_id, name)

    def rotate_secret(self, workspace_id: str, name: str, value: str) -> str:
        """New value, SAME ref (§1: refs are stable across rotation)."""
        if not isinstance(value, str) or not value:
            raise VaultError("secret value must be a non-empty string")
        _register_value_and_components(value)       # §4 defense-in-depth
        with self._lock, closing(self._conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            n = conn.execute(
                "UPDATE secrets SET sealed=?, rotated_at=? WHERE"
                " workspace_id=? AND name=? AND revoked=0",
                (self.sealer.seal(value.encode("utf-8")), _now(),
                 workspace_id, name)).rowcount
            if not n:
                conn.rollback()
                raise VaultError(
                    f"no live secret {name!r} to rotate - "
                    "store_secret it first")
            payload = self._insert_audit(
                conn, "secret_rotated", workspace_id=workspace_id, name=name)
            conn.commit()
        self._forward_audit("secret_rotated", payload)
        return make_ref(workspace_id, name)

    def revoke_secret(self, workspace_id: str, name: str) -> None:
        """Immediate (§3.5): the next resolve gets the typed error + fix."""
        with self._lock, closing(self._conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            n = conn.execute(
                "UPDATE secrets SET revoked=1 WHERE workspace_id=? AND name=?",
                (workspace_id, name)).rowcount
            if not n:
                conn.rollback()
                raise VaultError(f"no secret {name!r} to revoke")
            payload = self._insert_audit(
                conn, "secret_revoked", workspace_id=workspace_id, name=name)
            conn.commit()
        self._forward_audit("secret_revoked", payload)

    # ------------------------------------------------------------------ #
    # metadata surface (§2 — readable; never the value)
    # ------------------------------------------------------------------ #
    def list_secrets(self, workspace_id: str) -> list[dict]:
        with closing(self._conn()) as conn:
            rows = conn.execute(
                "SELECT name, kind, scopes, created_at, rotated_at, revoked,"
                " last_test, backend, destination FROM secrets"
                " WHERE workspace_id=? ORDER BY name", (workspace_id,)).fetchall()
        return [{
            "workspace_id": workspace_id, "name": r[0], "kind": r[1],
            "scopes": json.loads(r[2]), "created_at": r[3],
            "rotated_at": r[4], "revoked": bool(r[5]),
            "last_test": json.loads(r[6]) if r[6] else None,
            "backend": r[7],
            "destination": r[8],
            "ref": make_ref(workspace_id, r[0]),
        } for r in rows]

    def record_test(self, workspace_id: str, name: str, *, ok: bool,
                    error: str | None = None) -> None:
        """Store a connection-test outcome. ``last_test.error`` stores the
        SANITIZED form only (§2 schema, §4 error sanitation)."""
        from agentogami.api import sanitize_error   # one redactor, reused
        clean = sanitize_error(error) if error else None
        with self._lock, closing(self._conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            n = conn.execute(
                "UPDATE secrets SET last_test=? WHERE workspace_id=? AND name=?",
                (json.dumps({"ok": ok, "at": _now(), "error": clean}),
                 workspace_id, name)).rowcount
            if not n:
                conn.rollback()
                raise VaultError(
                    f"no secret {name!r} to record a test for")
            payload = self._insert_audit(
                conn, "secret_tested", workspace_id=workspace_id, name=name,
                detail={"ok": ok})
            conn.commit()
        self._forward_audit("secret_tested", payload)

    # ------------------------------------------------------------------ #
    # resolution (§3 — the load-bearing section)
    # ------------------------------------------------------------------ #
    def resolve(self, ref: str, *, tool: str, call_id: str,
                declared_refs: Iterable[str],
                workspace_id: str | None = None) -> str:
        """Server-side, per-tool-permissioned resolution (§3.1–§3.5).

        ``declared_refs`` is the tool's registration allowlist (§3.3, sourced
        from the registry record — SCAFFOLD-SAFETY §6); ``workspace_id`` is
        the calling workspace when known: a ref from ANOTHER workspace is
        refused even if declared (refs are workspace-scoped, §1/§2)."""
        ws_id, name = parse_ref(ref)
        if workspace_id is not None and workspace_id != ws_id:
            self._refuse(ref, tool, call_id, "cross-workspace")
            raise SecretPermissionError(
                f"tool {tool!r} in workspace {workspace_id} may not resolve "
                f"a secret of {ws_id} — refs are workspace-scoped (§2)")
        if ref not in set(declared_refs):
            self._refuse(ref, tool, call_id, "undeclared")
            raise SecretPermissionError(
                f"tool {tool!r} did not declare {ref} at registration — "
                "resolution refused and recorded (VAULT-AND-CONNECTORS §3.3);"
                " declare the ref in the tool manifest and re-register")
        failure: BaseException | None = None
        plaintext: str | None = None
        event = "secret_resolve_refused"
        payload: dict
        with self._lock, closing(self._conn()) as conn:
            # Serialize the read, unseal, and authoritative audit record with
            # rotate/revoke across every Vault instance sharing this file.
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT sealed, revoked FROM secrets WHERE workspace_id=?"
                " AND name=?", (ws_id, name)).fetchone()
            detail: dict | None = None
            if row is None:
                detail = {"reason": "unknown"}
                failure = VaultError(
                    f"no secret {name!r} in the vault for {ws_id} — enter it "
                    "in the vault UI (store_secret)")
            else:
                sealed, revoked = row
                if revoked:
                    detail = {"reason": "revoked"}
                    failure = SecretRevokedError(
                        f"secret {name!r} was revoked — re-enter it in the "
                        "vault")
                else:
                    try:
                        plaintext = self.sealer.unseal(sealed).decode("utf-8")
                    except SealIntegrityError as exc:
                        detail = {"reason": "seal-integrity"}
                        failure = exc
                    else:
                        event = "secret_resolved"
            payload = self._insert_audit(
                conn, event, workspace_id=ws_id, name=name, ref=ref,
                tool=tool, call_id=call_id, detail=detail)
            conn.commit()
        self._forward_audit(event, payload)
        if failure is not None:
            raise failure
        assert plaintext is not None
        _register_value_and_components(plaintext)   # active-ref (§4) —
        #   covers values sealed before this process started
        return plaintext

    # ------------------------------------------------------------------ #
    # item 10: workspace erasure
    # ------------------------------------------------------------------ #
    def workspace_inventory(self, workspace_id: str) -> list[dict]:
        """The workspace's secrets as `{name, kind, backend}` rows, sorted by name: names and kinds only, never a
        value, a scope list or a destination. A plain read for the retirement census."""
        _check_ws(workspace_id)
        with closing(self._conn()) as conn:
            rows = conn.execute("SELECT name, kind, backend FROM secrets WHERE workspace_id=? ORDER BY name",
                                (workspace_id,)).fetchall()
        return [{"name": r[0], "kind": r[1], "backend": r[2]} for r in rows]

    def erase_workspace(self, workspace_id: str) -> dict:
        """Delete every secret and audit row of one workspace, and return the counts.

        Idempotent (a replay deletes nothing more). `secure_delete` overwrites the freed pages and a TRUNCATE
        checkpoint empties the write-ahead log, so the sealed bytes do not linger in this file's free space
        (nothing is promised about a copy of the file itself, or about the process heap). The audit rows
        go with the secrets: they name the workspace and its secrets. Nothing is audited about the erasure here;
        the lifecycle row is the tombstone."""
        _check_ws(workspace_id)
        with self._lock, closing(self._conn()) as conn:
            conn.execute("PRAGMA secure_delete = ON")
            conn.execute("BEGIN IMMEDIATE")
            secrets = conn.execute("DELETE FROM secrets WHERE workspace_id=?", (workspace_id,)).rowcount
            audit = conn.execute("DELETE FROM audit WHERE workspace_id=?", (workspace_id,)).rowcount
            conn.commit()
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.DatabaseError:  # a busy checkpoint is retried by the next connection; never an error
                pass
        return {"secrets": secrets, "audit": audit}

    # ------------------------------------------------------------------ #
    # audit (§3.4 — engine-authored, value-free)
    # ------------------------------------------------------------------ #
    def audit_log(self, workspace_id: str | None = None) -> list[dict]:
        q = ("SELECT seq, at, event, workspace_id, name, ref, tool, call_id,"
             " detail FROM audit")
        args: tuple = ()
        if workspace_id is not None:
            q += " WHERE workspace_id=?"
            args = (workspace_id,)
        with closing(self._conn()) as conn:
            rows = conn.execute(q + " ORDER BY seq", args).fetchall()
        return [{
            "seq": r[0], "at": r[1], "event": r[2], "workspace_id": r[3],
            "name": r[4], "ref": r[5], "tool": r[6], "call_id": r[7],
            "detail": json.loads(r[8]) if r[8] else {},
        } for r in rows]

    def _refuse(self, ref: str, tool: str, call_id: str, reason: str) -> None:
        ws_id = ref[len(_REF_PREFIX):].partition("/")[0] or None
        name = ref.rpartition("/")[2] or None
        self._audit("secret_resolve_refused", workspace_id=ws_id, name=name,
                    ref=ref, tool=tool, call_id=call_id,
                    detail={"reason": reason})

    def _audit(self, event: str, *, workspace_id: str | None = None,
               name: str | None = None, ref: str | None = None,
               tool: str | None = None, call_id: str | None = None,
               detail: dict | None = None) -> None:
        # Structured fields only — there is no parameter through which a
        # value could reach this method, by construction.
        with self._lock, closing(self._conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            payload = self._insert_audit(
                conn, event, workspace_id=workspace_id, name=name, ref=ref,
                tool=tool, call_id=call_id, detail=detail)
            conn.commit()
        self._forward_audit(event, payload)

    @staticmethod
    def _insert_audit(
        conn: sqlite3.Connection,
        event: str,
        *,
        workspace_id: str | None = None,
        name: str | None = None,
        ref: str | None = None,
        tool: str | None = None,
        call_id: str | None = None,
        detail: dict | None = None,
    ) -> dict:
        """Insert into an existing transaction and return the safe envelope."""
        conn.execute(
            "INSERT INTO audit (at, event, workspace_id, name, ref, tool,"
            " call_id, detail) VALUES (?,?,?,?,?,?,?,?)",
            (_now(), event, workspace_id, name, ref, tool, call_id,
             json.dumps(detail) if detail else None))
        return {k: v for k, v in {
            "workspace_id": workspace_id, "name": name, "ref": ref,
            "tool": tool, "call_id": call_id, **(detail or {}),
        }.items() if v is not None}

    def _forward_audit(self, event: str, payload: dict) -> None:
        """Best-effort projection; the SQLite audit row is authoritative."""
        if self._forward is not None:
            try:
                self._forward(event, payload)
            except Exception as exc:  # noqa: BLE001 — projection is secondary
                _log.warning(
                    "vault audit forwarding degraded event=%s error_type=%s",
                    event, type(exc).__name__)

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA synchronous = FULL")
        return conn

    def _init_db(self) -> None:
        with self._lock, _SCHEMA_LOCK, closing(self._conn()) as conn:
            self._enable_wal(conn)
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    k TEXT PRIMARY KEY, v TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS secrets (
                    workspace_id TEXT NOT NULL,
                    name         TEXT NOT NULL,
                    kind         TEXT NOT NULL,
                    scopes       TEXT NOT NULL,
                    sealed       BLOB NOT NULL,
                    created_at   TEXT NOT NULL,
                    rotated_at   TEXT,
                    revoked      INTEGER NOT NULL DEFAULT 0,
                    last_test    TEXT,
                    backend      TEXT NOT NULL DEFAULT 'local',
                    destination  TEXT,
                    PRIMARY KEY (workspace_id, name));
                CREATE TABLE IF NOT EXISTS audit (
                    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
                    at           TEXT NOT NULL,
                    event        TEXT NOT NULL,
                    workspace_id TEXT,
                    name         TEXT,
                    ref          TEXT,
                    tool         TEXT,
                    call_id      TEXT,
                    detail       TEXT);
                """)
            # Additive column (pass 3, G2-sbx-C2): a vault written before it
            # gains a NULL destination; older readers name their columns, so
            # the schema number stays (nothing they read changed meaning).
            cols = {r[1] for r in conn.execute("PRAGMA table_info(secrets)")}
            if "destination" not in cols:
                conn.execute("ALTER TABLE secrets ADD COLUMN destination TEXT")
            schema = self._meta(conn, "schema")
            if schema is None:
                conn.execute("INSERT INTO meta (k, v) VALUES ('schema', ?)",
                             (str(SCHEMA_VERSION),))
            elif int(schema) != SCHEMA_VERSION:
                raise VaultError(
                    f"vault schema v{schema} != code v{SCHEMA_VERSION} — "
                    "fail-fast; migrate the vault DB before use")
            pinned = self._meta(conn, "sealer")
            if pinned is None:
                conn.execute("INSERT INTO meta (k, v) VALUES ('sealer', ?)",
                             (self.sealer.mode,))
            elif pinned != self.sealer.mode:
                raise VaultError(
                    f"vault was sealed under sealer {pinned!r}; opening with "
                    f"{self.sealer.mode!r} would make every record "
                    "un-unsealable — fail-fast (re-seal migration is an "
                    "explicit operation, not an accident)")
            conn.commit()

    @staticmethod
    def _enable_wal(conn: sqlite3.Connection) -> None:
        deadline = time.monotonic() + 30.0
        while True:
            try:
                mode = conn.execute(
                    "PRAGMA journal_mode = WAL").fetchone()[0]
                if str(mode).lower() == "wal":
                    return
                raise VaultError(
                    f"vault refused WAL journal mode: {mode!r}")
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", None)
                if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) \
                        or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

    @staticmethod
    def _meta(conn: sqlite3.Connection, k: str) -> str | None:
        row = conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return None if row is None else row[0]


def audit_to_store(store) -> Callable[[str, dict], None]:
    """Forward vault audit events into the workspace event log (§3.4: the
    platform recorder shows every store/rotate/revoke/resolve/refusal —
    sanitized summaries, never values; the vault's own audit table stays
    authoritative). Duck-typed store: anything with ``record_event``."""
    def _forward(event: str, payload: dict) -> None:
        ws_id = payload.get("workspace_id")
        if not ws_id:
            return                      # vault_opened et al — platform-level
        try:
            store.record_event(ws_id, event, payload)
        except Exception:  # noqa: BLE001 — the vault's own audit table is
            pass           # authoritative; a missing workspace must not make
            #                store_secret fail after the value was sealed
    return _forward


# --------------------------------------------------------------------------- #
# platform opener (master key per §2: keyring, or env for dev — audited)
# --------------------------------------------------------------------------- #

def open_vault(path: str | Path | None = None, *,
               workspaces_root: str | Path | None = None,
               audit: Callable[[str, dict], None] | None = None) -> Vault:
    """Open the platform vault with the best available sealer + master key.

    Master key: ``AGENTOGAMI_VAULT_KEY`` env (dev; prototype-only per §2) or the
    OS keyring (``keyring`` package; created on first use). Sealer:
    :class:`LocalSealer` when ``cryptography`` is installed, else
    :class:`DevSealer`. Both choices are recorded in the audit log."""
    key = os.environ.get("AGENTOGAMI_VAULT_KEY")
    if key:
        key_mode = "env"
    else:
        try:
            import keyring  # lazy optional extra
            key = keyring.get_password("agentogami-vault", "master")
            if key is None:
                key = _secrets.token_hex(32)
                keyring.set_password("agentogami-vault", "master", key)
            key_mode = "keyring"
        except ImportError:
            raise VaultError(
                "no vault master key: set AGENTOGAMI_VAULT_KEY (dev) or "
                "pip install agentogami[vault] for OS-keyring support (§2)")
    try:
        sealer: Sealer = LocalSealer(key, key_mode=key_mode)
    except VaultError:
        # cryptography missing. DevSealer is PROTOTYPE-only — do NOT silently
        # seal the 'local' backend with it (adversarial review 2026-07-10:
        # a production deploy expecting real AEAD would get HMAC-CTR unaware).
        # Fail closed with the fix unless the operator explicitly opts in.
        if os.environ.get("AGENTOGAMI_VAULT_DEV") not in ("1", "true"):
            raise VaultError(
                "the 'local' vault backend needs the 'cryptography' package — "
                "pip install agentogami[vault]. For a dev/prototype run with the "
                "stdlib DevSealer (NOT production-grade), set AGENTOGAMI_VAULT_DEV=1 "
                "(the choice is recorded in the audit log).")
        sealer = DevSealer(key, key_mode=key_mode)
    if path is None:
        base = os.environ.get("AGENTOGAMI_DATA_DIR")
        if base is None:
            if os.name == "nt":
                base = os.environ.get(
                    "LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
            else:
                base = os.environ.get(
                    "XDG_DATA_HOME", str(Path.home() / ".local" / "share"))
        path = Path(base) / "agentogami" / "vault.sqlite"
    return Vault(path, sealer, workspaces_root=workspaces_root, audit=audit)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
