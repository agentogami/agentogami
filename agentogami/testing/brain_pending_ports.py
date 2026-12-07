"""Executable ports of two brain closures that have no native tool yet (05.55 `promote_to_eval`, 05.17 `propose_enhancement`).

Split out of `legacy_brain_tools` in 05.74, which deleted the legacy `@tool` layer: these bodies never used it (plain
functions over the workspace store), so `tests/test_ext_moat.py` and `tests/test_enhancements.py` keep running them
until the native tools land (`agentogami/testing/brain_census.py:pending`); then this module and those two cases retire
with them. It is not part of the product and nothing imports it at runtime.
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path


def promote_to_eval(store, ws_id: str, feedback_id: str, kind: str, question: str, expected: str, difficulty: str,
                    privacy: str, traces_to: str = "") -> str:
    """Turn a real feedback item into a proposed golden-set case (the moat's ratchet, EVAL-CONTRACT section 7).

    """
    from brain.ext.goldenset import BEHAVIORS, DIFFICULTIES
    items = {f["id"]: f for f in store.feedback(ws_id)}
    if feedback_id not in items:
        return (f"no feedback item {feedback_id!r} — promote only real "
                "feedback (its fb_ id is the source_ref the case cites)")
    if difficulty not in DIFFICULTIES:
        return f"difficulty must be one of {DIFFICULTIES}"
    if privacy not in ("normal", "sensitive"):
        return "privacy must be 'normal' or 'sensitive'"
    try:
        exp = json.loads(expected)
    except json.JSONDecodeError as exc:
        return f"expected is not valid JSON ({exc})"
    if len(set(exp) & {"answer", "criteria", "behavior"}) != 1:
        return ("expected must have exactly one of answer / criteria / "
                "behavior")
    if "behavior" in exp:
        if exp["behavior"] not in BEHAVIORS:
            return (f"behavior must be one of {sorted(BEHAVIORS)} — a "
                    "feedback item cannot invent a behavior assertion")
        if exp["behavior"] == "refuses" and not exp.get("forbidden_tool"):
            return "a refuses case must name expected.forbidden_tool"
    case = {"kind": kind, "input": question, "expected": exp,
            "difficulty": difficulty, "provenance": "promoted_feedback",
            "source_ref": feedback_id, "privacy": privacy,
            "traces_to": [t.strip() for t in traces_to.split(",")
                          if t.strip()]}
    store.write_file(ws_id, "eval/proposed-case.json", json.dumps(case, indent=2), "brain")
    return ("proposed from feedback — ask the client to confirm it joins "
            "their test set (then it runs in every future eval).")


# one enhancement request at a time on this host: a workspace is counted once per gap
_ENHANCEMENT_LOCK = threading.Lock()


def _enhancement_needs(ids: list[str], needs: str) -> tuple[dict[str, str], str]:
    """p8, item f: an enhancement request serves statements the client made that are still current — the same rule as a
    you-said line (item c). Ported verbatim from agentogami@16948aec clients/brain/src/brain/tools.py:_enhancement_needs."""
    from brain.tools import _ASSUMED, _parse_needs
    if not ids:
        return {}, ("REFUSED: give need_ids — the ids of the client's statements this "
                    "request serves (e.g. 'S2'). Nothing was written.")
    statements, replaced = _parse_needs(needs)
    unknown = [i for i in ids if i not in statements]
    if unknown:
        return {}, (f"REFUSED: {', '.join(unknown)} {'is' if len(unknown) == 1 else 'are'} "
                    "not in the client's needs list: record the client's words with "
                    "record_needs first. Nothing was written.")
    stale = [i for i in ids if i in replaced]
    if stale:
        return {}, ("REFUSED: " + ", ".join(f"{i} was replaced by {replaced[i]}"
                                            for i in stale)
                    + "; request for the latest statement. Nothing was written.")
    if all(_ASSUMED.match(statements[i]) for i in ids):
        return {}, ("REFUSED: " + ", ".join(ids) + (" is an assumption" if len(ids) == 1
                    else " are assumptions") + ", not something the client asked for. "
                    "Nothing was written.")
    return statements, ""


class ProposeEnhancement:
    """The legacy `propose_enhancement` closure (HE SYSTEM-DESIGN UD-02, item f), kept executable until its native tool exists.

    No native tool does this yet (`brain_census.pending`: "05.17 remaining document migration"), so `tests/test_enhancements.py`
    runs on this port of agentogami@16948aec clients/brain/src/brain/tools.py:_propose_enhancement and its registration. `sent` is the
    set of tool names the brain was sent (the closed set of gaps follows them). Retires when the native tool lands."""

    def __init__(self, store, ws_id: str, sent) -> None:
        from brain import facts
        self.store, self.ws_id = store, ws_id
        self.gaps = facts.enhancement_gaps(frozenset(sent) | {"propose_enhancement"})

    @property
    def gap_enum(self) -> list[str]:
        return sorted(self.gaps)

    @property
    def description(self) -> str:
        return ("When this build cannot meet a need the client stated, after you offered "
                "what it can do now: record the request. need_ids: the client's statement "
                "ids (e.g. 'S2,S5'). gap: one of — "
                + "; ".join(f"{k} ({d})" for k, d in self.gaps.items())
                + ". why_not: why this build cannot. smallest_build: the smallest build "
                  "that would. alternative: what you offered instead. The workspace keeps the "
                  "request in the client's words; the platform's shared list keeps only the "
                  "gap and how many workspaces asked, never the client's words.")

    def _read(self, rel: str) -> str:
        try:
            return self.store.read_file(self.ws_id, rel)
        except Exception:  # noqa: BLE001 — absent file reads as empty
            return ""

    def _append(self, rel: str, block: str) -> None:
        old = self._read(rel)
        joiner = "" if not old or old.endswith("\n") else "\n"
        self.store.write_file(self.ws_id, rel, old + joiner + block, "brain")

    def __call__(self, need_ids: str, gap: str, why_not: str, smallest_build: str, alternative: str) -> str:
        from brain.ext.enhancements import EnhancementList
        gaps, store = self.gaps, self.store
        for value, what in ((why_not, "why this build cannot meet it (why_not)"),
                            (smallest_build, "the smallest build that would (smallest_build)")):
            if not value.strip():
                return f"REFUSED: say {what}. Nothing was written."
        if not alternative.strip():
            return ("REFUSED: first offer what this build can do now, and give it as "
                    "alternative — a request never replaces a supported alternative. Nothing "
                    "was written.")
        if gap not in gaps:
            return (f"REFUSED: {gap!r} is not a gap this platform lists. Name one of: "
                    + "; ".join(f"{k} ({d})" for k, d in gaps.items())
                    + ". Nothing was written.")
        ids = [t.strip() for t in need_ids.split(",") if t.strip()]
        statements, refusal = _enhancement_needs(ids, self._read("needs/user-needs.md"))
        if refusal:
            return refusal
        with _ENHANCEMENT_LOCK:
            numbers = re.findall(r"^## E(\d+) ", self._read("needs/enhancements.md"), re.M)
            eid = f"E{max(map(int, numbers), default=0) + 1}"
            counted_before = any(
                e.get("type") == "enhancement_proposed"
                and e.get("payload", {}).get("gap") == gap
                and e.get("payload", {}).get("counted")
                for e in (json.loads(x) for x in self._read("events.jsonl").splitlines()
                          if x.strip()))
            self._append("needs/enhancements.md",
                         f"## {eid} — {gaps[gap]}\n"
                         + "".join(f"- the client asked: [{i}] {statements[i]}\n" for i in ids)
                         + f"- gap: {gap}\n"
                           f"- why this build cannot: {why_not.strip()}\n"
                           f"- the smallest build that would: {smallest_build.strip()}\n"
                           f"- offered now: {alternative.strip()}\n"
                           f"- platform list: {'already counted' if counted_before else 'counted'}"
                           "\n\n")
            if not counted_before:
                EnhancementList(Path(store.root) / ".platform").count(gap)
            store.record_event(self.ws_id, "enhancement_proposed",
                               {"id": eid, "gap": gap, "need_ids": ids,
                                "counted": not counted_before})
        return (f"recorded {eid} in needs/enhancements.md, in the client's words. The "
                "platform's shared list " + ("already counted this gap for this workspace"
                                             if counted_before else "counted this gap")
                + " — it keeps only the gap, never the client's words. Tell the client: this "
                  "build cannot do it today; what you offered instead; and that the request "
                  "is recorded for the platform. Never say it is planned, coming or ready.")
