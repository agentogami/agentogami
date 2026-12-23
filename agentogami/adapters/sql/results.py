"""Client-local bounded sanitization of untrusted SQL results (04.07; I4)."""
from __future__ import annotations

import json
from base64 import b64encode, urlsafe_b64encode
import math
import re
from datetime import date, datetime, time
from decimal import Decimal
from urllib.parse import unquote
from uuid import UUID

from agentogami.adapters.http.sanitize import sanitize_error
from . import SqlRefused, SqlResult

# Reuse the proven04.16 review bounds, not an unbounded recursive result walker.
_CHARS, _NODES, _DEPTH = 1_000_000, 10_000, 32


def _inspect(metadata, credentials):
    
    # _check_credentials(L29-68), with changes: SQL result diagnostics, bounded
    # URL decoding as in04.49; inspect JSON text/keys before emitting any value.
    literals = {variant for value in credentials for variant in (value, json.dumps(value)[1:-1])}
    # Exact known-value fingerprints, including short values that generic
    # long-blob redaction cannot recognize. Never decode arbitrary result data.
    for value in credentials:
        for encode in (b64encode, urlsafe_b64encode):
            encoded = encode(value.encode('utf-8')).decode('ascii')
            literals.update((encoded, encoded.rstrip('=')))
    pending = [(metadata, 0)]
    remaining_chars, remaining_nodes = _CHARS, _NODES
    while pending:
        value, depth = pending.pop()
        remaining_nodes -= 1
        if remaining_nodes < 0 or depth > _DEPTH:
            raise SqlRefused("result_bounds_exceeded")
        # Inspect the same scalar representation clean() emits, without changing
        # the returned numeric/bool/null types or bypassing the existing bounds.
        if isinstance(value, (datetime, date, time)):
            value = value.isoformat()
        elif isinstance(value, (Decimal, UUID)):
            value = str(value)
        elif value is None or type(value) in (bool, int) or (type(value) is float and math.isfinite(value)):
            value = json.dumps(value, allow_nan=False)
        if isinstance(value, str):
            remaining_chars -= len(value)
            if remaining_chars < 0:
                raise SqlRefused("result_bounds_exceeded")
            if any(literal in value for literal in literals):
                raise SqlRefused("result_credential_refused")
            decoded_url = unquote(value)
            if decoded_url != value:
                pending.append((decoded_url, depth + 1))
            candidate = value.strip()
            if candidate[:1] in ('{', '[', '"'):
                try:
                    decoded = json.loads(candidate)
                except json.JSONDecodeError:
                    continue
                except RecursionError:
                    raise SqlRefused("result_bounds_exceeded") from None
                pending.append((decoded, depth + 1))
        elif isinstance(value, dict):
            if 2 * len(value) + len(pending) > remaining_nodes:
                raise SqlRefused("result_bounds_exceeded")
            for key, item in value.items():
                pending.extend(((key, depth + 1), (item, depth + 1)))
        elif isinstance(value, (list, tuple)):
            if len(value) + len(pending) > remaining_nodes:
                raise SqlRefused("result_bounds_exceeded")
            pending.extend((item, depth + 1) for item in value)


def safe_result(result, credential, ssh=None, *, _sha256=()):
    raw = credential.reveal()
    parts = json.loads(raw)
    credentials = (raw, parts["user"], parts["password"])
    if ssh is not None:
        ssh_raw = ssh.reveal()
        credentials += (ssh_raw, *json.loads(ssh_raw).values())
    # an empty value (the password of a user who has none) is part of every string: there is nothing to look for
    credentials = tuple(value for value in credentials if value)
    payload = {"columns": result.columns, "rows": result.rows}
    _inspect(payload, credentials)
    # Only the fixed trusted completion callback supplies computed digest pins.
    # Inspect every original value against actual credentials BEFORE retaining
    # these exact hashes; the generic long-blob regex otherwise redacts SHA256.
    if any(type(pin) is not str or re.fullmatch(r'[a-f0-9]{64}',pin) is None for pin in _sha256):
        raise SqlRefused("result_type_refused")
    pins=frozenset(_sha256)
    remaining = [_NODES, _CHARS]

    def clean(value, depth=0):
        remaining[0] -= 1
        if remaining[0] < 0 or depth > _DEPTH:
            raise SqlRefused("result_bounds_exceeded")
        if isinstance(value, (datetime, date, time)):
            value = value.isoformat()
        elif isinstance(value, (Decimal, UUID)):
            value = str(value)
        if isinstance(value, str):
            remaining[1] -= len(value)
            if remaining[1] < 0:
                raise SqlRefused("result_bounds_exceeded")
            # These two IDs contain a server-computed SHA256 component. Never
            # exempt arbitrary strings containing a pin or unknown long blobs.
            pinned=(value in pins or any(value.startswith(prefix) and value[len(prefix):] in pins
                for prefix in ('rpc-','task_')))
            return value if pinned else sanitize_error(value, secrets=credentials)
        if value is None or type(value) in (bool, int):
            return value
        if type(value) is float and math.isfinite(value):
            return value
        if isinstance(value, dict):
            out = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise SqlRefused("result_type_refused")
                key = clean(key, depth + 1)
                if key in out:
                    raise SqlRefused("result_key_collision")
                out[key] = clean(item, depth + 1)
            return out
        if isinstance(value, (list, tuple)):
            return tuple(clean(item, depth + 1) for item in value)
        raise SqlRefused("result_type_refused")

    safe = clean(payload)
    return SqlResult(result.ok, result.error, safe["rows"], safe["columns"], result.capped)
