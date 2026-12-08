"""WS-B (docs/use-cases/CLAUDE-CODE-STUDY.md section 3.3 "What the platform injects, and how much"; top-ten item 7): one tested
budget for the designer's always-on per-request blocks at prompt p12.

The host sends the designer's per-turn state after the history on every model request (layer 7, never stored, never cached:
design 10.1), so every token of it is paid on every request. At p12 the always-on blocks (the platform's facts of the
project record, the plan and the last reasons, the needs once, the knowledge map, the lessons, the status line,
the workbench line and the working records) fit `TAIL_BUDGET_TOKENS` together, counted with the gateway's own estimator (the
host passes `agentogami.kernel.events.estimate.estimate_tokens_rough` as `measure`: a CJK letter is a token, other text a token
per four UTF-8 bytes). p11 is not changed by anything here.

The rule for what is cut, first to last (`STEPS`); each step cuts only as far as the budget needs, by whole lines, and every
cut is said in a platform line outside the block's data tags (`CUT_LINE`), never silently:

1. the working records (`## Workspace records`: earlier decisions, the briefing, the research reads, as JSON): whole;
2. the knowledge map: its last lines first;
3. the lessons: their last lines first;
4. the needs: the oldest lines first, except the first S1 line (the purpose; review finding 3: only the first, so a needs file
   of forty `[S1]` lines cannot pin the tail over its budget), which is also held to `S1_CHARS`;
5. the project record's reasons ("Why"): the oldest first;
6. the project record's plan ("Now and next"): its last lines first;
7. the project record's timeline ("Recent events"): the oldest first;
8. the first S1 line itself;
9. the status line (`## Design phases`; from p12 on the facts block, under the same tag), from its end, by characters: the last resort, so the total is a real bound.

Never cut: the headings and notes of every block, the workbench line, the Home counts and WS-A's pointer line to
the project tree (`## Project files`, one line of counts, about 85 tokens: it is how the brain finds what was cut). They are
platform text of a fixed shape; the budget test (tests/clients/brain/test_tail_budget.py) renders every block at its worst case, in ASCII,
Persian and CJK, and holds the total to the budget.

How a block is found: every data block the host renders is either a hash-tagged block (`brain.prompt._p9_block`: its body is
HTML-escaped, so it holds no `<` and cannot close or open a tag) or an `<untrusted_tool_result>` block (`agentogami` events'
`maybe_wrap_untrusted`: a forged delimiter inside is neutralised). The untrusted blocks are found first, and a tagged block is
looked for only outside them, so text quoted inside the knowledge map that looks like another block is never taken for one.
WS-A's one-line name spans (`brain.project_files.name_span`, `<source-name-…>…</source-name-…>`) sit only in rendered files,
never in the tail; were one ever inside a block's body, that body holds a `<`, so the block is kept whole as text, never cut.

Benchmark: claude-code (closed source; its report, 2026-10-09 "07. Compaction" and "Rebuild from disk") re-injects CLAUDE.md,
memory and the plan after a summary and turns a file over 5,000 tokens into a reference, not its text: what does not fit is
pointed to, never silently dropped. hermes-agent@0a374d16 agent/model_metadata.py:estimate_tokens_rough is the estimator the
gateway uses (ported verbatim in kernel/events/estimate.py); the budget is counted in its units, not characters (review
finding 2: Persian is two bytes a letter, CJK a token a letter).
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field

# NET-NEW (WS-B; CLAUDE-CODE-STUDY.md section 3.3: "a tested budget of about 12,000 characters"): 12,000 ASCII characters in the
# estimator's units, so a Persian or CJK tail costs no more than an English one. The tail is never cached: it is paid on every
# request, and the first request of a fresh conversation must fit the 32,000 input tokens beside the brain's 32,000 output.
TAIL_BUDGET_TOKENS = 3_000
# NET-NEW: the protected S1 line's length (records.FIELD_CAPS["statement"], the cap a recorded statement already has; a hand
# edit of the needs file can be longer).
S1_CHARS = 240
# The wording of a cut (WS-B review finding 5): with the reading tool offered (WS-A's project_read, brain/project_files.py), the
# line names the file of the tree that holds what was cut; without it, or for what no file holds, only that it is not shown.
CUT_LINE = "(…{count} more {what} not shown.)"
CUT_LINE_OPEN = "(…{count} more {what} not shown: open them with {tool}(\"{path}\").)"

_UNTRUSTED = re.compile(r'<untrusted_tool_result source="(?P<name>[^"\n]+)">\n(?P<body>.*?)\n</untrusted_tool_result>', re.DOTALL)
_TAGGED = re.compile(r'<(?P<name>[a-z][a-z-]*)-(?P<mark>[0-9a-f]{12})>\n(?P<body>[^<]*)\n</(?P=name)-(?P=mark)>')
_S1 = re.compile(r'^\s*-\s*\[S1\]')
# The untrusted wrapper's fixed preamble and the host's two lines (the file, what it is): the first lines of its body, kept
# with the block (they say what it is; hosts/brain_lessons.py).
_UNTRUSTED_HEAD_LINES = 4


@dataclass
class Block:
    """One part of the tail: `kind` 'tagged', 'untrusted' or 'text' (anything else, kept as it is); `head` the text before the
    data (a tagged block's heading and note, an untrusted block's opening tag and preamble), `lines` its data lines, `tail` the
    text after them (the closing tag), `name` its tag or source; `cuts` what was cut from it, in order, as (what, count)."""
    kind: str
    name: str = ""
    head: str = ""
    lines: list | None = None
    tail: str = ""
    cuts: dict = field(default_factory=dict)
    paths: dict = field(default_factory=dict)   # what -> the tree file that holds it (None: no file)
    reader: str | None = None                   # the reading tool's name when it is offered

    def render(self) -> str:
        if self.kind == "text":
            return self.head
        if self.kind == "tagged":
            body = "\n".join(self.lines or ())
            mark = hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
            text = f"{self.head}<{self.name}-{mark}>\n{body}\n</{self.name}-{mark}>"
        else:
            text = self.head + "\n".join(self.lines or ()) + self.tail
        for what, count in self.cuts.items():
            path = self.paths.get(what)
            line = (CUT_LINE_OPEN.format(count=f"{count:,}", what=what, tool=self.reader, path=path)
                    if path and self.reader else CUT_LINE.format(count=f"{count:,}", what=what))
            text += "\n" + line
        return text


def _tagged_blocks(text: str) -> list[Block]:
    blocks, at = [], 0
    for found in _TAGGED.finditer(text):
        start = text.rfind("\n## ", at, found.start())
        start = start + 1 if start >= 0 else (at if text.startswith("## ", at) else -1)
        if start < 0 or start > found.start():
            continue
        if start > at:
            blocks.append(Block("text", head=text[at:start]))
        blocks.append(Block("tagged", found.group("name"), head=text[start:found.start()],
                            lines=found.group("body").split("\n")))
        at = found.end()
    if at < len(text):
        blocks.append(Block("text", head=text[at:]))
    return blocks


def split_blocks(text: str) -> list[Block]:
    """The tail as its blocks, in order; joining their `render()` gives `text` back byte for byte when nothing is cut."""
    blocks, at = [], 0
    for found in _UNTRUSTED.finditer(text):
        if found.start() > at:
            blocks.extend(_tagged_blocks(text[at:found.start()]))
        body = found.group("body").split("\n")
        keep = min(_UNTRUSTED_HEAD_LINES, len(body))
        head = text[found.start():found.start("body")] + "".join(line + "\n" for line in body[:keep])
        blocks.append(Block("untrusted", found.group("name"), head=head, lines=body[keep:],
                            tail="\n</untrusted_tool_result>"))
        at = found.end()
    if at < len(text):
        blocks.extend(_tagged_blocks(text[at:]))
    return blocks


def _first_s1(lines: list) -> int | None:
    return next((i for i, line in enumerate(lines) if _S1.match(line)), None)


def _after(lines: list, marker: str, prefix: str, *, first: bool) -> int | None:
    """The index of the first (or last) line starting with `prefix` in the run of such lines after the line `marker`."""
    try:
        start = lines.index(marker) + 1
    except ValueError:
        return None
    found = []
    for index in range(start, len(lines)):
        if lines[index].startswith(prefix):
            found.append(index)
        elif found:
            break
    return (found[0] if first else found[-1]) if found else None


# Each step: (block name, what a cut says, the index of the next line to take off, or None when the step has nothing left).
def _records(lines):
    return len(lines) - 1 if lines else None


def _from_end(lines):
    return len(lines) - 1 if lines else None


def _needs(lines):
    keep = _first_s1(lines)
    return next((i for i in range(len(lines)) if i != keep), None)


def _reasons(lines):
    return _after(lines, "Why:", "- ", first=True)


def _plan(lines):
    return _after(lines, "Now and next:", "| ", first=False)


def _events(lines):
    return _after(lines, "Recent events:", "- ", first=True)


def _s1(lines):
    return _first_s1(lines)


# (block name, what a cut says, the next line to take off, the tree file that holds what was cut or None). The paths are WS-A's
# (brain/project_files.TREE; test_tail_budget.py pins each in it): PROJECT.md shows the whole plan and every reason; the timeline
# file every event. The working records (earlier decisions, the briefing, the research reads) are in no tree file as a whole, and
# the status line is the platform's own line: no file is named for either.
STEPS: tuple[tuple[str, str, Callable, str | None], ...] = (
    ("workspace-records", "lines of the working records", _records, None),
    ("workspace_knowledge_map", "lines of the knowledge map", _from_end, "knowledge-map.md"),
    ("workspace_lessons", "lines of the lessons", _from_end, "lessons-learned.md"),
    ("client-needs", "lines of the needs", _needs, "needs/user-needs.md"),
    ("project-notes", "earlier reasons", _reasons, "PROJECT.md"),
    ("project-notes", "plan lines", _plan, "PROJECT.md"),
    ("project-facts", "earlier events", _events, "progress/timeline.md"),
    ("client-needs", "lines of the needs (the purpose, S1)", _s1, "needs/user-needs.md"),
)


def fit_tail(text: str | None, *, measure: Callable[[str], int], budget: int = TAIL_BUDGET_TOKENS,
             reader: str | None = None) -> str | None:
    """`text` (the host's always-on blocks, joined) held to `budget` in `measure`'s units by `STEPS`, then the status line's
    characters (see the module docstring); each cut said, naming `reader` (the reading tool, when it is offered) and the file.
    Text already within the budget is returned unchanged."""
    if text is None or measure(text) <= budget:
        return text
    blocks = split_blocks(text)
    for block in blocks:
        block.reader = reader

    def size() -> int:
        return measure("".join(block.render() for block in blocks))
    for block in blocks:   # finding 3: the one protected S1 line is held to S1_CHARS
        if block.name == "client-needs" and block.lines:
            index = _first_s1(block.lines)
            if index is not None and len(block.lines[index]) > S1_CHARS:
                block.lines[index] = block.lines[index][:S1_CHARS] + "…"
    for name, what, pick, path in STEPS:
        for block in blocks:
            if block.name != name or block.kind == "text":
                continue
            block.paths[what] = path
            while size() > budget:
                index = pick(block.lines or [])
                if index is None:
                    break
                block.lines.pop(index)
                block.cuts[what] = block.cuts.get(what, 0) + 1
        if size() <= budget:
            return "".join(block.render() for block in blocks)
    for block in blocks:   # the last resort: the status line, from its end
        if block.name != "design-phases" or not block.lines:
            continue
        line, cut = block.lines[-1], 0
        while size() > budget and line:
            step = max(len(line) // 8, 1)
            line, cut = line[:-step], cut + step
            block.lines[-1] = line + "…"
            block.cuts["characters of the status line"] = cut
    return "".join(block.render() for block in blocks)
