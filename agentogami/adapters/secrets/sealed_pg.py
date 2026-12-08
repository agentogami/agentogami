"""04.86: AEAD only; the private host supplies scoped, owned current rows.

No SQL, ambient principal, plaintext cache, deployment-wide resolver replacement,
or provider secret fallback. Keys are resolved afresh from the original port.
"""
from contextlib import AsyncExitStack, asynccontextmanager
import hashlib
import json
import secrets

from agentogami.contracts import Secret, SecretErrorKind, SecretUnavailable


def associated_data(row):
    return json.dumps(["agentogami.sealed.v1", row["client_id"], row["tenant_id"], row["ref"],
        row["owner_subject_id"], row["key_id"], row["revision"], row["kind"], row["destination"]],
        ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")



# ChaCha20Poly1305 and fresh 12-byte nonce. Versioned canonical scope/owner/ref
# associated data replaces the legacy constant prefix; no development sealer.
def seal(value: Secret, key: Secret, row):
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    nonce = secrets.token_bytes(12)
    cipher = ChaCha20Poly1305(hashlib.sha256(key.reveal().encode("utf-8")).digest())
    return nonce, cipher.encrypt(nonce, value.reveal().encode("utf-8"), associated_data(row))


async def seal_from(original, key_ref, value, row):
    """Contain backend/crypto errors before they reach host exception logging."""
    result = await _seal_lookup(original, key_ref, value, row)
    if isinstance(result, tuple):
        return result
    raise SecretUnavailable(key_ref.secret, result)


async def _seal_lookup(original, key_ref, value, row):
    try:
        return seal(Secret(value), await original.resolve(key_ref), row)
    except Exception:
        return SecretErrorKind.INTERNAL


class SealedSecretResolver:
    """One trusted invocation; the private scope spans release and helper I/O."""

    def __init__(self, read_owned, keys, original, *, _release_scope=None):
        self._read_owned, self._keys, self._original = read_owned, dict(keys), original
        self._release_scope = _release_scope

    async def resolve(self, ref):
        async with self._resolve_scoped(ref) as value:
            return value

    async def _prepare(self, ref):
        try:
            row = await self._read_owned(ref)
            if row is None:
                return SecretErrorKind.NOT_CONFIGURED
            key_ref = self._keys.get(row["key_id"])
            if key_ref is None:
                return SecretErrorKind.NOT_CONFIGURED
            # External lookup is outside the later policy/credential locks.
            key = await self._original.resolve(key_ref)
            return row, key
        except Exception:
            return SecretErrorKind.INTERNAL

    @asynccontextmanager
    async def _resolve_scoped(self, ref, *, _binding=None):
        prepared = await self._prepare(ref)
        if not isinstance(prepared, tuple):
            raise SecretUnavailable(ref.secret, prepared)
        row, key = prepared
        async with AsyncExitStack() as stack:
            refused = False
            try:
                if self._release_scope is not None:
                    await stack.enter_async_context(self._release_scope(ref, row, _binding))
            except Exception:
                refused = True
            # Raise outside except: no authority/backend context can carry values.
            if refused:
                raise SecretUnavailable(ref.secret, SecretErrorKind.INTERNAL)
            value = self._decrypt(row, key)
            if not isinstance(value, Secret):
                raise SecretUnavailable(ref.secret, value)
            # No await between final authorization, decryption and release. A SQL
            # helper keeps this scope open through driver I/O, including DNS.
            yield value

    @staticmethod
    def _decrypt(row, key):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
            cipher = ChaCha20Poly1305(hashlib.sha256(key.reveal().encode("utf-8")).digest())
            value = cipher.decrypt(row["nonce"], row["ciphertext"], associated_data(row)).decode("utf-8")
            return Secret(value)
        except Exception:
            return SecretErrorKind.INTERNAL
