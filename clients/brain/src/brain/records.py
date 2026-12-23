"""Conversation-backed READ records (02.02d).

Ported from hermes-agent@0a374d167 run_agent.py:_latest_todo_response,
_tool_response_matches_todo_call and tools/todo_tool.py:TodoStore.restore:
only complete matching assistant-call/result pairs hydrate bounded working state.
Changes: typed SDK messages, immutable per-call values, and canonical call arguments
plus small structured acknowledgments instead of a second durable store. The p9
guards and exact dedupe come from clients/brain/src/brain/tools.py.

04.71 must preserve these canonical pairs (or reinject validated pairs from the
canonical records). projection() is bounded data, never a summary authority or a
new compactor. Part f still owns legacy BrainHost retirement; 05 owns the package move.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, replace
from typing import Any, Iterable

from pydantic_ai.messages import ModelRequest, ModelResponse, RetryPromptPart, SystemPromptPart, ToolCallPart, ToolReturnPart, UserPromptPart

from brain.ext import research_limits
from brain import limits
from brain.buildspec import OPTIONAL_CARDS
from brain.tools import _left_out_lines, _split_statements, _you_said_refusal

# Hermes TodoStore's count/content bounds; existing brain/research caps are tighter.
MAX_RECORDS = 256
MAX_CONTENT_CHARS = 4000
# Living notes are short. One entry is a line or a clause, never a paragraph (generous for Persian, which is not shorter).
FIELD_CAPS = {"statement": 240, "line": 240, "why": 160, "kind": 20, "traces_to": 100, "title": 120, "ladder_path": 200,
              "decision": 400, "alternatives_rejected": 300, "left_out": 2400, "was": 80, "id": 12, "covered_by": 200}
ACTIONS = ("add", "replace", "remove")
MAX_NEEDS_CHARS = limits.BRAIN_NEEDS_MAX_CHARS  # existing p9 bound, shared with the opt-in doc adapter
MAX_BRIEFING_CHARS = limits.BRAIN_BRIEFING_MAX_CHARS
MAX_STATE_BYTES = research_limits.RESEARCH_TOOL_RESULT_MAX_BYTES
MAX_DEPTH = 64  # below the JSON decoder's recursion limit; malformed inputs fail before parsing
RECORD_NAMES = frozenset({"record_needs", "design_decision", "write_adr", "update_briefing"})
_SID = re.compile(r"\[S(\d+)\]")
_REC = re.compile(r"^([a-z_]+)\.R\d+$")
_SNAPSHOT = re.compile(r"^[0-9a-f]{16}$")


@dataclass(frozen=True)
class OpenedRecord:
    snapshot_id: str
    recommendation_id: str
    topic: str
    labels: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class BrainState:
    needs: str = ""
    decisions: tuple[str, ...] = ()
    adrs: tuple[str, ...] = ()
    briefing: str = ""
    revision: int = 0
    opened: tuple[OpenedRecord, ...] = ()
    named_cards: frozenset[str] = frozenset()
    adr_left_out: tuple[tuple[str, tuple[str, ...], str], ...] = ()
    tied_once: tuple[tuple[str, tuple[str, ...]], ...] = ()
    issued: tuple[tuple[str, int], ...] = ()    # The highest S/D/A number ever issued; an id is never reused

    def next_number(self, prefix: str, present: int) -> int:
        return max(present, dict(self.issued).get(prefix, 0)) + 1

    def with_issued(self, prefix: str, number: int) -> "BrainState":
        return replace(self, issued=tuple(sorted({**dict(self.issued), prefix: number}.items())))

    def projection(self, *, needs: bool = True) -> str:
        """Detached bounded state for layer 7 and 04.71's future canonical-pair preservation. WS-B: `needs=False` leaves the
        needs out (at p12 the host sends them once, as their own text block: hosts/buildspec_destination.py `context`)."""
        return _json({**({"needs": self.needs} if needs else {}), "decisions": self.decisions, "adrs": self.adrs,
                      "briefing": self.briefing, "revision": self.revision,
                      "opened": [[r.snapshot_id, r.recommendation_id, r.topic, r.labels] for r in self.opened],
                      "named_cards": sorted(self.named_cards), "adr_left_out": self.adr_left_out,
                      "tied_once": self.tied_once})


class RecordRefused(ValueError):
    pass


def _full_refusal(state: BrainState, changed: BrainState) -> str:
    """The cap stays; the model is told usage, limit and what frees room, then to retry (the known no-effect refusal).

    Ported from hermes-agent@0a374d167 tools/memory_tool_store.py:MemoryStore.add (L288-292) and :replace (L357-360):
    "Memory at X/Y chars. ... would exceed the limit. Consolidate now: ... then retry". needs, decisions and ADRs
    now have replace and remove inside their own tool (Hermes memory tool add/replace/remove), so the message points at
    them and shows which part holds the bytes."""
    used, new = len(state.projection().encode("utf-8")), len(changed.projection().encode("utf-8"))
    part = lambda value: len(_json(value).encode("utf-8"))
    return (f"Nothing was written (safe to retry): workspace records are at {used:,}/{MAX_STATE_BYTES:,} bytes and this write "
            f"would make them {new:,}, which exceeds the materialized state limit. In use: needs {part(state.needs):,}, "
            f"decisions {part(state.decisions):,}, ADRs {part(state.adrs):,}, briefing {part(state.briefing):,} bytes. "
            "Make room, then retry this same write: replace or remove outdated or duplicate entries (record_needs, "
            "design_decision and write_adr take action replace or remove with the entry's id), merge related points into "
            "fewer, shorter entries, or send a shorter briefing with update_briefing. If the records stay full, tell the "
            "client in plain words that the notes are full.")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _bounded_json(raw: Any) -> Any:
    # Hermes checks length BEFORE json.loads (GHSA-5g4g-6jrg-mw3g). Also reject
    # deep nesting before decoding, without treating brackets inside strings as nesting.
    if not isinstance(raw, str) or len(raw) > research_limits.RESEARCH_TOOL_RESULT_MAX_BYTES:
        raise RecordRefused("record is too large")
    try:
        size = len(raw.encode("utf-8"))
    except UnicodeError as error:
        raise RecordRefused("record is not valid JSON") from error
    if size > research_limits.RESEARCH_TOOL_RESULT_MAX_BYTES:
        raise RecordRefused("record is too large")
    depth, quoted, escaped = 0, False, False
    for char in raw:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                raise RecordRefused("record is nested too deeply")
        elif char in "]}":
            depth -= 1
    try:
        return json.loads(raw)
    except (ValueError, TypeError, RecursionError) as error:
        raise RecordRefused("record is not valid JSON") from error


# Every character str.splitlines() (and so the notes' own readers) treats as a line break.
_BREAKS = re.compile("[\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029]+")


def one_line(value: str) -> str:
    """A single-line field never carries a line break: a '### D1 — ' or '- [S1] ' typed inside it would forge an entry
    the file's readers parse back as a second record. Breaks collapse to one space (review, finding 1)."""
    return _BREAKS.sub(" ", value).strip()


def _text(args: dict[str, Any], name: str, *, cap: int = MAX_CONTENT_CHARS, default: str | None = None,
          line: bool = False) -> str:
    value = args.get(name, default)
    if not isinstance(value, str) or len(value) > cap:
        raise RecordRefused(f"{name} must be text within {cap} characters")
    return one_line(value) if line else value.strip()


def _call_args(call: ToolCallPart) -> dict[str, Any]:
    args = _bounded_json(call.args) if isinstance(call.args, str) else call.args
    if type(args) is not dict:
        raise RecordRefused("record arguments must be an object")
    _bounded_arguments(args)
    return args


def _bounded_arguments(args: dict[str, Any]) -> None:
    """Bound JSON's actual encoded size without constructing an unbounded dictionary encoding.

    Hermes's pre-decode raw cap applies to SDK dictionaries too (F1).
    A bounded exact-type walk rejects cycles/depth/non-JSON before streaming the
    stdlib encoder; each string and integer chunk is already bounded at that point.
    """
    limit = research_limits.RESEARCH_TOOL_RESULT_MAX_BYTES
    seen: set[int] = set()
    floor = 0
    def visit(value: Any, depth: int) -> None:
        nonlocal floor
        kind = type(value)
        floor += 1  # every JSON value needs at least one encoded byte
        if floor > limit:
            raise RecordRefused("record is too large")
        if kind in (dict, list):
            depth += 1
            if depth > MAX_DEPTH or id(value) in seen:
                raise RecordRefused("record is nested too deeply or cyclic")
            seen.add(id(value))
            if kind is dict:
                for key, item in value.items():
                    if type(key) is not str:
                        raise RecordRefused("record is not valid JSON")
                    visit(key, depth)
                    visit(item, depth)
            else:
                for item in value:
                    visit(item, depth)
            seen.remove(id(value))
        elif kind is str:
            if len(value) > limit:
                raise RecordRefused("record is too large")
            floor += len(value.encode("utf-8"))
        elif kind is int:
            # Bound before decimal conversion (including Python's own digit limit).
            if value.bit_length() > limit * 4:
                raise RecordRefused("record is too large")
        elif kind is float:
            if not math.isfinite(value):
                raise RecordRefused("record is not valid JSON")
        elif value is not None and kind is not bool:
            raise RecordRefused("record is not valid JSON")
        if floor > limit:
            raise RecordRefused("record is too large")
    try:
        visit(args, 0)
        size = 0
        for chunk in json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":")).iterencode(args):
            size += len(chunk.encode("utf-8"))
            if size > limit:
                raise RecordRefused("record is too large")
    except (UnicodeError, ValueError, TypeError, RecursionError) as error:
        if isinstance(error, RecordRefused):
            raise
        raise RecordRefused("record is not valid JSON") from error


# The refusal of over-long needs names each one, so one call can fix them all. NET-NEW
# (docs/REFERENCE-PARAMETERS.md): at most LONG_SHOWN statements named, each by its first LONG_HEAD_WORDS words (at most
# LONG_HEAD_CHARS characters); the whole refusal stays within LONG_REFUSAL_MAX_CHARS.
LONG_SHOWN = 5
LONG_HEAD_WORDS = 6
LONG_HEAD_CHARS = 40
LONG_REFUSAL_MAX_CHARS = 1_000


def _head(statement: str) -> str:
    words = statement.split()
    head = " ".join(words[:LONG_HEAD_WORDS])
    if len(head) > LONG_HEAD_CHARS:
        head = head[:LONG_HEAD_CHARS].rstrip()
    return head + ("…" if head != statement else "")


def _too_long(items: list[str], *, one: bool) -> str:
    """The refusal of a record_needs call with statements over the limit: which ones (number, first words, length), the limit, and
    what is accepted. The whole call is refused, so the other statements are named as not written either."""
    cap = FIELD_CAPS["statement"]
    long = [(n, s) for n, s in enumerate(items, 1) if len(s) > cap]
    named = "; ".join(f'statement {n} of {len(items)} ("{_head(s)}") is {len(s)} characters' for n, s in long[:LONG_SHOWN])
    more = f"; and {len(long) - LONG_SHOWN} more" if len(long) > LONG_SHOWN else ""
    how = ("Send it shorter: replace takes one statement (add the rest as new needs with action add)." if one else
           "Send each again shorter, or split it into several needs, one per line in statements (one call holds them all)"
           + (", and send the other statements of this call again too." if len(long) < len(items) else "."))
    return (f"Nothing was written: a need is one line of at most {cap} characters, and {named}{more}. {how}")


# At prompt p13 a note over its limit is stored
# cut, never refused for its length. A note is the brain's own working data, not machine truth; the limits still bound what is
# stored and what the tail carries. The cut keeps whole sentences when it can, else whole words, and ends in CUT_MARK; the tool
# result names the note, its length, the limit and the words that were left out (at most CUT_REST_CHARS of them).
CUT_MARK = "…"
CUT_REST_CHARS = 160   # NET-NEW (docs/REFERENCE-PARAMETERS.md): the left-out words a result quotes back, so they can be sent as a note of their own
_SENTENCE_END = re.compile(r"[.;!?؟](?=\s)")


def cut_text(text: str, cap: int) -> tuple[str, str]:
    """(`text` cut to at most `cap` characters, ending in CUT_MARK, the words left out) when it is longer than `cap`, else
    (`text`, ""). The cut is at the last sentence end that keeps at least half of `cap`, else at the last space, else hard."""
    if len(text) <= cap:
        return text, ""
    room = cap - len(CUT_MARK)
    head = text[:room]
    ends = [match.end() for match in _SENTENCE_END.finditer(head) if match.end() >= cap // 2]
    at = ends[-1] if ends else head.rfind(" ") if head.rfind(" ") >= cap // 2 else room
    kept = text[:at].rstrip()
    return kept + CUT_MARK, text[at:].strip()


def cut_note(what: str, length: int, cap: int, rest: str) -> str:
    """The result's line for one note stored cut."""
    quoted = rest if len(rest) <= CUT_REST_CHARS else rest[:CUT_REST_CHARS].rstrip() + CUT_MARK
    return (f"{what} was {length:,} characters, over the {cap:,} of one; it is stored cut, and these words were left out: "
            f"\"{quoted}\"")


def cut_statements(raw: str) -> tuple[str, list[str]]:
    """Record_needs' `statements` with every statement over its limit cut (`cut_text`), as a JSON list the parser reads, and
    the result's lines for each cut one; `raw` itself when nothing is over. The other rules (the count, the tags) stay."""
    if raw.startswith("["):
        try:
            body = _bounded_json(raw)
        except RecordRefused:
            return raw, []
        if not isinstance(body, list) or any(not isinstance(item, str) for item in body):
            return raw, []
    items = [item for item in map(one_line, _split_statements(raw)) if item]
    cap = FIELD_CAPS["statement"]
    if not any(len(item) > cap for item in items):
        return raw, []
    kept, notes = [], []
    for number, item in enumerate(items, 1):
        text, rest = cut_text(item, cap)
        kept.append(text)
        if rest:
            notes.append(cut_note(f"Statement {number} of {len(items)}", len(item), cap, rest))
    return json.dumps(kept, ensure_ascii=False), notes


def _statements(raw: str, *, one: bool = False) -> list[str]:
    if raw.startswith("["):
        body = _bounded_json(raw)
        if not isinstance(body, list) or len(body) > MAX_RECORDS or any(not isinstance(s, str) for s in body):
            raise RecordRefused("statements must be a bounded list of text")
    items = [item for item in map(one_line, _split_statements(raw)) if item]     # JSON-list items may hold line breaks
    if len(items) > MAX_RECORDS:
        raise RecordRefused(f"{len(items)} statements in one call; at most {MAX_RECORDS}. Nothing was written.")
    if any(len(s) > FIELD_CAPS["statement"] for s in items):
        raise RecordRefused(_too_long(items, one=one))
    return items


def _named(*texts: str) -> frozenset[str]:
    return frozenset(c for c in OPTIONAL_CARDS for text in texts
                     if re.search(rf"(?<![A-Za-z0-9_]){c}(?![A-Za-z0-9_])", text))


_NEED_LINE = re.compile(r"^\s*-\s*\[(S\d+)\]")

# RF-06 (review finding B4): what a need is about, a typed tag the brain sets with record_needs and the host reads back for the
# build card's needs-coverage audit (agentogami/hosts/needs_coverage.py). It is the brain's CLAIM, never a coverage fact: the host
# derives how the draft covers the need. A need without a tag is "not classified" on the card. The tag ends the stored line
# (`- [S2] text {kind: live_data; by: lookup_order}`), so every older reader of the line text still reads the text first.
NEED_KINDS = ("knowledge", "live_data", "action", "behavior")
_NEED_TAG = re.compile(r"\s*\{kind: (knowledge|live_data|action|behavior)(?:; by: ([A-Za-z0-9_.:, -]{1,200}))?\}\s*$")
_TOOL_REF = re.compile(r"[A-Za-z0-9_.:-]{1,80}")
MAX_COVERED_BY = 5


def split_need_tag(statement: str) -> tuple[str, str | None, tuple[str, ...]]:
    """(the statement without its tag, the kind or None, the tool names it says cover it) of one stored need's text."""
    found = _NEED_TAG.search(statement)
    if found is None:
        return statement, None, ()
    by = tuple(name for name in (part.strip() for part in (found.group(2) or "").split(",")) if name)
    return statement[:found.start()], found.group(1), by


def need_entries(raw: str) -> list[dict[str, Any]]:
    """The current needs of needs/user-needs.md as {id, text, kind, by}: `text` without its tag (a "(was: ...)" tail stays: the card shows a reworded need as it is), `kind`
    None for a need nobody classified (every need written before RF-06), `by` the tools the brain says cover it."""
    entries = []
    for line in raw.splitlines():
        match = re.match(r"^\s*-\s*\[(S\d+)\]\s*(.*\S)\s*$", line)
        if match:
            body, kind, by = split_need_tag(match.group(2))
            entries.append({"id": match.group(1), "text": _unlabelled(body).strip(), "kind": kind, "by": by})
    return entries


def _need_tag(args: dict[str, Any]) -> tuple[str | None, tuple[str, ...]]:
    """The kind and the covering tool names a record_needs call carries (both optional), validated: an unknown kind, a name that
    is not a plain tool name or too many names is refused by name."""
    kind = args.get("kind")
    if kind is not None and kind not in NEED_KINDS:
        raise RecordRefused(f"kind must be one of {' | '.join(NEED_KINDS)}. Nothing was written.")
    raw = _text(args, "covered_by", cap=FIELD_CAPS["covered_by"], default="", line=True)
    names = tuple(dict.fromkeys(part.strip() for part in raw.split(",") if part.strip()))
    if len(names) > MAX_COVERED_BY or any(not _TOOL_REF.fullmatch(name) for name in names):
        raise RecordRefused(f"covered_by lists up to {MAX_COVERED_BY} tool names of the draft, comma separated (letters, digits, "
                            "_ . : -). Nothing was written.")
    if len(", ".join(names)) > FIELD_CAPS["covered_by"]:
        # the stored tag joins the names with ", ": it must still fit what the reader accepts (_NEED_TAG, 200 characters)
        raise RecordRefused(f"covered_by is longer than {FIELD_CAPS['covered_by']} characters once the names are joined with "
                            "', '. Name fewer or shorter tools. Nothing was written.")
    if names and kind is None:
        raise RecordRefused("covered_by needs a kind (knowledge, live_data, action or behavior). Nothing was written.")
    return kind, names


def _refuse_tag_in_text(statements: list[str]) -> None:
    """A statement never carries the tag itself: the kind and the covering tools come only from the typed fields."""
    if any(_NEED_TAG.search(statement) for statement in statements):
        raise RecordRefused("a statement may not end with a {kind: ...} tag: use the kind and covered_by fields. "
                            "Nothing was written.")


# A kind sent with the purpose row is left out, never refused: the need-by-need audit reads S2 onwards only
PURPOSE_KIND_LEFT_OUT = "S1 is the purpose and carries no kind, so S1 was kept without it"


def _tagged(statement: str, kind: str | None, by: tuple[str, ...]) -> str:
    if kind is None:
        return statement
    return f"{statement} {{kind: {kind}" + (f"; by: {', '.join(by)}" if by else "") + "}"


_LABEL = re.compile(r"^\s*S\d+\s*[:：.)\-–—]\s*(?=\S)", re.IGNORECASE)


def _unlabelled(statement: str) -> str:
    """`statement` without a leading record label such as "S1:" (the live model writes the purpose as "S1: ...", and the note
    already carries its [S1] id). A word that merely starts with S and a number ("S10 cafes") or a label with nothing after
    it is left alone."""
    return _LABEL.sub("", statement, count=1)


def purpose_of(raw: bytes) -> tuple[str | None, str | None]:
    """The purpose statement and its reference, from the exact bytes of needs/user-needs.md.

    The purpose is what the agent is for and who it serves: need S1 (the one the prompt tells the brain to write first;
    it can be replaced but not removed). The confirmation is bound to that statement alone, so a new, changed or removed OTHER need never asks again and
    a real change of the purpose does. A needs file without [S] statements (legacy text) is its own purpose, byte for byte."""
    import hashlib
    text = raw.decode("utf-8")
    if not text.strip():
        return None, None
    found = [(match.group(1), match.group(2)) for line in text.splitlines()
             if (match := re.match(r"^\s*-\s*\[(S\d+)\]\s*(.*\S)\s*$", line))]
    if found:
        purpose = [statement for sid, statement in found if sid == "S1"]
        if len(purpose) != 1:       # other needs but no single S1: there is no purpose to ask about
            return None, None
        # The reference binds the stored line; the text shown has the record label the live model repeats inside it
        # ("- [S1] S1: ...") taken off (lane A, D15).
        return _unlabelled(purpose[0]), "sha256:" + hashlib.sha256(purpose[0].encode("utf-8")).hexdigest()
    return text, "sha256:" + hashlib.sha256(raw).hexdigest()


def _action(args: dict[str, Any]) -> str:
    action = args.get("action", "add")
    if action not in ACTIONS:
        raise RecordRefused("action must be add | replace | remove")
    return action


def _entry_id(args: dict[str, Any], prefix: str, action: str) -> str:
    value = _text(args, "id", cap=FIELD_CAPS["id"], default="", line=True)
    if not re.fullmatch(rf"{prefix}\d+", value):
        raise RecordRefused(f"{action} needs the entry's id, like {prefix}1 (see your notes); nothing was written")
    return value


def _was(args: dict[str, Any]) -> str:
    return _text(args, "was", cap=FIELD_CAPS["was"], default="", line=True)


def _next_id(prefix: str, items: tuple[str, ...], state: BrainState) -> str:
    return f"{prefix}{state.next_number(prefix, max((int(json.loads(item)['id'][1:]) for item in items), default=0))}"


def _index(items: tuple[str, ...], rid: str, what: str) -> int:
    found = [position for position, item in enumerate(items) if json.loads(item).get("id") == rid]
    if len(found) > 1:
        raise RecordRefused(f"{rid} appears {len(found)} times in the {what} notes, so it cannot be edited by id. Nothing was "
                            "written; tell the client the notes need repair.")
    if found:
        return found[0]
    raise RecordRefused(f"{rid} is not a current {what}; use an id from your notes. Nothing was written.")


def _put(items: tuple[str, ...], position: int, record: dict[str, Any] | None) -> tuple[str, ...]:
    return (*items[:position], *(() if record is None else (_json(record),)), *items[position + 1:])


def _adr_derived(adrs: tuple[str, ...]) -> dict[str, Any]:
    """adr_left_out / tied_once from the ADRs that remain (the latest ADR's lines; every card once tied to a need)."""
    latest: dict[str, tuple[list[str], str]] = {}
    tied: dict[str, tuple[str, ...]] = {}
    for item in adrs:
        latest, _ = _left_out_lines(json.loads(item).get("left_out", ""))
        tied.update({c: tuple(ids) for c, (ids, _) in latest.items() if ids})
    return {"adr_left_out": tuple((c, tuple(ids), why) for c, (ids, why) in sorted(latest.items())),
            "tied_once": tuple(sorted(tied.items()))}


def _named_from(decisions: tuple[str, ...], adrs: tuple[str, ...]) -> frozenset[str]:
    texts = [value for item in decisions for key in ("line", "why") for value in (json.loads(item).get(key, ""),)]
    texts += [value for item in adrs for value in json.loads(item).values() if isinstance(value, str)]
    return _named(*texts)


def _transition(state: BrainState, name: str, args: dict[str, Any]) -> tuple[BrainState, dict[str, Any]]:
    refs: list[str] = []
    left_out = ""      # what of the call was not stored, said in the acknowledgement
    changed = state
    action = "add" if name == "update_briefing" else _action(args)
    if name == "record_needs":
        norm = lambda s: " ".join(s.split()).casefold()
        lines_now = state.needs.splitlines()
        kind, by = _need_tag(args)
        if action == "add":
            raw = _text(args, "statements", cap=limits.BRAIN_NEEDS_MAX_CHARS)
            existing = {norm(split_need_tag(line.split("]", 1)[1])[0]) for line in lines_now if "]" in line}
            n = state.next_number("S", max((int(i) for i in _SID.findall(state.needs)), default=0)) - 1
            lines = []
            statements = _statements(raw)
            _refuse_tag_in_text(statements)
            if by and len(statements) > 1:
                raise RecordRefused("covered_by names the tools for one need: send one statement with it. Nothing was written.")
            for statement in statements:
                key = norm(statement)
                if key in existing:
                    continue
                existing.add(key)
                n += 1
                refs.append(f"S{n}")
                if n == 1 and kind is not None:
                    left_out = PURPOSE_KIND_LEFT_OUT
                    lines.append(f"- [S{n}] {statement}")
                    continue
                lines.append(f"- [S{n}] {_tagged(statement, kind, by)}")
            needs = "\n".join(filter(None, (state.needs, "\n".join(lines))))
            if n > MAX_RECORDS:
                raise RecordRefused(f"Needs hold more than {MAX_RECORDS} statements, so no statements accepted (safe to retry). "
                                    "Remove outdated needs with action remove, then retry.")
        else:
            rid = _entry_id(args, "S", action)
            hits = [i for i, line in enumerate(lines_now) if (m := _NEED_LINE.match(line)) and m.group(1) == rid]
            if len(hits) > 1:
                raise RecordRefused(f"{rid} appears {len(hits)} times in the needs, so it cannot be edited by id. Nothing was "
                                    "written; tell the client the notes need repair.")
            if not hits:
                raise RecordRefused(f"{rid} is not a current need; use an id from your notes. Nothing was written.")
            at = hits[0]
            if rid == "S1" and action == "remove":
                raise RecordRefused("S1 is the purpose (what the agent is for and who it serves): replace the purpose instead "
                                    "(action replace, id S1) when it really changes. Nothing was written.")
            refs = [rid]
            if rid == "S1" and kind is not None and action == "replace":
                kind, by, left_out = None, (), PURPOSE_KIND_LEFT_OUT
            if action == "remove":
                del lines_now[at]
            else:
                raw = _text(args, "statements", cap=limits.BRAIN_NEEDS_MAX_CHARS, default="")
                old_body, old_kind, old_by = split_need_tag(lines_now[at].split("]", 1)[1].strip())
                if not raw and left_out:
                    pass       # a kind for S1 alone: there is nothing to store
                elif not raw and (kind is not None or by):
                    # a retag: only the kind and the covering tools of this need change, its text stays byte for byte
                    lines_now[at] = f"- [{rid}] {_tagged(old_body, kind, by)}"
                else:
                    items = _statements(raw, one=True)
                    _refuse_tag_in_text(items)
                    if len(items) != 1:
                        raise RecordRefused("replace takes exactly one statement: the new text of that need. Nothing was written.")
                    others = {norm(split_need_tag(line.split("]", 1)[1])[0]) for i, line in enumerate(lines_now)
                              if i != at and "]" in line}
                    if norm(items[0]) in others:
                        raise RecordRefused("another need already says this; remove this one instead. Nothing was written.")
                    was = _was(args)
                    # a new wording keeps the need's kind and tools unless this call says otherwise (the host still checks them)
                    new_kind, new_by = (kind, by) if kind is not None else (old_kind, old_by)
                    lines_now[at] = f"- [{rid}] " + _tagged(items[0] + (f" (was: {was})" if was else ""),
                                                            None if rid == "S1" else new_kind, new_by)
            needs = "\n".join(lines_now)
        if len(needs) > limits.BRAIN_NEEDS_MAX_CHARS:
            raise RecordRefused(
                f"Needs are at {len(state.needs):,}/{limits.BRAIN_NEEDS_MAX_CHARS:,} chars; this would make them "
                f"{len(needs):,}, which exceeds the conversation limit, so no statements accepted (safe to retry). Replace or "
                "remove outdated needs (action replace or remove with the S id), merge related statements into fewer, "
                "shorter ones and send only what is new, then retry.")
        changed = replace(state, needs=needs)
        if action == "add" and refs:
            changed = changed.with_issued("S", int(refs[-1][1:]))
    elif name == "design_decision":
        if action == "remove":
            position = _index(state.decisions, _entry_id(args, "D", action), "decision")
            refs = [json.loads(state.decisions[position])["id"]]
            decisions = _put(state.decisions, position, None)
        else:
            record = {key: _text(args, key, cap=FIELD_CAPS[key], line=True) for key in ("line", "why", "kind")}
            ids = [s.strip() for s in _text(args, "traces_to", cap=FIELD_CAPS["traces_to"], default="", line=True).split(",") if s.strip()]
            if not record["line"] or not record["why"]:
                raise RecordRefused("a decision needs a short line and a short why")
            if record["kind"] not in {"you-said", "designer-added", "auto"}:
                raise RecordRefused("kind must be you-said | designer-added | auto")
            if record["kind"] == "you-said" and (refusal := _you_said_refusal(ids, state.needs)):
                raise RecordRefused(refusal)
            if action == "add":
                refs = [_next_id("D", state.decisions, state)]
            else:
                position = _index(state.decisions, _entry_id(args, "D", action), "decision")
                refs = [json.loads(state.decisions[position])["id"]]
            record.update(id=refs[0], traces_to=ids)
            if action == "replace" and (was := _was(args)):
                record["was"] = was
            decisions = (*state.decisions, _json(record)) if action == "add" else _put(state.decisions, position, record)
        changed = replace(state, decisions=decisions,
                          named_cards=state.named_cards | _named(*(() if action == "remove" else (record["line"], record["why"]))))
        if action != "add":
            changed = replace(changed, named_cards=_named_from(decisions, state.adrs))
        else:
            changed = changed.with_issued("D", int(refs[0][1:]))
    elif name == "write_adr":
        if action == "remove":
            position = _index(state.adrs, _entry_id(args, "A", action), "ADR")
            refs = [json.loads(state.adrs[position])["id"]]
            adrs = _put(state.adrs, position, None)
        else:
            record = {key: _text(args, key, cap=FIELD_CAPS[key], default="", line=True) for key in
                      ("title", "ladder_path", "decision", "alternatives_rejected")}
            if not record["title"] or not record["decision"]:
                raise RecordRefused("an ADR needs a title and a short decision")
            record["traces_to"] = _text(args, "traces_to", cap=FIELD_CAPS["traces_to"], default="", line=True)
            raw = _text(args, "left_out", cap=FIELD_CAPS["left_out"], default="")
            if raw.startswith("["):
                _statements(raw)  # guard the legacy helper's decoder before it runs
            lines, _ = _left_out_lines(raw)    # Left_out is a note; a wrong line is kept as text, never refused
            if action == "add":
                refs = [_next_id("A", state.adrs, state)]
            else:
                position = _index(state.adrs, _entry_id(args, "A", action), "ADR")
                refs = [json.loads(state.adrs[position])["id"]]
            record.update(id=refs[0], left_out=raw)
            if action == "replace" and (was := _was(args)):
                record["was"] = was
            adrs = (*state.adrs, _json(record)) if action == "add" else _put(state.adrs, position, record)
        if action == "add":
            tied = dict(state.tied_once)
            tied.update({c: tuple(ids) for c, (ids, _) in lines.items() if ids})
            changed = replace(state, adrs=adrs, named_cards=state.named_cards | _named(*record.values()),
                              adr_left_out=tuple((c, tuple(ids), why) for c, (ids, why) in sorted(lines.items())),
                              tied_once=tuple(sorted(tied.items()))).with_issued("A", int(refs[0][1:]))
        else:
            changed = replace(state, adrs=adrs, named_cards=_named_from(state.decisions, adrs), **_adr_derived(adrs))
    elif name == "update_briefing":
        changed = replace(state, briefing=_text(args, "body", cap=limits.BRAIN_BRIEFING_MAX_CHARS))
    else:
        raise RecordRefused("unknown record tool")
    changed = replace(changed, revision=state.revision + 1)
    if len(changed.decisions) > MAX_RECORDS or len(changed.adrs) > MAX_RECORDS:
        raise RecordRefused(f"Workspace records hold {len(state.decisions)} decisions and {len(state.adrs)} ADRs of at most "
                            f"{MAX_RECORDS} each, which exceeds the materialized state limit, so nothing was written. "
                            "Remove outdated entries with action remove (design_decision, write_adr), then retry.")
    if len(changed.projection().encode("utf-8")) > MAX_STATE_BYTES:
        raise RecordRefused(_full_refusal(state, changed))
    # Small acknowledgments cannot be profitably spilled (dispatch.spill.shrinks).
    # Canonical CALLS carry the content; this immutable RESULT authorizes its replay.
    # Older acknowledgements (add) carry no "action" key, so they still replay byte for byte.
    ack = {"brain_record": 1, "tool": name, "revision": changed.revision, "refs": refs}
    if left_out:
        ack["left_out"] = left_out
    return changed, ({**ack, "action": action} if action != "add" else ack)


def _read(state: BrainState, call: ToolCallPart, body: Any) -> BrainState:
    if not isinstance(body, dict) or any(key in body for key in ("error", "truncated", "omitted", "paging")):
        return state
    sid, kind, ref = body.get("snapshot_id"), body.get("kind"), body.get("ref")
    if not isinstance(sid, str) or not _SNAPSHOT.fullmatch(sid) or ref != _call_args(call).get("ref"):
        return state
    shown = [body] if kind == "recommendation" else body.get("proposals") if kind == "topic" else None
    if not isinstance(shown, list) or len(shown) > MAX_RECORDS:
        return state
    opened = {(r.snapshot_id, r.recommendation_id, r.topic): r for r in state.opened}
    topic = ref[6:] if isinstance(ref, str) and ref.startswith("topic:") else ""
    additions = []
    for rec in shown:
        if not isinstance(rec, dict) or any(key in rec for key in ("omitted", "truncated", "paging")):
            return state
        rid = rec.get("id")
        if not isinstance(rid, str) or not (match := _REC.fullmatch(rid)):
            return state
        if kind == "recommendation" and ref != "rec:" + rid:
            return state
        if topic and match.group(1) != topic:
            return state
        labels = tuple((k, rec[k]) for k in ("name", "confidence_label", "basis", "confidence_why")
                       if isinstance(rec.get(k), str) and len(rec[k]) <= MAX_CONTENT_CHARS)
        additions.append(OpenedRecord(sid, rid, match.group(1), labels))
    if kind == "topic":
        if not topic or topic not in OPTIONAL_CARDS and not re.fullmatch(r"[a-z_]+", topic):
            return state
        additions.append(OpenedRecord(sid, "", topic))
    for rec in additions:
        opened[(rec.snapshot_id, rec.recommendation_id, rec.topic)] = rec
    changed = replace(state, opened=tuple(opened[key] for key in sorted(opened)))
    if len(changed.opened) > MAX_RECORDS or len(changed.projection().encode("utf-8")) > MAX_STATE_BYTES:
        return state
    return changed


def _complete(message: ModelResponse) -> bool:
    return message.state == "complete" and message.finish_reason in (None, "stop", "tool_call")


def _paired_calls(messages: Iterable[Any]):
    """Canonical complete pairs; boundaries and consumed/reused IDs never reapply."""
    pending, used = {}, set()
    for message in messages:
        if isinstance(message, ModelResponse):
            pending.clear()
            if not _complete(message):
                continue  # length/content-filter/error responses never authorize records
            for part in message.parts:
                if isinstance(part, ToolCallPart) and part.tool_call_id:
                    if part.tool_call_id in used:
                        pending.pop(part.tool_call_id, None)
                        continue
                    used.add(part.tool_call_id)
                    if part.tool_name in RECORD_NAMES or part.tool_name == "research_read":
                        pending[part.tool_call_id] = part
        elif isinstance(message, ModelRequest):
            for part in message.parts:
                if isinstance(part, (UserPromptPart, SystemPromptPart)):
                    pending.clear()
                elif isinstance(part, RetryPromptPart):
                    pending.pop(part.tool_call_id, None)
                elif isinstance(part, ToolReturnPart):
                    call = pending.pop(part.tool_call_id, None)
                    if call is None or call.tool_name != part.tool_name or part.outcome != "success":
                        continue
                    yield call, part


def _record_states(messages: Iterable[Any]):
    """Reuse the canonical fold for bounded, untrusted search projections (04.69)."""
    state = BrainState()
    for call, part in _paired_calls(messages):
        try:
            body = _bounded_json(part.content)
            if call.tool_name == "research_read":
                state = _read(state, call, body)
            else:
                changed, accepted = _transition(state, call.tool_name, _call_args(call))
                if body != accepted or not isinstance(body, dict) or type(body.get("brain_record")) is not int or type(body.get("revision")) is not int:
                    continue
                state = changed
            yield call, state
        except (RecordRefused, ValueError, TypeError, RecursionError):
            continue


def brain_state(messages: Iterable[Any]) -> BrainState:
    """Pure fold. Boundaries invalidate pending calls; consumed/reused IDs never reapply."""
    state = BrainState()
    for _, state in _record_states(messages):
        pass
    return state


def design_refusal(state: BrainState, resolved: dict[str, Any], research: Any) -> str:
    """p9's reading/table guards, over validated conversation state. (G1): the left-out evidence check is gone; the
    notes are optional and never hold the design check.

    Ported from clients/brain/src/brain/tools.py:_p7_refusal, _p9_left_out_refusal,
    _p8_table_refusal. The citation guard remains the existing pure helper.
    """
    from brain import engine_table
    from brain.tools import _check_research_citation
    # Reuse the legacy pure citation check without exposing store/parser error
    # text (02.03), which can contain private paths or pack content.
    try:
        pack, sid = research.reader(), research.active_id()
    except Exception:
        return "REFUSED: the research pack cannot be read; drop the citation and say the design is provisional" if resolved.get("research") else ""
    class CheckedResearch:
        def reader(self):
            return pack
        def active_id(self):
            return sid
    refusal, _, _ = _check_research_citation(CheckedResearch(), resolved)
    if refusal:
        return refusal
    cited = resolved.get("research")
    enabled = set(resolved["enabled_cards"])
    opened = {(r.snapshot_id, r.recommendation_id): r for r in state.opened if r.recommendation_id}
    if cited:
        missing = [rid for rid in cited["recommendations"] if (cited["snapshot_id"], rid) not in opened]
        if missing:
            return "REFUSED: research_read did not completely show " + ", ".join(missing) + " in a completed prior batch; receive the full read, then call check_spec in your next response; cite only opened records"
        for rid in cited["recommendations"]:
            rec = opened[(cited["snapshot_id"], rid)]
            found = engine_table.row(rid, dict(rec.labels).get("name"))
            if found is not None and (found["topic"] in OPTIONAL_CARDS and found["topic"] not in enabled or engine_table.state(found) == "none"):
                return f"REFUSED: {rid} cites a capability this design does not use or this build does not implement"
    return ""
