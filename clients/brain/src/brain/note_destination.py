"""05.17 note destination (design 7.3, 8.3-8.4; D134).

Like build_destination.py, keep host-bound storage separate from the public
@tool declaration so hosts never import the client API through a destination.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from brain import records
from brain.build_destination import BrainBuildDestination, ToolOutcome
from brain.knowledge_map import MAP_CAP, MAP_PATH, validate_knowledge_map
from brain.lessons import LESSONS_CAP, LESSONS_PATH, _WRITE_CHECK, validate_lessons
from brain.project_record import NOTES_PATH as PROJECT_NOTES_PATH, ProjectArgs, ProjectArgsP12, ProjectRefused, apply_update
from brain.ext.workspace import WorkspaceBusy, WorkspaceError, _BrainNoteChanged, _BrainNoteRenderRefused, _MAX_FILE


def _cap(name):
    """A field with its cap. The JSON schema still says maxLength; an over-long value is refused with the field, its length and
    the limit named (a generic pydantic message would not tell the model what to shorten)."""
    cap = records.FIELD_CAPS[name]

    def check(value: str) -> str:
        if len(value) > cap:
            raise ValueError(f"{name} is {len(value):,} characters; the limit is {cap:,}. Shorten it to one short line or "
                             "clause. Nothing was written.")
        return value
    return Annotated[str, Field(json_schema_extra={"maxLength": cap}), AfterValidator(check)]


_PATHS = {"record_needs": "needs/user-needs.md", "design_decision": "decision-log.md",
          "write_adr": "decision-log.md", "update_briefing": "progress-briefing.md",
          "update_lessons": LESSONS_PATH, "update_knowledge_map": MAP_PATH,
          "update_project": PROJECT_NOTES_PATH}   # RF-22: the designer's part of PROJECT.md
# The notes loaded to the model as untrusted text: their write is published only under the host's current-authority check.
_SCANNED = ("update_lessons", "update_knowledge_map")


_CHANGED = ("Nothing was written: the workspace notes changed after this write was prepared (another note write "
            "landed first). Retry this same write now; it will be applied to the current notes.")


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Living(_Args):
    # Add, replace or remove one entry by its stable id, inside the same tool (Hermes memory tool shape).
    action: Literal["add", "replace", "remove"] = "add"
    id: _cap("id") = ""
    was: _cap("was") = ""


class NeedsArgs(_Living):
    statements: Annotated[str, StringConstraints(max_length=records.MAX_NEEDS_CHARS)] = ""
    # RF-06 (review finding B4): what the need is about, for the build card's needs-coverage audit. The host derives how the
    # draft covers it; covered_by is only the brain's claim of which tool does, and the host checks it against the draft.
    kind: Annotated[Literal["knowledge", "live_data", "action", "behavior"] | None, Field(description=(
        "What this need is about. live_data: answers need the client's current records (an order, an account, stock, a price "
        "list that changes). action: the agent must do or change something (book, refund, update, send). knowledge: facts "
        "from the client's documents or pages. behavior: how the agent speaks or what it refuses (tone, language, rules). "
        "Leave it out when unsure: the build card then says the need was not classified. Not for S1."))] = None
    covered_by: _cap("covered_by") = Field(default="", description=(
        "The tool name(s) of the draft that cover this need, comma separated, for live_data and action needs. The build card "
        "checks the names against the draft: a name the draft does not have shows the need as not built."))


class DecisionArgs(_Living):
    line: _cap("line") = ""
    why: _cap("why") = ""
    kind: _cap("kind") = ""
    traces_to: _cap("traces_to") = ""


class AdrArgs(_Living):
    title: _cap("title") = ""
    ladder_path: _cap("ladder_path") = ""
    decision: _cap("decision") = ""
    alternatives_rejected: _cap("alternatives_rejected") = ""
    traces_to: _cap("traces_to") = ""
    left_out: _cap("left_out") = ""


class BriefingArgs(_Args):
    # Keep the legacy p9 tool argument, text (D134's READ tool uses body).
    text: Annotated[str, StringConstraints(max_length=records.MAX_BRIEFING_CHARS)]


class LessonsArgs(_Args):
    text: Annotated[str, StringConstraints(max_length=LESSONS_CAP)]


class KnowledgeMapArgs(_Args):
    text: Annotated[str, StringConstraints(max_length=MAP_CAP)]


_MODELS = {"record_needs": NeedsArgs, "design_decision": DecisionArgs,
           "write_adr": AdrArgs, "update_briefing": BriefingArgs, "update_lessons": LessonsArgs,
           "update_knowledge_map": KnowledgeMapArgs, "update_project": ProjectArgs}
# WS-C: what the destination validates a prepared call with. p12's update_project binding sends `ProjectArgsP12`, a superset of
# p11's model (the declared schema of each prompt stays its own: `_MODELS` above is what the tool declares at p11).
_VALIDATE = {**_MODELS, "update_project": ProjectArgsP12}


def _p13() -> bool:
    """The brain's notes are stored cut, never refused for form, at prompt p13 only (read at call time)."""
    from brain import tool_text
    return tool_text.at_p13()


# A stored note that no longer agrees with its operation (a file edited outside the governed write, an operation never settled): the
# brain cannot repair that, so the refusal says not to retry and gives the one sentence for the client (live ra1: it retried twice).
_UNSETTLED = ("workspace records require reconciliation before another typed write. Nothing was written, and a retry gets the same "
              "answer. Tell the client once: \"I could not save this note, because this workspace's saved notes need a check on our "
              "side; I keep what you said in our conversation and carry on.\" Then go on with the design without this tool.")


def stored_args(name, args):
    """The arguments a typed note is stored with, and the lines its result adds for what was left out: a need over its limit
    is stored cut, never refused for its length. The write (at p13) and the host's replay of the typed records
    (hosts/brain.py:_workspace_records) both render through this, because the operation row keeps the brain's own arguments: a
    replay from those alone read every cut write as a changed record, and the workspace refused each later typed write (live ra1).
    It changes nothing a write at p12 stored, since p12 refused such a need and the needs parser strips the text anyway."""
    if name != "record_needs" or not args.get("statements"):
        return args, []
    statements, cut = records.cut_statements(args["statements"].strip())
    return {**args, "statements": statements}, cut


def _p12() -> bool:
    """WS-C: the project record's structural rules run at prompt p12 only (read at call time, as the host's p12 lines are)."""
    from brain import tool_text
    return tool_text.PROMPT in tool_text.P12_SURFACE


def _today() -> str:
    """The platform's date for a line it stamps (UTC)."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class BrainNoteDestination:
    """The existing authenticated workspace binding, rechecked on every send."""
    def __init__(self, bound: BrainBuildDestination):
        self.bound = bound
        self.store, self.workspace_id = bound.store, bound.workspace_id
        self._snapshot = None

    def record_version(self):
        """Current typed journal and files, read under the existing writer."""
        paths = {_PATHS[name] for name in records.RECORD_NAMES}
        return (tuple(event.get("payload", {}).get("checksum") for event in self.store._events(self.workspace_id)
                if event.get("type") == "brain_note_written" and event.get("payload", {}).get("path") in paths),
            tuple((rel, self._hash(self._read(rel))) for rel in sorted(paths)))

    def _read(self, rel):
        path = self.store._proposal_path(self.workspace_id, rel)
        if not path.exists():
            return None
        if not path.is_file() or path.stat().st_size > _MAX_FILE:
            raise WorkspaceError("brain note is not a bounded regular file")
        return self.store.read_file(self.workspace_id, rel)

    @staticmethod
    def _hash(content):
        return None if content is None else "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()

    def resource(self, name):
        self.bound._status(self.workspace_id)
        return f"brain:workspace:{self.workspace_id}:{'lessons' if name == 'update_lessons' else _PATHS[name]}"

    def preconditions(self, name):
        with self.store.writer(self.workspace_id):
            self.bound._status(self.workspace_id)
            result = {"note_hash": self._hash(self._read(_PATHS[name]))}
            if name in ("design_decision", "write_adr"):
                result["needs_hash"] = self._hash(self._read("needs/user-needs.md"))
            return result

    def has_record(self, action):
        """Whether this operation already has a record in the notes: a journal receipt, or a started intent (a crash between
        its file and its receipt). Such a write is a replay, and the store answers it from its own record."""
        name = action.prepared.tool
        if name not in _PATHS:
            return False
        wid, store = self.workspace_id, self.store
        with store.writer(wid):
            self.bound._status(wid)
            intent = store._brain_note_intent(wid, _PATHS[name])
            return (intent is not None and intent["key"] == action.idempotency_key) or any(
                event.get("type") == "brain_note_written"
                and event.get("payload", {}).get("operation_key") == action.idempotency_key
                for event in store._events(wid))

    def unchanged(self, action):
        """The ok text when this write equals what is already there, else None. Only reads; never writes.

        The write is rendered the way `execute` renders it, against the current note, and compared with it: an equal result
        (a briefing already saying this, needs all recorded, a replace with the same words, a decision already on the log) has
        nothing to record. A write that `has_record` is never skipped: it is a replay."""
        name = action.prepared.tool
        if name not in _PATHS or (action.prepared.tool_version, action.prepared.resource_key) != ("1", self.resource(name)):
            return None
        args = _VALIDATE[name].model_validate(dict(action.prepared.args)).model_dump()
        if _p13():
            args, _ = stored_args(name, args)
        rel, wid, store = _PATHS[name], self.workspace_id, self.store
        if self.has_record(action):
            return None
        with store.writer(wid):
            old, needs = self._read(rel), self._read("needs/user-needs.md")
        try:
            content, _ = _render(name, args, old, needs or "", today=_today())
        except Exception:       # a refused or unreadable write is execute's to answer
            return None
        before = old or ""
        if content == before:
            return "Already up to date: this write changes nothing, so nothing was recorded."
        if name in ("design_decision", "write_adr") and args.get("action", "add") == "add":
            # An add that only repeats an entry already on the log (same words under a new id) changes nothing either.
            blocks = _blocks(content)
            added = _strip_id(blocks[-1][1])
            for rid, text in blocks[:-1]:
                if rid and _strip_id(text) == added:
                    return f"Already recorded as {rid}: this write changes nothing, so nothing was recorded."
        return None

    def execute(self, action, *, check=None, evidence=None, notes=()):
        """`evidence` (WS-C): the host's verified (kind, id) of a tried line's evidence argument, or None. `notes` (p13): lines
        the result carries after its own, such as evidence that was not found and so not stored."""
        name = action.prepared.tool
        if name in _SCANNED:
            check = check or _WRITE_CHECK.get()
        if name not in _PATHS or (action.prepared.tool_version, action.prepared.resource_key) != (
                "1", self.resource(name)):
            raise WorkspaceError("brain note destination binding changed")
        args = _VALIDATE[name].model_validate(dict(action.prepared.args)).model_dump()
        cut = []
        if _p13():
            args, cut = stored_args(name, args)
        if _p13() and name == "update_lessons":
            # A lesson file that breaks the form is stored in the form, never refused for it (lessons.fit_lessons)
            from brain.lessons import fit_lessons
            text, cut = fit_lessons(args["text"])
            args = {**args, "text": text}
        if name in _SCANNED:
            try:
                self.store._validate_scanned_note(_PATHS[name], args["text"])
            except WorkspaceError as error:
                return ToolOutcome.no_effect_failure(model_result=str(error))
        try:
            records._bounded_arguments(args)
        except records.RecordRefused as error:
            return ToolOutcome.no_effect_failure(model_result=str(error))
        wid, store, rel = self.workspace_id, self.store, _PATHS[name]
        with store.writer(wid):
            self.bound._status(wid)
            if check is not None:
                try:
                    check()
                except WorkspaceBusy as error:
                    # The host's check met a busy lock before any intent or note was written:
                    # a known refusal the model may retry, never an unknown outcome (design 7.6). A busy later in the
                    # write may follow an intent, so it stays the destination's ordinary error there.
                    return ToolOutcome.no_effect_failure(model_result=f"Nothing was written ({error}). Retry this "
                                                                      "same write shortly.")
            def prepare(old):
                # This callback runs ONLY before persisting a new intent. A
                # partial write or lost acknowledgement never rerenders it.
                needs = self._read("needs/user-needs.md")
                if name in ("design_decision", "write_adr") and action.prepared.preconditions.get("needs_hash") != self._hash(needs):
                    raise _BrainNoteChanged("brain needs changed since preparation")
                if name in records.RECORD_NAMES and self._snapshot is not None:
                    # A concurrent note write or external edit invalidates the
                    # authenticated fold. Refuse before creating any intent;
                    # dispatch can prepare again against current state.
                    if self.record_version() != self._snapshot.version:
                        raise _BrainNoteChanged("brain records changed since binding")
                    if not self._snapshot.settled:
                        raise records.RecordRefused(_UNSETTLED)
                    # Size the same current needs the renderer uses, including
                    # legacy display data. This check grants no typed authority;
                    # hydration still requires authentic operation receipts.
                    state = replace(self._snapshot.state, needs=(needs or "").rstrip("\n"))
                    records._transition(state, name,
                        {"body": args["text"]} if name == "update_briefing" else args)
                return _render(name, args, old, needs or "",
                               () if self._snapshot is None else self._snapshot.state.issued, today=_today(), evidence=evidence,
                               notes=(*cut, *notes))
            try:
                receipt = store.write_brain_note(wid, rel, action.idempotency_key,
                    binding=[name, "1", action.prepared.resource_key], args=dict(action.prepared.args),
                    preconditions=dict(action.prepared.preconditions), prepare=prepare, check=check)
            except (records.RecordRefused, _BrainNoteRenderRefused) as error:
                return ToolOutcome.no_effect_failure(model_result=str(error))
            except _BrainNoteChanged:
                # Raised only before an intent exists: nothing was written, so this is a known refusal (not an unknown
                # outcome, no reconciliation) and the model can read the notes again and retry.
                return ToolOutcome.no_effect_failure(model_result=_CHANGED)
        return ToolOutcome.success(receipt=receipt, model_result=receipt["model_result"])


_BLOCK_HEAD = re.compile(r"^### (?:(D\d+) — |(A\d+) ADR — )")


def _blocks(text):
    """decision-log.md as [(id or None, block text)]: a block starts at a '### ' line; text before the first is id None."""
    blocks = []
    for line in text.splitlines(keepends=True):
        if line.startswith("### ") or not blocks:
            match = _BLOCK_HEAD.match(line)
            blocks.append([match and (match.group(1) or match.group(2)), ""])
        blocks[-1][1] += line
    return [(rid, body if body.endswith("\n") else body + "\n") for rid, body in blocks]


def _strip_id(block):
    """A block without its id, to tell an entry from a copy of it."""
    return _BLOCK_HEAD.sub("### ", block, count=1)


def _by_id(items, rid):
    found = [record for record in map(json.loads, items) if record["id"] == rid]
    if len(found) != 1:
        raise records.RecordRefused(f"{rid} appears {len(found)} times in the notes, so it cannot be edited by id. "
                                    "Nothing was written; tell the client the notes need repair.")
    return found[0]


def _decision_block(record):
    return (f"### {record['id']} — {record['line']}\n- why: {record['why']}\n- kind: {record['kind']}\n"
            f"- traces_to: {', '.join(record['traces_to']) or '—'}\n" + (f"- was: {record['was']}\n" if record.get("was") else ""))


def _adr_block(record, needs):
    lines, extras = records._left_out_lines(record["left_out"])    # A free note; a line in another form stays as text
    return (f"### {record['id']} ADR — {record['title']}\n"
            + (f"- ladder: {record['ladder_path']}\n" if record["ladder_path"] else "")
            + f"- decision: {record['decision']}\n"
            + (f"- rejected: {record['alternatives_rejected']}\n" if record["alternatives_rejected"] else "")
            + "".join(f"- left out: {card}: {', '.join(ids) or 'none'} — {why}\n" for card, (ids, why) in lines.items())
            + "".join(f"- left out: {line}\n" for line in extras)
            + f"- traces_to: {record['traces_to'] or '—'}\n" + (f"- was: {record['was']}\n" if record.get("was") else ""))



def _render(name, args, old, needs, issued=(), *, today=None, evidence=None, notes=()):
    """`notes` are added to the result line (what a p13 write stored cut, or did not store); see `_render_text`."""
    content, result = _render_text(name, args, old, needs, issued, today=today, evidence=evidence)
    if not notes:
        return content, result
    return content, result.rstrip(".") + ". " + " ".join(line if line.endswith(".") else line + "." for line in notes)


def _render_text(name, args, old, needs, issued=(), *, today=None, evidence=None):
    """Adapted from clients/brain/src/brain/tools.py:make_brain_tools (p9).

    Preserve legacy Markdown, acknowledgements, exact dedupe and references. Reuse D134/Hermes's bounded validator; never
    execute the legacy closures or swallow unreadable files as empty notes. an entry is added, replaced or removed
    by its stable id, so decision-log.md carries the ids (### D1, ### A1 ADR) and the old text does not stay."""
    if name == "update_lessons":
        return validate_lessons(args["text"]), "lessons replaced"
    if name == "update_knowledge_map":
        return validate_knowledge_map(args["text"]), "knowledge map replaced"
    if name == "update_project":
        # RF-22: only the designer's part; the platform's part of PROJECT.md is derived from engine records on read.
        try:
            return apply_update(old, args, needs, p12=_p12(), today=today, evidence=evidence, cut=_p13())
        except ProjectRefused as error:
            raise records.RecordRefused(str(error)) from None
    action = args.get("action", "add")
    if name == "record_needs":
        state = records.BrainState(needs=(old or "").rstrip("\n"), issued=issued)
    else:
        found = _blocks(old or "")
        state = records.BrainState(needs=needs, issued=issued,
            decisions=tuple(records._json({"id": rid}) for rid, _ in found if rid and rid[0] == "D"),
            adrs=tuple(records._json({"id": rid}) for rid, _ in found if rid and rid[0] == "A"))
    changed, accepted = records._transition(state, name,
        {"body": args["text"]} if name == "update_briefing" else args)
    if name == "record_needs":
        refs = accepted["refs"]
        if action != "add":
            result = f"{'replaced' if action == 'replace' else 'removed'} {refs[0]}"
        else:
            skipped = len(records._statements(args["statements"].strip())) - len(refs)
            if refs:
                result = "recorded " + ", ".join(refs) + (f" (skipped {skipped} already-recorded)" if skipped else "")
            else:
                result = (f"nothing new — {skipped} statement(s) already recorded with stable ids; do not re-record them"
                          if skipped else "nothing to record")
        if accepted.get("left_out"):
            result += f". {accepted['left_out']}."
        return changed.needs + ("\n" if changed.needs else ""), result
    if name == "update_briefing":
        return changed.briefing + "\n", "briefing replaced"
    rid = accepted["refs"][0]
    is_decision = name == "design_decision"
    block = None
    if action != "remove":
        block = (_decision_block(_by_id(changed.decisions, rid)) if is_decision
                 else _adr_block(_by_id(changed.adrs, rid), needs))
    what = "decision" if is_decision else "ADR"
    result = {"add": f"{what} {rid} landed on the canvas" if is_decision else f"ADR {rid} recorded",
              "replace": f"{what} {rid} replaced", "remove": f"{what} {rid} removed"}[action]
    found = _blocks(old or "")
    if action == "add":
        found.append((rid, block))
    else:
        found = [(i, block) if i == rid and action == "replace" else (i, text) for i, text in found
                 if not (i == rid and action == "remove")]
    return "".join(text for _, text in found), result


@dataclass(frozen=True)
class _BoundNotes:
    destination: BrainNoteDestination
    run_id: str
    generation: int
    check: object = None
    # WS-C, bound by the host at prompt p12 only (hosts/brain_notes.py); None elsewhere:
    evidence: object = None    # async (argument) -> (kind, id) of a record of this workspace and person, or ProjectRefused
    catch_up: object = None    # async (stamp) -> None when the change may go on, else the refusal text (hosts/brain_resume.py)
    holds_secret: object = None  # (text) -> True when the repo's credential check finds a secret-shaped literal (rule 8)
