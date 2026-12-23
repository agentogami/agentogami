"""Pure, inert connector drafts from supplied OpenAPI 3 text or curl (04.09).

Design section 12.7: a draft grants nothing and provisions nothing. No URL is fetched,
file opened, command executed, credential stored or connector activated. ``{arg}``
strings describe arguments; ``{"secret": name}`` objects describe unfilled SecretRefs.
They are data for review, not executable request templates or an AgentSpec.

Ported with changes from the owner's reference-connector-app: prefills and raw argument examples
are removed, nested secrets become refs, and only 40 tools are constructed while at most
300 operations are inspected. Warnings never quote input. W7a: an OAuth2
scheme with a client-credentials flow becomes refs for its client id and secret and its
token URL; every other OAuth flow stays unsupported. A curl `Authorization: Bearer` header
becomes the bearer auth slot, and an operation's summary is its tool's description.
"""
from __future__ import annotations

import base64
import json
import re
import shlex
from typing import Any
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit, urlunsplit

import yaml

from agentogami.adapters.http.sanitize import redact_values, sanitize_error

__all__ = ["SpecImportError", "parse_document", "from_openapi", "from_curl"]


# backend/app/connectors/spec_import.py:MAX_DOC_BYTES/_looks_secret/slug (L37-80), with changes.
MAX_DOC_BYTES = 2_000_000
MAX_OPERATIONS = 300
DEFAULT_MAX_TOOLS = 40
_REF_DEPTH = 12
_METHODS = ("get", "post", "put", "patch", "delete")
_PARAM_TYPES = ("string", "number", "integer", "boolean")
_SECRET_HINTS = ("key", "token", "secret", "password", "passwd", "auth", "merchant", "signature", "cookie", "credential")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_TOKENISH = re.compile(r"^[0-9a-fA-F]{16,}$|^[0-9a-fA-F-]{32,36}$|^\d+$")
_OMIT = object()  # an unresolved field is absent, never an invented JSON null


class SpecImportError(ValueError):
    """Supplied text cannot be safely represented as an inert draft."""


def slug(value: Any) -> str:
    text = _CAMEL.sub("_", str(value or ""))
    text = re.sub(r"[^a-zA-Z0-9]+", "_", text).strip("_").lower()
    if not text or not text[0].isalpha():
        text = "value_" + text
    return text[:64]


def _unique(name: str, taken: set[str]) -> str:
    candidate, suffix = name[:64], 2
    while candidate in taken:
        tail = f"_{suffix}"
        candidate = name[:64-len(tail)] + tail
        suffix += 1
    taken.add(candidate)
    return candidate


def _looks_secret(name: str) -> bool:
    lowered = name.lower()
    return any(hint in lowered for hint in _SECRET_HINTS)


def _warn(warnings: list[str], message: str) -> None:
    if message not in warnings:
        warnings.append(message)


def _bounded(value: Any) -> None:
    """Reject cyclic YAML and alias expansion before any recursive traversal.

    The source's depth-12 cap applies to reference/schema expansion below; OpenAPI
    wrappers around a schema do not consume that budget. Parser recursion errors
    are caught separately, and the byte cap bounds the supplied tree.
    """
    stack, seen = [(value, 0)], set()
    while stack:
        node, depth = stack.pop()
        if isinstance(node, (dict, list)):
            if id(node) in seen:
                raise SpecImportError("recursive or aliased containers are not supported")
            seen.add(id(node))
            if isinstance(node, dict):
                if not all(isinstance(key, str) for key in node):
                    raise SpecImportError("document keys must be strings")
                stack.extend((item, depth + 1) for item in node.values())
            else:
                stack.extend((item, depth + 1) for item in node)
        elif not isinstance(node, (str, int, float, bool, type(None))):
            raise SpecImportError("the document must contain JSON values only")



# backend/app/connectors/spec_import.py:parse_document (L133-156), with changes: no parser fragments.
def parse_document(text: str, *, max_bytes: int = MAX_DOC_BYTES) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip():
        raise SpecImportError("the document is empty")
    try:
        if len(text.encode("utf-8")) > min(max_bytes, MAX_DOC_BYTES):
            raise SpecImportError("the document exceeds the byte limit")
        try:
            doc = json.loads(text)
        except ValueError:
            doc = yaml.safe_load(text)
        _bounded(doc)
    except (yaml.YAMLError, RecursionError, UnicodeError, OverflowError):
        raise SpecImportError("the document is not safe JSON or YAML") from None
    if not isinstance(doc, dict):
        raise SpecImportError("the document must be an object")
    return doc



# backend/app/connectors/spec_import.py:_Resolver (L159-201), with changes: shallow ref-only resolution,
# bounded siblings too, no external reference text in warnings, cycles refused without expanding them.
class _Resolver:
    def __init__(self, root: dict[str, Any], warnings: list[str]):
        self.root, self.warnings = root, warnings

    def resolve(self, node: Any, seen: tuple[str, ...] = ()) -> dict[str, Any]:
        if not isinstance(node, dict):
            return {}
        ref = node.get("$ref")
        if not isinstance(ref, str):
            return node
        if not ref.startswith("#/"):
            _warn(self.warnings, "external reference skipped")
            return {}
        if ref in seen or len(seen) >= _REF_DEPTH:
            _warn(self.warnings, "cyclic or deep reference skipped")
            return {}
        current: Any = self.root
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if isinstance(current, dict) and part in current:
                current = current[part]
            elif isinstance(current, list) and part.isdigit() and len(part) < 10 and int(part) < len(current):
                current = current[int(part)]
            else:
                _warn(self.warnings, "unresolved reference skipped")
                return {}
        resolved = self.resolve(current, (*seen, ref))
        return {**resolved, **{key: value for key, value in node.items() if key != "$ref"}}


class _Draft:
    def __init__(self, source: str):
        self.data: dict[str, Any] = {"source": source, "name": "", "description": "", "spec": {"base_url": "", "headers": {}, "tools": []},
                                     "secret_refs": [], "operations": [], "warnings": []}
        self.taken: set[str] = set()
        self.values: set[str] = set()

    @property
    def warnings(self) -> list[str]:
        return self.data["warnings"]

    def ref(self, name: str, literal: Any = None) -> dict[str, str]:
        key = _unique(slug(name), self.taken)
        ref = {"secret": key}
        self.data["secret_refs"].append(ref)
        self.remember(literal)
        return ref

    def remember(self, value: Any) -> None:
        if isinstance(value, dict):
            for child in value.values():
                self.remember(child)
        elif isinstance(value, list):
            for child in value:
                self.remember(child)
        elif isinstance(value, str) and value.strip():
            self.values.add(value)

    def finish(self) -> dict[str, Any]:
        # Redact in strings before JSON serialization: replacing raw strings in serialized JSON can
        # break escapes or miss quoted credentials. Ref names describe slots, never source values.
        def clean(node: Any) -> Any:
            if isinstance(node, str):
                return redact_values(node, self.values)
            if isinstance(node, dict):
                if set(node) == {"secret"}:
                    return dict(node)  # a generated slot name, never the supplied value
                return {key: clean(value) for key, value in node.items()}
            if isinstance(node, list):
                return [clean(value) for value in node]
            return node
        return clean(self.data)


def _param(name: str, schema: dict[str, Any], *, required: bool = False) -> dict[str, Any]:
    # Source _param/_nullable (L94-119, L250-262), adapted: never carry container defaults/examples.
    type_ = schema.get("type", "string")
    nullable = schema.get("nullable") is True or isinstance(type_, list) and "null" in type_
    if isinstance(type_, list):
        type_ = next((item for item in type_ if item != "null"), "string")
    result = {"name": name, "type": type_ if type_ in _PARAM_TYPES else "string", "required": required}
    if nullable:
        result["nullable"] = True
    if "default" in schema and (isinstance(schema["default"], (str, int, float, bool)) or schema["default"] is None and nullable):
        result["default"] = schema["default"]
    return result


def _body(schema: Any, draft: _Draft, resolver: _Resolver, params: list[dict[str, Any]],
          taken: set[str], *, name: str = "body", required: bool = False, depth: int = 0) -> Any:
    if depth >= _REF_DEPTH:
        _warn(draft.warnings, "deep body schema skipped")
        return _OMIT
    schema = resolver.resolve(schema)
    if _looks_secret(name):
        return draft.ref(name, [schema.get(key) for key in ("default", "example", "examples", "enum")])
    properties = schema.get("properties")
    if isinstance(properties, dict):
        body = {}
        required_fields = schema.get("required") if isinstance(schema.get("required"), list) else []
        # Never forward nested defaults or examples; descend only through the declared properties.
        for wire, prop in properties.items():
            prop = resolver.resolve(prop)
            if prop.get("readOnly"):
                continue
            child_name = wire if name == "body" else name + "_" + wire
            child = _body(prop, draft, resolver, params, taken, name=child_name, required=wire in required_fields, depth=depth+1)
            if child is not _OMIT:
                body[wire] = child
        return body
    arg = _unique(slug(name), taken)
    params.append(_param(arg, schema, required=required))
    return "{" + arg + "}"


def _base_url(doc: dict[str, Any], source_url: str | None, draft: _Draft) -> str:
    servers = doc.get("servers")
    server = servers[0] if isinstance(servers, list) and servers and isinstance(servers[0], dict) else {}
    url = server.get("url", "")
    if not isinstance(url, str) or not url:
        _warn(draft.warnings, "no server URL in the document; fill in the base URL")
        return ""
    variables = server.get("variables")
    for name, var in (variables.items() if isinstance(variables, dict) else []):
        if isinstance(var, dict) and isinstance(var.get("default"), str) and not _looks_secret(name):
            url = url.replace("{" + name + "}", var["default"])
    if "{" in url or "}" in url:
        _warn(draft.warnings, "unresolved server variables; fill in the base URL")
        return ""
    if not url.startswith(("https://", "http://")) and source_url:
        url = urljoin(source_url, url)
    return _safe_url(url, draft, userinfo=False).rstrip("/")


def _safe_url(url: str, draft: _Draft, *, userinfo: bool) -> str:
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.port == 0 or re.search(r"[\s\\\x00-\x1f\x7f]", url):
            raise ValueError()
        if parts.username is not None or parts.password is not None:
            if not userinfo:
                raise ValueError()
            draft.data["spec"]["auth"] = {"kind": "basic", "username": draft.ref("username", unquote(parts.username or "")),
                                           "password": draft.ref("password", unquote(parts.password or ""))}
            _warn(draft.warnings, "URL userinfo replaced with secret refs")
        host = parts.hostname
        if ":" in host:
            host = "[" + host + "]"
        netloc = host + (f":{parts.port}" if parts.port else "")
        if parts.query or parts.fragment:
            _warn(draft.warnings, "server query or fragment omitted")
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except ValueError:
        _warn(draft.warnings, "unresolved destination; fill in the base URL")
        return ""


def _client_credentials(scheme: dict[str, Any], draft: _Draft, scopes: list[str] | None) -> bool:
    """W7a: an OAuth2 scheme's client-credentials flow as the auth slot (its token URL, two refs and the scopes the
    document's security requirements name); False when the scheme has no usable such flow."""
    flows = scheme.get("flows")
    flow = flows.get("clientCredentials") if isinstance(flows, dict) else None
    url = flow.get("tokenUrl") if isinstance(flow, dict) else None
    if not isinstance(url, str) or not url:
        return False
    if not url.startswith(("https://", "http://")) and draft.data["spec"]["base_url"]:
        url = urljoin(draft.data["spec"]["base_url"] + "/", url)
    token_url = _safe_url(url, draft, userinfo=False)
    if not token_url:
        return False
    names = [item for item in (scopes or []) if isinstance(item, str) and re.fullmatch(r"[\x21-\x7e]{1,200}", item)]
    draft.data["spec"]["auth"] = {"kind": "oauth2_client_credentials", "token_url": token_url,
                                  "client_id": draft.ref("client_id"), "client_secret": draft.ref("client_secret"),
                                  "scope": " ".join(dict.fromkeys(names)) or None}
    return True


def _security_from(doc: dict[str, Any], resolver: _Resolver, draft: _Draft, referenced: set[str] | None,
                   scopes: dict[str, list[str]] | None = None
                   ) -> tuple[dict[str, Any], dict[tuple[str, str], dict[str, str]]]:
    # Source _security_from (L283-386): refs only; OAuth/cookie schemes are explicitly unsupported.
    components = doc.get("components")
    schemes = components.get("securitySchemes") if isinstance(components, dict) else {}
    query: dict[str, Any] = {}
    slots: dict[tuple[str, str], dict[str, str]] = {}
    for name, scheme in (schemes.items() if isinstance(schemes, dict) else []):
        if referenced is not None and name not in referenced:
            continue
        scheme = resolver.resolve(scheme)
        kind = scheme.get("type")
        http_scheme = scheme.get("scheme") if isinstance(scheme.get("scheme"), str) else ""
        if kind == "apiKey" and scheme.get("in") in ("header", "query"):
            wire = scheme.get("name")
            if isinstance(wire, str) and wire:
                target = draft.data["spec"]["headers"] if scheme["in"] == "header" else query
                target[wire] = ref = draft.ref(wire)
                slots[(scheme["in"], wire.casefold() if scheme["in"] == "header" else wire)] = ref
        elif kind == "http" and http_scheme.lower() == "basic":
            draft.data["spec"]["auth"] = {"kind": "basic", "username": draft.ref("username"), "password": draft.ref("password")}
        elif kind == "http" and http_scheme.lower() == "bearer":
            draft.data["spec"]["auth"] = {"kind": "header", "header": "Authorization", "scheme": "Bearer", "ref": draft.ref("token")}
        elif kind == "oauth2" and _client_credentials(scheme, draft, scopes.get(name) if scopes else None):
            pass
        elif kind in ("oauth2", "openIdConnect"):
            _warn(draft.warnings, "OAuth is unsupported; configure authentication after review")
        else:
            _warn(draft.warnings, "unsupported security scheme skipped")
    return query, slots



# backend/app/connectors/spec_import.py:from_openapi (L483-645), with changes documented above.
def from_openapi(doc: dict[str, Any] | str, *, source_url: str | None = None, max_tools: int = DEFAULT_MAX_TOOLS) -> dict[str, Any]:
    if isinstance(doc, str):
        doc = parse_document(doc)
    if not isinstance(doc, dict) or not isinstance(doc.get("openapi"), str) or not doc["openapi"].startswith("3.") or not isinstance(doc.get("paths"), dict):
        raise SpecImportError("an OpenAPI 3 document with paths is required")
    _bounded(doc)
    try:
        if len(json.dumps(doc, allow_nan=False, ensure_ascii=False).encode("utf-8")) > MAX_DOC_BYTES:   # P65: UTF-8 bytes
            raise SpecImportError("the document exceeds the byte limit")
    except (ValueError, RecursionError, UnicodeError):
        raise SpecImportError("the document exceeds limits or contains invalid JSON values") from None
    if isinstance(max_tools, bool) or not isinstance(max_tools, int) or max_tools < 1:
        raise SpecImportError("max_tools must be a positive integer")
    max_tools = min(max_tools, DEFAULT_MAX_TOOLS)
    draft = _Draft("openapi")
    resolver = _Resolver(doc, draft.warnings)
    spec = draft.data["spec"]
    info = doc.get("info")
    if isinstance(info, dict):
        draft.data["name"] = sanitize_error(str(info.get("title") or ""))[:80]
        draft.data["description"] = sanitize_error(str(info.get("description") or ""))[:300]
    spec["base_url"] = _base_url(doc, source_url, draft)
    operations = []
    referenced: set[str] = set()
    scopes: dict[str, list[str]] = {}
    security_declared = "security" in doc
    for path, item in doc["paths"].items():
        if len(operations) >= MAX_OPERATIONS:
            _warn(draft.warnings, "only the first 300 operations were inspected")
            break
        item = resolver.resolve(item)
        for method in _METHODS:
            if len(operations) >= MAX_OPERATIONS:
                break
            operation = item.get(method)
            if isinstance(operation, dict):
                operations.append((path, item, method, operation))
                security_declared |= "security" in operation
                security = operation.get("security", doc.get("security", []))
                for requirement in security if isinstance(security, list) else []:
                    if isinstance(requirement, dict):
                        referenced.update(requirement)
                        for scheme_name, listed in requirement.items():
                            if isinstance(listed, list):
                                scopes.setdefault(scheme_name, []).extend(listed)
    query, auth_slots = _security_from(doc, resolver, draft, referenced if security_declared else None, scopes)
    names: set[str] = set()
    for path, item, method, operation in operations:
        name = _unique(slug(operation.get("operationId") or method + "_" + path), names)
        selected = len(spec["tools"]) < max_tools
        draft.data["operations"].append({"name": name, "method": method.upper(), "selected": selected})
        if not selected:
            continue
        if not path.startswith("/") or path.startswith("//") or "?" in path or "#" in path or re.search(r"[\s\\]", path):
            raise SpecImportError("operation paths must be clean relative paths")
        tool: dict[str, Any] = {
            "name": name, "method": method.upper(), "path": path,
            "query": dict(query), "headers": {}, "params": [],
            "permission": "read" if method == "get" else "write", "requires_approval": method != "get",
        }
        summary = operation.get("summary") or operation.get("description")
        if isinstance(summary, str) and summary.strip():
            # W7a: what the operation does, for the tool's description (sanitized and cut like the title)
            tool["description"] = sanitize_error(" ".join(summary.split()))[:300]
        taken: set[str] = set()
        merged: dict[tuple[str, str], dict[str, Any]] = {}
        for entries in (item.get("parameters"), operation.get("parameters")):
            for entry in entries if isinstance(entries, list) else []:
                entry = resolver.resolve(entry)
                if isinstance(entry.get("name"), str) and isinstance(entry.get("in"), str):
                    merged[(entry["in"], entry["name"])] = entry
        for (where, wire), entry in merged.items():
            if where not in ("path", "query", "header"):
                _warn(draft.warnings, "unsupported parameter location skipped")
                continue
            schema = resolver.resolve(entry.get("schema"))
            ref = auth_slots.get((where, wire.casefold() if where == "header" else wire))
            if ref is not None or _looks_secret(wire):
                literals = [entry.get("example"), entry.get("examples"),
                            *[schema.get(key) for key in ("default", "example", "examples", "enum")]]
                if ref is None:
                    ref = draft.ref(wire, literals)
                else:
                    draft.remember(literals)
                if where == "path":
                    _warn(draft.warnings, "credential in path needs manual review")
                else:
                    tool["headers" if where == "header" else "query"][wire] = ref
                continue
            arg = _unique(slug(wire), taken)
            tool["params"].append(_param(arg, schema, required=entry.get("required") is True or where == "path"))
            # RF-27 / the document marks a read's customer argument as the signed-in visitor's (the host fills it),
            # or a factor the platform checks against the answer's own field (a verified lookup); the check refuses a
            # mark it cannot keep (agentogami/connector_recipes.py)
            if method == "get" and entry.get("x-agentogami-visitor") is True:
                tool["visitor"] = arg
            match = entry.get("x-agentogami-match")
            if method == "get" and isinstance(match, str) and match:
                tool["lookup"] = {"param": arg, "field": match[:200]}
                continue   # a checked factor is never sent to the API
            # one identifier its owner has (an order number): the API is asked by it, and the answer's own field must be it.
            # A second factor in the same operation (`x-agentogami-match`) always wins, whichever comes first
            by = entry.get("x-agentogami-lookup")
            if method == "get" and isinstance(by, str) and by and "lookup" not in tool:
                tool["lookup"] = {"param": arg, "field": by[:200], "single": True}
            if where == "path":
                tool["path"] = tool["path"].replace("{" + wire + "}", "{" + arg + "}")
            else:
                tool["headers" if where == "header" else "query"][wire] = "{" + arg + "}"
        request_body = resolver.resolve(operation.get("requestBody"))
        content = request_body.get("content")
        if isinstance(content, dict) and content:
            media = content.get("application/json") or content.get("application/x-www-form-urlencoded")
            if isinstance(media, dict):
                body = _body(media.get("schema"), draft, resolver, tool["params"], taken,
                             required=request_body.get("required") is True)
                if body is not _OMIT:
                    tool["body"] = body
                    tool["body_format"] = "json" if "application/json" in content else "form"
            else:
                _warn(draft.warnings, "unsupported request body skipped")
        spec["tools"].append(tool)
    if len(draft.data["operations"]) > max_tools:
        _warn(draft.warnings, "only selected operations were drafted as tools")
    return draft.finish()


_SKIP_FLAGS = {"-s", "--silent", "-S", "--show-error", "-k", "--insecure", "-L", "--location", "-i", "--include", "-v", "--verbose", "--compressed", "-f", "--fail", "-g", "--globoff", "-N", "--no-buffer", "--http1.1", "--http2", "-#", "--progress-bar", "--basic", "--digest", "--tlsv1.2", "--tlsv1.3", "-4", "-6", "--ssl-no-revoke"}
_SKIP_WITH_VALUE = {"-o", "--output", "-w", "--write-out", "-m", "--max-time", "--connect-timeout", "-e", "--referer", "--retry", "-c", "--cookie-jar", "--cacert", "--cert", "--key", "-x", "--proxy", "-r", "--range", "--limit-rate", "-T", "--upload-file", "-F", "--form", "--form-string"}



# backend/app/connectors/spec_import.py:_curl_tokens/from_curl (L667-1017), with changes.
def _curl_tokens(command: str) -> list[str]:
    if not isinstance(command, str) or not command.strip():
        raise SpecImportError("paste a curl command")
    if len(command.encode("utf-8")) > MAX_DOC_BYTES:
        raise SpecImportError("the command exceeds the byte limit")
    text = re.sub(r"\\\r?\n|\^\r?\n", " ", command.strip())
    text = re.sub(r"^\$\s+", "", text)
    if "$(" in text or "`" in text or "\n" in text or "\r" in text:
        raise SpecImportError("shell expressions are unsupported")
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=";&|<>")
        lex.whitespace_split, lex.commenters = True, ""
        tokens = list(lex)
    except ValueError:
        raise SpecImportError("cannot read the curl command") from None
    if not tokens or tokens.pop(0).lower() not in ("curl", "/usr/bin/curl") or any(token in {";", "&", "&&", "|", "||", ">", "<"} for token in tokens):
        raise SpecImportError("one curl invocation is required")
    return tokens


def from_curl(command: str) -> dict[str, Any]:
    tokens = _curl_tokens(command)
    draft = _Draft("curl")
    method, url, user, raw_body = None, None, None, []
    headers, get_flag, json_flag = [], False, False
    i = 0
    while i < len(tokens):
        token = tokens[i]
        flag, equal, attached = token.partition("=") if token.startswith("--") else (token, "", "")
        if not token.startswith("--") and len(token) > 2 and token[:2] in {"-X", "-H", "-d", "-u", "-b", "-A"}:
            flag, equal, attached = token[:2], "=", token[2:]
        needs_value = flag in {"-X", "--request", "-H", "--header", "-d", "--data", "--data-raw", "--data-binary", "--data-ascii", "--data-urlencode", "--json", "-u", "--user", "--url", "-A", "--user-agent", "-b", "--cookie"} or flag in _SKIP_WITH_VALUE
        value = attached
        if needs_value and not equal:
            i += 1
            if i >= len(tokens):
                raise SpecImportError("a curl option is missing its value")
            value = tokens[i]
        if flag in ("--next", "-:", "--config", "-K"):
            raise SpecImportError("multi-request or file configuration is unsupported")
        if flag in ("-X", "--request"):
            method = value.upper()
        elif flag in ("-H", "--header"):
            if ":" in value:
                name, header_value = value.split(":", 1)
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}", name.strip()) or re.search(r"[\x00-\x08\x0a-\x1f\x7f]", header_value):
                    raise SpecImportError("invalid header in command")
                headers.append((name.strip(), header_value.strip()))
        elif flag in ("-d", "--data", "--data-raw", "--data-binary", "--data-ascii", "--data-urlencode", "--json"):
            if value.startswith("@") or flag == "--data-urlencode" and "@" in value:
                _warn(draft.warnings, "file body skipped")
            else:
                raw_body.append(value)
            json_flag |= flag == "--json"
        elif flag in ("-u", "--user"):
            user = value
        elif flag in ("-G", "--get"):
            get_flag = True
        elif flag == "--url" or not flag.startswith("-"):
            if url is not None:
                raise SpecImportError("one URL is required")
            url = value if flag == "--url" else token
        elif flag in ("-A", "--user-agent", "-b", "--cookie"):
            headers.append(("Cookie" if flag in ("-b", "--cookie") else "User-Agent", value))
        else:
            _warn(draft.warnings, "unsupported curl option ignored")
            if flag not in _SKIP_FLAGS and flag not in _SKIP_WITH_VALUE and not equal and i + 1 < len(tokens) and not tokens[i+1].startswith(("-", "https://", "http://")):
                i += 1
        i += 1
    if not url:
        raise SpecImportError("no URL in the command")
    clean_url = _safe_url(url, draft, userinfo=True)
    if not clean_url:
        raise SpecImportError("the command requires an absolute HTTP URL")
    parts = urlsplit(clean_url)
    spec = draft.data["spec"]
    spec["base_url"] = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    if user is not None:
        username, _, password = user.partition(":")
        spec["auth"] = {"kind": "basic", "username": draft.ref("username", username), "password": draft.ref("password", password)}
    content_type = ""
    for name, value in headers:
        lower = name.lower()
        if lower == "content-type":
            content_type = value.lower()
        elif lower not in ("host", "content-length", "connection", "accept-encoding"):
            if lower == "authorization" and value.lower().startswith("basic "):
                try:
                    decoded = base64.b64decode(value[6:], validate=True).decode("utf-8")
                    username, password = decoded.split(":", 1)
                    spec["auth"] = {"kind": "basic", "username": draft.ref("username", username), "password": draft.ref("password", password)}
                    draft.remember(value)
                    continue
                except (ValueError, UnicodeError):
                    pass
            if lower == "authorization" and value.lower().startswith("bearer "):
                # W7a: the bearer slot, so the client enters the token alone (the kit adds "Bearer ")
                spec["auth"] = {"kind": "header", "header": "Authorization", "scheme": "Bearer",
                                "ref": draft.ref("token", value[7:])}
                draft.remember(value)
            elif _looks_secret(name):
                spec["headers"][name] = draft.ref(name, value)
            else:
                spec["headers"][name] = sanitize_error(value)
    raw_data = "&".join(raw_body)
    method = method or ("POST" if raw_data and not get_flag else "GET")
    if method.lower() not in _METHODS:
        raise SpecImportError("unsupported HTTP method")
    tool: dict[str, Any] = {"name": slug(method.lower() + "_" + parts.path), "method": method, "path": parts.path or "/", "query": {}, "headers": {}, "params": [], "permission": "read" if method == "GET" else "write", "requires_approval": method != "GET"}
    taken: set[str] = set()
    def argument(name: str, value: Any) -> Any:
        if _looks_secret(name):
            return draft.ref(name, value)
        if isinstance(value, dict):
            return {key: argument(key if name == "body" else name + "_" + key, item) for key, item in value.items()}
        if isinstance(value, list):
            return [argument(name + "_" + str(index), item) for index, item in enumerate(value)]
        arg = _unique(slug(name), taken)
        type_ = "boolean" if isinstance(value, bool) else "integer" if isinstance(value, int) else "number" if isinstance(value, float) else "string"
        schema: dict[str, Any] = {"type": type_}
        if value is None:
            schema.update(nullable=True, default=None)
        elif not isinstance(value, list):
            schema["default"] = value
        tool["params"].append(_param(arg, schema, required=True))
        return "{" + arg + "}"
    segments = tool["path"].split("/")
    for index, segment in enumerate(segments):
        if segment and _TOKENISH.fullmatch(segment) and not (index == 1 and segment.isdigit() and len(segment) <= 2):
            segments[index] = argument(slug(segments[index-1]).rstrip("s") + "_id", unquote(segment))
    tool["path"] = "/".join(segments)
    query = parse_qsl(urlsplit(url).query, keep_blank_values=True)
    if get_flag:
        query += parse_qsl(raw_data, keep_blank_values=True)
        raw_data = ""
    for name, value in query:
        tool["query"][name] = argument(name, value)
    if raw_data:
        is_json = json_flag or "json" in content_type or raw_data.lstrip().startswith(("{", "["))
        if is_json:
            try:
                body = json.loads(raw_data)
                _bounded(body)
                tool["body"] = argument("body", body)
                tool["body_format"] = "json"
            except (ValueError, RecursionError):
                _warn(draft.warnings, "invalid or deep JSON body skipped")
        else:
            tool["body"] = {name: argument(name, value) for name, value in parse_qsl(raw_data, keep_blank_values=True)}
            tool["body_format"] = "form"
    spec["tools"].append(tool)
    draft.data["operations"].append({"name": tool["name"], "method": method, "selected": True})
    return draft.finish()
