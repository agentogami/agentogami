"""Which actions of an agent go through on the client's word: read from the connections' declarations, which the build's approval binds
(`kernel/policy/by_word.py` says what admission does with them)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agentogami.contracts import EffectClass, SpecRef
from agentogami.kernel.compose.mcp import mcp_prefixed_tool_name
from agentogami.kernel.policy.by_word import ClientWord

__all__ = ["client_words"]


def _word(runs: Any, version: str, owner: Mapping[str, str], build: SpecRef) -> ClientWord | None:
    if not isinstance(runs, Mapping) or runs.get("at_once") is not True:
        return None
    return ClientWord(tool_version=version, owner=(owner["client_id"], owner["tenant_id"], owner["subject_id"]), said=runs["said"], build=build)


def client_words(bindings, servers: Mapping[str, Mapping[str, Any]], mcp: Mapping[str, Any], build: SpecRef) -> dict[str, ClientWord]:
    """{tool name: the client's word} of the connector writes among `bindings` and of the tools of the connected `servers` ({name:
    declaration}) that this spec's allowlist (`mcp`) holds as writes, in the version it pins. `build`: the spec, which the word is recorded with."""
    found = {}
    for binding in bindings:
        marker = getattr(getattr(binding, "fn", None), "_agentogami_http_recipe", None)
        if marker is None or binding.spec.effect is EffectClass.READ:
            continue
        declaration, name = marker
        runs = next(tool.get("runs") for tool in declaration["tools"] if tool["name"] == name)
        found[binding.spec.name] = _word(runs, binding.spec.version, declaration["owner"], build)
    for server, declaration in servers.items():
        listed = declaration.get("tools") or {}
        for raw, entry in mcp[server].allow.items():
            if entry.effect is not EffectClass.READ and (listed.get(raw) or {}).get("schema") == entry.schema_hash:
                found[mcp_prefixed_tool_name(server, raw)] = _word(listed[raw].get("runs"), entry.schema_hash, declaration["owner"], build)
    return {name: word for name, word in found.items() if word is not None}
