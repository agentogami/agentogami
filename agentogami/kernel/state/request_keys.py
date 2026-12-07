"""/ migration 0030: the one storage encoding of a `run_requests` request key.

`run_requests.request_key` holds this digest of the exact caller key, never the key itself. Every
comparison and INSERT on that column goes through `request_key_digest`: runtime's `_reserve`, the
child lookup, the host replay probes (spec routing, question context, task starter), migration 0030's
backfill, and the fixtures that write rows directly. An incoming string that already looks like a
digest is hashed like any other key; nothing infers that it was hashed before. There is no raw-key
fallback and no second request registry.

The domain and encoding are frozen: migration 0030 converted stored keys with them, so changing either
would orphan every stored request (`tests/kernel/state/test_request_key_digest_schema.py` pins a vector).

Only stdlib `hashlib`; no PostgreSQL extension. Kept free of SQLAlchemy and the rest of the kernel so the
migration can import it without importing mutable application code.
"""

from __future__ import annotations

import hashlib

# Pattern from hermes-agent@0a374d16 gateway/browser_control_artifacts.py:artifact_scope_key (L88-105:
# sha256 over NUL-separated, UTF-8 encoded identity text, hexdigest), with changes: one fixed,
# versioned domain label before the NUL, so this digest never equals another agentogami digest
# (fingerprints, child call keys) of the same text.
_DOMAIN = b"agentogami/run_requests.request_key/v1\x00"


def request_key_digest(raw: str) -> str:
    """The stored form of the caller's request key `raw`: SHA-256 of the domain and its exact UTF-8.

    A non-string is refused; a string the codec cannot encode (a lone surrogate) raises
    `UnicodeEncodeError`. The caller's key is otherwise validated where it enters (`RunRequest`)."""
    if not isinstance(raw, str):
        raise TypeError("a request key is text")
    return hashlib.sha256(_DOMAIN + raw.encode("utf-8")).hexdigest()
