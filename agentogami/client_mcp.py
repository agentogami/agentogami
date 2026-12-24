"""Item C (design 10.5): the declaration of an MCP server a client connected, and how its tools are classified.

The client connects their own remote MCP server by talking to the brain. The host stages what they said as a generated client
module, `src/agentogami_mcp_<sha256>/__init__.py`: one JSON literal, its name the hash of the canonical JSON, read as data
(compose never imports it), exactly like a connector recipe (agentogami/connector_recipes.py). It holds the server's name, its
URL, the NAME of the key (a credential ref, never a value) and the person whose stored key it uses. It lists no tools: each
tool's pin and effect are in the spec's `mcp` allowlist, where puts them.

`classify` is the rule that needs no person: a tool is read-only (READ, no approval) only when the server said
`readOnlyHint: true` at discovery (strictly the boolean, Hermes tools/mcp_tool_handlers.py:_tool_is_read_only, L53); every
other tool is `WRITE_UNSAFE`: one send per call, a lost answer is `unknown` and never sent again (I7), and it asks the client
in plain words on each call under the deployment's one `connector.write` rule (WR1).

A read by the client's word: most public servers send no hint, so the listing may name tools that only read. Such an entry has
the read effect and says `client_read: true`, apart from the server's hint; it is a read the client approved on the build card
(this module's hash is part of the build), never one the server vouched for, so a lost answer is not asked again
(adapters/mcp `prepare_read_resend` wants the server's hint). `public: true` marks a read a website visitor may ask for: it takes
`visitor.read`, the one read scope a visitor holds. Both keys are absent when they do not apply, so an older declaration keeps
its bytes and its address. A write may say `runs`: the client's answer on whether it goes through at once or asks him on each call, with
his exact words (connector_recipes.runs_answer); without it, it asks.

C2: `auth.kind` is `bearer` (the key as a bearer token), `header` (the key as the value of one named header, `auth.header`),
`none` (a public server that asks for no login: no key, no card, no header is sent) or `oauth` (a sign-in: the NAME of a grant kept in the client's credential custody, `auth.ref`, and the optional `auth.scope`
the client asked for). All four live in this content-hashed declaration, so no contract changes: a bearer declaration keeps its
bytes, and a changed header or scope is another module and never reuses an old grant.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from agentogami.connector_recipes import runs_answer
from agentogami.contracts import ToolSpec
from agentogami.kernel.dispatch.fixtures import LostResponseDeclaration

__all__ = ["McpWriteFixture", "PREFIX", "auth_of", "identity_of", "MAX_TOOLS", "MAX_SERVERS", "READ_SCOPE", "WRITE_SCOPE", "check", "classify", "declaration_of", "host_of",
           "module_name", "read_declaration", "unusable_names", "read_source", "ref_of", "source_of", "version"]

PREFIX = "agentogami_mcp_"
MAX_TOOLS = 40      # OBSERVED: agentogami/connector_recipes.py MAX_TOOLS (a connector holds at most 40 tools); Hermes has no cap
MAX_SERVERS = 5     # NET-NEW: a client's agent talks to a handful of services; every server is a place its data can go
READ_SCOPE = "tools.read"             # = connector_recipes: a connector read
VISITOR_READ_SCOPE = "visitor.read"   # = connector_recipes: a read a public-widget visitor may ask for
WRITE_SCOPE = "connectors.write"      # = connector_recipes.CONNECTOR_WRITE_SCOPE: a connector write
_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
_TOOL = re.compile(r"[A-Za-z0-9._-]{1,128}")
_FIELDS = frozenset({"v", "name", "url", "auth", "owner"})
MAX_CATALOG = 200   # NET-NEW: tools one discovery keeps for the client to choose from (the agent uses at most MAX_TOOLS)
# who said a tool only reads, who may ask for it, how the client said a write runs, and that the server itself calls it a change or
# destructive: the declaration's alone
_READ_FLAGS = frozenset({"client_read", "public"})
_FLAGS = _READ_FLAGS | {"runs", "changes_by_its_server"}
_ENTRY_KEYS = frozenset({"effect", "scopes", "schema", "approval", "resource"}) | _FLAGS
_OWNER = ("client_id", "tenant_id", "subject_id")
_HEADER = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}")      # NET-NEW: a header token (RFC 9110 tchar subset), short
_SCOPE = re.compile(r"[A-Za-z0-9:._/+-]+(?: [A-Za-z0-9:._/+-]+)*")    # NET-NEW: RFC 6749 scope tokens, plain ones, 200 characters
MAX_SCOPE_CHARS = 200
# NET-NEW: the headers a key must not ride in: the platform's own (the SDK sets them), framing and routing ones a client could
# use to confuse a proxy, and `Authorization` (that is the `bearer` kind).
_RESERVED_HEADERS = frozenset({
    "authorization", "host", "content-length", "content-type", "content-encoding", "transfer-encoding", "connection", "te",
    "trailer", "upgrade", "expect", "cookie", "set-cookie", "origin", "referer", "accept", "accept-encoding", "user-agent",
    "last-event-id", "forwarded", "via", "range", "if-match", "if-none-match", "date"})
_RESERVED_PREFIXES = ("mcp-", "proxy-", "sec-", "x-forwarded-", "x-real-ip", "cf-")


def canonical(declaration: dict) -> str:
    return json.dumps(declaration, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def version(declaration: dict) -> str:
    return hashlib.sha256(canonical(declaration).encode("utf-8")).hexdigest()


def identity_of(declaration: dict) -> str:
    """What a key test is a test OF: the server's name, address, key name and owner, whatever catalog a later discovery pinned."""
    return version({key: value for key, value in declaration.items() if key != "tools"})


def module_name(declaration: dict) -> str:
    return PREFIX + version(declaration)


_SOURCE_PREFIX = ("# An MCP server a client connected, generated by agentogami (item C): data only, read by the platform and "
                  "never run.\n# Its name is the sha256 of this declaration, so any change to it is refused.\n"
                  "import json\n\nDECLARATION = json.loads(")
_SOURCE_SUFFIX = ")\n"


def source_of(declaration: dict) -> str:
    """The generated module: data only (it imports nothing of agentogami)."""
    return _SOURCE_PREFIX + repr(canonical(declaration)) + _SOURCE_SUFFIX


def _url(value: Any) -> str:
    if not isinstance(value, str) or any(ord(char) <= 32 or ord(char) == 127 for char in value) or "\\" in value:
        raise ValueError("url")
    parts = urlsplit(value)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment or "%" in parts.netloc or parts.hostname.endswith(".")):
        raise ValueError("url")
    parts.port   # noqa: B018  (a malformed port raises)
    return value


def check(declaration: Any) -> None:
    """ValueError unless `declaration` is exactly a client MCP server's declaration."""
    if not isinstance(declaration, dict) or not _FIELDS <= set(declaration) <= _FIELDS | {"tools"} or declaration["v"] != 1:
        raise ValueError("declaration")
    name = declaration["name"]
    if not isinstance(name, str) or not _NAME.fullmatch(name) or "__" in name:
        raise ValueError("name")      # `__` would be read as the separator of mcp__<server>__<tool>
    _url(declaration["url"])
    _auth(declaration["auth"], name)
    tools = declaration.get("tools")
    if tools is not None:
        # the allowlist entries the last discovery classified (see `classify`); the spec's `mcp` allowlist is what governs
        if (not isinstance(tools, dict) or len(tools) > MAX_CATALOG
                or any(not isinstance(tool, str) or not _TOOL.fullmatch(tool) or not isinstance(entry, dict)
                       or not set(entry) <= _ENTRY_KEYS or entry.get("effect") not in ("read", "write_unsafe")
                       or not _flags_agree(entry)
                       for tool, entry in tools.items())):
            raise ValueError("tools")
    owner = declaration["owner"]
    if not isinstance(owner, dict) or set(owner) != set(_OWNER) or not all(isinstance(owner[key], str) and owner[key] for key in _OWNER):
        raise ValueError("owner")


def _flags_agree(entry: dict) -> bool:
    """The flags are the boolean true or absent, only on a read, and `public` is there exactly when the visitor's scope is; `runs` is the
    client's answer, only on a write, and `changes_by_its_server` the boolean true, only on a write."""
    if "changes_by_its_server" in entry and (entry["changes_by_its_server"] is not True or entry["effect"] == "read"):
        return False
    if "runs" in entry:
        if entry["effect"] == "read":
            return False
        runs_answer(entry["runs"])
    flags = _READ_FLAGS & set(entry)
    if any(entry[flag] is not True for flag in flags) or (flags and entry["effect"] != "read"):
        return False
    scopes = entry.get("scopes")
    return (scopes == [VISITOR_READ_SCOPE] if "public" in flags
            else not isinstance(scopes, list) or VISITOR_READ_SCOPE not in scopes)


def allow_entry(entry: dict) -> dict:
    """A declared tool as the spec's allowlist holds it: without the flags, which stay in the declaration."""
    return {key: value for key, value in entry.items() if key not in _FLAGS}


def _auth(auth: Any, name: str) -> None:
    """ValueError unless `auth` is exactly one of the four kinds, with the ref and the extra field its kind has."""
    if not isinstance(auth, dict) or not isinstance(auth.get("kind"), str):
        raise ValueError("auth")
    kind = auth["kind"]
    if auth == {"kind": "none"}:
        return
    if kind == "bearer" and auth == {"kind": "bearer", "ref": f"mcp_{name}_key"}:
        return
    if kind == "header" and set(auth) == {"kind", "ref", "header"} and auth["ref"] == f"mcp_{name}_key":
        header = auth["header"]
        if (isinstance(header, str) and _HEADER.fullmatch(header) and header.lower() not in _RESERVED_HEADERS
                and not header.lower().startswith(_RESERVED_PREFIXES)):
            return
    if kind == "oauth" and set(auth) in ({"kind", "ref"}, {"kind", "ref", "scope"}) and auth["ref"] == f"mcp_{name}_oauth":
        scope = auth.get("scope", "")
        if "scope" not in auth or (isinstance(scope, str) and len(scope) <= MAX_SCOPE_CHARS and _SCOPE.fullmatch(scope)):
            return
    raise ValueError("auth")


def auth_of(declaration: dict) -> tuple[str, str | None]:
    """(kind, header name or None): how the server is signed in to."""
    auth = declaration["auth"]
    return auth["kind"], auth.get("header")


def declaration_of(*, name: str, url: str, owner: dict, tools: dict | None = None, auth_kind: str = "bearer",
                   header: str | None = None, scope: str | None = None) -> dict:
    if auth_kind == "bearer" and header is None and scope is None:
        auth = {"kind": "bearer", "ref": f"mcp_{name}_key"}
    elif auth_kind == "header" and scope is None:
        auth = {"kind": "header", "ref": f"mcp_{name}_key", "header": header}
    elif auth_kind == "none" and header is None and scope is None:
        auth = {"kind": "none"}
    elif auth_kind == "oauth" and header is None:
        auth = {"kind": "oauth", "ref": f"mcp_{name}_oauth", **({} if scope is None else {"scope": scope})}
    else:
        raise ValueError("auth")
    declaration = {"v": 1, "name": name, "url": url, "auth": auth,
                   "owner": {key: owner[key] for key in _OWNER}, **({} if tools is None else {"tools": tools})}
    check(declaration)
    return declaration


def read_declaration(module: str, source: str) -> dict:
    """The declaration of a generated module, parsed without running it; ValueError unless the module is exactly the
    canonical source of that declaration under its own name."""
    if not isinstance(source, str) or not source.startswith(_SOURCE_PREFIX) or not source.endswith(_SOURCE_SUFFIX):
        raise ValueError("MCP server source changed")
    try:
        declaration = json.loads(ast.literal_eval(source[len(_SOURCE_PREFIX):-len(_SOURCE_SUFFIX)]))
    except (ValueError, SyntaxError, TypeError, RecursionError, MemoryError):
        raise ValueError("MCP server source changed") from None
    check(declaration)
    if module != module_name(declaration) or source != source_of(declaration):
        raise ValueError("MCP server source changed")
    return declaration


def read_source(module: str, source: str) -> tuple:
    """What compose reads from a generated module: it declares no tool (the server's tools are the spec's allowlist)."""
    read_declaration(module, source)
    return ()


def ref_of(declaration: dict) -> str | None:
    """The NAME of its key or sign-in; None for a server without a login (`auth.kind` `none`)."""
    return declaration["auth"].get("ref")


def host_of(declaration: dict) -> str:
    return urlsplit(declaration["url"]).hostname


def unusable_names(pins: dict[str, str]) -> list[str]:
    """The tools of a listing whose names cannot be tool names here (they are skipped, and the brain is told which)."""
    return sorted(tool for tool in pins if not _TOOL.fullmatch(tool))


def classify(server: str, pins: dict[str, str], read_only: dict[str, Any],
             reviewed: frozenset[str] = frozenset(), *, client_reads: frozenset[str] = frozenset(),
             public: frozenset[str] = frozenset(), runs: dict[str, dict] | None = None,
             changes: frozenset[str] = frozenset()) -> dict[str, dict]:
    """The allowlist entries of `server`'s tools, from what discovery found: `pins` {tool: pin of its final definition} and
    `read_only` {tool: the server's readOnlyHint}. No person fills effect, scopes or approval in at discovery. `reviewed`: the
    tools a ready connection marks as reads and whose served definitions still hash to its reviewed digest
    (`connections.reviewed_reads`); a person reviewed those before the entry was merged. `client_reads`: the tools the listing
    named as reads, which the client approves on the build card; `public`: the reads a website visitor may ask for; `runs`: the
    client's answer on each write he answered for; `changes`: the tools the server itself calls a change or destructive, which the
    build card says."""
    entries: dict[str, dict] = {}
    for tool, pin in sorted(pins.items()):
        if not _TOOL.fullmatch(tool):
            continue      # not usable as a tool name here: left out, and `unusable_names` says which
        vouched = read_only.get(tool) is True or tool in reviewed
        if vouched or tool in client_reads:
            entries[tool] = {"effect": "read", "scopes": [VISITOR_READ_SCOPE if tool in public else READ_SCOPE], "schema": pin,
                             **({} if vouched else {"client_read": True}), **({"public": True} if tool in public else {})}
        else:
            entries[tool] = {"effect": "write_unsafe", "scopes": [WRITE_SCOPE], "schema": pin, "approval": "always",
                             "resource": f"mcp:{server}:{tool}", **({"runs": dict(runs[tool])} if tool in (runs or {}) else {}),
                             **({"changes_by_its_server": True} if tool in changes else {})}
    return entries


@dataclass(frozen=True)
class McpWriteFixture(LostResponseDeclaration):
    """A client-added server's write: its lost-response fixture declaration (`act`'s write-fixtures; design section 10.3), its
    exact declaration and callback. `WRITE_UNSAFE`: a lost answer is `unknown` and never sent again (I7);
    tests/hosts/test_client_mcp_dispatch.py proves it through dispatch."""
    spec: ToolSpec
    callback: Any
