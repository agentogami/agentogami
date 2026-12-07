"""The honesty notes a proposal's reply carries to the brain (honesty round items a, d, e, h; next round b, d, e, g; HE fix plan item 7).

The legacy `propose_spec` appended these to its reply, and 05.74 dropped them with the factory; the native proposal tool returns
them again in its result's `note`, beside the research note, so the brain tells the client the same things before they confirm:
why each capability was added on its own, how sure the research it cites is and what it rests on, what the engine table says this
build does for each cited id, the dials the research has no default for, whether the agent can reach anyone outside its chat,
that the scheduler is not running, what the memory store holds, the capabilities that give the agent nothing, the capabilities
left out (the ADR's `left_out` lines), and the closing summary's facts.

Pure: a function of the resolved design, the conversation's folded state (`records.BrainState`) and the research pack. Ported
verbatim from agentogami@16948aec clients/brain/src/brain/tools.py:_p7_notes and the tail of `propose_spec`, with the opened labels read
from the state and the "No default yet" dials read from the pack instead of from the tool's remembered result."""
from __future__ import annotations

import json

from brain.buildspec import OPTIONAL_CARDS, auto_enabled_reasons
from brain import engine_table as _table
from brain import facts as _facts

__all__ = ["proposal_notes"]


def _no_default_dials(research, snapshot_id: str, topics: list[str]) -> list[str]:
    """`topic/dial` for each dial of the cited topics whose research default reads "No default yet"."""
    try:
        pack = research.reader()
    except Exception:  # noqa: BLE001 - an unreadable pack adds no note (the citation check already said so)
        return []
    if pack is None or getattr(pack, "id", snapshot_id) != snapshot_id:
        return []
    found = []
    for topic in topics:
        try:
            card = pack.read(f"topic:{topic}")
        except Exception:  # noqa: BLE001
            continue
        for dial in card.get("dials") or ():
            if (isinstance(dial, dict) and isinstance(dial.get("name"), str)
                    and str(dial.get("default") or "").strip().casefold() == "no default yet"):
                found.append(f"{topic}/{dial['name']}")
    return sorted(found)


def proposal_notes(resolved: dict, state, research) -> str:
    """The notes for `resolved`, as one string starting with a space ('' never: the no-outward-tool note is always present)."""
    enabled = set(resolved["enabled_cards"])
    notes: list[str] = []
    reasons = auto_enabled_reasons(resolved)
    if reasons:
        notes.append("Added on its own (auto): " + "; ".join(
            f"{card} — required by {r['required_by']}: {r['reason']} (basis: {r['basis']})"
            for card, rs in reasons.items() for r in rs)
            + ". Explain each to the client with this reason, in plain words; "
              "never guess another. Say the rule is our design, not current research.")
    cited = resolved.get("research")
    if cited and cited["recommendations"]:
        sid = cited["snapshot_id"]
        opened = {r.recommendation_id: dict(r.labels) for r in state.opened if r.snapshot_id == sid and r.recommendation_id}
        topics = sorted({r.split(".", 1)[0] for r in cited["recommendations"]})
        notes.append(
            "Research you cite — when you rely on one, tell the client in plain words "
            "how sure the research is and what it rests on: " + " | ".join(
                f"{rid} ({opened.get(rid, {}).get('name', 'no name shown')}): "
                f"{opened.get(rid, {}).get('confidence_label', 'confidence not shown')}; basis: "
                f"{opened.get(rid, {}).get('basis', 'not shown')}"
                + (f"; why: {opened[rid]['confidence_why'].rstrip('.')}" if opened.get(rid, {}).get("confidence_why") else "")
                for rid in cited["recommendations"]) + ".")
        rows = [(rid, _table.row(rid, opened.get(rid, {}).get("name"))) for rid in cited["recommendations"]]
        notes.append(
            "What this build does for each id you cite (the engine table: our design, "
            "from the G3 review, not research): " + " | ".join(
                f"{rid}: " + (
                    "background only — the engine table has no row for it, so it is "
                    "never the reason a capability is on; do not tell the client it is"
                    if found is None else
                    ("always on" if found["topic"] not in OPTIONAL_CARDS
                     else f"{_facts.plain(found['topic'])} ({found['topic']}), on")
                    + " — " + _table.rules_text(found))
                for rid, found in rows) + ".")
        unset = _no_default_dials(research, sid, topics)
        if unset:
            notes.append(
                f"The research gives no default for {', '.join(unset)} (\"No default "
                "yet\"): never present them as the research agreeing with a value you "
                "chose.")
    servers = (resolved.get("mcp") or {}).get("servers") if isinstance(resolved.get("mcp"), dict) else None
    if not resolved.get("registered_tools") and not ("mcp_auth" in enabled and servers):
        notes.append(
            "This agent has no tool that reaches anyone outside its chat (no registered "
            "tool, no connected server): its prompt must not say it sent, forwarded, "
            "booked or handed anything to anyone — it drafts the message or tells the "
            "person what to do next.")
    else:
        notes.append(
            "Only the agent's registered or connected tools reach anyone outside its "
            "chat: its prompt may say something was sent or handed over only when such "
            "a tool's result confirms it.")
    if "proactive_triggers" in enabled:
        notes.append(
            "proactive_triggers is not running in this build: nothing starts its "
            "scheduler, so the agent does nothing on a schedule or while nobody is "
            "watching. Tell the client so; never promise reminders or unattended work.")
    if "external_memory" in enabled:
        notes.append(
            "external_memory: the built agent gets remember / recall / forget over this "
            "workspace's memory store, and it keeps only the facts it saves with them — "
            "say exactly that.")
    for note in _facts.empty_capabilities(resolved, intake=True):
        notes.append(note[0].upper() + note[1:] + ".")
    kept_out = [(c, ids, why) for c, ids, why in state.adr_left_out if c not in enabled]
    if kept_out:
        notes.append(
            "For \"What it won't do\", what your latest ADR leaves out — say each in "
            "plain words, with its why: " + " | ".join(
                f"{_facts.plain(c)} ({c}): "
                + (f"could serve {', '.join(ids)}, left out" if ids else "serves no stated need")
                + f" — {why.rstrip('.')}" for c, ids, why in kept_out) + ".")
    notes.append("For your closing summary, say these in plain words: " + " | ".join(
        f"{part}: {sentence}" for part, sentence in _facts.closing_facts(resolved, p9=True)) + ".")
    return " " + " ".join(notes)
