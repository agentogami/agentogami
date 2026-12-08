"""The one error sanitizer (work item 04.06; spec 04 README "Connector kit", Errors: "One sanitizer, moved out of
`ext/mcp.py:sanitize_error`"; design section 12.7).

Every error text that leaves a connector, an MCP bridge or a connection test for the model, a log or a stored
row passes through `sanitize_error`. It strips credential-looking substrings by pattern, and the literal
value of any credential the caller resolved for the call (`secrets`), which no pattern can know.

This module imports only the standard library, and `agentogami/adapters/http/__init__.py` imports nothing, so
the optional, stdlib-only `agentogami.ext.mcp` (Group 3) can import it without loading `httpx` or `pydantic`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote, quote_plus

__all__ = ["REDACTED", "redact_values", "redact_json", "sanitize_error"]

REDACTED = "[redacted]"

# Ported from hermes-agent@0a374d167 tools/mcp_tool_common.py:_CREDENTIAL_PATTERN (L72-75) and
# `_sanitize_error` (L85-87), through agentogami's `agentogami/ext/mcp.py:sanitize_error`, which this module
# replaces, with changes: the legacy patterns (provider key shapes, JWTs, long base64 blobs, DSN userinfo),
# and the value of an `Authorization: <scheme> <token>` pair now includes the token after its scheme word.
# The legacy `authorization[:=]\s*\S+` stopped at `Bearer` and left the token in the text.
_CRED_PATTERNS = re.compile(
    r"(?:"
    r"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|"
    r"authorization|bearer|password|passwd|secret|pwd?|token)\s*[:=]\s*(?:(?:bearer|basic|digest)\s+)?\S+"
    r"|bearer\s+[A-Za-z0-9._~+/-]{8,}=*"
    r"|sk-[A-Za-z0-9_-]{8,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9._-]{10,}"  # JWTs
    r"|[A-Za-z0-9+/]{40,}={0,2}"  # long base64 blobs
    r")",
    re.IGNORECASE,
)

# A URL/DSN with userinfo credentials: scheme://user:PASSWORD@host. The password (and often the whole
# userinfo) is a secret. DB DSNs (postgres://u:pw@h/db) reach connection-test errors and stored errors;
# without this the embedded password leaks (adversarial review 2026-07-10).
_DSN_USERINFO = re.compile(
    r"(?P<scheme>[a-z][a-z0-9+.\-]*://)(?P<user>[^:/@\s]+):(?P<pw>[^@/\s]+)@",
    re.IGNORECASE,
)
_URL_QUERY_VALUE = re.compile(r"([?&][^\s=&#]+)=([^\s&#\"'<>]*)")


def redact_values(text: str, secrets: Iterable[str]) -> str:
    """Replace every literal occurrence of the values in `secrets` (the credential the caller resolved for
    this call: an upstream error may echo it in any shape). Longest first, so a value that contains another is
    not left half-visible. A blank value redacts nothing: an empty needle would match between every two
    characters. URL-encoded and JSON-escaped echoes are redacted too. A caller that cuts a long text for `sanitize_error`'s regexes calls this on the whole text
    first, so a value is never cut in half and left unmatched."""
    secrets = tuple(s for s in secrets if s and s.strip())
    # JSON echo bodies escape quotes/backslashes (and sometimes non-ASCII); URL percent hex is case-insensitive.
    values = {variant for s in secrets for variant in (s, quote(s, safe=""), quote_plus(s), json.dumps(s)[1:-1], json.dumps(s, ensure_ascii=False)[1:-1])}
    for encoded in sorted({v for s in secrets for v in (quote(s, safe=""), quote_plus(s)) if "%" in v}, key=len, reverse=True):
        text = re.sub(re.escape(encoded), lambda match: REDACTED, text, flags=re.IGNORECASE)
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, REDACTED)
    return text


def redact_json(value: Any, secrets: Iterable[str]) -> Any:
    """Redact decoded JSON strings, including keys; raw-text fallbacks work too.

    Walk the finite parser-owned tree iteratively, without a second recursion
    limit. Reserve all original object keys so a redacted key cannot overwrite
    an ordinary sibling; collision suffixes advance at most once per used key.
    """
    secrets = tuple(secrets)
    if isinstance(value, str):
        return redact_values(value, secrets)
    pending = [value]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            for index, child in enumerate(node):
                if isinstance(child, str):
                    node[index] = redact_values(child, secrets)
                elif isinstance(child, (list, dict)):
                    pending.append(child)
        elif isinstance(node, dict):
            used = set(node)
            entries = list(node.items())
            node.clear()
            suffix = 0
            for key, child in entries:
                clean = redact_values(key, secrets)
                if clean != key:
                    while clean in used:
                        suffix += 1
                        clean = f"{REDACTED} key {suffix}"
                    used.add(clean)
                if isinstance(child, str):
                    child = redact_values(child, secrets)
                elif isinstance(child, (list, dict)):
                    pending.append(child)
                node[clean] = child
    return value


def sanitize_error(text: str, *, secrets: Iterable[str] = ()) -> str:
    """Strip credential-looking substrings from an error bound for the model, a log or a stored row.

    (Hermes `_sanitize_error`.) Over-redaction is acceptable; leakage is not. Also redacts the password out
    of a `scheme://user:pw@host` DSN or URL, and every literal occurrence of the values in `secrets`
    (`redact_values`), which go first."""
    text = redact_values(text, secrets)
    text = _DSN_USERINFO.sub(rf"\g<scheme>\g<user>:{REDACTED}@", text)
    text = _URL_QUERY_VALUE.sub(rf"\1={REDACTED}", text)
    return _CRED_PATTERNS.sub(REDACTED, text)
