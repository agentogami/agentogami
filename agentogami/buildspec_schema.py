"""Pure BuildSpec authoring schema and resolver (spec 01 section 4.5; 05.48).

Moved unchanged from agentogami.buildspec_schema; no legacy runtime factory belongs here.
Package data remains beside this module in agentogami/data.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Mapping

from agentogami.buildspec_limits import SUBAGENT_HELPERS_MAX, SUBAGENT_PROMPT_MAX_CHARS

__all__ = ["BuildSpecError", "OPTIONAL_CARDS", "resolve",
           "spec_diff", "load_archetype", "list_archetypes",
           "resolved_defaults", "built_status", "auto_enabled_reasons",
           "DIAL_CEILINGS", "not_built_cards", "REQUIRES_BASIS"]

# Package data (ships in the wheel — post-P2 review: was outside the package
# so a `pip install` had no card graph or archetypes).
_GRAPH_PATH = Path(__file__).resolve().parent / "data" / "card-graph.json"

# Group 3 — the 10 optional add-ons (ARCHITECTURE §2). Everything else in the
# graph is Group 1/2: always on, dialed never deleted.
OPTIONAL_CARDS = frozenset({
    "rag_quality", "subagents", "mcp_auth", "skills", "code_mode",
    "external_memory", "perception_grounding", "planning_tools",
    "proactive_triggers", "inwindow_memory",
})

_SPEC_VERSION = 1

# Group-3 cards with a live wiring path in build(). Everything else is
# declarable but NOT YET WIRED — enabling one is refused rather than silently
# ignored, so a spec's enabled_cards never overstates the running agent
# (post-P2 review: archetypes reported cards build() didn't wire).
# Sprint-1 review: `mcp_auth` gained its real wiring branch (HANDOFF §7b:
# mcp.servers[] → register_mcp_server, auto eager/deferred), so it stays.
# `proactive_triggers` is OUT: TriggerScheduler is a host-level loop object,
# not part of the composed Agent — its wiring is the serving layer's (P3).
_BUILT_CARDS = frozenset({
    "skills", "external_memory", "rag_quality", "subagents", "code_mode",
    "mcp_auth", "planning_tools", "inwindow_memory",
})

# Cards that configure the SERVING layer, not the composed Agent: build()
# accepts them (never refuses) but adds no agent tool — the host reads the
# resolved spec and attaches the machinery. proactive_triggers is the
# TriggerScheduler (a host-level loop, cards note it is not part of the Agent).
_HOST_MANAGED_CARDS = frozenset({"proactive_triggers"})

# The Group-2 dial defaults build() resolves when a spec leaves a dial unset.
# One table, read by build() and stamped on every saved spec version as
# `provenance.resolved_defaults` (RESEARCH-BRIDGE G5) — the same literal in
# two places is the "two divergent defaults" bug REFERENCE-PARAMETERS warns of.
# Values: REFERENCE-PARAMETERS §1/§3 (max_cost_usd NET-NEW; max_wall_clock_s
# NET-NEW; max_turns PROPOSED; window_tokens PROPOSED fallback) — unchanged.
_DIAL_DEFAULTS: dict[str, float | int] = {
    "max_cost_usd": 5.0, "max_wall_clock_s": 900.0, "max_turns": 50,
    "window_tokens": 200_000,
}

# The most a design may set each run limit to (HE fix plan F4; the owner's values, D2,
# 2026-10-05). NET-NEW: the largest shipped archetype's figures (REFERENCE-PARAMETERS §3,
# browser 100 turns, research 1800 s; the column's largest), so no archetype is refused. max_cost_usd: the brain's own limit.
DIAL_CEILINGS: dict[str, float | int] = {
    "max_cost_usd": 40.0,  # The brain's own per-run limit, now that limits count at the provider's list price
    "max_turns": 500, "max_wall_clock_s": 1800.0,
}

# The dials build() reads (``resolved_defaults``). Any other name would be silently ignored,
# so it is refused, as an unknown top-level key is (HE fix plan F4).
_DIAL_NAMES = frozenset({*_DIAL_DEFAULTS, "max_tokens_hard"})
_WHOLE_DIALS = frozenset({"max_turns", "window_tokens"})
_DIAL_UNITS = {"max_cost_usd": "USD a run", "max_turns": "turns a run",
               "max_wall_clock_s": "seconds a run"}

# The fields one helper in ``subagents`` has (``build()`` reads exactly these into a
# SubagentSpec). Any other key would be silently ignored, so it is refused (HE fix plan F8).
_HELPER_KEYS = frozenset({"name", "description", "system_prompt", "tools"})

# A design may cite research only in this shape (RESEARCH-BRIDGE G5): the
# snapshot id the pack carries and topic-qualified recommendation ids.
_SNAPSHOT_ID_RE = re.compile(r"[0-9a-f]{16}")
_RECOMMENDATION_RE = re.compile(r"[a-z0-9_]+\.[A-Za-z0-9_-]+")
_RESEARCH_KEYS = frozenset({"snapshot_id", "recommendations"})

# Every top-level key the engine reads (FIRST-SLICE check 4: an unknown setting
# refuses, with the shape). ``resolve()`` reads the first group and writes the
# second; ``build()`` reads the third; the hosted server persists the fourth
# (``_HOSTED_DURABLE_SPEC_KEYS``). A key missing here is either a typo or a
# setting the engine would silently ignore — both are refused, never passed
# through (owner's decision 2026-10-04, item 4; was pass-through before).
_SPEC_KEYS = frozenset({
    "v", "toggles", "dials", "sandbox", "store_path", "research",
    "enabled_cards", "auto_enabled",
    "system_prompt", "ask_user", "tenant", "skills_roots",
    "skills_self_authoring", "skills_user_root", "memory_path", "rag", "mcp",
    "subagents",
    "registered_tools",
})


class BuildSpecError(ValueError):
    """A spec that cannot compile — always with the reason and the fix."""


def _load_graph() -> tuple[set[str], dict[str, set[str]], list[tuple[str, str]]]:
    g = json.loads(_GRAPH_PATH.read_text(encoding="utf-8"))
    ids = {n["id"] for n in g["nodes"]}
    requires: dict[str, set[str]] = {}
    conflicts: list[tuple[str, str]] = []
    for e in g["edges"]:
        if e["type"] == "requires":
            requires.setdefault(e["from"], set()).add(e["to"])
        elif e["type"] == "conflictsWith":
            conflicts.append((e["from"], e["to"]))
    return ids, requires, conflicts


def resolve(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Validate + normalize a BuildSpec. Pure; raises :class:`BuildSpecError`.

    Returns the resolved spec: the input plus ``enabled_cards`` (the full
    Group-3 set after requires-closure), ``auto_enabled`` (what the closure
    added — surfaced so the UI can show it, never silent), and normalized
    ``dials``.
    """
    if spec.get("v") != _SPEC_VERSION:
        # The fix must name the exact key: a live model (2026-07-09 smoke) read
        # the old "expected 1" text and retried with `"version": 1` — same
        # refusal, dead end. BuildSpecError's contract is reason AND fix.
        raise BuildSpecError(
            f"unsupported BuildSpec version {spec.get('v')!r}: the spec's "
            f'top-level field must be exactly "v": {_SPEC_VERSION} — an '
            'integer, under the key "v" (not "version")')
    unknown = sorted(str(k) for k in set(spec) - _SPEC_KEYS)
    if unknown:
        raise BuildSpecError(
            f"unknown top-level BuildSpec key(s) {unknown}; a BuildSpec has only "
            f"{sorted(_SPEC_KEYS)} — a card is switched under \"toggles\", a "
            'setting is tuned under "dials"; remove or rename the key(s)')
    ids, requires, conflicts = _load_graph()

    toggles = dict(spec.get("toggles") or {})
    for name, value in toggles.items():
        if name not in ids:
            raise BuildSpecError(f"unknown card {name!r} in toggles (a capability such as the shop connector is added with "
                                 "propose_agent_ops add_capability, not as a card)")
        if name not in OPTIONAL_CARDS:
            raise BuildSpecError(
                f"{name!r} is Group 1/2 — always on; tune it via dials, not toggles")
        if not isinstance(value, bool):
            raise BuildSpecError(f"toggle {name!r} must be true/false")

    enabled = {n for n, v in toggles.items() if v}

    # Requires-closure: enabling a card pulls its OPTIONAL requirements in
    # (Group 1/2 requirements are always satisfied by construction).
    auto: set[str] = set()
    frontier = list(enabled)
    while frontier:
        card = frontier.pop()
        for req in requires.get(card, ()):
            if req in OPTIONAL_CARDS and req not in enabled:
                enabled.add(req)
                auto.add(req)
                frontier.append(req)

    for a, b in conflicts:
        if a in enabled and b in enabled:
            raise BuildSpecError(f"cards {a!r} and {b!r} conflict; disable one")

    sandbox = dict(spec.get("sandbox") or {})
    tier = (sandbox.get("tier") or "none").lower()
    if "code_mode" in enabled and tier in ("", "none"):
        raise BuildSpecError(
            "code_mode requires a real sandbox tier (SAFETY-DOCTRINE lock): "
            'set sandbox.tier to "container" or stronger')
    if "proactive_triggers" in enabled and not spec.get("store_path"):
        raise BuildSpecError(
            "proactive_triggers requires durable persistence: set store_path "
            "(idempotent fires need the on-disk IdempotencyStore)")

    dials = dict(spec.get("dials") or {})
    unknown_dials = sorted(str(k) for k in set(dials) - _DIAL_NAMES)
    if unknown_dials:
        raise BuildSpecError(
            f"unknown dial(s) {unknown_dials}; the dials are {sorted(_DIAL_NAMES)} — "
            "remove or rename them (a setting the engine does not read is refused, "
            "never ignored)")
    for k, v in dials.items():
        if not isinstance(v, (int, float, str, bool)):
            raise BuildSpecError(f"dial {k!r} must be a scalar")
    hard = dials.get("max_tokens_hard")
    if hard is not None and (isinstance(hard, bool) or not isinstance(hard, int) or hard < 1):
        # The hard token stop (G-C1): a positive whole number of tokens, or
        # absent — the compiler never sets one itself (no default exists).
        raise BuildSpecError(
            f"dial 'max_tokens_hard' must be a positive whole number of tokens, not {hard!r}")
    for name in sorted(set(dials) & set(_DIAL_DEFAULTS)):
        _check_limit(name, dials[name])
    if spec.get("subagents") is not None:
        _check_helpers(spec["subagents"])

    out = {
        **dict(spec),
        "sandbox": {**sandbox, "tier": tier},
        "enabled_cards": sorted(enabled),
        "auto_enabled": sorted(auto),
        "dials": dials,
    }
    if spec.get("research") is not None:
        out["research"] = _resolve_research(spec["research"])
    return out


def _check_limit(name: str, value: Any) -> None:
    """One run limit a design sets (HE fix plan F4): a finite number above zero, whole for a
    count, never a bool, and at most the platform's ceiling. A NaN cost would switch the cost
    cap off (the governor's ``cost >= NaN`` is never true); a text count would pass here and
    fail inside build(), after the client confirmed."""
    whole = name in _WHOLE_DIALS
    if isinstance(value, bool) or not isinstance(value, (int, float)) or (
            whole and not isinstance(value, int)):
        kind = "a positive whole number" if whole else "a positive number"
        raise BuildSpecError(f"dial {name!r} must be {kind}, not {value!r}")
    if not math.isfinite(value) or value <= 0:
        raise BuildSpecError(f"dial {name!r} must be a finite number above zero, not {value!r}")
    ceiling = DIAL_CEILINGS.get(name)
    if ceiling is not None and value > ceiling:
        raise BuildSpecError(
            f"dial {name!r} is {value!r}, above this platform's ceiling of {ceiling:g} "
            f"{_DIAL_UNITS[name]}; set it at or below the ceiling")


def _check_helpers(helpers: Any) -> None:
    """The helper list a design writes (HE fix plan F8; card subagents): the shape
    ``build()`` reads, so a helper with no name is refused here instead of raising a
    KeyError inside build() after the client confirmed, and the caps of one design
    (SUBAGENT_HELPERS_MAX, SUBAGENT_PROMPT_MAX_CHARS). Whether its tools are
    the agent's is checked at proposal (``agent_tool_names``): it needs a build."""
    shape = ('"subagents": [{"name": "...", "description": "...", "system_prompt": "...", '
             '"tools": ["<a tool of the agent>", ...]}]')
    if not isinstance(helpers, list):
        raise BuildSpecError(f"subagents must be a list of helpers: {shape}")
    cap = SUBAGENT_HELPERS_MAX
    if len(helpers) > cap:
        raise BuildSpecError(
            f"subagents lists {len(helpers)} helpers; a design may list at most {cap}")
    seen: set[str] = set()
    for i, helper in enumerate(helpers):
        if not isinstance(helper, Mapping):
            raise BuildSpecError(f"subagents[{i}] must be an object: {shape}")
        unknown = sorted(str(k) for k in set(helper) - _HELPER_KEYS)
        if unknown:
            raise BuildSpecError(
                f"subagents[{i}] has unknown key(s) {unknown}; a helper has only "
                f"{sorted(_HELPER_KEYS)} (a setting the engine does not read is refused)")
        name = helper.get("name")
        if not isinstance(name, str) or not name.strip():
            raise BuildSpecError(f"subagents[{i}] needs a \"name\": a non-empty text")
        if name in seen:
            raise BuildSpecError(f"subagents names {name!r} twice; each helper's name is unique")
        seen.add(name)
        for field in ("description", "system_prompt"):
            if not isinstance(helper.get(field, ""), str):
                raise BuildSpecError(f"subagents {name!r}: {field!r} must be text")
        tools = helper.get("tools", [])
        if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
            raise BuildSpecError(
                f"subagents {name!r}: 'tools' must be a list of the agent's tool names")
        limit = SUBAGENT_PROMPT_MAX_CHARS
        if len(helper.get("system_prompt", "")) > limit:
            raise BuildSpecError(
                f"subagents {name!r}: its system_prompt is {len(helper['system_prompt']):,} "
                f"characters; a helper's instructions may be at most {limit:,}")


def _resolve_research(block: Any) -> dict[str, Any]:
    """The optional ``research`` block (RESEARCH-BRIDGE G5): what a design
    cites. Strict — an unknown key or a malformed id is refused with the
    shape (FIRST-SLICE check 4: unknown settings refuse)."""
    shape = ('{"research": {"snapshot_id": "<16 hex>", '
             '"recommendations": ["<topic>.<Rn>", ...]}}')
    if not isinstance(block, Mapping):
        raise BuildSpecError(f"research must be an object: {shape}")
    unknown = sorted(set(block) - _RESEARCH_KEYS)
    if unknown:
        raise BuildSpecError(f"unknown research key(s) {unknown}; the shape is {shape}")
    sid = block.get("snapshot_id")
    if not isinstance(sid, str) or not _SNAPSHOT_ID_RE.fullmatch(sid):
        raise BuildSpecError(
            f"research.snapshot_id {sid!r} is not a 16-hex snapshot id (the id "
            "research_what_is_built reports as active)")
    recs = block.get("recommendations", [])
    if not isinstance(recs, list) or not all(
            isinstance(r, str) and _RECOMMENDATION_RE.fullmatch(r) for r in recs):
        raise BuildSpecError(
            f"research.recommendations {recs!r} must be a list of recommendation "
            'ids like "budgets.R1" (topic.Rn, as research_read reports them)')
    return {"snapshot_id": sid, "recommendations": sorted(set(recs))}


def resolved_defaults(resolved: Mapping[str, Any]) -> dict[str, Any]:
    """The Group-2 dials build() will run with: the spec's value where set,
    else the package default (same table build() reads). Stamped on each
    saved spec version so a design can be read back with the defaults it
    was approved under (RESEARCH-BRIDGE G5 provenance)."""
    dials = resolved.get("dials") or {} if isinstance(resolved, Mapping) else {}
    hard = dials.get("max_tokens_hard")
    return {
        "max_cost_usd": dials.get("max_cost_usd", _DIAL_DEFAULTS["max_cost_usd"]),
        "max_wall_clock_s": dials.get("max_wall_clock_s", _DIAL_DEFAULTS["max_wall_clock_s"]),
        "max_turns": int(dials.get("max_turns", _DIAL_DEFAULTS["max_turns"])),
        "window_tokens": int(dials.get("window_tokens", _DIAL_DEFAULTS["window_tokens"])),
        # The hard token stop has NO package default (pack dial `max_tokens_hard`
        # "No default yet"; owner's decision 2026-10-04, G-C1): None = axis off,
        # and the stamp says so — a design is read back with the cap it had.
        "max_tokens_hard": int(hard) if hard is not None else None,
    }


def not_built_cards(resolved: Mapping[str, Any]) -> list[str]:
    """The enabled optional cards this engine declares but has not built. propose_spec and the
    confirm route both refuse a design with any (HE fix plan F4: one check on both paths, so
    a spec written through the files API is refused before the old agent is quiesced)."""
    return sorted(set(resolved["enabled_cards"]) & set(built_status()["declared_not_built"]))


def built_status() -> dict[str, list[str]]:
    """What this engine has built, by card (the fourth research tool's truth;
    RESEARCH-BRIDGE G5): ``always_on`` (Groups 1+2), ``built`` and
    ``host_managed`` optional cards, and the optional cards that are declared
    but NOT built — a design may not propose those."""
    ids, _, _ = _load_graph()
    return {
        "always_on": sorted(ids - OPTIONAL_CARDS),
        "built": sorted(_BUILT_CARDS),
        "host_managed": sorted(_HOST_MANAGED_CARDS),
        "declared_not_built": sorted(OPTIONAL_CARDS - _BUILT_CARDS - _HOST_MANAGED_CARDS),
    }


# Why an optional card's requirement pulls another optional card in (honesty round,
# item h, 2026-10-04): resolve() adds the required card to ``auto_enabled``; this
# says why, so the brain explains it instead of guessing (G7: R1 and R3 guessed
# what the auto-added memory card stores). Keyed by the card-graph ``requires``
# edge. Each reason restates the July card's requires line (rag_quality.md and
# code_mode.md, "Dependency edges") and then what THIS build wires (build()
# below): the brain must not take a research reason for a running behaviour.
_REQUIRES_REASONS: dict[tuple[str, str], str] = {
    ("rag_quality", "external_memory"): (
        "the research card graph lists document search as needing a store kept "
        "outside the conversation (the July rag_quality card: the searched corpus "
        "lives in that store). In this build the two are separate: the documents "
        "are searched in the workspace's knowledge base, and external_memory gives "
        "the agent its own memory store with remember / recall / forget, holding "
        "only the facts the agent saves with them"),
    ("code_mode", "mcp_auth"): (
        "the research card graph lists running code as needing connected servers "
        "(the July code_mode card: the tools code mode drives mostly come from "
        "connected servers). In this build mcp_auth adds no tool until a server is "
        "configured for the agent, so on its own it connects nothing"),
}
_NO_REQUIRES_REASON = "no reason is recorded for this requirement"
# H-1 (the owner's decision on the honesty checkpoint, 2026-10-04, next round item h):
# both optional→optional edges stay as engineering rules, labelled for what they are.
# The edges come from the July cards (card-graph.json); research snapshot b14 states
# neither (Review 17, card difference). Every requirement carries this label.
REQUIRES_BASIS = "our design (July cards), not current research"


def auto_enabled_reasons(resolved: Mapping[str, Any]) -> dict[str, list[dict[str, str]]]:
    """For each card in a resolved spec's ``auto_enabled``: which enabled card
    required it, why, and on what basis (``{"required_by", "reason", "basis"}``;
    a requirement with no recorded reason says so, never a guess; the basis is
    :data:`REQUIRES_BASIS`, H-1). Pure; reads the card graph. A separate
    function, so ``resolve()``'s output keeps its shape."""
    _, requires, _ = _load_graph()
    enabled = sorted(resolved.get("enabled_cards") or ())
    out: dict[str, list[dict[str, str]]] = {}
    for card in resolved.get("auto_enabled") or ():
        out[card] = [{"required_by": src,
                      "reason": _REQUIRES_REASONS.get((src, card), _NO_REQUIRES_REASON),
                      "basis": REQUIRES_BASIS}
                     for src in enabled if card in requires.get(src, ())]
    return out


def spec_diff(old: Mapping[str, Any], new: Mapping[str, Any], *,
              evidence: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Diff two RESOLVED specs (PLATFORM-CONTRACTS §6.4): cards added/removed,
    dials changed (old→new), and whether the system prompt changed — the
    artifact behind the re-resolve / rollback UX (Part 5 §5.1.5).

    ``evidence`` (statement ids, feedback ids) is carried through verbatim so
    a diff line traces to what drove it — the caller supplies it from the
    dirty cascade / feedback that triggered the redesign (§4.3)."""
    old_cards = set(old.get("enabled_cards", []))
    new_cards = set(new.get("enabled_cards", []))
    old_dials = old.get("dials", {}) or {}
    new_dials = new.get("dials", {}) or {}
    changed = []
    for key in sorted(set(old_dials) | set(new_dials)):
        if old_dials.get(key) != new_dials.get(key):
            changed.append({"key": key, "from": old_dials.get(key),
                            "to": new_dials.get(key)})
    return {
        "schema": 1,
        "cards": {"added": sorted(new_cards - old_cards),
                  "removed": sorted(old_cards - new_cards)},
        "dials": {"changed": changed},
        "system_prompt_changed":
            (old.get("system_prompt", "") != new.get("system_prompt", "")),
        "evidence": dict(evidence or {}),
    }


def load_archetype(name: str) -> dict[str, Any]:
    """Load one of the shipped archetype presets (a preset IS a BuildSpec)."""
    path = _GRAPH_PATH.parent / "archetypes" / f"{name}.json"
    if not path.is_file():
        raise BuildSpecError(
            f"unknown archetype {name!r}; shipped: {list_archetypes()}")
    return json.loads(path.read_text(encoding="utf-8"))


def list_archetypes() -> list[str]:
    """Names of the shipped archetype presets (the starting bundles)."""
    return sorted(p.stem for p in (_GRAPH_PATH.parent / "archetypes").glob("*.json"))
