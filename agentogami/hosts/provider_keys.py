"""The agent appliance's provider keys (Docker feature step 4; the module review's finding F8; proposed): a key the
owner types into the console is sealed in one file on the volume and resolved before the environment.

On only when `AGENTOGAMI_PROVIDER_KEYS` names the file (the appliance sets `/data/secrets/provider-keys.json`); every other
deployment resolves its `{secret: name}` references from the environment alone (`EnvSecretResolver`).

- **Sealed.** Each value is sealed with ChaCha20-Poly1305 under a 32-byte key kept beside the file
  (`provider-keys.json.key`, 0600, made when the store is first opened), a fresh 12-byte nonce, and the secret's name
  and address as associated data: a value moved under another name or address, or any changed byte, does not open, and
  the reference resolves as unavailable (the error names the reference, never a value). The record holds no value in
  the clear and no hash of one; the owner sees a name, the last four characters, the address and when it was set. The
  database, and so its `pg_dump` backups, never holds a provider key. A record with keys and no sealing-key file
  refuses the start (a new sealing key would open none of them).
- **Bound to one address.** Each key is set for the one address it may be sent to (`address`); the model screen
  sends a stored key nowhere else and serves it at no other address (`model_portal.py`), so an owner session cannot
  read a key back by naming another address.
- **Write-only.** `set` and `delete` are the only ways in; nothing reads a value back except `resolve`, at use (the
  gateway re-resolves a key for each request, so a new key works without a restart).
- **Resolved first.** `host_secrets(environ)` chains this store before the environment: a key the owner set wins over a
  variable of the same reference, and a reference the store does not hold falls through to the environment. A person's
  credential cards (04.86) are a different store and never resolve as a provider key.
- **The previous key (the Operator area's Models and keys, `hosts/admin_keys.py`).** `replace` keeps the key it replaces under
  `<name>#previous` in the same version-1 file, sealed again under that name (the name is in the associated data), and
  `restore_previous` swaps the two. A `#` is refused in every name a caller gives (`set`, `replace`), and a name with one
  never resolves: the previous key is no reference of its own, nothing but a restore reads it, and `names` does not list it.
- **Written whole.** Every change holds one lock and writes a temporary file of its own, then renames it (owner_access's
  rule); the record is read strictly at start, and one that does not read refuses the start in one line with its reset.

"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import secrets
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agentogami.contracts import Secret, SecretErrorKind, SecretRef, SecretResolver, SecretUnavailable
from agentogami.hosts.owner_access import _write_whole
from agentogami.hosts.settings import SettingsError

__all__ = ["PROVIDER_KEYS_VAR", "ChainedSecrets", "ProviderKeys", "host_secrets"]

logger = logging.getLogger(__name__)

PROVIDER_KEYS_VAR = "AGENTOGAMI_PROVIDER_KEYS"
KEY_BYTES = 32
NONCE_BYTES = 12
_AAD_PREFIX = b"agentogami.appliance.provider-key.v1\x00"
_RESET = "delete it and its .key file and restart the container, then enter the provider keys again"
PREVIOUS = "#previous"  # the suffix of the key a `replace` kept; `#` is refused in a caller's name


def _named(name: str) -> None:
    """Refuse a name that is no `{secret: name}` reference of a caller's, or that holds the store's own `#`."""
    SecretRef(secret=name)
    if "#" in name:
        raise ValueError("a provider key name cannot hold '#'")


def _aad(name: str, address: str) -> bytes:
    return _AAD_PREFIX + name.encode("utf-8") + b"\x00" + address.encode("utf-8")


class ProviderKeys:
    """The sealed store of one appliance (the module docstring). Build it with `open`."""

    def __init__(self, path: Path, key: bytes, entries: dict[str, dict]) -> None:
        self.path = path
        self._key = key
        self._entries = entries  # name -> {"nonce", "sealed", "hint", "address", "set_at"}, nonce and sealed in base64
        self._lock = asyncio.Lock()

    @classmethod
    def open(cls, path: Path) -> ProviderKeys:
        key_path = path.with_name(path.name + ".key")
        try:
            entries: dict[str, dict] = {}
            if path.exists():
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("keys"), dict):
                    raise ValueError
                for name, entry in raw["keys"].items():
                    SecretRef(secret=name)
                    if (not isinstance(entry, dict) or set(entry) != {"nonce", "sealed", "hint", "address", "set_at"}
                            or not all(isinstance(entry[k], str) for k in entry)):
                        raise ValueError
                    if len(base64.b64decode(entry["nonce"], validate=True)) != NONCE_BYTES:
                        raise ValueError
                    base64.b64decode(entry["sealed"], validate=True)
                    entries[name] = entry
            if key_path.exists():
                key = key_path.read_bytes()
                if len(key) != KEY_BYTES:
                    raise ValueError
            elif entries:  # the sealing key is lost: a new one would open none of them
                raise ValueError
            else:
                key = secrets.token_bytes(KEY_BYTES)
                descriptor = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(key)
                    handle.flush()
                    os.fsync(handle.fileno())
        except (OSError, ValueError, TypeError):
            raise SettingsError(PROVIDER_KEYS_VAR, f"names a provider key store that cannot be read: {_RESET}") from None
        return cls(path, key, entries)

    def _cipher(self):
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

        return ChaCha20Poly1305(self._key)

    def _snapshot(self) -> str:
        return json.dumps({"version": 1, "keys": self._entries}, indent=1, sort_keys=True) + "\n"

    # --- what the owner may do --------------------------------------------------------------------------------------

    def names(self) -> list[dict]:
        return [{"name": name, "hint": entry["hint"], "address": entry["address"], "set_at": entry["set_at"]}
                for name, entry in sorted(self._entries.items()) if "#" not in name]

    def has(self, name: str) -> bool:
        return "#" not in name and name in self._entries

    def entry(self, name: str) -> dict | None:
        """What may be shown of the key `name`: its last four characters, its address and when it was set (never a value)."""
        entry = None if "#" in name else self._entries.get(name)
        return None if entry is None else {"hint": entry["hint"], "address": entry["address"], "set_at": entry["set_at"]}

    def previous(self, name: str) -> dict | None:
        """The same for the key the last `replace` of `name` kept, or None."""
        entry = None if "#" in name else self._entries.get(name + PREVIOUS)
        return None if entry is None else {"hint": entry["hint"], "address": entry["address"], "set_at": entry["set_at"]}

    def address(self, name: str) -> str | None:
        """The one address the key `name` may be sent to, or None when it is not set."""
        entry = self._entries.get(name)
        return None if entry is None else entry["address"]

    def _seal(self, name: str, value: str, address: str, set_at: str | None = None) -> dict:
        nonce = secrets.token_bytes(NONCE_BYTES)
        sealed = self._cipher().encrypt(nonce, value.encode("utf-8"), _aad(name, address))
        return {"nonce": base64.b64encode(nonce).decode(), "sealed": base64.b64encode(sealed).decode(), "hint": value[-4:],
                "address": address,
                "set_at": set_at or datetime.fromtimestamp(time.time(), timezone.utc).isoformat(timespec="seconds")}

    def _open_entry(self, name: str, entry: dict) -> str:
        """The value of `entry`, stored under `name`; raises when it does not open (a changed byte, a moved value)."""
        return self._cipher().decrypt(base64.b64decode(entry["nonce"]), base64.b64decode(entry["sealed"]),
                                      _aad(name, entry["address"])).decode("utf-8")

    @staticmethod
    def _checked(name: str, value: str, address: str) -> str:
        _named(name)
        value = value.strip()
        Secret(value)  # refuses an empty or blank value
        if not address:
            raise ValueError("a provider key is set for one address")
        return value

    async def set(self, name: str, value: str, address: str) -> None:
        value = self._checked(name, value, address)
        async with self._lock:
            self._entries[name] = self._seal(name, value, address)
            await asyncio.to_thread(_write_whole, self.path, self._snapshot())
        logger.info("provider key %s set", name)

    async def replace(self, name: str, value: str, address: str) -> str:
        """Set `name` and keep the key it replaces as its previous key (one, the newest). Answers the new key's hint.
        A current key that no longer opens is dropped, not kept: a previous key that cannot be put back is no use."""
        value = self._checked(name, value, address)
        async with self._lock:
            current = self._entries.get(name)
            if current is not None:
                try:
                    kept = self._open_entry(name, current)
                except Exception:  # noqa: BLE001 - never a value, never a traceback
                    logger.warning("provider key %s did not open and is not kept as the previous key", name)
                else:
                    self._entries[name + PREVIOUS] = self._seal(name + PREVIOUS, kept, current["address"], current["set_at"])
            self._entries[name] = self._seal(name, value, address)
            await asyncio.to_thread(_write_whole, self.path, self._snapshot())
        logger.info("provider key %s replaced", name)
        return value[-4:]

    async def restore_previous(self, name: str) -> str | None:
        """Make the previous key of `name` its key again, and the key it had (if any) the previous one. Answers the hint of
        the key now in use, or None when there is no previous key (nothing changes)."""
        _named(name)
        async with self._lock:
            kept = self._entries.get(name + PREVIOUS)
            if kept is None:
                return None
            try:
                value = self._open_entry(name + PREVIOUS, kept)
                current = self._entries.get(name)
                now = None if current is None else (self._open_entry(name, current), current)
            except Exception:  # noqa: BLE001 - never a value, never a traceback
                logger.warning("provider key %s or its previous key does not open; enter it again", name)
                raise SecretUnavailable(name, SecretErrorKind.INTERNAL) from None
            self._entries[name] = self._seal(name, value, kept["address"], kept["set_at"])
            if now is None:
                del self._entries[name + PREVIOUS]
            else:
                self._entries[name + PREVIOUS] = self._seal(name + PREVIOUS, now[0], now[1]["address"], now[1]["set_at"])
            await asyncio.to_thread(_write_whole, self.path, self._snapshot())
        logger.info("provider key %s: the previous key is back", name)
        return value[-4:]

    async def delete(self, name: str) -> bool:
        async with self._lock:
            if self._entries.pop(name, None) is None:
                return False
            await asyncio.to_thread(_write_whole, self.path, self._snapshot())
        logger.info("provider key %s removed", name)
        return True

    # --- self-hosted workspace defaults companion file (WP2 F7; keeps version-1 keys file byte-compatible) ---

    @property
    def _defaults_path(self) -> Path:
        return self.path.with_name(self.path.stem + ".defaults.json")

    def read_defaults(self) -> dict[str, Any]:
        path = self._defaults_path
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return dict(raw) if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}

    async def write_defaults(self, defaults: Mapping[str, Any]) -> dict[str, Any]:
        payload = {
            "billing_mode": str(defaults.get("billing_mode") or "local"),
            "default_brain_model": str(defaults.get("default_brain_model") or "anthropic:claude-sonnet-4-6"),
            "default_llm": str(defaults.get("default_llm") or "anthropic:claude-sonnet-4-6"),
            "default_embedding": str(defaults.get("default_embedding") or "openrouter:baai/bge-m3"),
            "default_reranker": defaults.get("default_reranker"),
            "updated_at": datetime.fromtimestamp(time.time(), timezone.utc).isoformat(timespec="seconds"),
        }
        async with self._lock:
            await asyncio.to_thread(
                _write_whole,
                self._defaults_path,
                json.dumps(payload, indent=1, sort_keys=True) + "\n",
            )
        return payload

    # --- the resolver ---------------------------------------------------------------------------------------------

    async def resolve(self, ref: SecretRef) -> Secret:
        entry = None if "#" in ref.secret else self._entries.get(ref.secret)   # a kept previous key is no reference
        if entry is None:
            raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
        try:
            value = self._open_entry(ref.secret, entry)
        except Exception:  # noqa: BLE001 - a changed byte or a moved value: never a value, never a traceback
            logger.warning("provider key %s does not open (changed on disk?); enter it again", ref.secret)
            raise SecretUnavailable(ref.secret, SecretErrorKind.INTERNAL) from None
        return Secret(value)


class ChainedSecrets:
    """The store first, then the environment, for the references the store does not hold."""

    def __init__(self, first: ProviderKeys, then: SecretResolver) -> None:
        self.provider_keys = first
        self._then = then

    @property
    def server(self) -> SecretResolver:
        """The resolver behind the store (the server's environment): what applies when the store holds no key."""
        return self._then

    async def resolve(self, ref: SecretRef) -> Secret:
        if self.provider_keys.has(ref.secret):
            return await self.provider_keys.resolve(ref)
        return await self._then.resolve(ref)


def host_secrets(environ: Mapping[str, str]) -> SecretResolver:
    """The host's resolver: the environment, with the appliance's sealed store first when `AGENTOGAMI_PROVIDER_KEYS` is
    set. Raises `SettingsError` for a store that does not read."""
    from agentogami.adapters.secrets import EnvSecretResolver

    env = EnvSecretResolver(environ)
    value = (environ.get(PROVIDER_KEYS_VAR) or "").strip()
    if not value:
        return env
    path = Path(value)
    if not path.parent.is_dir():
        raise SettingsError(PROVIDER_KEYS_VAR, "must name a file in an existing folder (the appliance's volume)")
    return ChainedSecrets(ProviderKeys.open(path), env)
