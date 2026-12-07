"""The vault adapter of the `SecretResolver` port (work item 02.49; runtime-hosts.md section 2 row `ext/vault.py`
("adapt behind the port") and section 6 T02.49; spec 01 section 4.1 L55; design section 4.4 L330, section 12.1
L1123, section 12.2 L1212-1223).

`VaultSecretResolver(vault, workspace_id)` maps a reference `{secret: name}` to the vault's handle
(`secret_ref://<workspace_id>/<name>`, `brain.ext.vault.make_ref`) and calls `Vault.resolve` on a worker
thread (`asyncio.to_thread`, the vault is synchronous SQLite). It adds no custody rule and removes none:
the vault's sealed storage, its refusals and its audit row for every resolve and every refusal are the vault's
own, unchanged, and `clients/brain/src/brain/ext/vault.py` is not edited.

**What the adapter passes to `Vault.resolve`**, which asks for a caller the port does not have:

| Argument | Value | Why |
|---|---|---|
| `tool` | `AUDIT_TOOL` (``"secret_resolver"``) | the vault audits the tool that resolved; here it is always the port, so the row says so |
| `call_id` | ``secret-<uuid4 hex>``, new at each call | the audit's call id is per call; the port has none to give |
| `declared_refs` | the handle itself, or the handles of `declared` when the adapter was given that allowlist | a deploy file that lists its secrets can hand the list over, and the vault then refuses and audits any other name (`SecretPermissionError`); without it, the reference the caller already holds is the declaration |
| `workspace_id` | the adapter's workspace | the vault's cross-workspace refusal stays in force |

**Errors.** Each failure is one `SecretUnavailable(name, kind)`, raised fresh with no cause and no context, so
no vault message, no `UnicodeDecodeError` holding the plaintext bytes and no traceback frame travels with it.
The error carries the reference's name and the kind only.

| What happened | Kind |
|---|---|
| the name is not the vault's grammar (`[a-z0-9._-]{1,64}`), so `make_ref` refuses it before the vault is called | `REF_INVALID` |
| `SecretRevokedError`: the secret was revoked (valid once, not now; the fix is to re-enter it in the vault) | `AUTH_EXPIRED` |
| `SecretPermissionError`: the handle is not in the declared set, or is another workspace's | `AUTH_FAILED` |
| `SealIntegrityError`: a sealed box failed authentication (tampered, corrupted, or the wrong master key) | `INTERNAL` |
| a plain `VaultError`: the only one `Vault.resolve` raises for a well-formed handle is "no secret by that name" | `NOT_CONFIGURED` |
| the value is empty or blank (the vault stores `"   "`, a `Secret` refuses it) | `EMPTY_VALUE` |
| anything else (a SQLite error, a decode error, a bug) | `INTERNAL` |

The adapter logs one WARNING line for an `INTERNAL` failure, naming the reference, the kind and the exception's
type, and nothing else; no other path logs. It never logs a value, an exception's text or a traceback.

Pattern from hermes-agent@0a374d167 agent/secret_sources/base.py:ErrorKind (L65-77, the taxonomy, in
contracts) and agent/secret_sources/registry.py:_fetch_with_timeout (L251-252: an exception a source did not
expect is contained and reported as `INTERNAL`), with changes: Hermes writes the exception's text into the
error (`f"fetch raised {type(exc).__name__}: {exc}"`); here the error has the name and the kind only, because a
backend's exception can quote what it read. Not adopted: Hermes's wall-clock budget around a fetch (L225-253;
the vault's SQLite waits at most its own 30 s busy timeout) and its cache (no value is kept here).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from uuid import uuid4

from agentogami.contracts import Secret, SecretErrorKind, SecretRef, SecretUnavailable
from brain.ext.vault import (
    SealIntegrityError,
    SecretPermissionError,
    SecretRevokedError,
    Vault,
    VaultError,
    make_ref,
)

logger = logging.getLogger(__name__)

AUDIT_TOOL = "secret_resolver"


class VaultSecretResolver:
    """Resolves a reference from a `Vault`, in one workspace (see the module docstring).

    `declared`, when given, is the names the deployment declares; the vault then refuses any other. Without it a
    reference is resolved because the caller holds it.
    """

    def __init__(self, vault: Vault, workspace_id: str, *, declared: Iterable[str] | None = None) -> None:
        make_ref(workspace_id, "workspace")  # a workspace id the vault refuses fails here, once, not at every call
        self._vault = vault
        self._workspace_id = workspace_id
        self._declared = None if declared is None else frozenset(make_ref(workspace_id, name) for name in declared)

    async def resolve(self, ref: SecretRef) -> Secret:
        outcome = await self._lookup(ref.secret)
        if isinstance(outcome, Secret):
            return outcome
        raise SecretUnavailable(ref.secret, outcome)  # outside any `except`: no context rides along

    async def _lookup(self, name: str) -> Secret | SecretErrorKind:
        try:
            handle = make_ref(self._workspace_id, name)
        except VaultError:
            return SecretErrorKind.REF_INVALID
        try:
            value = await asyncio.to_thread(
                self._vault.resolve,
                handle,
                tool=AUDIT_TOOL,
                call_id=f"secret-{uuid4().hex}",
                declared_refs=(handle,) if self._declared is None else self._declared,
                workspace_id=self._workspace_id,
            )
        except Exception as error:  # noqa: BLE001 - every failure is classified, none is passed on
            return _classify(name, error)
        try:
            return Secret(value)
        except ValueError:
            return SecretErrorKind.EMPTY_VALUE


def _classify(name: str, error: Exception) -> SecretErrorKind:
    """The kind for a failure of `Vault.resolve` (the table in the module docstring)."""
    if isinstance(error, SecretRevokedError):
        return SecretErrorKind.AUTH_EXPIRED
    if isinstance(error, SecretPermissionError):
        return SecretErrorKind.AUTH_FAILED
    if isinstance(error, VaultError) and not isinstance(error, SealIntegrityError):
        return SecretErrorKind.NOT_CONFIGURED
    # The text of `error` is never logged or passed on: a backend's exception can quote what it read.
    logger.warning("secret %r: the vault failed (%s): %s", name, type(error).__name__, SecretErrorKind.INTERNAL.value)
    return SecretErrorKind.INTERNAL
