"""brain.tools — the brain's pure design rules (BRAIN-SPEC §4, §9.6).

05.74: the legacy tool factories this module used to hold (`make_brain_tools`, `make_intake_tools`, `make_verify_tools`,
`make_connections_tools`) are gone. Their native twins are the brain's declared tools (`document_tools`, `proposal`,
`connection_tools`, the knowledge and quality capabilities, `record_context`). What stays is what those twins and the draft
check still call: the compiled-part filter, the design refusal (`_design_refusal`), the needs and left-out parsers, the
you-said guard and the research-citation check. They are pure functions of a design and a conversation.
"""

from __future__ import annotations

import json
import re
import textwrap
import threading

from brain import limits
from brain.buildspec import OPTIONAL_CARDS
from brain import facts as _facts

_SID = re.compile(r"\[S(\d+)\]")


def _split_statements(raw: str) -> list[str]:
    """One statement per item — robust to how a real model actually calls the
    tool. Live smoke (2026-07-09, anthropic gateway) showed models passing a
    JSON array (``["need a", "need b"]``) into ``statements``; the old
    newline-only split stored the whole array as ONE malformed ``[Sn]``,
    collapsing four needs into one and wrecking traceability (rubric a). Accept
    a JSON list of scalars OR newline-separated text; a plain string stays one
    statement."""
    raw = (raw or "").strip()
    if raw.startswith("["):
        try:
            arr = json.loads(raw)
        except json.JSONDecodeError:
            arr = None
        if isinstance(arr, list):
            return [str(x).strip() for x in arr if str(x).strip()]
    return [s.strip() for s in raw.splitlines() if s.strip()]




# p7 (item e): the labels research_read shows on a recommendation, carried to the reply
_REC_LABELS = ("name", "confidence_label", "basis", "confidence_why")






# p9 (HE fix plan F8): what propose_spec's description adds about helpers, the cards a design
# cannot use and the platform's fields, from the code (config, facts), never typed by hand.
_P9_DESIGN_CONTRACT = textwrap.fill(
    'Helpers (subagents) exist only when the spec lists them: "subagents": [{"name": '
    '"...", "description": "...", "system_prompt": "...", "tools": [a subset of the '
    f"agent's tools]}}] — at most {limits.HELPERS_MAX} helpers, each "
    f"system_prompt at most {limits.HELPER_PROMPT_MAX_CHARS:,} characters; subagents on "
    "with none listed is refused, and so is a list with subagents off. Not usable in this "
    f"build, so refused: {', '.join(_facts.NOT_USABLE)}. The platform sets "
    f"{', '.join(_facts.PLATFORM_FIELDS)}: a design that sets one is refused.", width=72)


def _compiled_part(spec):
    """p9 (HE fix plan F8): what the compiler checks of a design — all of it but the
    platform's fields and the cards this build cannot use turned on. Their own compiler
    refusals name a setting only the platform sets ("set store_path", "set sandbox.tier"),
    which invites the model to write it; :func:`_design_refusal` refuses them instead. Order
    only: nothing is stripped from a saved design, since a design with any of them is
    refused."""
    if not isinstance(spec, dict):
        return spec
    out = {k: v for k, v in spec.items() if k not in _facts.PLATFORM_FIELDS}
    if isinstance(spec.get("toggles"), dict):
        out["toggles"] = {c: on for c, on in spec["toggles"].items()
                          if not (c in _facts.NOT_USABLE and on is True)}
    return out


def _design_refusal(spec: dict, resolved: dict, tool_names=None) -> str | None:
    """p9 (HE fix plan F8; cards subagents, skills, mcp_auth, code_mode, proactive_triggers):
    what a design sets that this build cannot honour — a platform field, a card it cannot
    use, helpers on with none listed or listed with helpers off, a helper tool the agent
    does not have (subagents C5). ``resolved`` is the compiled part (:func:`_compiled_part`).
    Every problem in one refusal, so one retry fixes them all (HE item 7)."""
    problems = []
    fields = [f for f in _facts.PLATFORM_FIELDS if f in spec]
    if fields:
        problems.append(", ".join(repr(f) for f in fields)
                        + (" is" if len(fields) == 1 else " are")
                        + " set by the platform, never by a design: remove "
                        + ("it" if len(fields) == 1 else "them"))
    chosen = {c for c, on in (spec.get("toggles") or {}).items()
              if c in _facts.NOT_USABLE and on is True}
    enabled = set(resolved["enabled_cards"])
    cited = (resolved.get("research") or {}).get("recommendations") or []
    for card in sorted(chosen | (enabled & set(_facts.NOT_USABLE))):
        added = "" if card in chosen else " (the compiler added it for a card you chose)"
        ids = [r for r in cited if r.split(".")[0] == card]
        drop = f", and drop its citation(s) {', '.join(ids)}" if ids else ""
        problems.append(f"{card} is not usable in this build{added}: "
                        f"{_facts.NOT_USABLE[card]} — redesign without it{drop}")
    helpers = resolved.get("subagents") or []
    if "subagents" in enabled and not helpers:
        problems.append('subagents is on but the spec lists no helper: list each in '
                        '"subagents" ({"name", "description", "system_prompt", "tools"}) or '
                        "turn subagents off")
    if helpers and "subagents" not in enabled:
        problems.append('the spec lists helpers in "subagents" but subagents is off: turn it '
                        "on or remove the list")
    if any(h.get("tools") for h in helpers):
        # the agent's tools as the composer lists them (not a dry legacy build), helpers aside. The caller that holds the
        # compiled AgentSpec supplies them; where there is none (the retired legacy proposal tool) this check is skipped,
        # and the deployment's own check names a helper whose tools do not exist.
        names = tool_names() if tool_names is not None else None
        for h in (helpers if names is not None else ()):
            missing = [t for t in h.get("tools", []) if t not in names]
            if missing:
                problems.append(
                    f"helper {h['name']!r} lists tool(s) {missing} the agent does not have; "
                    f"the agent's tools are {sorted(names)} — list only those, or none")
    if not problems:
        return None
    return ("REFUSED: this design sets what this build cannot honour — "
            + "; ".join(problems) + ". Fix every one and propose again.")


# The facts of this build research_what_is_built adds at p7 and on: one source, shared
# with the p8 prompt and propose_spec's reply (clients/brain/src/brain/facts.py).
_this_build = _facts.this_build


_ASSUMED = re.compile(r"^\s*(?:assumed|assumption)\b", re.IGNORECASE)
_SUPERSEDES = re.compile(r"\(supersedes:\s*(S\d+)\)")


def _parse_needs(needs: str) -> tuple[dict[str, str], dict[str, str]]:
    """The needs list's statements by id, and each replaced id → the id replacing it."""
    statements: dict[str, str] = {}
    replaced: dict[str, str] = {}
    for line in needs.splitlines():
        m = re.match(r"^\s*-\s*\[(S\d+)\]\s*(.*)$", line)
        if m:
            statements[m.group(1)] = m.group(2)
            for old in _SUPERSEDES.findall(m.group(2)):
                replaced[old] = m.group(1)
    return statements, replaced




# one enhancement request at a time on this host: a workspace is counted once per gap
_ENHANCEMENT_LOCK = threading.Lock()


def _you_said_refusal(ids: list[str], needs: str) -> str:
    """p8, item c: a you-said line traces to statements the client made that are still
    current — not to no statement, an unknown id, a statement a later one replaced, or
    only to assumptions (which the interview contract records as "assumed: ...")."""
    if not ids:
        return ("REFUSED: a you-said line needs traces_to — the ids of the client's own "
                "statements it comes from (e.g. 'S1,S3'). If the client did not say it, it "
                "is designer-added, with your why. Nothing was written.")
    statements, replaced = _parse_needs(needs)
    unknown = [i for i in ids if i not in statements]
    if unknown:
        return (f"REFUSED: {', '.join(unknown)} {'is' if len(unknown) == 1 else 'are'} not "
                "in the client's needs list. A you-said line traces only to statements "
                "record_needs gave an id; otherwise it is designer-added. Nothing was written.")
    stale = [i for i in ids if i in replaced]
    if stale:
        return ("REFUSED: " + ", ".join(f"{i} was replaced by {replaced[i]}" for i in stale)
                + "; the design follows only the latest statement — trace to it. Nothing "
                  "was written.")
    if all(_ASSUMED.match(statements[i]) for i in ids):
        return ("REFUSED: " + ", ".join(ids) + (" is an assumption" if len(ids) == 1 else
                " are assumptions") + ", not something the client said: label the line "
                "designer-added, with your why. Nothing was written.")
    return ""


# p9 (HE fix plan item 7): one write_adr left_out line — "<id>: <need ids> — why" or
# "<id>: none — why"; an em or en dash, or one or two hyphens
_LEFT_OUT_LINE = re.compile(
    r"^([a-z_]+)\s*:\s*(none|S\d+(?:\s*,\s*S\d+)*)\s*(?:—|–|-{1,2})\s*(\S.*)$",
    re.IGNORECASE)


def _left_out_lines(raw: str) -> tuple[dict[str, tuple[list[str], str]], list[str]]:
    """Write_adr's left_out is a free note, never a precondition. The lines in the form
    "<card>: <need ids|none> — why" (a JSON list or one per line) by optional card, and every other line as written.
    It never refuses: a line in another form, an unknown card or an id that is not in the needs is kept as text, because
    notes are optional and nothing else (the design check, the proposal) is held back by them. Was `_parse_left_out`
    (p9, HE fix plan item 7), which refused the whole write for the first wrong line."""
    parsed: dict[str, tuple[list[str], str]] = {}
    extras: list[str] = []
    for line in _split_statements(raw):
        m = _LEFT_OUT_LINE.match(line.lstrip("-* "))
        if m is None or m.group(1) not in OPTIONAL_CARDS:
            extras.append(line)
            continue
        ids = ([] if m.group(2).casefold() == "none"
               else [i.strip().upper() for i in m.group(2).split(",")])
        parsed[m.group(1)] = (ids, m.group(3).strip())
    return parsed, extras


_NO_PACK_GAP = "no research pack is active on this platform"
_NO_PACK_NOTE = (" PROVISIONAL: no research pack is active on this platform, so this "
                 "design cites no research; it stands on the engine's built parts "
                 "alone. Tell the client the design is provisional.")


def _check_research_citation(research, resolved: dict) -> tuple[str, str, str]:
    """``(refusal, note, gap)``: the refusal text when a spec CITES a snapshot
    that is not the active one, a recommendation id the pack does not carry,
    or research while the pack cannot be read; otherwise "" plus the note for
    the brain and the gap to log — "" when the design is properly cited, else
    why it is provisional (owner's decision 2026-10-04, item 7: a design citing
    no research is accepted as provisional, clearly labelled, gap logged;
    FIRST-SLICE check 3). It is never refused for citing nothing."""
    from brain.ext.research import ResearchError
    cited = resolved.get("research")
    try:
        active = research.active_id()
    except ResearchError as exc:
        if cited:
            return (f"REFUSED: the research pack cannot be read ({exc}); the design "
                    "cannot cite research until the operator fixes the pack — "
                    'drop the "research" field and say the design is provisional', "", "")
        gap = f"no research cited; the research pack cannot be read ({exc})"
        return "", (f" PROVISIONAL: {gap}. The design stands on the engine's built "
                    "parts alone; tell the client it is provisional and that the "
                    "operator must fix the pack."), gap
    if not cited:
        if not active:
            return "", _NO_PACK_NOTE, _NO_PACK_GAP
        gap = "no research cited"
        return "", (f" PROVISIONAL: {gap}. The design is accepted as provisional "
                    "until a recommendation id and the snapshot id are cited "
                    "(research_search → research_read → propose again with the "
                    '"research" field). Tell the client it is provisional.'), gap
    if active is None:
        return ("REFUSED: no research pack is active on this platform, so the "
                '"research" field cannot be checked; drop it and say the design is '
                "provisional", "", "")
    if cited["snapshot_id"] != active:
        return (f"REFUSED: the spec cites snapshot {cited['snapshot_id']} but the "
                f"active research snapshot is {active}; look it up again in the active "
                "snapshot and cite that id", "", "")
    try:
        pack = research.reader()
    except ResearchError as exc:
        return f"REFUSED: the active research pack cannot be read ({exc})", "", ""
    known = pack.proposals() if pack is not None else {}
    unknown = [r for r in cited["recommendations"] if r not in known]
    if unknown:
        return (f"REFUSED: recommendation id(s) {', '.join(unknown)} are not in "
                f"snapshot {active}; ids look like budgets.R1 — read the topic card "
                "(research_read topic:<id>) and cite an id it lists", "", "")
    return "", "", ""






