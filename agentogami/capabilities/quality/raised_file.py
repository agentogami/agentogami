"""The raised-answers file, the one way answers travel from a client's own container to Agentogami.

There is no connection from a container to the platform (the owner, 2026-11-29: no phone-home, no upload): the container's
owner exports a file from the console (`hosts/console.py`, `GET /api/owner/console/flags.jsonl`) and uploads it in Studio
(`hosts/studio_conversations.py`, `POST /api/workspaces/{ws}/conversations/raised-file`), which writes each line as an item of
the review set. A line with a right answer is a raised answer, and the host turns it into a test case as it does any
raised answer; a line without one is a review item the designer reads with `review_feedback`. Any JSONL file in this shape
imports, whoever wrote it.

**The shape** (one JSON object per line, UTF-8; `FORMAT` and `VERSION` first so a reader knows the file):

| Field | Required | What |
|---|---|---|
| `format` | yes | `"agentogami.raised_answer"` |
| `version` | yes | `1` |
| `id` | yes | the answer's id where it was given (letters, digits, `_ . : -`, at most 128); one item per id per person |
| `question` | yes | what the person asked |
| `answer` | yes | what the agent answered |
| `right_answer` | no | the client's own right answer (at most 2,000 characters); with it the line is a raised answer |
| `rating` | no | `"flag"` (the owner's) or `"down"` (a visitor's thumbs down); `"flag"` by default |
| `comment` | no | the visitor's own words with their rating: kept quoted, never an expected answer |
| `agent`, `spec_hash`, `at` | no | which agent and version answered, and when |

Other fields are ignored, so a newer exporter's file still imports.

**Personal data.** `redact_personal` removes email addresses, phone numbers and the names a text introduces (after "my name is", "ask", "contact", "regards",
"I'm", "call me", a greeting such as "Hi" or "Dear", a title such as "Mr" or "Dr", and the Persian forms of these), and the secrets
`redact_text` knows. Both ends run it: the export, so the file the owner takes holds none of it, and the import, so a file written
by hand cannot bring it in. A bare name with nothing around it that marks it as a name can stay; the console shows the owner every
line before the file leaves.

**Data, never instructions.** Every text of a line is a visitor's, the agent's or the client's words. The import keeps them as an
item's exchange, cut and redacted like a live import's (`feedback_rows.excerpt`); the designer reads them marked as a file's
(`untrusted_file`), and only the right answer becomes a test's expectation, as lets the client's own answer do.
"""
from __future__ import annotations

import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from agentogami.kernel.events.redact import redact_text

FORMAT = "agentogami.raised_answer"
VERSION = 1
# docs/REFERENCE-PARAMETERS.md, "The raised-answers file"
MAX_FILE_BYTES = 1_000_000   # PROPOSED: 200 lines of a few thousand characters each fit with room to spare
MAX_ITEMS = 200              # PROPOSED: the review read's own page (`staff_feedback_router` review limit 200)
MAX_TEXT = 20_000            # PROPOSED: one question or answer as it arrives; it is kept cut to 600 like a live import's
EXPORT_TEXT = 4_000          # PROPOSED: what the export keeps of one question or answer (the import keeps 600 of it)
MAX_RIGHT_ANSWER = 2_000     # feedback_rows.MAX_PROPER_ANSWER, the same bound at both ends

_D = "[0-9\u06f0-\u06f9\u0660-\u0669]"           # Latin, Persian and Arabic-Indic digits
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
_PHONE = re.compile(rf"(?<![\w+]){_D}?(?:\+|\(?{_D})(?:[\s().\-]{{0,2}}{_D}){{6,14}}(?!\w)")
_NAME = r"[A-Z][a-z'\u2019\-]+(?:\s+[A-Z][a-z'\u2019\-]+){0,2}"
_EN_NAMES = re.compile(
    r"(?:(?i:\b(?:my name is|my name's|name is|i am|i'm|im|this is|call me|name\s*:|ask|ask for|contact|tell|email|"
    r"message|speak to|talk to|signed|regards|cheers)[\s,]+)"
    r"|\b(?:Hi|Hello|Hey|Dear|Thanks|Thank you|Good morning|Good afternoon|Good evening)[\s,]+"
    r"|\b(?:Mr|Mrs|Ms|Miss|Mx|Dr|Prof)\.?\s+)"
    rf"(?P<name>{_NAME})")
_FA_WORD = "[\u0621-\u064a\u067e\u0686\u0698\u06a9\u06af\u06cc\u200c]+"
_FA_NOT_NAME = r"(?!(?:است|هست|هستم|می|را)(?![\u0621-\u06ff]))"
_FA_NAMES = re.compile(
    r"(?:(?:اسم من|اسمم|نام من|نامم|اسم بنده|بنده)\s+(?:را\s+)?|(?:آقای|خانم|جناب|سرکار)\s+)"
    rf"(?P<name>{_FA_NOT_NAME}{_FA_WORD}(?:\s+{_FA_NOT_NAME}{_FA_WORD})?)")
_FA_I_AM = re.compile(rf"(?<![\u0621-\u06ff])من\s+(?P<name>{_FA_NOT_NAME}{_FA_WORD}(?:\s+{_FA_NOT_NAME}{_FA_WORD})?)\s+هستم")


def _digits(text: str) -> int:
    return sum(1 for char in text if char.isdigit())


def _phone(match: re.Match) -> str:
    """A run of digits is a phone number when it has 9 to 15 digits, or 7 or more after a `+` or a leading 0; a date
    (2026-11-28, eight digits) or a price is not."""
    found = match.group(0)
    count = _digits(found)
    lead = found.lstrip("(")[:1]
    if 9 <= count <= 15 or (count >= 7 and (lead == "+" or lead in "0\u06f0\u0660")):
        return "[phone]"
    return found


def _name(match: re.Match) -> str:
    start, end = match.span("name")
    whole = match.group(0)
    return whole[:start - match.start()] + "[name]" + whole[end - match.start():]


def redact_personal(text: str | None) -> str:
    """The text without email addresses, phone numbers, introduced names and known secrets (the module docstring)."""
    if not text:
        return ""
    cleaned = redact_text(str(text).replace("\x00", ""))
    cleaned = _EMAIL.sub("[email]", cleaned)
    cleaned = _PHONE.sub(_phone, cleaned)
    for pattern in (_EN_NAMES, _FA_NAMES, _FA_I_AM):
        cleaned = pattern.sub(_name, cleaned)
    return cleaned


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def export_line(*, item_id: str, question: str, answer: str, right_answer: str | None, rating: str, comment: str | None,
                agent: str | None, spec_hash: str | None, at: str | None) -> str:
    """One line of the file, every text redacted (the module docstring)."""
    right = redact_personal(right_answer).strip() or None
    said = redact_personal(comment).strip() or None
    return json.dumps({"format": FORMAT, "version": VERSION, "id": item_id,
                       "question": _cut(redact_personal(question), EXPORT_TEXT),
                       "answer": _cut(redact_personal(answer), EXPORT_TEXT),
                       "right_answer": None if right is None else _cut(right, MAX_RIGHT_ANSWER), "rating": rating,
                       "comment": None if said is None else _cut(said, MAX_RIGHT_ANSWER), "agent": agent,
                       "spec_hash": spec_hash, "at": at}, ensure_ascii=False, separators=(",", ":"))


Text = Annotated[str, StringConstraints(max_length=MAX_TEXT)]


class RaisedLine(BaseModel):
    """One line as the import reads it: the required fields strict, the rest optional, unknown fields ignored."""
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True, strict=True)
    format: Literal["agentogami.raised_answer"]
    version: Literal[1]
    id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:\-]{1,128}$")]
    question: Annotated[str, StringConstraints(min_length=1, max_length=MAX_TEXT)]
    answer: Text
    right_answer: Annotated[str, StringConstraints(max_length=MAX_RIGHT_ANSWER)] | None = None
    rating: Literal["flag", "down"] = "flag"
    comment: Annotated[str, StringConstraints(max_length=MAX_RIGHT_ANSWER)] | None = None
    agent: Annotated[str, StringConstraints(max_length=120)] | None = None
    spec_hash: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] | None = None
    at: Annotated[str, StringConstraints(pattern=r"^[0-9T:.+\-Z ]{1,64}$")] | None = None   # a time, nothing else


class FileRefused(ValueError):
    """The file is not a raised-answers file: `line` is the first line that is wrong (0 for the file as a whole)."""

    def __init__(self, line: int, reason: str) -> None:
        super().__init__(reason)
        self.line, self.reason = line, reason


def read_file(content: str) -> list[RaisedLine]:
    """The lines of a file, every one checked and redacted, or `FileRefused` for the first that is wrong: a file imports whole
    or not at all. Blank lines are skipped; an id given twice is refused."""
    if "\x00" in content:
        raise FileRefused(0, "the file holds a NUL character")
    if len(content.encode("utf-8", "surrogatepass")) > MAX_FILE_BYTES:
        raise FileRefused(0, f"the file is larger than {MAX_FILE_BYTES:,} bytes")
    found: list[RaisedLine] = []
    seen: set[str] = set()
    for number, raw in enumerate(content.lstrip("\ufeff").splitlines(), start=1):
        if not raw.strip():
            continue
        if len(found) == MAX_ITEMS:
            raise FileRefused(number, f"the file has more than {MAX_ITEMS} answers")
        try:
            data = json.loads(raw)
            line = RaisedLine.model_validate(data)
        except ValueError as wrong:
            fields = ", ".join(sorted({str(error["loc"][0]) for error in wrong.errors() if error["loc"]})) \
                if isinstance(wrong, ValidationError) else ""
            raise FileRefused(number, f"line {number} is not a raised answer" + (f" ({fields})" if fields else "")) from None
        if line.id in seen:
            raise FileRefused(number, f"line {number} repeats the id of an earlier line")
        seen.add(line.id)
        right = redact_personal(line.right_answer).strip() or None
        said = redact_personal(line.comment).strip() or None
        found.append(line.model_copy(update={"question": redact_personal(line.question), "answer": redact_personal(line.answer),
                                             "right_answer": right, "comment": said,
                                             "agent": None if line.agent is None else redact_personal(line.agent)}))
    if not found:
        raise FileRefused(0, "the file has no answers")
    return found
