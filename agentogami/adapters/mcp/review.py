"""Proposal-only MCP discovery (04.16; design 10.5)."""

from __future__ import annotations

import asyncio
import json

from pydantic_ai.tools import ToolDefinition

from agentogami.connections import served_pin
from agentogami.contracts import ToolSpec
from . import MCPTransportError, build_toolset, model_tool_definition, prepare_model_definition, shown_definition, tool_definition_pin
from .schema import mcp_prefixed_tool_name


def unverified(diagnostic):
    return {"status": "unverified", "diagnostic": diagnostic, "changes": {}, "proposed_allowlist_patch": {}}


# NET-NEW review work bounds: at most 1 MB of inspected strings, 10,000 JSON
# nodes and 32 nesting/decoding steps. Refuse larger metadata rather than emit
# an incompletely inspected proposal; these are backstops, not deployment knobs.
_METADATA_CHARS = 1_000_000
_METADATA_NODES = 10_000
_METADATA_DEPTH = 32


def _check_credentials(metadata, credentials):
    """Inspect JSON leaves/keys and JSON text without rewriting pinned definitions."""
    # Like events.redact_payload, inspect keys as well as string values. Keep
    # credential matches client-local and literal, as the existing MCP sanitizer
    # does; decoded JSON is inspection-only and never replaces the definition.
    literals = tuple((value, json.dumps(value)[1:-1]) for value in credentials)
    pending = [(metadata, 0)]
    remaining_chars, remaining_nodes = _METADATA_CHARS, _METADATA_NODES
    while pending:
        value, depth = pending.pop()
        remaining_nodes -= 1
        if remaining_nodes < 0 or depth > _METADATA_DEPTH:
            raise MCPTransportError("MCP catalog metadata exceeds review bounds")
        if isinstance(value, str):
            remaining_chars -= len(value)
            if remaining_chars < 0:
                raise MCPTransportError("MCP catalog metadata exceeds review bounds")
            if any(raw in value or escaped in value for raw, escaped in literals):
                raise MCPTransportError("MCP catalog contains credential-valued metadata")
            candidate = value.strip()
            if candidate[:1] in ('{', '[', '"'):
                try:
                    decoded = json.loads(candidate)
                except json.JSONDecodeError:
                    continue  # Ordinary prose is still covered by literal checks.
                except RecursionError:
                    raise MCPTransportError("MCP catalog metadata exceeds review bounds") from None
                pending.append((decoded, depth + 1))
        elif isinstance(value, dict):
            if 2 * len(value) + len(pending) > remaining_nodes:
                raise MCPTransportError("MCP catalog metadata exceeds review bounds")
            for key, item in value.items():
                pending.extend(((key, depth + 1), (item, depth + 1)))
        elif isinstance(value, (list, tuple)):
            if len(value) + len(pending) > remaining_nodes:
                raise MCPTransportError("MCP catalog metadata exceeds review bounds")
            pending.extend((item, depth + 1) for item in value)


async def propose_pins(binding, *, server_id, allow, secrets, include_return_schema=False, **transport_options):
    """Temporarily connect/list/close via the governed adapter; never authorize or call a tool."""
    # Adapted from hermes-agent@0a374d167 hermes_cli/mcp_config.py:
    # _probe_single_server (L414-520), cmd_mcp_test (L803-847): bounded temporary
    # discovery and guaranteed cleanup, but no process-global loop/registration,
    # environment interpolation, resource/prompt probes or credential display.
    default = ToolSpec.model_fields["timeout_s"].default
    timeout = max((entry.timeout_s or default for entry in allow.values()), default=default)

    class ReviewSecrets:
        async def resolve(self, ref):
            try:
                return await secrets.resolve(ref)
            except Exception as error:
                # The resolver may raise any type, including our adapter error
                # type. Its text is not sanitized transport output yet. C2: a fixed `plain` sentence of the
                # custody (a sign-in that is gone) is not output of anything: it passes on, so the card can say so.
                refusal = RuntimeError("MCP secret resolution failed")
                plain = getattr(error, "plain", None)
                if isinstance(plain, str):
                    refusal.plain = plain
                raise refusal from None

    async def probe():
        toolset = await build_toolset(binding, server_id=server_id, allow=allow, secrets=ReviewSecrets(),
                                     include_return_schema=include_return_schema, **transport_options)
        async with toolset:
            revision = toolset.client._revision
            catalog = await toolset._source.list_tools()
            changes = {kind: [] for kind in ("new", "changed", "removed", "unchanged")}
            patch, definitions, names, seen = {}, {}, set(), set()
            configured_names = {mcp_prefixed_tool_name(server_id, raw) for raw in allow}
            with toolset.client._diagnostics():
                for raw in sorted(catalog, key=lambda tool: tool.name):
                    name = mcp_prefixed_tool_name(server_id, raw.name)
                    if name in names or (raw.name not in allow and raw.name in configured_names):
                        raise MCPTransportError("MCP catalog has a generated name collision")
                    names.add(name)
                    seen.add(raw.name)
                    entry = allow.get(raw.name)
                    definition = prepare_model_definition(ToolDefinition(
                        name=name, description=raw.description, parameters_json_schema=raw.inputSchema,
                        return_schema=raw.outputSchema or None, include_return_schema=include_return_schema),
                        ref_arg=None if entry is None else entry.ref_arg)
                    pin = tool_definition_pin(definition)
                    kind = "new" if entry is None else "unchanged" if pin == entry.schema_hash else "changed"
                    changes[kind].append(raw.name)
                    if kind in ("new", "changed"):
                        definitions[raw.name] = model_tool_definition(shown_definition(definition))   # as the model reads it
                    if kind == "new":
                        patch[raw.name] = {"schema": pin, "effect": None, "scopes": None,
                                           "approval": None, "expose": False}
                    elif kind == "changed":
                        patch[raw.name] = {**entry.model_dump(mode="json", by_alias=True, exclude_unset=True), "schema": pin}
                for raw in sorted(set(allow) - seen):
                    changes["removed"].append(raw)
                    patch[raw] = None
                # The server's own word on each tool, kept strictly: only the boolean true counts as read-only
                hints = {raw.name: raw.annotations is not None and raw.annotations.readOnlyHint is True for raw in catalog}
                # And its own word that a tool is not a read, as strictly: nobody may name such a tool as one
                denied = {raw.name: raw.annotations is not None and (raw.annotations.readOnlyHint is False
                                                                     or raw.annotations.destructiveHint is True)
                          and not hints[raw.name] for raw in catalog}
                # Each tool exactly as served (name, description before cleaning, input schema): what a ready connection's
                # reviewed digest is compared with (agentogami/connections.py)
                served = {raw.name: served_pin(raw.name, raw.description, raw.inputSchema) for raw in catalog}
                result = {"status": "reviewed", "changes": changes, "definitions": definitions, "read_only": hints,
                          "not_read": denied,
                          "served": served, "proposed_allowlist_patch": patch}
                _check_credentials(result, (value.reveal() for value in toolset.client._credentials))
            if revision != toolset.client._revision:
                raise MCPTransportError("MCP catalog changed during pin review; retry discovery")
        return result

    try:
        return await asyncio.wait_for(probe(), timeout)
    except asyncio.TimeoutError:
        return unverified("MCP pin review timed out")
    except MCPTransportError as error:
        return unverified(str(error))
    except Exception as error:
        # Secret resolution/custom deployment bugs may quote credentials before
        # an adapter client exists. Keep only the type, never arbitrary text.
        return unverified(f"MCP pin review failed ({type(error).__name__})")
