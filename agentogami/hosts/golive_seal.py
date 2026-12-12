"""§8 (C3): a credential value travels from the platform app to the host's Go live deployer sealed to the deployer.

The deployer holds one X25519 key (`<home>/.credential_key`, 0600, never mounted in the app) and publishes its public half
in its heartbeat (`state/deployer.json`, `credential_key`). For one serve request the app makes one ephemeral key, derives a
ChaCha20-Poly1305 key from the shared secret with HKDF-SHA256, and seals each value with associated data that names the
request id, the workspace, the export's sha256, the credential ref and its kind. A copy replayed into another request,
workspace, export or ref does not open. The file holds ciphertext only.

This is the age X25519 recipient construction (ephemeral share, HKDF-SHA256 salted with both public keys, ChaCha20-Poly1305;
Hermes uses age for the same job: hermes-agent@0a374d16 optional-skills/security/unbroker/scripts/crypto.py:ensure_identity
L45, `encrypt` L81) built on `cryptography` (already a pin of the image; `adapters/secrets/sealed_pg.py` L24 is the vault's
own ChaCha20-Poly1305), with the AAD binding of hermes-agent@0a374d16 agent/secret_sources/bitwarden.py
`_write_encrypted_disk_cache` (L124: random nonce, the serialized key as associated data). The seal is confidentiality and
binding, not authorization: the person's ledger record authorizes a request (design §4 row 1, §8.1 C3).
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
from pathlib import Path

__all__ = ['MAX_SEALED_BYTES', 'SealRefused', 'Sealer', 'TOKEN_KIND', 'TOKEN_REF', 'deployer_key', 'load_or_create_key', 'open_sealed',
           'public_key_of', 'token_binding']

SCHEMA = 'agentogami.golive.credentials.v1'
INFO = SCHEMA.encode('ascii')
MAX_SEALED_BYTES = 65536   # NET-NEW: a shop key pair and a few database logins are a few hundred bytes each
MAX_ENTRIES = 16           # NET-NEW: two shop refs and a handful of logins
MAX_VALUE_BYTES = 8192     # NET-NEW: a key, a password or a {user, password} JSON
_KEY = re.compile(r'^[A-Za-z0-9_-]{43}$')


# A live agent's sign-in token (`hosts/mcp_token_platform.py`) is sealed the same way, as the one entry of its answer, bound to
# the answer's spool request id, the workspace and the ask it answers (`token_binding`, in the place of an export's sha256)
TOKEN_REF, TOKEN_KIND = 'access_token', 'mcp_oauth'


def token_binding(key: str) -> str:
    import hashlib
    return hashlib.sha256(f'agentogami.mcp-token.v1|{key}'.encode('ascii')).hexdigest()


class SealRefused(Exception):
    """The sealed file cannot be opened for this request. One fixed line; never a value."""


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def _unb64(text: str, size: int | None = None) -> bytes:
    if not isinstance(text, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100000}', text):
        raise SealRefused('not a sealed file')
    try:
        raw = base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise SealRefused('not a sealed file') from None
    if size is not None and len(raw) != size:
        raise SealRefused('not a sealed file')
    return raw


def _associated(request_id: str, workspace_id: str, export_sha256: str, ref: str, kind: str) -> bytes:
    return json.dumps([SCHEMA, request_id, workspace_id, export_sha256, ref, kind], ensure_ascii=True,
                      separators=(',', ':')).encode('ascii')


def _cipher(private, peer_public: bytes, ephemeral_public: bytes, deployer_public: bytes):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    shared = private.exchange(X25519PublicKey.from_public_bytes(peer_public))
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=ephemeral_public + deployer_public, info=INFO).derive(shared)
    return ChaCha20Poly1305(key)


def _raw_public(private) -> bytes:
    from cryptography.hazmat.primitives import serialization
    return private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def public_key_of(private) -> str:
    return _b64(_raw_public(private))


def load_or_create_key(path: Path):
    """The deployer's X25519 key at `path` (32 raw bytes, 0600), created once."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    path = Path(path)
    if not path.exists():
        raw = X25519PrivateKey.generate().private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                                        serialization.NoEncryption())
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
    if path.is_symlink() or path.stat().st_size != 32:
        raise SystemExit('the Go live credential key is not a 32-byte file')
    os.chmod(path, 0o600)
    return X25519PrivateKey.from_private_bytes(path.read_bytes())


def deployer_key(state_dir: Path) -> str | None:
    """The deployer's public key from its heartbeat, or None (it never ran with credential support)."""
    from agentogami.hosts.golive_spool import DEPLOYER_FILE, read_json
    value = (read_json(Path(state_dir) / DEPLOYER_FILE) or {}).get('credential_key')
    return value if isinstance(value, str) and _KEY.fullmatch(value) else None


class Sealer:
    """The app's side: one ephemeral key per request; `add` is synchronous, so a caller can seal inside a custody scope
    without an await between the release of a value and its encryption (`sealed_pg.py` `_resolve_scoped`)."""

    def __init__(self, deployer_public: str, *, request_id: str, workspace_id: str, export_sha256: str):
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        if not isinstance(deployer_public, str) or not _KEY.fullmatch(deployer_public):
            raise SealRefused('the deployer key is not usable')
        self._peer = _unb64(deployer_public, 32)
        ephemeral = X25519PrivateKey.generate()
        self._ephemeral = _raw_public(ephemeral)
        self._aead = _cipher(ephemeral, self._peer, self._ephemeral, self._peer)
        self._binding = (request_id, workspace_id, export_sha256)
        self._entries: list[dict] = []

    def add(self, ref: str, kind: str, value: str) -> None:
        raw = value.encode('utf-8')
        if not raw or len(raw) > MAX_VALUE_BYTES or len(self._entries) >= MAX_ENTRIES:
            raise SealRefused('a credential value is empty or too large')
        if any(entry['ref'] == ref for entry in self._entries):
            raise SealRefused('a credential is sealed twice')
        nonce = os.urandom(12)
        sealed = self._aead.encrypt(nonce, raw, _associated(*self._binding, ref, kind))
        self._entries.append({'ref': ref, 'kind': kind, 'nonce': _b64(nonce), 'sealed': _b64(sealed)})

    def dump(self) -> bytes:
        request_id, workspace_id, _ = self._binding
        return json.dumps({'schema': SCHEMA, 'request_id': request_id, 'workspace_id': workspace_id,
                           'deployer_key': _b64(self._peer), 'ephemeral': _b64(self._ephemeral),
                           'entries': self._entries}, sort_keys=True).encode('ascii')


def open_sealed(raw: bytes, private, *, request_id: str, workspace_id: str, export_sha256: str,
                expected: dict[str, str]) -> dict[str, str]:
    """The deployer's side: {ref: value} for exactly the `expected` {ref: kind}, bound to THIS request (the binding comes
    from the request being served, never from the file). Raises `SealRefused` with a fixed line."""
    if not isinstance(raw, bytes) or len(raw) > MAX_SEALED_BYTES:
        raise SealRefused('not a sealed file')
    try:
        doc = json.loads(raw.decode('ascii'))
    except (UnicodeDecodeError, ValueError):
        raise SealRefused('not a sealed file') from None
    if (not isinstance(doc, dict) or set(doc) != {'schema', 'request_id', 'workspace_id', 'deployer_key', 'ephemeral',
                                                  'entries'} or doc['schema'] != SCHEMA
            or not isinstance(doc['entries'], list) or len(doc['entries']) > MAX_ENTRIES):
        raise SealRefused('not a sealed file')
    mine = _raw_public(private)
    if _unb64(doc['deployer_key'], 32) != mine:
        raise SealRefused('sealed to another deployer')
    ephemeral = _unb64(doc['ephemeral'], 32)
    aead = _cipher(private, ephemeral, ephemeral, mine)
    from cryptography.exceptions import InvalidTag
    values: dict[str, str] = {}
    for entry in doc['entries']:
        if not isinstance(entry, dict) or set(entry) != {'ref', 'kind', 'nonce', 'sealed'}:
            raise SealRefused('not a sealed file')
        ref = entry['ref']
        if ref not in expected or ref in values or entry['kind'] != expected[ref]:
            raise SealRefused('the sealed credentials are not the ones this version needs')
        try:
            plain = aead.decrypt(_unb64(entry['nonce'], 12), _unb64(entry['sealed']),
                                 _associated(request_id, workspace_id, export_sha256, ref, expected[ref]))
            values[ref] = plain.decode('utf-8')
        except (InvalidTag, UnicodeDecodeError):
            raise SealRefused('a sealed credential does not open for this request') from None
    if set(values) != set(expected):
        raise SealRefused('the sealed credentials are not the ones this version needs')
    return values
