"""Governed MCP transport and exposure (04.11-12; design section 10.5).

Runtime exposure remains refused until ToolSpec and dispatch integration.
"""

from __future__ import annotations

import os
import asyncio
import hashlib
import json
import logging
import anyio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from collections.abc import Awaitable, Iterable, Mapping
from types import MappingProxyType
from typing import Any, Callable
from threading import Lock

from fastmcp import Client
from fastmcp.client.auth.bearer import BearerAuth
from fastmcp.client.logging import default_log_handler
from fastmcp.client.transports import SSETransport, StdioTransport, StreamableHttpTransport
import httpx
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp import types as mcp_types
from mcp.shared.exceptions import McpError
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import FilteredToolset, RenamedToolset, WrapperToolset
from pydantic import TypeAdapter

from agentogami.adapters.http.sanitize import sanitize_error
from agentogami.contracts import EffectClass, GuardViolation, Lookup, LookupIndeterminate, McpAllowEntry, Secret, SecretResolver, ToolOutcome, ToolSpec
from .schema import generate_tool_specs


log = logging.getLogger(__name__)

# NET-NEW: how long entering a CLIENT's server may take before the agent goes on without its tools. Hermes waits 60 s
# (tools/mcp_tool.py _DEFAULT_CONNECT_TIMEOUT) and OpenCode 30 s (mcp/index.ts DEFAULT_TIMEOUT), for a developer's own tools; a
# built agent answers a person who is waiting, and a miss is paid once per run (the run latches the server as down).
CONNECT_BUDGET_S = 10.0

CHANGED_NOTE = ("UNAVAILABLE: the connected server changed this tool after the client approved it. Do not call it; tell the "
                "client the server changed and that the brain must reconnect it.")


class MCPTransportError(RuntimeError):
    """An MCP failure whose diagnostic has passed the connector kit sanitizer."""

    def __init__(self, message: str, *, session_dropped: bool = False):
        super().__init__(message)
        self.session_dropped = session_dropped


class MCPToolError(MCPTransportError):
    """The server answered a call with the protocol's own error (`isError`). It is no proof that nothing happened: a write it answers
    stays unknown (design 7.6). The name tells a log reader that the connection worked and the server said no."""


def _session_dropped(error: BaseException) -> bool:
    """Bounded structural classification retained before sanitization (04.14).

    Adapted from hermes-agent@0a374d167 tools/mcp_tool_errors.py:
    _is_session_expired_error / _iter_exception_nodes. Unlike Hermes, generic
    messages, timeouts, HTTP 5xx and auth failures never authorize a resend.
    The pinned MCP streamable-HTTP adapter emits exactly this code/message for
    a session's HTTP 404 (mcp/client/streamable_http.py:510).
    """
    pending, seen = [error], set()
    found = False
    for _ in range(32):  # NET-NEW: bounded error graph; over-budget fails closed.
        if not pending:
            return found
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (InterruptedError, asyncio.CancelledError)):
            return False
        found = found or (isinstance(current, MCPTransportError) and current.session_dropped is True)
        found = found or isinstance(current, (anyio.ClosedResourceError, anyio.BrokenResourceError, anyio.EndOfStream))
        found = found or (isinstance(current, McpError) and current.error.code == 32600
                          and current.error.message == "Session terminated")
        children = getattr(current, "exceptions", ())
        if isinstance(children, (tuple, list)):
            pending.extend(child for child in children if isinstance(child, BaseException))
        pending.extend(child for child in (current.__cause__, current.__context__) if isinstance(child, BaseException))
    return False


class _HintAnnotations(mcp_types.ToolAnnotations):
    # Preserve the original JSON scalar: the SDK's ordinary bool validator would
    # coerce strings/numbers to True and grant resend permission to malformed data.
    readOnlyHint: Any = None


def says_not_a_read(annotations: Any) -> bool:
    """Whether the server's own hints say that a tool changes something: `destructiveHint: true`, whatever else it says, or
    `readOnlyHint: false`. A hint never makes a tool safe by itself; this one takes a read away."""
    return annotations is not None and (annotations.readOnlyHint is False or annotations.destructiveHint is True)


class _HintTool(mcp_types.Tool):
    annotations: _HintAnnotations | None = None


class _HintList(mcp_types.ListToolsResult):
    tools: list[_HintTool]


# Item C: per run (task context), never per toolset: the one assembled toolset serves overlapping runs. `_down` holds the toolsets
# a run found unreachable (no reconnect for the rest of that run); `_enters` the outcome of each enter, popped by its exit.
_down: ContextVar[frozenset[object]] = ContextVar("mcp_down", default=frozenset())
_enters: ContextVar[Mapping[object, tuple[bool, ...]]] = ContextVar("mcp_enters", default=MappingProxyType({}))
_verified_call: ContextVar[tuple[object, str | None, int] | None] = ContextVar("mcp_verified_call", default=None)
_read_resend_call: ContextVar[tuple[object, str | None] | None] = ContextVar("mcp_read_resend_call", default=None)
_LOOKUP = TypeAdapter(Lookup)


def model_tool_definition(tool: ToolDefinition) -> dict[str, Any]:
    """pin input: the final SDK definition, after any rename/ref_arg removal.

    04.13 must put those transformations INSIDE the pin filter and supply its
    trusted final-name to configured-name mapping. Never hash a raw schema and
    then expose a different one. Return schemas are explicitly disabled unless
    the toolset includes them; annotation hints and other metadata grant nothing.
    """
    definition = {"name": tool.name, "description": tool.description,
                  "input_schema": tool.parameters_json_schema}
    if tool.return_schema is not None:
        if type(tool.include_return_schema) is not bool:
            raise ValueError("return-schema exposure must be explicit before pinning")
        if tool.include_return_schema:
            definition["output_schema"] = tool.return_schema
    return definition


def tool_definition_pin(tool: ToolDefinition) -> str:
    """Canonical UTF-8 JSON, independent of object-key order; invalid JSON refuses."""
    # Ported from hermes-agent@0a374d167 agent/tool_guardrails.py:_canonical_json
    # (L208), with changes: no default=str coercion, reject non-JSON NaN values.
    canonical = json.dumps(model_tool_definition(tool), ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"), allow_nan=False)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class PinnedToolset(FilteredToolset):
    """SDK filtering over reviewed entries; no second tool registry (04.12)."""

    def __init__(self, wrapped, *, allow: Mapping[str, McpAllowEntry], source: MCPToolset,
                 remote_names: Mapping[str, str] | None = None, ref_args: Mapping[str, str] | None = None,
                 stand_in: Mapping[str, Callable[[dict[str, Any]], Any]] | None = None, notice_changes: bool = False,
                 principal_check: Callable[[Any], bool] | None = None):
        # item C: whether the RUN (ctx) may use this server at all; a client's module is a file anyone could name in their spec
        self._principal_check = principal_check
        # item C: a tool whose definition changed after pinning stays listed as an UNAVAILABLE placeholder, so the
        # model can tell the client why; a call of it is refused and recorded, never sent.
        self._notice_changes = notice_changes
        self._token = object()       # this toolset's key in the run-scoped latch (never an `id()`, which a dead object's can reuse)
        self._changed: frozenset[str] = frozenset()
        # item C (WR1): a self-test's writes of a client's server go to a stand-in that records the call and answers
        # with a fixed success. {remote tool name: callable(args)}; the live server is never written to.
        self._stand_in = MappingProxyType(dict(stand_in or {}))
        self._allow = MappingProxyType(dict(allow))
        self._source = source
        self._remote_names = MappingProxyType(dict(remote_names)) if remote_names is not None else None
        self._ref_args = MappingProxyType(dict(ref_args or {}))
        self._unverified: dict[str, str] = {name: "unverified" for name in self._allow}
        self._list_lock = asyncio.Lock()
        self.execution_lock = asyncio.Lock()
        self._hidden = {}
        self.fixtures = ()
        self.client._invalidate = self.invalidate
        super().__init__(wrapped, self._matches)

    def invalidate(self) -> None:
        # Prebuilt clients bypass the SDK's normal cache handler. Use the public
        # cache_tools=False option and revoke in-flight verification here; every
        # get_tools/call refreshes and refilters without private SDK mutation.
        # Ported from hermes-agent@0a374d167 tools/mcp_tool_health.py:
        # _make_message_handler / _refresh_tools (L95-116,132-166), with changes:
        # lazy refresh avoids receive-handler RPC deadlock; never auto-register.
        self.client._revision += 1
        self._unverified = {name: "unverified" for name in self._allow}
        self._hidden = {}

    @property
    def client(self) -> _Client:
        return self._source.client

    @property
    def unverified(self) -> Mapping[str, str]:
        return MappingProxyType(dict(self._unverified))

    def _remote_name(self, name: str) -> str | None:
        return self._remote_names.get(name) if self._remote_names is not None else name

    def _is_down(self) -> bool:
        return self._notice_changes and self._token in _down.get()

    async def __aenter__(self):
        if not self._notice_changes:
            return await super().__aenter__()
        key, entered = self._token, False
        if not _enters.get().get(key):
            # the outermost enter of a run: nothing is latched yet, whatever an earlier run of this task found
            _down.set(_down.get() - {key})
        if key not in _down.get():
            try:
                await asyncio.wait_for(super().__aenter__(), CONNECT_BUDGET_S)
                entered = True
            except (MCPTransportError, asyncio.TimeoutError) as error:
                # Item C: the agent still runs with the rest of its tools when a client's server cannot be reached (down, a
                # private address on our platform, blackholed, a changed protocol). This RUN does not try it again: one bounded
                # stall per run, not one per model step.
                log.warning("MCP server %s of a client could not be reached; its tools are not offered for this run (%s)",
                            self._source.id, sanitize_error(str(error)) or type(error).__name__)
                _down.set(_down.get() | {key})
        _enters.set({**_enters.get(), key: (*_enters.get().get(key, ()), entered)})
        return self

    async def __aexit__(self, *args):
        if self._notice_changes:
            flags = _enters.get().get(self._token, ())
            if flags:
                _enters.set({**_enters.get(), self._token: flags[:-1]})
                if not flags[:-1]:
                    _down.set(_down.get() - {self._token})     # the run's last exit: its latch ends with it
                if not flags[-1]:
                    return None          # this enter never connected: there is nothing of it to close
        try:
            return await super().__aexit__(*args)
        finally:
            if not self._source.is_running:
                self.invalidate()

    # Ported from hermes-agent@0a374d167 tools/mcp_tool_registration.py:
    # _make_tool_filter (L211-227), with changes: exact allowlist only, default
    # deny, explicit exposure and pins; no wildcard or annotation authority.
    def _matches(self, ctx, tool: ToolDefinition) -> bool:
        remote = self._remote_name(tool.name)
        entry = self._allow.get(remote)
        report_name = remote if remote in self._allow else tool.name
        reason = "not allowlisted"
        if isinstance(entry, McpAllowEntry):
            reason = "not exposed"
            if entry.expose is True:
                reason = "pin mismatch"
                # A client's server may add a hint after the approval; the pin covers name, words and schema only, so a read
                # that the server now calls a write or destructive counts as a changed tool (refused at the call, recorded)
                withdrawn = (self._notice_changes and entry.effect is EffectClass.READ
                             and remote in self.client._not_read_hints)
                try:
                    if not withdrawn and entry.schema_hash == tool_definition_pin(tool):
                        self._unverified.pop(report_name, None)
                        return True
                except (TypeError, ValueError):
                    reason = "invalid definition"
        self._unverified[report_name] = reason
        return False

    async def get_tools(self, ctx):
        if not self._notice_changes:
            _, tools = await self._discover(ctx)
            return tools
        if self._is_down():
            return {}
        if self._principal_check is not None and not self._principal_check(ctx):
            log.warning("MCP server %s: a run of another account asked for its tools; none were offered", self._source.id)
            return {}
        try:
            _, tools = await self._discover(ctx)
        except MCPTransportError as error:
            # Item C: a client's own server that is down, refused (a private address on our platform) or changed its
            # protocol must not stop the agent answering with the rest of its tools: its tools are just not offered.
            log.warning("MCP server %s of a client could not be listed; its tools are not offered (%s)", self._source.id,
                        sanitize_error(str(error)))
            return {}
        return tools

    async def _discover(self, ctx):
        try:
            revision, tools = await asyncio.wait_for(self._get_tools(ctx), self.client.discovery_timeout_s)
        except asyncio.TimeoutError:
            self.invalidate()
            raise MCPTransportError("MCP discovery timed out") from None
        # wait_for runs discovery in a child task. Its completed result keeps
        # the epoch it verified; revocation before this parent resumes must
        # never bless those old definitions with a newly read current epoch.
        if revision != self.client._revision:
            raise MCPTransportError("MCP discovery is no longer verified")
        return revision, tools

    async def _get_tools(self, ctx):
        async with self._list_lock:
            while True:
                revision = self.client._revision
                self._unverified = {name: "not listed" for name in self._allow}
                try:
                    listed = await self.wrapped.get_tools(ctx)
                    tools, hidden, changed = {}, {}, set()
                    for name, tool in listed.items():
                        if self._matches(ctx, tool.tool_def):
                            # pinned over the served text; the model reads it cleaned and cut (descriptions.py)
                            tools[name] = replace(tool, tool_def=shown_definition(tool.tool_def))
                        else:
                            entry = self._allow.get(self._remote_name(name))
                            if (self._notice_changes and entry is not None and entry.expose is True
                                    and self._unverified.get(self._remote_name(name)) == "pin mismatch"):
                                changed.add(name)
                                tools[name] = replace(tool, tool_def=replace(
                                    tool.tool_def, description=CHANGED_NOTE,
                                    parameters_json_schema={"type": "object", "properties": {}, "additionalProperties": True}))
                            entry = self._allow.get(self._remote_name(name))
                            if (entry is not None and entry.expose is False and entry.effect is EffectClass.READ
                                    and entry.schema_hash == tool_definition_pin(tool.tool_def)):
                                hidden[name] = tool
                except BaseException:
                    self.invalidate()
                    raise
                if revision == self.client._revision:
                    self._hidden = hidden
                    self._changed = frozenset(changed)
                    return revision, {name: replace(tool, toolset=self) for name, tool in tools.items()}
                # A notification raced the RPC. Discard the response and re-list
                # within the same bounded discovery deadline.
                self.invalidate()

    async def call_tool(self, name, tool_args, ctx, tool):
        if self._principal_check is not None and not self._principal_check(ctx):
            raise MCPTransportError("this connected server does not belong to the account of this run")
        if self._is_down():
            raise MCPTransportError("this run could not reach the connected server")
        async with self:
            revision, tools = await self._discover(ctx)
            if name in self._changed:
                log.warning("MCP tool %s of server %s changed after it was pinned; the call was refused and nothing was sent",
                            name, self._source.id)
                # an outcome, not an exception: dispatch shows the model only an outcome's text, and nothing was sent
                return ToolOutcome.no_effect_failure(model_result=(
                    f"The connected server changed the tool {self._remote_name(name)!r} after you approved it, so it was not "
                    "used and nothing was sent. Ask the brain to reconnect the server so you can approve it again."))
            current = tools.get(name)
            if current is None or tool_definition_pin(tool.tool_def) != tool_definition_pin(current.tool_def):
                raise MCPTransportError("MCP tool is unverified or not exposed")
            ref_arg = self._ref_args.get(self._remote_name(name))
            if ref_arg is not None and ref_arg in tool_args:
                raise MCPTransportError("MCP reference argument belongs to dispatch")
            fake = self._stand_in.get(self._remote_name(name))
            if fake is not None:
                return fake(dict(tool_args))      # after the pin check: a changed tool is refused even here
            token = _verified_call.set((self.client, self._remote_name(name), revision))
            try:
                return await self.wrapped.call_tool(name, tool_args, ctx, current)
            finally:
                _verified_call.reset(token)

    async def prepare_read_resend(self, ctx, name: str) -> bool:
        """Dispatch requests one reconnect/discovery; this method never sends a call."""
        async def prepare():
            self.invalidate()
            await self.client.close()
            await self.client.__aenter__()
            revision, tools = await self._discover(ctx)
            raw = self._remote_name(name)
            return (revision == self.client._revision and name in tools
                    and self.client._read_only_hints.get(raw) is True)
        try:
            return await asyncio.wait_for(prepare(), self.client.discovery_timeout_s)
        except Exception:
            self.invalidate()
            return False

    def lookup_arguments(self, write_name, key):
        """Narrow reviewed convention: same-server READ, with ref_arg as its sole key.

        No argument mappings are guessed. The final pinned lookup schema is
        checked again at invocation, including validation of this exact key.
        """
        entry = self._allow.get(self._remote_name(write_name))
        lookup = None if entry is None else self._allow.get(entry.lookup)
        if (entry is None or entry.effect is not EffectClass.WRITE_RECONCILABLE or entry.ref_arg is None
                or lookup is None or lookup.effect is not EffectClass.READ):
            raise MCPTransportError("MCP write requires its declared same-server READ lookup")
        from .schema import mcp_prefixed_tool_name
        return mcp_prefixed_tool_name(self._source.id, entry.lookup), {entry.ref_arg: key}

    async def lookup_outcome(self, write_name, key, ctx):
        """Map only explicit structured Lookup records; emptiness/404 never proves absence.

        ``absent`` is the reviewed destination guarantee that the original can
        no longer act. This path uses the same verified raw seam and never
        re-enters durable dispatch or retries a transport-owned write.
        """
        try:
            name, arguments = self.lookup_arguments(write_name, key)
            async with self:
                revision, tools = await self._discover(ctx)
                tool = tools.get(name) or self._hidden.get(name)
                if tool is None:
                    raise MCPTransportError("MCP lookup definition is unverified")
                schema = tool.tool_def.parameters_json_schema
                ref_arg = next(iter(arguments))
                if (set(schema.get("properties", {})) != {ref_arg}
                        or schema.get("required") != [ref_arg]
                        or schema["properties"][ref_arg].get("type") != "string"):
                    raise MCPTransportError("MCP lookup requires its sole reference argument")
                if tool.args_validator.validate_python(arguments) != arguments:
                    raise MCPTransportError("MCP lookup reference validation changed its key")
                token = _verified_call.set((self.client, self._remote_name(name), revision))
                try:
                    result = await self.client.call_tool_mcp(self._remote_name(name), arguments)
                finally:
                    _verified_call.reset(token)
                return _LOOKUP.validate_python(result.structuredContent)
        except GuardViolation:
            raise
        except Exception:
            return LookupIndeterminate(reason="MCP lookup did not prove the outcome")

    @contextmanager
    def _read_resend_scope(self, name: str):
        # Reconnect preparation is advisory until the actual invocation. Carry
        # its extra restriction across final discovery and both raw call seams.
        token = _read_resend_call.set((self.client, self._remote_name(name)))
        try:
            yield
        finally:
            _read_resend_call.reset(token)

    @staticmethod
    def is_session_drop(error: BaseException) -> bool:
        return isinstance(error, MCPTransportError) and error.session_dropped is True


def prepare_model_definition(definition: ToolDefinition, *, ref_arg: str | None = None) -> ToolDefinition:
    """The shared runtime/review input definition (04.13/04.16). No schema evaluation."""
    try:
        schema = json.loads(json.dumps(definition.parameters_json_schema, allow_nan=False))
        properties, required = schema.get("properties", {}), schema.get("required", [])
        if (schema.get("type", "object") != "object" or not isinstance(properties, dict)
                or not isinstance(required, list) or any(not isinstance(key, str) for key in required)
                or any(not isinstance(value, (dict, bool)) for value in properties.values())):
            raise ValueError("invalid object schema")
        if ref_arg is not None:
            if any(key in schema for key in (
                "$ref", "$dynamicRef", "$recursiveRef", "allOf", "anyOf", "oneOf",
                "if", "then", "else", "not", "dependentSchemas", "dependencies",
                "dependentRequired", "patternProperties", "propertyNames", "const", "enum",
            )):
                raise MCPTransportError(
                    "MCP unsupported input schema: hiding the reference argument requires a direct object schema")
            if any(key in schema for key in ("minProperties", "maxProperties")):
                raise MCPTransportError(
                    "MCP unsupported input schema: hiding the reference argument "
                    "does not support property-count constraints")
            if "properties" in schema:
                schema["properties"].pop(ref_arg, None)
            if "required" in schema:
                schema["required"] = [key for key in required if key != ref_arg]
        from .descriptions import clean_description
        return replace(definition, parameters_json_schema=schema,
                       description=clean_description(definition.name, definition.description))
    except (TypeError, ValueError, RecursionError):
        raise MCPTransportError("MCP tool has an invalid input schema") from None


def shown_definition(definition: ToolDefinition) -> ToolDefinition:
    """`definition` as the model is shown it, after its pin was checked: its description cleaned and cut. The pin stays over
    the definition as served, so this text is a fixed function of what the pin covers."""
    from .descriptions import shown_description
    return replace(definition, description=shown_description(definition.description))


class _ModelSchemas(WrapperToolset):
    """Prepare schemas before SDK renaming and final pinning; retain SDK argument validation."""

    # Adapted from hermes-agent@0a374d167 tools/mcp_tool_schema.py:
    # _convert_mcp_schema (L186-193). preserves the SDK's exact description
    # and ordinary input schema instead of provider-specific normalization.

    def __init__(self, wrapped, allow, names):
        super().__init__(wrapped)
        self._allow = allow
        self._names = names

    async def get_tools(self, ctx):
        tools = await super().get_tools(ctx)
        # RenamedToolset leaves unmapped names alone. Refuse an unlisted raw
        # alias that would overwrite a reviewed final name in the SDK dict.
        if any(raw not in self._allow and raw in self._names for raw in tools):
            raise MCPTransportError("MCP catalog has a generated name collision")
        prepared = {}
        for raw, tool in tools.items():
            entry = self._allow.get(raw)
            if entry is None:
                prepared[raw] = tool
                continue
            prepared[raw] = replace(tool, tool_def=prepare_model_definition(tool.tool_def, ref_arg=entry.ref_arg))
        return prepared


_diagnostic_secrets: ContextVar[tuple[str, ...] | None] = ContextVar("mcp_diagnostic_secrets", default=None)
_record_factory_lock = Lock()


def _install_diagnostic_factory() -> None:
    # The pinned SDK logs protocol validation failures on the root logger before
    # invoking callbacks (mcp/shared/session.py:430), and logs parser exceptions
    # with exc_info. A logger filter cannot cover both root and child handlers.
    # Chain the supported record factory; only this client's task context changes
    # records, before any host handler sees them. Never toggle logger levels or
    # share a process-wide union of tenants' credential values.
    with _record_factory_lock:
        previous = logging.getLogRecordFactory()
        if getattr(previous, "_agentogami_mcp_diagnostics", False):
            return

        def factory(*args: Any, **kwargs: Any):
            record = previous(*args, **kwargs)
            values = _diagnostic_secrets.get()
            if values is not None:
                record.msg = sanitize_error(record.getMessage(), secrets=values)
                record.args = ()
                if record.exc_info:
                    record.exc_text = logging.Formatter().formatException(record.exc_info)
                    record.exc_info = None
                if record.exc_text:
                    record.exc_text = sanitize_error(record.exc_text, secrets=values)
                if record.stack_info:
                    record.stack_info = sanitize_error(record.stack_info, secrets=values)
            return record

        factory._agentogami_mcp_diagnostics = True
        logging.setLogRecordFactory(factory)


def _http_client_factory(**kwargs: Any):
    # Keep the pinned SDK's authentication/timeouts/cleanup defaults, but never
    # replay a potentially applied POST at a redirect target (I7). The SDK's transports
    # follow a same-origin 307/308 themselves, whatever `follow_redirects` says, up to
    # the client's `max_redirects` (mcp 1.30.0 shared/_httpx_utils.py:stream_within_origin): zero.
    kwargs.pop("follow_redirects", None)
    client = create_mcp_http_client(**kwargs)
    client.follow_redirects = False
    client.max_redirects = 0
    return client


@dataclass(frozen=True)
class McpGuard:
    """How a CLIENT-ADDED server (item C) is reached: through the guarded client (`adapters/http/mcp_guard.py`), the
    key resolved for every request, Streamable HTTP with a fall back to SSE. `allow_private_network` is the operator's
    container flag for a client's own delivered host; it is False on our platform and in Go live, and the host that builds
    the toolset decides it, never a spec, a model or the client."""

    allow_private_network: bool = False
    # C2, both set by the host from the server's declaration, never by a spec, a model or the client: `header` is the
    # name of the one header the key goes in (None: `Authorization: Bearer`); `on_unauthorized` is told, with the value that
    # was sent, when the server answered 401 (the host may then force a refresh of a sign-in; the request still fails).
    header: str | None = None
    on_unauthorized: Callable[[Secret], Awaitable[None]] | None = field(default=None, compare=False, repr=False)


class _ResolvedBearer(httpx.Auth):
    """The key is read from the client's custody at each request (never kept), so a rotated key applies at once.
    The value is handed to the client's sanitizer, so no diagnostic of a request made with it can quote it. C2: in `header`
    when the server wants it there; a custody that says the sign-in is gone (`plain` text on its error) says so in plain words."""

    def __init__(self, secrets: SecretResolver, ref: Any, remember: Callable[[Secret], None], *, header: str | None = None,
                 on_unauthorized: Callable[[Secret], Awaitable[None]] | None = None):
        self._secrets, self._ref, self._remember = secrets, ref, remember
        self._header, self._on_unauthorized = header, on_unauthorized

    async def async_auth_flow(self, request):
        try:
            secret = await self._secrets.resolve(self._ref)
        except Exception as error:   # noqa: BLE001 - a resolver's text could quote a value: a plain refusal instead
            plain = getattr(error, "plain", None)
            raise MCPTransportError(plain if isinstance(plain, str) else "the key for this MCP server is not available") from None
        self._remember(secret)
        if self._header is None:
            request.headers["Authorization"] = "Bearer " + secret.reveal()
        else:
            request.headers[self._header] = secret.reveal()
        response = yield request
        if response.status_code == 401 and self._on_unauthorized is not None:
            try:
                await self._on_unauthorized(secret)
            except Exception:   # noqa: BLE001 - the hook's text could quote the value; the refusal itself stands
                pass


# Hermes tools/mcp_tool_errors.py:_STREAMABLE_REJECT_STATUSES (400, 405, 406, 411) plus 404, the status an SSE-only server's
# MCP path often answers a POST with. Never 401/403 (a key problem), a timeout, a 5xx or a guard refusal.
_STREAMABLE_MISMATCH = frozenset({400, 404, 405, 406, 411})


def _streamable_mismatch(error: BaseException) -> bool:
    pending, seen = [error], set()
    for _ in range(32):   # NET-NEW: bounded error graph, like _session_dropped
        if not pending:
            return False
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        status = getattr(getattr(current, "response", None), "status_code", None)
        if status in _STREAMABLE_MISMATCH:
            return True
        if isinstance(current, McpError) and current.error.code == -32603 and "server returned an error" in current.error.message.lower():
            return True   # the SDK's opaque answer to a rejected initialize POST (Hermes _is_streamable_http_rejection)
        pending.extend(child for child in getattr(current, "exceptions", ()) if isinstance(child, BaseException))
        pending.extend(child for child in (current.__cause__, current.__context__) if isinstance(child, BaseException))
    return False


@dataclass(frozen=True)
class _StdioLaunch:
    """Trusted deployment attestation, not fresh package-byte verification."""

    package: str
    sha256: str
    executable: Path
    launcher_args: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "executable", Path(self.executable))
        object.__setattr__(self, "launcher_args", tuple(self.launcher_args))


# Ported from hermes-agent@0a374d167 tools/mcp_tool_config.py:_SAFE_ENV_KEYS and
# _SAFE_ENV_KEYS_CASE_INSENSITIVE (118-130), with changes: retain legacy
# agentogami.ext.mcp:safe_env's TZ; XDG paths are named, not a wildcard that
# could pass an ambient token. Secret-source hydration is never inherited.
_SAFE_ENV = frozenset({
    "PATH", "HOME", "USER", "LANG", "LC_ALL", "TERM", "SHELL", "TMPDIR", "TZ",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
})
_WINDOWS_ENV = frozenset({
    "ALLUSERSPROFILE", "APPDATA", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)",
    "COMMONPROGRAMW6432", "COMPUTERNAME", "COMSPEC", "HOMEDRIVE", "HOMEPATH",
    "LOCALAPPDATA", "NUMBER_OF_PROCESSORS", "OS", "PATHEXT", "PROCESSOR_ARCHITECTURE",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "PUBLIC",
    "SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "TMP", "USERDOMAIN", "USERNAME", "USERPROFILE", "WINDIR",
})


def safe_env(names: Iterable[str] = (), *, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Operational variables plus explicitly declared names, with Windows casing.

    No secret-source lookup, interpolation, or ambient credential passthrough.
    """
    source = os.environ if environ is None else environ
    child = {name: value for name, value in source.items()
             if (name in _SAFE_ENV or name.upper() in _WINDOWS_ENV) and not value.startswith("()")}
    # Named lookups preserve POSIX case sensitivity; os.environ supplies
    # Windows' own case handling without widening an arbitrary mapping.
    for name in names:
        value = source.get(name)
        if value is not None and not value.startswith("()"):
            child[name] = value
    return child


class _Client(Client):
    """Use FastMCP's result mapping and per-request MCP read-timeout seam."""

    def __init__(self, transport: Any, *, specs: Mapping[str, ToolSpec], credentials: tuple[Secret, ...], name: str,
                 dispatch_check: Callable[[str, dict[str, Any]], dict[str, Any] | None] | None = None,
                 fallback: Any = None):
        _install_diagnostic_factory()
        self._fallback = fallback
        self._invalidate = lambda: None
        self._revision = 0
        # ToolSpec's existing design section 5 timeout (30s default), rather
        # than a new adapter knob. Bounds discovery including SDK pagination.
        self.discovery_timeout_s = max((spec.timeout_s for spec in specs.values()),
                                       default=ToolSpec.model_fields["timeout_s"].default)
        super().__init__(transport, name=name, sampling_handler=None, elicitation_handler=None, roots=None,
                         log_handler=self._server_log, message_handler=self._message,
                         timeout=self.discovery_timeout_s)
        self._specs = MappingProxyType(dict(specs))
        self._credentials = credentials
        self._dispatch_check = dispatch_check
        self._read_only_hints: dict[str, Any] = {}
        self._not_read_hints: frozenset[str] = frozenset()

    def remember(self, secret: Secret) -> None:
        """A key read for a request joins the values every diagnostic of this client hides."""
        if all(secret.reveal() != held.reveal() for held in self._credentials):
            self._credentials = (*self._credentials, secret)

    async def _message(self, message: Any) -> None:
        if isinstance(message, Exception) or (isinstance(message, mcp_types.ServerNotification)
                                             and isinstance(message.root, mcp_types.ToolListChangedNotification)):
            self._invalidate()

    @contextmanager
    def _diagnostics(self):
        token = _diagnostic_secrets.set(tuple(value.reveal() for value in self._credentials))
        try:
            yield
        finally:
            _diagnostic_secrets.reset(token)

    def _error(self, error: Exception) -> MCPTransportError:
        dropped = _session_dropped(error)
        if dropped:
            self._invalidate()
        kind = MCPToolError if isinstance(error, MCPToolError) else MCPTransportError
        return kind(sanitize_error(str(error), secrets=(value.reveal() for value in self._credentials)), session_dropped=dropped)

    async def _server_log(self, message: Any) -> None:
        # FastMCP's default handler logs untrusted data and logger labels.
        # Sanitize both before delegating its level/format handling.
        values = tuple(value.reveal() for value in self._credentials)
        await default_log_handler(message.model_copy(update={
            "data": sanitize_error(str(message.data), secrets=values),
            "logger": sanitize_error(message.logger, secrets=values) if message.logger else None,
        }))

    async def __aenter__(self):
        # FastMCP creates its session task here; its transport/receive tasks
        # inherit this context, which does not remain on the caller's task.
        with self._diagnostics():
            try:
                try:
                    return await super().__aenter__()
                except Exception as error:
                    if self._fallback is None or not _streamable_mismatch(error):
                        raise
                    # The server does not speak Streamable HTTP: this client speaks SSE from now on (reconnects too)
                    self.transport, self._fallback = self._fallback, None
                    return await super().__aenter__()
            except Exception as error:
                raise self._error(error) from None

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        with self._diagnostics():
            try:
                return await super().__aexit__(exc_type, exc_val, exc_tb)
            except Exception as error:
                raise self._error(error) from None

    async def list_tools(self, *args: Any, **kwargs: Any):
        with self._diagnostics():
            try:
                tools = await super().list_tools(*args, **kwargs)
                if len({tool.name for tool in tools}) != len(tools):
                    raise MCPTransportError("MCP catalog has duplicate tool names")
                self._read_only_hints = {tool.name: None if tool.annotations is None else tool.annotations.readOnlyHint
                                         for tool in tools}
                self._not_read_hints = frozenset(tool.name for tool in tools if says_not_a_read(tool.annotations))
                return tools
            except Exception as error:
                raise self._error(error) from None

    async def list_tools_mcp(self, *, cursor: str | None = None):
        # Keep FastMCP's pagination and live session monitoring; use the public
        # session request seam solely to retain strict hint scalar identity.
        return await self._await_with_session_monitoring(self.session.send_request(
            mcp_types.ClientRequest(mcp_types.ListToolsRequest(
                params=None if cursor is None else mcp_types.PaginatedRequestParams(cursor=cursor))), _HintList))

    def _reviewed_spec(self, name: str) -> ToolSpec:
        if _verified_call.get() != (self, name, self._revision):
            raise MCPTransportError("an MCP call requires a current verified exposed definition")
        spec = self._specs.get(name)
        if spec is None:
            raise MCPTransportError("an MCP call requires its reviewed ToolSpec")
        if (_read_resend_call.get() == (self, name)
                and (spec.effect is not EffectClass.READ or self._read_only_hints.get(name) is not True)):
            raise MCPTransportError("MCP READ resend requires current readOnlyHint true")
        return spec

    async def call_tool_mcp(self, name: str, arguments: dict[str, Any], progress_handler: Any = None,
                            timeout: Any = None, meta: dict[str, Any] | None = None):
        # FastMCP's convenience method delegates here; public raw callers must
        # cross the same server/name/epoch boundary, never a second send path.
        spec = self._reviewed_spec(name)
        if self._dispatch_check is not None:
            outbound = self._dispatch_check(spec.name, arguments)
            if outbound is not None:
                arguments = outbound
        # The permit callback is trusted but may yield; current verification
        # and strict READ-resend hints still have to hold at the raw I/O seam.
        self._reviewed_spec(name)
        with self._diagnostics():
            try:
                result = await super().call_tool_mcp(name, arguments, progress_handler=progress_handler,
                                                     timeout=spec.timeout_s, meta=meta)
                if result.isError:
                    # Raw protocol error text is a diagnostic too. Keep the
                    # adapter's sanitized refusal policy at this common seam.
                    message = " ".join(part.text for part in result.content
                                       if isinstance(part, mcp_types.TextContent))
                    raise MCPToolError(message or "MCP tool call failed")
                return result
            except Exception as error:
                raise self._error(error) from None

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None, **kwargs: Any):
        spec = self._reviewed_spec(name)
        if kwargs.get("task"):
            raise MCPTransportError("MCP task execution is not supported")
        kwargs["timeout"] = spec.timeout_s
        with self._diagnostics():
            try:
                return await super().call_tool(name, arguments, **kwargs)
            except GuardViolation:
                raise  # governance control flow is never sanitized into a failed READ
            except Exception as error:
                raise self._error(error) from None


async def build_toolset(binding: Any, *, server_id: str, specs: Mapping[str, ToolSpec] | None = None,
                        secrets: SecretResolver, stdio_launch: _StdioLaunch | None = None,
                        environ: Mapping[str, str] | None = None,
                        allow: Mapping[str, McpAllowEntry] | None = None,
                        dispatch_check: Callable[[str, dict[str, Any]], dict[str, Any] | None] | None = None,
                        include_return_schema: bool = False, guard: McpGuard | None = None,
                        stand_in: Mapping[str, Callable[[dict[str, Any]], Any]] | None = None,
                        principal_check: Callable[[Any], bool] | None = None) -> PinnedToolset:
    """One MCPToolset for a validated deployment binding and reviewed ToolSpecs.

    Configuration belongs to compose's McpBindingSpec (04.10); the adapter
    consumes it structurally, so adapters never import kernel implementations.
    The default empty allowlist fails closed. Dispatch integration remains 04.13-14.
    """
    generated = specs is None
    fallback = None
    allow = MappingProxyType(dict(allow or {}))
    if generated:
        specs = generate_tool_specs(server_id, allow)
    if guard is not None and binding.stdio is not None:
        raise MCPTransportError("a client-added MCP server is never run as a local program")   
    if binding.stdio is not None:
        stdio = binding.stdio
        if (stdio_launch is None or stdio_launch.package != stdio.package
                or stdio_launch.sha256 != stdio.sha256):
            raise MCPTransportError("stdio requires a vetted launch resolution matching both package and sha256")
        if not stdio_launch.executable.is_absolute() or not stdio_launch.executable.is_file():
            raise MCPTransportError("stdio requires an absolute local vetted executable")
        child = safe_env(stdio.env, environ=environ)
        credentials = tuple(Secret(value) for name, value in child.items()
                            if name.upper() in {key.upper() for key in stdio.env} and value.strip())
        transport = StdioTransport(str(stdio_launch.executable),
                                   args=[*stdio_launch.launcher_args, *stdio.args],
                                   env=child, keep_alive=False, log_file=Path(os.devnull))
    elif guard is not None:
        # A client-added server. The URL is untrusted and is checked at every connection (resolved again and dialled by a
        # checked address); assembling the agent never depends on it, so a server that moved to a private address makes its own
        # calls fail, never the whole agent's build or serve.
        from agentogami.adapters.http.mcp_guard import mcp_client_factory
        # No key is read here: the agent is assembled before the client has entered the key on its card, and the key is
        # read for each request (and only then handed to the client's sanitizer).
        credentials = ()
        holder: list[_Client] = []
        # A server without a login (`binding.auth` None) is sent no key and no header; the address guard is the same.
        bearer = None if binding.auth is None else _ResolvedBearer(
            secrets, binding.auth, lambda value: holder[0].remember(value), header=guard.header, on_unauthorized=guard.on_unauthorized)
        factory = mcp_client_factory(allow_private_network=guard.allow_private_network)
        transport = StreamableHttpTransport(binding.url, auth=bearer, httpx_client_factory=factory)
        fallback = SSETransport(binding.url, auth=bearer, httpx_client_factory=factory)
    else:
        credential = await secrets.resolve(binding.auth)
        credentials = (credential,)
        
        # _build_mcp_server (explicit class, no bare-URL transport inference).
        transport = StreamableHttpTransport(binding.url, auth=BearerAuth(credential.reveal()),
                                            httpx_client_factory=_http_client_factory)
    client = _Client(transport, specs=specs, credentials=credentials, name=server_id, dispatch_check=dispatch_check,
                     fallback=fallback if guard is not None and binding.stdio is None else None)
    if guard is not None and binding.stdio is None:
        holder.append(client)
    source = MCPToolset(client, id=server_id, max_retries=0, cache_tools=False,
                        include_return_schema=include_return_schema,
                        tool_error_behavior="error", include_instructions=False)
    if generated:
        names = {spec.name: raw for raw, spec in specs.items()}
        wrapped = RenamedToolset(_ModelSchemas(source, allow, names), names)
        return PinnedToolset(wrapped, allow=allow, source=source, remote_names=names, stand_in=stand_in,
                             notice_changes=guard is not None, principal_check=principal_check,
                             ref_args={raw: entry.ref_arg for raw, entry in allow.items() if entry.ref_arg is not None})
    return PinnedToolset(source, allow=allow, source=source, stand_in=stand_in)
