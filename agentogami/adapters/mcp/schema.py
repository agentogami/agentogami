"""MCP declarations from reviewed configuration (04.13; design 10.5).

Remote annotations never supply authority. Runtime MCP activation remains 04.14.
"""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
import logging
import re
from string import Formatter

from pydantic import BaseModel, ConfigDict, model_validator

from agentogami.contracts import ApprovalAlways, ApprovalNever, ApprovalWhen, EffectClass, McpAllowEntry, ToolSpec

logger = logging.getLogger(__name__)


# Ported from hermes-agent@0a374d167 tools/mcp_tool_schema.py:
# sanitize_mcp_name_component (L147), mcp_prefixed_tool_name (L172), verbatim.
def sanitize_mcp_name_component(value: str) -> str:
    """Replace every char outside ``[A-Za-z0-9_]`` with ``_`` (hyphens included, the
    historical behavior) so generated names pass provider validation."""
    return re.sub(r"[^A-Za-z0-9_]", "_", str(value or ""))


MCP_TOOL_NAME_PREFIX = "mcp__"
_MCP_TOOL_NAME_MAX_LENGTH = 64
_MCP_TOOL_NAME_HASH_LENGTH = 8
_clamped_names_warned: set[str] = set()


def mcp_prefixed_tool_name(server_name: str, tool_name: str) -> str:
    """Registry/wire name: ``mcp__<sanitizedServer>__<sanitizedTool>``, clamped to 64 chars with a
    stable hash suffix when the natural name is longer."""
    full_name = f"{MCP_TOOL_NAME_PREFIX}{sanitize_mcp_name_component(server_name)}__{sanitize_mcp_name_component(tool_name)}"
    if len(full_name) <= _MCP_TOOL_NAME_MAX_LENGTH:
        return full_name
    suffix = "_" + hashlib.sha256(full_name.encode("utf-8")).hexdigest()[:_MCP_TOOL_NAME_HASH_LENGTH]
    if full_name not in _clamped_names_warned:  # recomputed on every health refresh; warn once
        _clamped_names_warned.add(full_name)
        logger.warning("MCP tool name %r (%d chars) exceeds the %d-char provider limit; shortened to a "
                       "deterministic hash-suffixed name", full_name, len(full_name), _MCP_TOOL_NAME_MAX_LENGTH)
    return full_name[:_MCP_TOOL_NAME_MAX_LENGTH - len(suffix)] + suffix


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="allow", hide_input_in_errors=True)


def _arguments(entry: McpAllowEntry) -> type[BaseModel]:
    fields = []
    for _, field, spec, conversion in Formatter().parse(entry.resource or ""):
        if field is None:
            continue
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", field) or spec or conversion is not None:
            raise ValueError("MCP resource template needs plain argument fields")
        if field == entry.ref_arg:
            raise ValueError("MCP resource template cannot use the hidden reference argument")
        if field not in fields:
            fields.append(field)

    class Arguments(_Arguments):
        model_config = ConfigDict(json_schema_extra={
            "properties": {field: {} for field in fields}, "required": fields,
        })

        @model_validator(mode="before")
        @classmethod
        def reviewed_arguments(cls, value):
            if isinstance(value, Mapping):
                if entry.ref_arg is not None and entry.ref_arg in value:
                    raise ValueError("MCP reference argument belongs to dispatch")
                if any(field not in value for field in fields):
                    raise ValueError("MCP resource argument is required")
            return value

    return Arguments


def _resolver(template: str | None):
    if template is None:
        return None

    def resolve(args, ctx):
        return template.format_map(args.model_dump(mode="json"))

    return resolve


def _describe(server: str, tool: str):
    """The client's card for one call of a connected server's write, in plain words: what is asked, of whom, with which values."""
    def describe(args) -> str:
        values = {key: item for key, item in args.model_dump(mode="json").items() if item is not None}
        sent = "; ".join(f"{key} = {json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)[:200]}"
                         for key, item in sorted(values.items())) or "no values"
        return f'Ask {server} to run "{tool}", with {sent}. This may change data in your system.'[:2000]
    return describe


def _every_call():
    from agentogami.connector_recipes import every_call
    return every_call


def generate_tool_specs(server_id: str, allow: Mapping[str, McpAllowEntry], *, ask_every_call: bool = False) -> dict[str, ToolSpec]:
    """Raw-name keyed declarations; versions bind approvals to reviewed final-definition pins.

    `ask_every_call` (item C, WR1/): a server the client connected has tool names known only after discovery, so a
    write asks on every call under the deployment policy's one `connector.write` rule (`ApprovalWhen(every_call)` takes the
    trusted host default; `ApprovalAlways` would need a rule per tool name). An operator-bound server keeps `ApprovalAlways`."""
    # Ported from hermes-agent@0a374d167 tools/mcp_tool_registration.py:
    # _resolve_name_collisions (L279-319), with changes: configuration rejects
    # every collision, without utility shadowing or silent duplicate removal.
    names = [mcp_prefixed_tool_name(server_id, raw) for raw in allow]
    if len(set(names)) != len(names):
        raise ValueError("MCP generated name collision")
    if any(entry.effect is EffectClass.WRITE_IDEMPOTENT and entry.idempotency_window_s is None
           for entry in allow.values()):
        raise ValueError("MCP idempotency window must be declared before transport construction")
    if any(entry.effect is EffectClass.WRITE_IDEMPOTENT and entry.ref_arg is None for entry in allow.values()):
        raise ValueError("MCP idempotent write requires its reference argument")
    return {
        raw: ToolSpec(
            name=mcp_prefixed_tool_name(server_id, raw), version=entry.schema_hash, input_model=_arguments(entry),
            effect=entry.effect, scopes=frozenset(entry.scopes),
            approval=(ApprovalNever() if (entry.approval or (
                "never" if entry.effect is EffectClass.READ else "always")) == "never"
                else ApprovalWhen(predicate=_every_call()) if ask_every_call else ApprovalAlways()),
            untrusted=True,
            resolve_resource=_resolver(entry.resource),
            **({"describe": _describe(server_id, raw)} if ask_every_call and entry.effect is not EffectClass.READ else {}),
            idempotency_window_s=entry.idempotency_window_s,
            **({} if entry.timeout_s is None else {"timeout_s": entry.timeout_s}),
            **({} if entry.max_result_tokens is None else {"max_result_tokens": entry.max_result_tokens}),
        ) for raw, entry in allow.items()
    }
