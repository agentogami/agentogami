"""/ migration 0030: the one stored form of a conversation id in custody rows.

`artifact_write_intents.session_digest` (and, later, `erased_runs.session_digest`) names the conversation
a row belongs to WITHOUT keeping the raw session text: the 0030 definition forbids raw sessions in custody
and receipt rows. The digest is scope-bound (client, tenant), so the same session name in two tenants gives
two digests, and it is domain-separated from `request_key_digest` and every other agentogami digest.

Pattern from hermes-agent@0a374d16 gateway/browser_control_artifacts.py:artifact_scope_key (L88-105: sha256
over delimited identity text, hexdigest) and this package's `request_keys.request_key_digest`, with changes:
the identity is a JSON array (ensure_ascii), so no part can run into another and a lone surrogate encodes.
Only stdlib; free of SQLAlchemy so a migration can import it. The domain and encoding are frozen once a row
stores them.
"""

from __future__ import annotations

import hashlib
import json

from agentogami.contracts import Scope

_DOMAIN = b"agentogami/session_digest/v1\x00"


def session_digest(scope: Scope, session_id: str) -> str:
    """SHA-256 of the domain and the JSON array [client_id, tenant_id, session_id] under a tenant scope.

    A system scope (no tenant) or a non-text/empty session is refused: a conversation belongs to one tenant."""
    if not isinstance(scope, Scope) or scope.tenant_id is None:
        raise ValueError("a session digest belongs to one tenant scope")
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("a session digest names a conversation")
    identity = json.dumps([scope.client_id, scope.tenant_id, session_id], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(_DOMAIN + identity.encode("ascii")).hexdigest()
