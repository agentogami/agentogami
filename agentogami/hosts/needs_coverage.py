"""RF-06 (review finding B4): the needs-coverage audit on the build card.

The brain records what the client needs (`record_needs`, need ids S1, S2, ...) and then designs the agent. Nothing used to check
that each need is covered by the draft: a support agent whose client needed account lookups went live with no lookup tool
. This module is the host's check, made in code from two records and nothing else:

- the needs file (`needs/user-needs.md`): each need's text and its typed tag (parsed by the caller with `brain.records.need_entries`: this module never imports the brain, tests/test_client_boundary.py): `kind`, set by the
  brain when it records the need, validated as an enum by the host, and `by`, the tool names the brain says cover it;
- the draft the client is about to build (the compiled spec the build approval binds, and the tools its modules, kept queries,
  MCP servers and capabilities really give it).

The kind and `by` are the brain's CLAIMS. They never make a need covered: coverage is derived from the draft, a `by` name the
draft does not have shows the need as not built, and a need nobody classified shows as not classified. States:

- `covered`: ONLY a live_data or action need, and only when a tool the draft really has is named for it (an action needs a tool
  that can write). The brain's `kind` alone never produces `covered` (review of RF-06, finding 1; Codex's completion audit:
  "treat uncertain or indirect evidence as not achieved");
- `by_instructions`: a behavior need and the agent has instructions. Neutral wording: no live lookup, no action;
- `from_documents`: a knowledge need and the agent reads documents or pages. Neutral wording: no live lookup;
  a knowledge need with no documents is `by_instructions` when the agent has instructions (facts given in the chat live there);
- `not_built`: no tool of the right sort is in the draft, or every tool the brain named is missing from it (live data and actions),
  or the agent reads no knowledge and has no instructions (knowledge), or has no instructions (behavior);
- `not_linked`: the draft has tools of the right sort, but the need names none of them, so the host cannot say which covers it;
- `not_classified`: the need has no kind (every need written before RF-06).

The audit is DISPLAY on the build card, like `build_changes`: it is derived from the needs file, which is not part of
the manifest, so it is outside the approval's `build_manifest_hash`. It cannot make a card unstable (a later note changes no
approved build and does not read as a new build), and the client can still approve, but never unknowingly: the card says it.
S1 (the purpose) is the card's first line already and is left out.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

__all__ = ["STATES", "audit", "draft_tools"]

STATES = ("covered", "by_instructions", "from_documents", "not_built", "not_linked", "not_classified")
_SHOWN_TEXT = 160
_SHOWN_TOOLS = 5

# Capabilities whose tools are built at run time: id -> {tool: "read" | "write"}. The capability id itself is a read-only name (a need
# can name it for live data, never for an action). Web search and fetch are READ (capabilities/web/adapter.py); deep search is a
# read-only web child; the code sandbox has no network and is no tool a need can be tied to. The shop's tools come from its real
# `make_parts` (hosts/brain_capability_tools._woocommerce), so a customer-facing build is not credited `list_customers`.
_READ_CAPABILITIES: dict[str, tuple[str, ...]] = {"web": ("web_fetch", "web_search"), "deep_search": ("deep_search",)}


def _shop_tools(config: Any, customer_facing: bool) -> dict[str, str | None]:
    from agentogami.hosts.brain_capability_tools import _woocommerce
    try:
        return {spec.name: _effect(spec.effect) for spec in _woocommerce(config or {}, customer_facing=customer_facing)}
    except Exception:
        return {}


def _effect(effect: Any) -> str | None:
    """'read', 'write' (any effect that changes something or runs code) or None (unclassified: it may do either)."""
    value = getattr(effect, "value", effect)
    if value == "read":
        return "read"
    return None if value == "unknown" else "write"


def draft_tools(manifest: Mapping[str, Any], client_root) -> dict[str, str | None]:
    """{name: 'read' | 'write' | None} of everything the draft really gives the agent that a need can be tied to: the tools of its
    modules (custom tools, connectors, named queries, built-in tool modules), the named queries the build captured, the tools
    an MCP server's allowlist lets through (each with the effect the spec declares; the server's name only when it has no allowlist,
    as a read), and the capabilities that carry tools (the id as a read, and their real tools with their real effects).
    Read from the compiled spec the approval binds; a module that does not read adds nothing (the build would refuse it)."""
    spec = manifest.get("spec") or {}
    found: dict[str, str | None] = {}
    modules = (spec.get("tools") or {}).get("modules") or ()
    modules = list(modules.keys() if isinstance(modules, dict) else modules)
    if modules:
        from agentogami.kernel.compose.tools import gather_bindings
        try:
            bindings, _ = gather_bindings(modules, _client_root=client_root)
        except Exception:
            bindings = []
        for binding in bindings:
            found[binding.spec.name] = _effect(binding.spec.effect)
    for record in manifest.get("kept_queries") or ():
        if isinstance(record, Mapping) and isinstance(record.get("name"), str) and record["name"]:
            found.setdefault(record["name"], "read")
    for server, entry in (spec.get("mcp") or {}).items():
        allow = entry.get("allow") if isinstance(entry, Mapping) else None
        for name, item in (allow or {}).items():
            # the effect the spec declares for that tool; a tool declared read cannot cover an action
            found[name] = _effect(item.get("effect") if isinstance(item, Mapping) else None)
        if not allow:
            found[server] = "read"      # a server with no allowlist: its name stands for reads only, never an action
    capabilities = spec.get("capabilities") or {}
    customer_facing = spec.get("audience") != "internal"
    for capability in capabilities:
        if capability in _READ_CAPABILITIES:
            found[capability] = "read"
            found.update({name: "read" for name in _READ_CAPABILITIES[capability]})
        elif capability == "woocommerce":
            found[capability] = "read"
            found.update(_shop_tools(capabilities[capability], customer_facing))
    return found


def _suits(effect: str | None, kind: str) -> bool:
    """A live-data need is served by any tool; an action needs one that can write (or one nobody classified)."""
    return kind == "live_data" or effect in ("write", None)


def _short(text: str) -> str:
    return text if len(text) <= _SHOWN_TEXT else text[:_SHOWN_TEXT - 1].rstrip() + "…"


def _item(entry: Mapping[str, Any], state: str, line: str, **more) -> dict[str, Any]:
    return {"id": entry["id"], "need": _short(entry["text"]), "kind": entry["kind"], "state": state, "line": line, **more}


def _judge(entry: Mapping[str, Any], *, instructions: bool, knowledge: list[str], tools: Mapping[str, str | None]) -> dict[str, Any]:
    kind, need = entry["kind"], _short(entry["text"])
    if kind is None:
        return _item(entry, "not_classified", f"{need}: not checked, it was not classified")
    if kind == "behavior":
        return (_item(entry, "by_instructions", f"{need}: handled by the agent's instructions (no live lookup, no action)")
                if instructions else _item(entry, "not_built", f"{need}: not built, the agent has no instructions"))
    if kind == "knowledge":
        shown = list(knowledge[:_SHOWN_TOOLS])
        if knowledge:
            return _item(entry, "from_documents", f"{need}: answered from documents: {', '.join(shown)} (no live lookup)", covered_by=shown)
        # facts the client gave in the chat live in the instructions when no document carries them: neutral, as for a behaviour need
        return (_item(entry, "by_instructions", f"{need}: answered from the agent's instructions (no documents, no live lookup)")
                if instructions else _item(entry, "not_built", f"{need}: not built, the agent reads no documents or pages"))
    lower = {name.casefold(): name for name in tools}
    claimed = list(entry["by"])
    verified = [lower[name.casefold()] for name in claimed
                if name.casefold() in lower and _suits(tools[lower[name.casefold()]], kind)]
    taken = {name.casefold() for name in verified}
    missing = [name for name in claimed if name.casefold() not in taken]   # named, but not in the draft (or cannot do this)
    if verified:
        return _item(entry, "covered", f"{need}: covered by {', '.join(verified)}", covered_by=verified,
                     **({"unmatched": missing} if missing else {}))
    suitable = sorted(name for name, effect in tools.items() if _suits(effect, kind))
    if claimed or not suitable:
        return _item(entry, "not_built", f"{need}: not built", **({"unmatched": claimed} if claimed else {}))
    return _item(entry, "not_linked", f"{need}: no tool is named for it (the agent has: {', '.join(suitable[:_SHOWN_TOOLS])})",
                 available=suitable[:_SHOWN_TOOLS])


def audit(needs: Iterable[Mapping[str, Any]] | None, *, instructions: str | None, knowledge: Iterable[str],
          tools: Mapping[str, str | None]) -> dict | None:
    """The audit of every need except S1, from the parsed needs ({id, text, kind, by} each, as `brain.records.need_entries` reads
    the needs file: the caller, a recorded brain adapter, parses it) and what the draft has; None when there is nothing to audit
    (no needs file, or the purpose alone). `instructions` is the draft's own text, `knowledge` the names of its sources."""
    entries = [entry for entry in needs or () if entry["id"] != "S1"]
    if not entries:
        return None
    sources = [name for name in knowledge if isinstance(name, str) and name]
    items = [_judge(entry, instructions=bool((instructions or "").strip()), knowledge=sources, tools=tools) for entry in entries]
    counts = {state: sum(1 for item in items if item["state"] == state) for state in STATES}
    return {"items": items, "counts": counts}
