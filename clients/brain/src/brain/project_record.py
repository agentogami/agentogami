"""RF-22 (review finding B8): the agent's project record, `PROJECT.md`, and the project folder layout.

One running file per agent workspace that a later session, another engineer or the client can read and continue from
(docs/use-cases/BRAIN-WORKBENCH-DESIGN.md section 4). It has two voices, kept apart:

* **The platform's part** (purpose, builds, self-tests, Go live and a timeline) is derived by the host from engine records
  every time it is read (`agentogami/hosts/project_record.py`). Nothing the model writes reaches it: `render_project` takes the
  facts only as `ProjectFacts`, built by host code from records, and never reads any file for a fact. `PROJECT.md` is not a
  stored file: it is engine-owned in the workspace authority map, so no write surface can plant one, and it is rendered on read.
* **The designer's part** ("Now and next" and "Why") is the brain's, stored in `project/notes.json` (engine-owned path, written
  only by the governed `update_project` tool through the note destination's exact-intent writer). Its text is capped, scanned
  for injection and credential shapes, and refused when it carries a marker of the platform's part. A brain line that only
  looks like a fact ("Build 3 approved") is allowed: it is rendered inside the designer's part, under the designer's label.

Earlier notes (`decision-log.md`, written by `design_decision` and `write_adr`, and `progress-briefing.md`, by
`update_briefing`) are not migrated or rewritten: they are shown inside the designer's part as "Earlier notes", so nothing is
lost and the change is reversible.

`work/` is the folder convention for the brain's own working files (the workbench, RF-19); this module only names it.

WS-C (docs/use-cases/CLAUDE-CODE-STUDY.md section 3.3, structural rules 3, 4 and 5; top-ten items 3 and 5), at prompt p12 only
(`apply_update(p12=True)`; p11 writes and reads exactly as before): a plan written has at most one current step ("now:"), and needs
one unless everything open is "waiting:" (live round 1), and a short
"waiting:" list, refused with how to fix it (a stored plan that breaks the rule still renders; a step marked done stays a note and no
gate reads it); a replaced or removed Why entry moves to an archive (project/why-archive.md), dated, never erased; section tried
appends one dated line to project/tried.md, append-only, with evidence only as the host verified it in this workspace's records
(hosts/project_record.tried_evidence). Both lists are capped and fold their oldest lines into a count. They live in the same
project/notes.json (schema 2, written only when one of them is not empty), so no new store, path or writer is added, and the two
files are rendered on read (brain/project_files.py).

Benchmark (WS-C): hermes-agent@0a374d16 tools/todo_tool.py:TodoStore (statuses pending / in_progress / completed / cancelled; "Only
ONE item in_progress at a time" is a line of the tool's description, never checked; a failed item is cancelled and a revised one
added, so it stays in the list) and tools/memory_tool_store.py:MemoryStore.replace/remove (an entry is erased; a drift guard backs up
a file another writer changed). Ours checks the one current step in code, keeps a dropped approach as a dated tried line and a
replaced reason in the archive.

Pattern from hermes-agent@0a374d16 tools/memory_tool_store.py:MemoryStore (a capped note, an add past the cap refused with
"merge or remove one", entries edited by add / replace / remove) and deepagents@4394bcd libs/deepagents/deepagents/middleware/
memory.py (a project memory file framed as reference material, not instructions). Changes: two voices, the platform's derived
from records and never model-written (docs/refactor/clients/brain.md section 6 rule 1: the brain never writes machine truth).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

PROJECT_PATH = "PROJECT.md"
NOTES_PATH = "project/notes.json"
WORK_DIR = "work/"     # RF-19's workbench files; RF-22 only reserves the convention
LEGACY_DECISIONS = "decision-log.md"
LEGACY_BRIEFING = "progress-briefing.md"

# docs/REFERENCE-PARAMETERS.md section 14 (RF-22 rows), all NET-NEW.
NOW_CAP = 1_200          # "Now and next": about 15 lines, a plan rather than a diary; replaced whole
WHY_CAP = 300            # one "Why" entry
WHY_MAX = 20             # entries; the 21st add is refused with "merge or remove one"
VIEW_CAP = 2_500         # the model view in the per-turn context
VIEW_TIMELINE = 8        # timeline lines in the model view
VIEW_WHY = 8             # newest "Why" entries in the model view
TIMELINE_MAX = 50        # timeline lines in PROJECT.md; older ones fold into a count
LEGACY_SHOWN = 4_000     # characters of an earlier note file shown in PROJECT.md (the file itself is kept whole)
DESIGN_REASONS = 8       # item 7: the newest accepted changes of the draft shown under "Why" (as VIEW_WHY)
# DECISION-NEEDED: at p12 (the default since 2026-11-19) the brain reads an earlier note file only as PROJECT.md shows it, its first
# LEGACY_SHOWN characters (the oldest entries), and the project tree has no path for the rest; the client sees the whole file in Studio
# and nothing is lost. A workspace of the three-note-tools era can hold a long decision log: should project_read offer decision-log.md
# and progress-briefing.md as read-only paths, so the brain can page the whole of it? — see docs/use-cases/BRAIN-P12-CORE.md
# "Existing workspaces and conversations"

# WS-C (docs/use-cases/CLAUDE-CODE-STUDY.md section 3.3, structural rules 3, 4 and 5), prompt p12 only; all NET-NEW
# (docs/REFERENCE-PARAMETERS.md section 14, the WS-C row).
TRIED_PATH = "project/tried.md"            # rendered on read from notes.json (brain/project_files.py TREE)
ARCHIVE_PATH = "project/why-archive.md"    # rendered on read from notes.json
TRIED_CAP = 300          # one tried line, its three parts together: the size of one Why entry
TRIED_MAX = 30           # tried lines kept; the oldest fold into a count (rule 5)
ARCHIVE_MAX = 50         # replaced or removed Why entries kept; the oldest fold into a count (rule 3)
WAITING_MAX = 5          # "waiting:" lines in the plan: what waits on the client, short (rule 4)
EVIDENCE_CHARS = 100     # an evidence argument: an evaluation id, a workbench run's operation id, or workbench
STAMP_CHARS = 64         # a record stamp argument (brain/resume.record_stamp gives 16 hex digits)

PLATFORM_LABEL = "Recorded by the platform from its own records. The designer cannot edit this part."
DESIGNER_LABEL = "Written by the designer. Reasoning and plans, not verified by the platform."
TIMELINE_HEADING = "## Timeline (platform)"
TIMELINE_COVERS = ("Covers the purpose confirmation, approved builds, self-tests (and the designer's own retests of candidate "
                   "changes) and Go live; restores show on the current build line. Advanced › Activity has the rest.")
_BEGIN_PLATFORM, _END_PLATFORM = "<!-- platform:begin -->", "<!-- platform:end -->"
_BEGIN_DESIGNER, _END_DESIGNER = "<!-- designer:begin -->", "<!-- designer:end -->"

# The markers of the platform's part. The designer's text may not carry one (folded: case, spacing and markdown emphasis), so it
# can never look like the start, end or a labelled line of the platform's part.
# The model view's own wording is here too (review RF-22 finding 1): its facts block opens with FACTS_HEADING and names its lines
# "Recent events:", "Current build:", "Self-test:" and "Live:".
_MARKERS = ("recorded by the platform", "the designer cannot edit this part", "timeline (platform)", "platform:begin",
            "platform:end", "designer:begin", "designer:end", "<!--", "from engine records", "trust it over your memory",
            "recent events:", "project-facts", "project-notes", "purpose (s1", "current build:")
# A line that STARTS with a label of the platform's lines (after a list mark or emphasis). Inside a sentence such words are the
# designer's own ("Next: run the self-test: ..."), and the view shows every note line quoted inside the notes block anyway.
_LINE_LABELS = re.compile(r"^[\s>*_#\-+|]*(?:self-test|live|current build|purpose)\s*[*_]*\s*(?:\([^)]*\))?\s*[*_]*:", re.I | re.M)
FACTS_HEADING = "## Project record: platform facts (PROJECT.md)"
NOTES_HEADING = "## Project record: your notes (PROJECT.md)"

_TRACE = re.compile(r"^S\d+(?:\s*,\s*S\d+)*$")
_SID = re.compile(r"\[S(\d+)\]")


class ProjectRefused(ValueError):
    """A refused update_project write: the reason names the field and what to change. Nothing was written."""


def _text_cap(value: str) -> str:
    """The schema says maxLength; an over-long text is refused naming its length and the limit (a generic pydantic message
    would not tell the model what to shorten), as records' field caps are (note_destination._cap)."""
    if len(value) > NOW_CAP:
        raise ValueError(f"text is {len(value):,} characters; the limit is {NOW_CAP:,} (Now and next) and {WHY_CAP:,} for one Why "
                         "entry. Keep the plan, drop the diary. Nothing was written.")
    return value


class ProjectArgs(BaseModel):
    """update_project's arguments (design section 4.3)."""
    model_config = ConfigDict(extra="forbid", strict=True)
    section: Literal["now", "why"]
    action: Literal["add", "replace", "remove"] | None = None
    id: Annotated[str, StringConstraints(max_length=12)] = ""
    text: Annotated[str, Field(json_schema_extra={"maxLength": NOW_CAP}), AfterValidator(_text_cap)] = ""
    kind: Literal["you-said", "designer-added"] | None = None
    traces_to: Annotated[str, StringConstraints(max_length=100)] = ""


def _compact(schema):
    """The p12 schema is sent on every request: no titles and no class text (as project_files and home_tools do)."""
    schema.pop("title", None)
    schema.pop("description", None)
    for prop in schema.get("properties", {}).values():
        prop.pop("title", None)


class ProjectArgsP12(ProjectArgs):
    """WS-C, prompt p12 only: update_project's arguments plus section tried (rule 5), the evidence of a tried line (verified by
    the host, never stored as the brain sent it) and the record stamp of the first change after a reset (rule 10). p11 keeps
    `ProjectArgs`, byte for byte; the destination validates with this superset at both (p11's arguments never carry its fields)."""
    model_config = ConfigDict(extra="forbid", strict=True, json_schema_extra=_compact)
    section: Literal["now", "why", "tried"]
    evidence: Annotated[str, StringConstraints(max_length=EVIDENCE_CHARS)] = ""
    stamp: Annotated[str, StringConstraints(max_length=STAMP_CHARS)] = ""


@dataclass(frozen=True)
class WhyEntry:
    id: str
    text: str
    kind: str
    traces_to: str = ""


@dataclass(frozen=True)
class TriedLine:
    """One line of project/tried.md (rule 5): the brain's three parts, the date the platform stamped and, when the brain named
    one, the evidence the host found for it in this workspace's records (`kind`, `id`); never an id the host did not find."""
    at: str                  # YYYY-MM-DD, the platform's date of the write
    tried: str
    result: str
    dropped: str
    evidence: tuple[str, str] | None = None     # (evaluation | workbench | trial | receipt, its record id)


@dataclass(frozen=True)
class ArchivedWhy:
    """A Why entry that update_project replaced or removed (rule 3): kept, never erased, dated by the platform."""
    id: str
    text: str
    kind: str
    traces_to: str
    at: str                  # YYYY-MM-DD
    how: str                 # replaced | removed


@dataclass(frozen=True)
class Notes:
    """The designer's part as stored in project/notes.json. `unreadable` is True when the file exists but is not a valid
    notes record (a hand edit, a damaged file): it is then shown as empty with that said, never trusted. WS-C: `tried` and
    `archive` (with the counts of their oldest lines folded away) are written at p12 only; a file without them is schema 1."""
    now: str = ""
    why: tuple[WhyEntry, ...] = ()
    next_id: int = 1
    unreadable: bool = False
    tried: tuple[TriedLine, ...] = ()
    tried_folded: int = 0
    archive: tuple[ArchivedWhy, ...] = ()
    archive_folded: int = 0

    @property
    def tried_count(self) -> int:
        return len(self.tried) + self.tried_folded

    @property
    def archive_count(self) -> int:
        return len(self.archive) + self.archive_folded


@dataclass(frozen=True)
class Fact:
    """One timeline line, derived by the host from one engine record. `kind` and `data` let Studio word it in the client's
    language; `text` is the English line PROJECT.md and the model view carry. `ref` is the record's own id."""
    at: str                 # ISO 8601 UTC, "YYYY-MM-DDTHH:MM:SSZ"
    # WS-A: source and serving only in progress/timeline.md; item 6: risk, a named risk the client accepted, there too
    kind: Literal["purpose", "build", "selftest", "live", "source", "serving", "risk"]
    text: str
    ref: str
    data: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ProjectFacts:
    """The platform's part, as the host derived it from engine records. Every field is a record's, never a file's."""
    name: str = ""
    purpose: str | None = None              # S1 as recorded (the designer's words; the confirmation is the client's)
    purpose_confirmed_at: str | None = None
    build: int | None = None                # the committed build's version
    build_approved_at: str | None = None
    self_test: str | None = None            # one line, e.g. "22 of 24 passed (evaluation ev_1, build v4)"
    live: str = "not live"                  # one line from the host's one live fact
    restored: bool = False                  # the committed build was put back by the client's Restore (the binding's pointer)
    timeline: tuple[Fact, ...] = ()


@dataclass(frozen=True)
class DesignReason:
    """Item 7: one accepted change of the draft, from the draft's own records (its evidence log and, for a change to a
    built agent, its improvement history): the setting it derived, what it rests on and its one-line why when it has one. The
    words are the brain's or the client's (data, shown in escaped spans); the kind is the record's."""
    setting: str
    kind: str                      # client_words | page | test
    evidence: str
    why: str | None = None


@dataclass(frozen=True)
class Legacy:
    """Earlier note files, shown in the designer's part as written (never parsed into facts or migrated)."""
    decisions: str | None = None
    briefing: str | None = None


# --------------------------------------------------------------------------------------------------------------------- #
# the designer's part: notes.json and update_project
# --------------------------------------------------------------------------------------------------------------------- #
def parse_notes(text: str | None) -> Notes:
    """project/notes.json as `Notes`; a missing file is empty, an invalid one is empty and `unreadable`."""
    if text is None or not text.strip():
        return Notes()
    try:
        value = json.loads(text)
        keys = {"schema", "now", "why", "next_id"}
        if not isinstance(value, dict) or value.get("schema") not in (1, 2):
            raise ValueError
        if value["schema"] == 2:
            keys |= set(_SCHEMA2)
        if (set(value) != keys or type(value["next_id"]) is not int or value["next_id"] < 1 or not isinstance(value["now"], str)
                or len(value["now"]) > NOW_CAP or not isinstance(value["why"], list) or len(value["why"]) > WHY_MAX):
            raise ValueError
        why = []
        for item in value["why"]:
            if (not isinstance(item, dict) or set(item) != {"id", "text", "kind", "traces_to"}
                    or not all(isinstance(item[key], str) for key in item) or len(item["text"]) > WHY_CAP
                    or not re.fullmatch(r"W\d+", item["id"]) or item["kind"] not in ("you-said", "designer-added")):
                raise ValueError
            why.append(WhyEntry(item["id"], item["text"], item["kind"], item["traces_to"]))
        if len({entry.id for entry in why}) != len(why):
            raise ValueError
        if value["schema"] == 1:
            return Notes(value["now"], tuple(why), value["next_id"])
        return Notes(value["now"], tuple(why), value["next_id"], tried=_parse_tried(value["tried"]),
                     tried_folded=_count(value["tried_folded"]), archive=_parse_archive(value["archive"]),
                     archive_folded=_count(value["archive_folded"]))
    except (ValueError, TypeError, KeyError, RecursionError):
        return Notes(unreadable=True)


# WS-C: the keys schema 2 adds (written only at p12, when a tried line or an archived reason exists).
_SCHEMA2 = ("tried", "tried_folded", "archive", "archive_folded")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
EVIDENCE_KINDS = ("evaluation", "workbench", "trial", "receipt")   # RF-18b: a trial its run; a dry run its receipt


def _count(value) -> int:
    if type(value) is not int or value < 0:
        raise ValueError
    return value


def _parse_tried(items) -> tuple[TriedLine, ...]:
    if not isinstance(items, list) or len(items) > TRIED_MAX:
        raise ValueError
    out = []
    for item in items:
        if (not isinstance(item, dict) or set(item) != {"at", "tried", "result", "dropped", "evidence"}
                or not all(isinstance(item[key], str) for key in ("at", "tried", "result", "dropped"))
                or not _DAY.fullmatch(item["at"]) or len(item["tried"]) + len(item["result"]) + len(item["dropped"]) > TRIED_CAP):
            raise ValueError
        evidence = item["evidence"]
        if evidence is not None and (not isinstance(evidence, dict) or set(evidence) != {"kind", "id"}
                                     or evidence["kind"] not in EVIDENCE_KINDS or not isinstance(evidence["id"], str)
                                     or not 0 < len(evidence["id"]) <= EVIDENCE_CHARS):
            raise ValueError
        out.append(TriedLine(item["at"], item["tried"], item["result"], item["dropped"],
                             None if evidence is None else (evidence["kind"], evidence["id"])))
    return tuple(out)


def _parse_archive(items) -> tuple[ArchivedWhy, ...]:
    if not isinstance(items, list) or len(items) > ARCHIVE_MAX:
        raise ValueError
    out = []
    for item in items:
        if (not isinstance(item, dict) or set(item) != {"id", "text", "kind", "traces_to", "at", "how"}
                or not all(isinstance(item[key], str) for key in item) or len(item["text"]) > WHY_CAP
                or not re.fullmatch(r"W\d+", item["id"]) or item["kind"] not in ("you-said", "designer-added")
                or not _DAY.fullmatch(item["at"]) or item["how"] not in ("replaced", "removed")):
            raise ValueError
        out.append(ArchivedWhy(item["id"], item["text"], item["kind"], item["traces_to"], item["at"], item["how"]))
    return tuple(out)


def dump_notes(notes: Notes) -> str:
    value = {"schema": 1, "now": notes.now, "next_id": notes.next_id,
             "why": [{"id": e.id, "text": e.text, "kind": e.kind, "traces_to": e.traces_to} for e in notes.why]}
    if notes.tried or notes.tried_folded or notes.archive or notes.archive_folded:
        # WS-C: schema 2 only when there is something of p12's to keep, so a file p11 writes stays byte for byte as before (and a
        # p11 write after a p12 one keeps the p12 parts: parse_notes reads them and this writes them back)
        value.update(schema=2, tried_folded=notes.tried_folded, archive_folded=notes.archive_folded,
                     tried=[{"at": t.at, "tried": t.tried, "result": t.result, "dropped": t.dropped,
                             "evidence": None if t.evidence is None else {"kind": t.evidence[0], "id": t.evidence[1]}}
                            for t in notes.tried],
                     archive=[{"id": a.id, "text": a.text, "kind": a.kind, "traces_to": a.traces_to, "at": a.at, "how": a.how}
                              for a in notes.archive])
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1) + "\n"


def _fold(text: str) -> str:
    return " ".join(text.replace("*", "").replace("_", " ").casefold().split())


def check_text(text: str, *, where: str) -> None:
    """Refuse the designer's text that could be mistaken for the platform's part, or that must never be stored."""
    from agentogami.api import looks_like_secret, scan_memory_content
    folded = _fold(text)
    marker = next((m for m in _MARKERS if _fold(m) in folded), None)
    if marker is None and (line := _LINE_LABELS.search(text)) is not None:
        marker = line.group(0).strip(" >*_#-+|")
    if marker is not None:
        raise ProjectRefused(f"{where} contains \"{marker}\", a marker of the platform's part of the project record, which only "
                             "the platform writes. Say it in your own words without it. Nothing was written.")
    if looks_like_secret(text):
        raise ProjectRefused(f"{where} looks like it holds a credential. Never write a key, token or password into the "
                             "project record. Nothing was written.")
    threat = scan_memory_content(text)
    if threat is not None:
        raise ProjectRefused(f"{where} was refused by the injection check ({threat}). Nothing was written.")


# WS-C (rule 4): a plan line that names a step's state, after any list mark, number, check box or emphasis: done, now, next, or
# waiting (on the client). Only "now" is counted for the one current step; "waiting" lines are capped.
_STEP = re.compile(r"^[\s>*_\-+|]*(?:\d+[.)]\s*)?(?:\[[ xX>~]?\]\s*)?[*_]*(done|now|next|waiting)[*_]*\s*:", re.I | re.M)
_TRIED_LINE = re.compile(r"\s*tried\s*:\s*(?P<tried>[^;\n]*?)\s*;\s*result\s*:\s*(?P<result>[^;\n]*?)\s*;\s*dropped\s*:\s*"
                         r"(?P<dropped>[^\n]*?)\s*", re.I)
# Review WS-C M3: the refusals say the parser's own rule (each step on its own line, a line starting with its state; a part of a
# tried line holds no ";"); the parser is not loosened.
# Live round 1 (fix 11): a plan whose only open item waits on the client (no step of the brain's own: no now:, no next:) is whole.
NO_CURRENT_STEP = ("The plan has no current step. A plan needs one \"now: <the step you work on now>\" line or, when everything waits "
                   "on the client, at least one \"waiting:\" line and no \"next:\" line. Write each step on its own line, starting "
                   f"with done:, now:, next: or waiting: (at most {WAITING_MAX} waiting: lines). A step marked done stays your note: "
                   "the platform's facts say what is built, tested or live. Nothing was written.")
TRIED_FORM = ("one line: \"tried: <what you tried>; result: <what happened>; dropped: <why you dropped it>\", and no part may "
              "contain \";\"")


def plan_problem(text: str) -> str | None:
    """WS-C (rule 4): why a plan breaks the shape, or None. Checked only when a plan is written at p12: a stored plan that breaks
    it still renders, and the rule applies on its next write."""
    found = list(_STEP.finditer(text))
    states = [match.group(1).casefold() for match in found]
    now, waiting, nexts = states.count("now"), states.count("waiting"), states.count("next")
    if now == 0 and not (waiting and not nexts):
        # uc01 live findings, problem 3: the line to copy, from the designer's own words (its first "next:" step is a step of its
        # own, so it is the current one, fix 11); a plan with no step at all keeps the refusal as it was
        first = next((match for match in found if match.group(1).casefold() == "next"), None)
        if first is None:
            return NO_CURRENT_STEP
        step = " ".join(text[first.end():].split("\n", 1)[0].split())   # its one line: the whole plan is NOW_CAP-bounded
        return NO_CURRENT_STEP.replace(" Nothing was written.", f" Your first \"next:\" step is your own, so it is the current "
                                       f"one: write that line as \"now: {step}\". Nothing was written.")
    if now > 1:
        return (f"The plan marks {now} steps \"now:\"; exactly one step is current. Keep one \"now:\" line and mark the others "
                "\"next:\" or \"done:\", each step on its own line. Nothing was written.")
    if waiting > WAITING_MAX:
        return (f"The plan has {waiting} \"waiting:\" lines; at most {WAITING_MAX}. Merge what waits on the client into fewer "
                "\"waiting:\" lines. Nothing was written.")
    return None


# The first plan of a new project was refused once on every model, before
# the model had seen the form. A step written after the end of a sentence on the same line ("... written. now: ... next: ...") is
# put on its own line, and when no step is current the first "next:" step is marked "now:" (fix 11's own rule: a step of the
# designer's own is the current one). The plan is stored in that form only when the result passes `plan_problem`; two current
# steps, or none at all, stay refused by name.
_INLINE_STEP = re.compile(r"(?<=[.;!?)])[ \t]+(?=[*_]*(?:done|now|next|waiting)[*_]*\s*:)", re.I)


def _canonical_plan(text: str) -> tuple[str, str, str | None]:
    """(the plan in the form the rule accepts, what changed in words or "", why it is still refused or None)."""
    split = "\n".join(part.rstrip().removesuffix(";").rstrip() for line in text.split("\n") for part in _INLINE_STEP.split(line))
    how = ["with each step on its own line"] if split != text else []
    problem = plan_problem(split)
    if problem is not None and problem.startswith("The plan has no current step"):
        first = next((m for m in _STEP.finditer(split) if m.group(1).casefold() == "next"), None)
        if first is not None:
            split = split[:first.start(1)] + "now" + split[first.end(1):]
            how.append('with your first "next:" step marked "now:"')
            problem = plan_problem(split)
    if problem is not None:
        return text, "", problem
    current = next(m for m in _STEP.finditer(split) if m.group(1).casefold() == "now")
    line = split[current.start():].split("\n", 1)[0].strip()
    return split, f'stored {" and ".join(how)}; the current step is "{line}"', None


def _p12_only(args) -> None:
    """At p11 none of p12's arguments is offered (`ProjectArgs`): a call that carries one is refused, never half applied."""
    if args.section == "tried" or args.evidence or args.stamp:
        raise ProjectRefused("This prompt version keeps only section now and section why. Nothing was written.")


def apply_update(old: str | None, raw_args: dict, needs: str = "", *, p12: bool = False, today: str | None = None,
                 evidence: tuple[str, str] | None = None, cut: bool = False) -> tuple[str, str]:
    """The new project/notes.json for one update_project call and its result line, or `ProjectRefused`.

    WS-C, at prompt p12 only (`p12`): the plan has at most one current step, and one unless everything open waits on the client
    (rule 4); a Why entry that is replaced or removed
    moves to the archive, dated `today` (rule 3); section tried appends one dated line, with `evidence` only as the host verified
    it (rule 5: the brain's `evidence` argument alone is never stored). At p11 everything is as before, byte for byte.
    at prompt p13 only (`cut`): a Why entry over WHY_CAP and a tried line over TRIED_CAP are stored cut, never refused for
    their length; the result says what was left out (brain.records.cut_text)."""
    args = ProjectArgsP12.model_validate(raw_args)
    if not p12:
        _p12_only(args)
    notes = parse_notes(old)
    if notes.unreadable:
        raise ProjectRefused("The project notes file cannot be read, so it was not changed. Tell the client the project "
                             "notes need repair. Nothing was written.")
    text = args.text.strip()
    if args.evidence and args.section != "tried":
        raise ProjectRefused("evidence belongs to a tried line (section tried). Nothing was written.")
    if args.section == "tried":
        return _add_tried(notes, args, text, today=today, evidence=evidence, cut=cut)
    if args.section == "now":
        if args.action not in (None, "replace") or args.id or args.kind or args.traces_to:
            raise ProjectRefused("section now is replaced whole: send only text (an empty text clears it). Nothing was written.")
        if len(text) > NOW_CAP:
            raise ProjectRefused(f"text is {len(text):,} characters; the limit for Now and next is {NOW_CAP:,}. Keep the plan, "
                                 "drop the diary. Nothing was written.")
        stored = ""
        if text:
            check_text(text, where="text")
            if p12 and plan_problem(text) is not None:
                canonical, stored, problem = _canonical_plan(text)     # An unambiguous plan is stored in the canonical form
                if problem is not None and not cut:
                    raise ProjectRefused(problem)
                if problem is not None:
                    # The plan is the brain's note, so it is stored as written; the result says what its form lacks
                    said = problem.replace(" Nothing was written.", "").rstrip(".")
                    stored = "stored as written, though " + said[:1].lower() + said[1:]
                else:
                    text = canonical
        if not text:
            return dump_notes(replace(notes, now=text)), "now and next cleared"
        return dump_notes(replace(notes, now=text)), "now and next replaced" + (f", {stored}" if stored else "")
    action = args.action or "add"
    if action == "remove":
        if not args.id or text or args.kind or args.traces_to:
            raise ProjectRefused("action remove takes only the id of the entry (W<n>). Nothing was written.")
        if not any(entry.id == args.id for entry in notes.why):
            raise ProjectRefused(f"There is no Why entry {args.id}. Nothing was written.")
        kept = replace(notes, why=tuple(e for e in notes.why if e.id != args.id))
        if p12:
            gone = next(e for e in notes.why if e.id == args.id)
            kept = _archived(kept, gone, today=today, how="removed")
            return dump_notes(kept), f"{args.id} removed (kept in {ARCHIVE_PATH})"
        return dump_notes(kept), f"{args.id} removed"
    if not text:
        raise ProjectRefused("A Why entry needs text: the choice and its reason in one or two sentences. Nothing was written.")
    said = ""
    if cut and len(text) > WHY_CAP:
        from brain.records import cut_note, cut_text
        whole = text
        text, rest = cut_text(whole, WHY_CAP)
        said = "; " + cut_note("the Why entry", len(whole), WHY_CAP, rest)
    if len(text) > WHY_CAP:
        raise ProjectRefused(f"text is {len(text):,} characters; the limit for one Why entry is {WHY_CAP:,}. Shorten it to the "
                             "choice and its reason. Nothing was written.")
    # A replace keeps the entry's attribution unless it is sent again (review RF-22 finding 8): "you said; S2" never turns into
    # "designer added" by omission. The S ids are checked against the current needs on every write, a kept trace too.
    previous = next((e for e in notes.why if e.id == args.id), None) if action == "replace" else None
    kind = args.kind or (previous.kind if previous else "designer-added")
    traces = (", ".join(part.strip() for part in args.traces_to.split(",")) if args.traces_to.strip()
              else previous.traces_to if previous and not args.kind else "")
    if traces and not _TRACE.fullmatch(traces):
        raise ProjectRefused("traces_to lists need ids like \"S2, S16\". Nothing was written.")
    if kind == "you-said":
        if not traces:
            raise ProjectRefused("A you-said entry names the client's needs it comes from in traces_to (\"S2, S16\"). "
                                 "Nothing was written.")
        known = {f"S{number}" for number in _SID.findall(needs)}
        missing = [sid for sid in traces.split(", ") if sid not in known]
        if missing:
            raise ProjectRefused(f"traces_to names {', '.join(missing)}, which the current needs do not have. Nothing was "
                                 "written.")
    check_text(text, where="text")
    if action == "add":
        if args.id:
            raise ProjectRefused("action add takes no id: the platform gives the next W id. Nothing was written.")
        if len(notes.why) >= WHY_MAX:
            raise ProjectRefused(f"Why already has {WHY_MAX} entries, the limit. Merge or remove one (action replace or "
                                 "remove with its id), then add. Nothing was written.")
        entry = WhyEntry(f"W{notes.next_id}", text, kind, traces)
        if any((e.text, e.kind, e.traces_to) == (entry.text, entry.kind, entry.traces_to) for e in notes.why):
            same = next(e.id for e in notes.why if e.text == entry.text)
            raise ProjectRefused(f"This is already recorded as {same}. Nothing was written.")
        return dump_notes(replace(notes, why=(*notes.why, entry), next_id=notes.next_id + 1)), f"{entry.id} recorded{said}"
    if not args.id or not any(entry.id == args.id for entry in notes.why):
        raise ProjectRefused(f"action replace needs the id of an existing Why entry{f' ({args.id} is not one)' if args.id else ''}."
                             " Nothing was written.")
    why = tuple(WhyEntry(e.id, text, kind, traces) if e.id == args.id else e for e in notes.why)
    previous = next(e for e in notes.why if e.id == args.id)
    if p12 and why != notes.why:
        # rule 3: the replaced words move to the archive (a replace that changes nothing archives nothing: G5 answers it)
        return (dump_notes(_archived(replace(notes, why=why), previous, today=today, how="replaced")),
                f"{args.id} replaced (the old words are kept in {ARCHIVE_PATH}){said}")
    return dump_notes(replace(notes, why=why)), f"{args.id} replaced{said}"


def _today(today: str | None) -> str:
    if today is None or not _DAY.fullmatch(today):
        raise ProjectRefused("The platform could not date this line, so nothing was written. Try again.")
    return today


def _archived(notes: Notes, entry: WhyEntry, *, today: str | None, how: str) -> Notes:
    """`notes` with `entry` added to the archive, its oldest lines folded into the count past `ARCHIVE_MAX` (rule 3)."""
    archive = (*notes.archive, ArchivedWhy(entry.id, entry.text, entry.kind, entry.traces_to, _today(today), how))
    folded = max(0, len(archive) - ARCHIVE_MAX)
    return replace(notes, archive=archive[folded:], archive_folded=notes.archive_folded + folded)


def _fit_tried(parts: tuple[str, str, str]) -> tuple[tuple[str, str, str], str]:
    """The three parts of a tried line cut, the longest first, until together they are within TRIED_CAP, and the result's
    line for what was left out ("" when nothing was)."""
    from brain.records import CUT_MARK, cut_note, cut_text
    fitted, whole = list(parts), sum(map(len, parts))
    left = []
    while sum(map(len, fitted)) > TRIED_CAP:
        longest = max(range(3), key=lambda index: len(fitted[index]))
        over = sum(map(len, fitted)) - TRIED_CAP
        kept, rest = cut_text(fitted[longest], max(len(CUT_MARK) + 1, len(fitted[longest]) - over))
        if kept == fitted[longest]:
            break
        fitted[longest] = kept
        left.append(rest)
    return tuple(fitted), (cut_note("the tried line", whole, TRIED_CAP, " … ".join(left)) if left else "")


def _add_tried(notes: Notes, args, text: str, *, today: str | None, evidence: tuple[str, str] | None,
               cut: bool = False) -> tuple[str, str]:
    """Rule 5: one dated tried line appended; the oldest past `TRIED_MAX` fold into the count. Append-only: no id, no edit."""
    if args.action not in (None, "add") or args.id or args.kind or args.traces_to:
        raise ProjectRefused("Tried lines are append-only: send only text (and evidence when you have it); a line stays as "
                             "written, so add a new one when you learn more. Nothing was written.")
    match = None if "\n" in text else _TRIED_LINE.fullmatch(text)
    if match is None or not all(match.group(part) for part in ("tried", "result", "dropped")):
        raise ProjectRefused(f"A tried line is {TRIED_FORM}. Nothing was written.")
    parts = tuple(" ".join(match.group(part).split()) for part in ("tried", "result", "dropped"))
    said = ""
    if cut and sum(map(len, parts)) > TRIED_CAP:
        parts, said = _fit_tried(parts)
        said = f"; {said}" if said else ""
    if sum(map(len, parts)) > TRIED_CAP:
        raise ProjectRefused(f"The tried line is {sum(map(len, parts)):,} characters; the limit is {TRIED_CAP}. Keep what was "
                             "tried, what happened and why it was dropped, short. Nothing was written.")
    check_text(text, where="text")
    if args.evidence.strip() and evidence is None:
        # never stored as if verified: only the host's own lookup becomes evidence
        if not cut:
            raise ProjectRefused(f"The evidence {args.evidence.strip()!r} was not found in this agent's records. Nothing was written.")
        # The line is the brain's note, so it is stored, without the evidence the host could not find
        said += (f"; the evidence {args.evidence.strip()[:100]!r} is not in this agent's records, so the line is stored without "
                 "evidence")
    line = TriedLine(_today(today), *parts, evidence=evidence)
    if any((t.tried, t.result, t.dropped) == parts for t in notes.tried):
        raise ProjectRefused("This tried line is already recorded. Nothing was written.")
    tried = (*notes.tried, line)
    folded = max(0, len(tried) - TRIED_MAX)
    kept = replace(notes, tried=tried[folded:], tried_folded=notes.tried_folded + folded)
    shown = f" with evidence {evidence[0]} {evidence[1]}" if evidence else ""
    return dump_notes(kept), f"tried line {kept.tried_count} recorded in {TRIED_PATH}{shown}{said}"


# --------------------------------------------------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------------------------------------------------- #
def _line(text: str | None, limit: int = 400) -> str:
    """One display line: whitespace folded, cut at `limit` with a marker."""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


def _block(text: str) -> str:
    """The designer's text as Markdown that cannot open a heading, a quote or an HTML comment of its own: a line that starts
    with '#' or '>' is escaped, and '<!--' is shown as text."""
    lines = []
    # Only '#', '>' and '<!--' are escaped (review RF-22 finding 10): setext underlines, tables and look-alike letters pass. That
    # is safe where this is shown today: Studio draws the parts from the structured view, and "Now and next" goes through
    # StreamingMarkdown (HTML off) inside the designer's box; the raw markdown is only shown in a <pre>. A future reader that
    # renders this markdown must keep the two parts apart by the host's markers, never by the text.
    for raw in text.replace("<!--", "&lt;!--").splitlines():
        stripped = raw.lstrip()
        lines.append(("\\" + stripped) if stripped[:1] in ("#", ">") else raw)
    return "\n".join(lines).strip()


def _day(at: str | None) -> str:
    return (at or "")[:10]


def _minute(at: str) -> str:
    return at[:16].replace("T", " ")


def header_lines(facts: ProjectFacts) -> list[str]:
    purpose = ("not recorded yet" if not facts.purpose else
               f"\"{_line(facts.purpose, 240)}\" · " + (f"confirmed by the client {_day(facts.purpose_confirmed_at)}"
                                                      if facts.purpose_confirmed_at else "not yet confirmed by the client"))
    build = ("none yet" if facts.build is None else
             f"v{facts.build}" + (f" (approved {_day(facts.build_approved_at)})" if facts.build_approved_at else "")
             + (", restored by the client" if facts.restored else ""))
    return [f"**Purpose (S1, as the designer recorded it):** {purpose}", f"**Current build:** {build}",
            f"**Self-test:** {facts.self_test or 'none of the current build yet'}", f"**Live:** {facts.live}"]


def timeline_line(fact: Fact) -> str:
    return f"- {_minute(fact.at)} {fact.text} ({fact.ref})"


STAMP_LINE = "**Record stamp:** {stamp}"
_FORGED_STAMP = re.compile(r"record\s*stamp\s*:", re.I)


def render_project(facts: ProjectFacts, notes: Notes, legacy: Legacy = Legacy(), pointers: str | None = None,
                   stamp: str | None = None, reasons: tuple[DesignReason, ...] = ()) -> str:
    """PROJECT.md, whole. The platform's part comes only from `facts`; the designer's part only from `notes` and `legacy`.
    WS-A: `pointers` is the platform's pointer line to the project tree (brain/project_files.pointer_line), shown after the header
    facts; None (Studio's read and every p11 read) renders the file byte for byte as before. WS-C (review I2): `stamp`, given only
    by project_read at p12, is the record stamp, shown as one line of the platform's part after the pointer line; every other
    "Record stamp:" in the file (a client's or the designer's words) is made inert first, so the platform's line is the only one.
    Item 7: `reasons`, given only by project_read, are the draft's accepted changes (`DesignReason`, newest last), the
    newest `DESIGN_REASONS` shown under "Why" after the designer's own entries; none renders the file byte for byte as before."""
    if stamp is not None:
        plain = _FORGED_STAMP.sub("record stamp -", render_project(facts, notes, legacy, pointers, reasons=reasons))
        at = plain.index("\n" + TIMELINE_HEADING)    # the end of the header lines (the first heading is the platform's own)
        return plain[:at] + STAMP_LINE.format(stamp=stamp) + "  \n" + plain[at:]
    title = _line(facts.name, 128).lstrip("#").strip() or "Agent"
    shown = facts.timeline[-TIMELINE_MAX:]
    folded = len(facts.timeline) - len(shown)
    out = [f"# {title}: project record", "", _BEGIN_PLATFORM, f"> {PLATFORM_LABEL}", "", *(f"{line}  " for line in header_lines(facts)),
           *([f"**{pointers}**  "] if pointers else []), "", TIMELINE_HEADING, f"_{TIMELINE_COVERS}_"]
    if folded:
        out.append(f"- {folded} earlier events, see Advanced › Activity.")
    out += [timeline_line(fact) for fact in shown] or ["- Nothing recorded yet."]
    out += [_END_PLATFORM, "", _BEGIN_DESIGNER, f"> {DESIGNER_LABEL}", "", "## Now and next"]
    if notes.unreadable:
        out.append("_The designer's notes file could not be read; it is shown as empty._")
    out.append(_block(notes.now) if notes.now else "_Nothing written yet._")
    out += ["", "## Why (decisions)"]
    out += [f"- {e.id} ({'you said' if e.kind == 'you-said' else 'designer added'}"
            f"{'; ' + e.traces_to if e.traces_to else ''}): {_line(e.text, WHY_CAP + 50)}" for e in notes.why] or (
        [] if reasons else ["_None yet._"])
    out += _design_log(reasons)
    for heading, text in (("Earlier decisions (decision-log.md, kept as written)", legacy.decisions),
                          ("Earlier briefing (progress-briefing.md, kept as written)", legacy.briefing)):
        if text and text.strip():
            cut = text.strip()
            more = f"\n\n_Cut at {LEGACY_SHOWN:,} of {len(cut):,} characters; the whole file is kept in the workspace._" \
                if len(cut) > LEGACY_SHOWN else ""
            out += ["", f"### {heading}", _block(cut[:LEGACY_SHOWN]) + more]
    out.append(_END_DESIGNER)
    return "\n".join(out) + "\n"


_EVIDENCE_WORDS = {"client_words": "the client's words", "page": "a page", "test": "a test"}
DESIGN_LOG_HEADING = ("### From the design log (each change you made with propose_agent_ops that landed, with its evidence; "
                      "your words, as data)")


def _design_log(reasons: tuple[DesignReason, ...]) -> list[str]:
    """Item 7: the newest `DESIGN_REASONS` accepted changes, oldest first; every word in its own escaped span (rule 1: a
    setting, an evidence or a why can neither close its span, open a heading nor end a part of the file)."""
    if not reasons:
        return []
    from brain.project_files import name_span
    shown = reasons[-DESIGN_REASONS:]
    out = ["", DESIGN_LOG_HEADING]
    if len(reasons) > len(shown):
        out.append(f"- ({len(reasons) - len(shown)} earlier changes are not shown here; the client sees each one in Studio's "
                   "Advanced › Build record)")
    for reason in shown:
        kind = _EVIDENCE_WORDS.get(reason.kind, "unknown evidence")
        out.append(f"- {name_span(reason.setting, 80, 'design-reason')} rests on {kind}: "
                   f"{name_span(reason.evidence, 300, 'design-reason')}"
                   + (f"; why: {name_span(reason.why, 200, 'design-reason')}" if reason.why else ""))
    return out


def _quoted(text: str) -> list[str]:
    """The designer's text in the model view: every line quoted ('| '), so no note line can stand as a line of its own."""
    return ["| " + line for line in text.splitlines()] or ["| "]


WORKSPACE_LINE = "Workspace id, for tools that ask for workspace_id: {wid}"


def model_view(facts: ProjectFacts, notes: Notes, legacy: Legacy = Legacy(), *,
               workspace_id: str | None = None) -> tuple[str, str]:
    """The brain's per-turn view of PROJECT.md as two texts, the platform's facts and the designer's notes, which the host sends as
    two separate data blocks with their own tags (review RF-22 finding 1: one block let a note forge a second facts part). Together
    at most `VIEW_CAP` characters; the facts are small by structure and the notes are cut first. `workspace_id`, given only
    by the host at p12 from the run's own workspace, is the facts' first line, so the brain never guesses it or asks the client."""
    facts_lines = [*([WORKSPACE_LINE.format(wid=workspace_id)] if workspace_id else []),
                   *(line.replace("**", "") for line in header_lines(facts))]
    recent = facts.timeline[-VIEW_TIMELINE:]
    if recent:
        facts_lines.append("Recent events:")
        facts_lines += [timeline_line(fact) for fact in recent]
    facts_text = "\n".join(facts_lines)
    head = ["Written by you with update_project: reasoning and plans, not verified by the platform. Each line is quoted."]
    if notes.unreadable:
        head.append("The notes file could not be read.")
    head.append("Now and next:")
    head += _quoted(notes.now) if notes.now else ["(empty)"]
    why = [f"- {e.id} ({'you said' if e.kind == 'you-said' else 'designer added'}{'; ' + e.traces_to if e.traces_to else ''}): "
           f"{_line(e.text, WHY_CAP)}" for e in notes.why[-VIEW_WHY:]]
    older = (f"({len(notes.why) - VIEW_WHY} older Why entries are not shown here; the client sees the whole record in Studio)"
             if len(notes.why) > VIEW_WHY else None)
    tail = []
    if (legacy.decisions or "").strip() or (legacy.briefing or "").strip():
        # True in any conversation (review RF-22 round 2): a new conversation may not show these files to the brain at all.
        tail.append("This workspace also keeps earlier decisions and a briefing (decision-log.md, progress-briefing.md) from "
                    "before the project record; the client sees them in Studio. Do not restate them from memory.")

    def notes_text(why_lines):
        body = head + (["Why:", *([older] if older else []), *why_lines] if why_lines or older else []) + tail
        return "\n".join(body)
    room = VIEW_CAP - len(facts_text)
    text = notes_text(why)
    marker = "\n[cut here; the client sees the whole record in Studio]"
    while why and len(text) > room:
        why.pop(0)
        older = (f"(older Why entries are not shown here; the client sees the whole record in Studio)")
        text = notes_text(why)
    if len(text) > room:
        text = text[:max(room - len(marker), 0)] + marker
    return facts_text, text


# The brain keeps its notes as files on its workbench, written with the ws_ tools; the notes part of the model
# view is cut to the same VIEW_CAP the update_project notes have. (owner, 2026-11-25): the files are the designer's choice
# under work/notes/ (the prompt offers BUSINESS.md, INTENT.md, PLAN.md and PROGRESS.md; none is required). The view quotes PLAN.md
# and PROGRESS.md when they exist (the newest part of PROGRESS.md when it is long) and names every other notes file with its size;
# a file that was not written is not mentioned.
WORK_NOTES_DIR = "work/notes/"
QUOTED_NOTES = ("PLAN.md", "PROGRESS.md")
WORK_NOTES_HEAD = "Your notes in work/notes/, as you wrote them: not verified by the platform. Each quoted line is a line of a file."
WORK_NOTES_NONE = "No notes in work/notes/."
WORK_NOTES_CUT = "\n[cut here; ws_read the file for the rest]"
PROGRESS_CUT_HEAD = "PROGRESS.md (its newest lines):"


def _named(name: str, text: str) -> str:
    count = len(text.splitlines())
    return f"{name}: {count} line{'' if count == 1 else 's'}, not quoted here."


def work_notes_view(notes: dict[str, str] | None, room: int) -> str:
    """The notes part of the p14 model view, at most `room` characters (the facts take the rest of VIEW_CAP): `notes` maps each
    file under work/notes/ (its name there) to its text. PLAN.md, then PROGRESS.md, quoted line by line; every other file named with
    its size. When both quoted files do not fit, PROGRESS.md keeps at least half of what is left, by its newest whole lines, and the
    plan is cut at its end with a line that says so. One line when there is no notes file."""
    notes = {name: text for name, text in (notes or {}).items() if isinstance(text, str)}
    if not notes:
        return WORK_NOTES_NONE
    head = "\n".join([WORK_NOTES_HEAD, *(_named(name, text) for name, text in sorted(notes.items()) if name not in QUOTED_NOTES)])
    plan = "\n".join(["PLAN.md:", *_quoted(notes["PLAN.md"].strip("\n"))]) if "PLAN.md" in notes else ""
    progress_lines = _quoted(notes["PROGRESS.md"].strip("\n")) if "PROGRESS.md" in notes else []
    progress = "\n".join(["PROGRESS.md:", *progress_lines]) if progress_lines else ""
    left = room - len(head)
    parts = [part for part in (plan, progress) if part]
    if sum(len(part) + 1 for part in parts) <= left:
        return "\n".join([head, *parts])
    if progress:
        keep = max(left - min(len(plan) + 1, left // 2), 0) if plan else left
        kept, size = [], len(PROGRESS_CUT_HEAD) + 1
        for line in reversed(progress_lines):
            if size + len(line) + 1 > keep:
                break
            kept.insert(0, line)
            size += len(line) + 1
        progress = "\n".join([PROGRESS_CUT_HEAD if len(kept) < len(progress_lines) else "PROGRESS.md:", *kept]) if kept else ""
    if plan:
        room_plan = left - (len(progress) + 1 if progress else 0) - 1
        if len(plan) > room_plan:
            plan = plan[:max(room_plan - len(WORK_NOTES_CUT), 0)] + WORK_NOTES_CUT
    return "\n".join([head, *(part for part in (plan, progress) if part)])[:room]
