"""A file of THIS conversation, found by the name the model sees, for a designed tool that takes it by reference.

A designed tool (agentogami/custom_tools.py) may declare an input as a file of the conversation (`export: File`). At a call the
model gives only a reference, and the host's binding (hosts/custom_tools.CustomTools) asks this resolver for the text it puts into
the confined runner's request. So the model never writes the file out again as the call's input.

What a reference names, in this order:

* an upload of the conversation (`attachment_sources`, 04.39 / ): by its artifact reference (the 32 hexadecimal characters
  after "Full output saved to: artifact" in its attachment block) or by its name (the block's "Attachment:" line). Its converted
  text is given, the text `read_artifact` reads.
* a pasted file of the conversation: a `[File: <name>]` ... `[End of file <name>]` block in a message the person sent in this
  session, by its name. It is the frame a try pastes its attached files in (hosts/agent_trial.pasted), so a try, a self-test case
  that carries a file and a served conversation all resolve through this one path.

* The person's own message, by the reserved reference `message` (their latest message in this conversation, whole) or
  `message-1`, `message-2`, ... (the ones before, newest first): the typed input of a root run of this session that this same person
  started, the same runs a pasted block is read from. It is how data the person pasted as plain text (no frame, no upload) reaches a
  tool. A file really named `message` (an upload's or a pasted block's name) is found first and wins: the reserved name is read
  only when no file has it. A child run's input is never the person's message, nor is another person's, another session's or
  another tenant's.
* When the message holds a clear table among other words (a request line, a note, a closing sentence),
  the tool gets the table, not the words (`pasted_table`). A table is a run of at least 2 consecutive lines that share a
  delimiter (comma, tab, semicolon or pipe) with one field count of at least 2; when a fenced block holds one, only fenced
  tables count. With no table, or when the table is the whole message, the tool gets the whole message as before. The result
  records the lines taken (`lines: [first, last]`, of the message, from 1); found live: a tool that read its input as CSV took
  the person's note as the header.
* A message can hold several tables (`message_tables`; found live: invoices and purchase orders pasted
  together, and gave the tool only the longer). Then `message` gives every table, so none is dropped (each under
  the line that names it, in order, without the words around them; found live: the whole message made a tool that splits one
  paste itself read the closing line as a data row), and each
  table is a file of its own: `message#<n>` (`message-1#<n>`, ...) by its position from 1, or by a name given on the line
  above it, a file name on it (`=== invoice lines (invoices.csv) ===`) or its words (`Invoice lines:`), case aside; the newest
  message holding the name wins. A name two tables of one message share is refused with the tables listed, never one of them
  guessed; so is one message reference given to several file inputs of a call (hosts/custom_tools.py).

When a name is there more than once, the newest wins (a person who sends a corrected export means that one); the result records
which (its reference or `pasted`, and its sha256).

The authority is `read_artifact`'s for an upload (manager's ruling 3, `read_artifact.resolve_artifact`): the run is read from the
database under the caller's client and tenant, its person must be the run's, and an upload counts only when it is associated with
the run's own persisted session, owned by that person. A pasted block counts only in a root run of that same session started by
that same person. So another conversation's, another person's, another workspace's (its own `brain:`/`agent:` session) or another
tenant's file is never found, and the refusal lists only this conversation's files. A reference is never a path.

The text is never logged here. MAX_FILE_INPUT_BYTES bounds what one call's file inputs carry together: the code-sandbox sidecar
takes a script of at most 1 MiB (adapters/code_sandbox/server.MAX_TEXT_BYTES) and the request travels inside it, escaped.
"""
from __future__ import annotations

import csv
import itertools
import re
from dataclasses import dataclass

from sqlalchemy import select

from agentogami.contracts import NotFound
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import ArtifactRepository

__all__ = ["MAX_FILE_INPUT_BYTES", "MESSAGE", "ConversationFile", "ConversationFiles", "FileRefused", "PastedTable",
           "message_tables", "own_messages", "pasted_files", "pasted_table", "several_tables"]

# PROPOSED (docs/REFERENCE-PARAMETERS.md): half the sidecar's 1 MiB script limit, which also carries the driver, the tool's
# code (at most 64 KiB) and the JSON and repr escaping of the text; a weekly export of a few thousand rows fits several times.
MAX_FILE_INPUT_BYTES = 524_288
# NET-NEW: the root runs of one session read for pasted blocks, newest first (a conversation's turns; a try has at most 8).
MAX_SESSION_RUNS = 200

# The reserved reference for the person's own message: `message` (the latest) or `message-<n>` (the n-th before it); n is
# bounded by the session runs read (MAX_SESSION_RUNS)
MESSAGE = "message"
_MESSAGE = re.compile(r"message(?:-([1-9][0-9]{0,2}))?")
# One table of such a message by its position, from 1 (`message#2`, `message-1#1`)
_TABLE_AT = re.compile(r"(message(?:-([1-9][0-9]{0,2}))?)#([1-9][0-9]{0,2})")
# A table in a message: NET-NEW (docs/REFERENCE-PARAMETERS.md), a header and one row, of at least two fields, in the
# delimiters a spreadsheet or a till exports (comma, tab, semicolon) and a Markdown table's pipe
TABLE_DELIMITERS = (",", "\t", ";", "|")
MIN_TABLE_LINES = 2
MIN_TABLE_FIELDS = 2
_FENCE = re.compile(r"\s*(```|~~~)")

# the frame of hosts/agent_trial.pasted: '[File: <name>]\n<text>\n[End of file <name>]'
_PASTED = re.compile(r"\[File: (?P<name>[^\]\n]{1,200})\]\n(?P<text>.*?)\n\[End of file (?P=name)\]", re.S)


class FileRefused(ValueError):
    """The reference names no file this conversation has; the message, for the model, lists the ones it can name."""


@dataclass(frozen=True)
class ConversationFile:
    name: str
    text: str
    source: str            # 'attachment', 'pasted' or 'message'
    ref: str | None = None   # an upload's artifact reference; a message's table, its position (`message#2`); else None
    lines: tuple[int, int] | None = None   # The message's lines a table was taken from (from 1); None: the whole message
    tables: tuple = ()     # The whole message given while it holds several tables: those tables (PastedTable)


def pasted_files(text: str) -> list[ConversationFile]:
    """The `[File: name]` blocks of one message, in order."""
    return [ConversationFile(match.group("name"), match.group("text"), "pasted")
            for match in _PASTED.finditer(text or "")]


def _fields(line: str, delimiter: str) -> int:
    """How many fields `line` has split by `delimiter`, quotes respected (a quoted "Smith, J" is one field); 0 without it."""
    if delimiter not in line:
        return 0
    try:
        return len(next(csv.reader([line], delimiter=delimiter)))
    except (csv.Error, StopIteration):
        return 0


def _runs(lines: list[str], offset: int = 0) -> list[tuple[int, int]]:
    """(first, last) of each run of consecutive lines with one delimiter and one field count, in order, from the top: at each
    line the longest such run that starts there (ties: the earlier delimiter), then on after it."""
    runs, index = [], 0
    while index < len(lines):
        end = index
        for delimiter in TABLE_DELIMITERS:
            width = _fields(lines[index], delimiter)
            if width < MIN_TABLE_FIELDS:
                continue
            stop = index + 1
            while stop < len(lines) and _fields(lines[stop], delimiter) == width:
                stop += 1
            end = max(end, stop)
        if end - index >= MIN_TABLE_LINES:
            runs.append((offset + index, offset + end - 1))
            index = end
        else:
            index += 1
    return runs


@dataclass(frozen=True)
class PastedTable:
    """One table of a message: its lines (from 1), and the names given above it: the file names on its heading line,
    then the heading's own words (without decoration and parentheses); empty without a heading."""
    text: str
    first: int
    last: int
    names: tuple[str, ...]
    heading: int = 0       # the line (from 1) the names were read from; 0: none


# a file name on a heading line ('=== invoice lines (invoices.csv) ===', 'Orders (orders.tsv):')
_FILE_NAME = re.compile(r"[\w][\w.-]*\.[A-Za-z][A-Za-z0-9]{0,4}\b")


def _named(table: PastedTable, reference: str) -> bool:
    wanted = " ".join(reference.split()).casefold()
    return any(wanted == name.casefold() for name in table.names)


def _heading_names(line: str) -> tuple[str, ...]:
    files = _FILE_NAME.findall(line)
    words = " ".join(re.sub(r"\([^)]*\)", " ", line).strip(" \t=#*_~>:-").split())
    return tuple(dict.fromkeys([*files, *([words] if words else [])]))


def message_tables(text: str) -> list[PastedTable]:
    """The tables a message holds, in order. When a fenced block (``` or ~~~) holds a table, only fenced tables
    count; otherwise every run of the rule above. Each is named by the nearest non-blank line above it that is not a fence and
    not in the table before it."""
    lines = [line.removesuffix("\r") for line in (text or "").split("\n")]
    fences = [index for index, line in enumerate(lines) if _FENCE.match(line)]
    runs = [run for start, end in zip(fences[::2], fences[1::2]) for run in _runs(lines[start + 1:end], start + 1)]
    runs = runs or _runs(lines)
    tables, floor = [], 0
    for first, last in runs:
        above = next((index for index in range(first - 1, floor - 1, -1)
                      if lines[index].strip() and not _FENCE.match(lines[index])), None)
        tables.append(PastedTable("\n".join(lines[first:last + 1]), first + 1, last + 1,
                                  _heading_names(lines[above]) if above is not None else (),
                                  above + 1 if above is not None else 0))
        floor = last + 1
    return tables


def pasted_table(text: str) -> tuple[str, int, int] | None:
    """(the table, its first line, its last line, from 1) a message holds among other words, or None: no table, the
    table is the whole message, or the message holds several, so the tool gets the whole message (module docstring)."""
    tables = message_tables(text)
    if len(tables) != 1:
        return None
    [table] = tables
    lines = (text or "").split("\n")
    if not any(line.strip() for index, line in enumerate(lines, 1) if not table.first <= index <= table.last):
        return None
    return table.text, table.first, table.last


def _table_list(reference: str, tables: list[PastedTable]) -> str:
    """'invoices.csv (message#1, lines 7-10), message#2 (lines 13-15)': how each table can be named."""
    return ", ".join(f"{table.names[0]} ({reference}#{n}, lines {table.first}-{table.last})" if table.names
                     else f"{reference}#{n} (lines {table.first}-{table.last})" for n, table in enumerate(tables, 1))


def several_tables(reference: str, tables: list[PastedTable], inputs: list[str]) -> str:
    """The refusal when one message reference goes to several file inputs of a call and the message holds several tables."""
    return (f"The person's message holds {len(tables)} tables: {_table_list(reference, tables)}. {' and '.join(inputs)} each "
            f"name {reference!r}, so which table each takes is not known and nothing ran. Give each its own table by the name "
            f"shown (or as {reference}#<n>); {reference} alone gives every table, each under its heading.")


def headed_tables(text: str, tables: list[PastedTable]) -> str:
    """The tables of a message, each under the line that names it (when it has one), in order, a blank line between them:
    the words around them left out, so a tool that splits one paste at its headers reads no sentence as a row."""
    lines = (text or "").split("\n")
    return "\n\n".join((lines[table.heading - 1].removesuffix("\r") + "\n" if table.heading else "") + table.text
                         for table in tables)


def message_file(reference: str, text: str) -> ConversationFile:
    """The person's message as a tool's file: the one table it holds among other words; with several,
    every table under its heading line, without the other words (so no table is dropped); with none, the whole message."""
    tables = message_tables(text)
    if len(tables) > 1:
        return ConversationFile(reference, headed_tables(text, tables), "message", tables=tuple(tables))
    table = pasted_table(text)
    if table is None:
        return ConversationFile(reference, text, "message")
    block, first, last = table
    return ConversationFile(reference, block, "message", lines=(first, last))


def table_file(reference: str, message: str, text: str) -> ConversationFile:
    """The table of the message `message` (`message`, `message-1`, ...) that `reference` names: `<message>#<n>` (n from 1),
    or one of the names given above it (case and spacing aside). FileRefused when none is, or when the name fits several."""
    tables = message_tables(text)
    position = _TABLE_AT.fullmatch(reference)
    if position is not None:
        found = tables[int(position.group(3)) - 1:int(position.group(3))]
    else:
        found = [table for table in tables if _named(table, reference)]
    if len(found) != 1:
        raise FileRefused(f"{'More than one table' if found else 'No table'} of the person's message is named {reference[:120]!r}, "
                          f"so nothing ran. Its tables: {_table_list(message, tables) or 'none'}. Give one by the name shown "
                          f"or as {message}#<n>.")
    [table] = found
    return ConversationFile(reference, table.text, "message", ref=f"{message}#{tables.index(table) + 1}",
                            lines=(table.first, table.last))


def own_messages(rows, subject_id: str) -> list[str]:
    """The person's own messages of a session, newest first, from its runs newest first (`input`, `subject`: the run's person,
    `parent`: its parent run): only a root run's input, only that person's."""
    return [row["input"] for row in rows if row["parent"] is None and row["subject"] == subject_id and isinstance(row["input"], str)]


def is_path(reference: str) -> bool:
    """A reference that names a place rather than a file of the conversation (a file's shown name holds no separator)."""
    return "/" in reference or "\\" in reference or reference.strip() in (".", "..") or reference.startswith("~")


class ConversationFiles:
    """`find(deps, reference)`: the file a running call's reference names in its own run's conversation (module docstring)."""

    def __init__(self, *, units, store) -> None:
        self.units, self.store = units, store

    async def _catalog(self, uow, deps):
        """(the run's person, its session's uploads newest first, its pasted blocks newest first), or FileRefused."""
        principal = deps.identity.principal
        try:
            run = await uow.runs.get(deps.identity.run_id)
        except NotFound:
            raise FileRefused(_listing("", [], [])) from None
        if run.principal.subject_id != principal.subject_id:
            raise FileRefused(_listing("", [], []))
        source = tables.attachment_sources
        uploads = (await uow.session.execute(select(
            source.c.artifact_id, source.c.display_name, source.c.text_artifact_id, source.c.created_at).where(
            source.c.client_id == principal.client_id, source.c.tenant_id == principal.tenant_id,
            source.c.owner == principal.subject_id, source.c.session_id == run.session_id,
        ).order_by(source.c.created_at.desc(), source.c.artifact_id.desc()))).mappings().all()
        runs = tables.runs
        inputs = (await uow.session.execute(select(runs.c.input, runs.c.principal, runs.c.parent_run_id).where(
            runs.c.client_id == principal.client_id, runs.c.tenant_id == principal.tenant_id,
            runs.c.session_id == run.session_id, runs.c.parent_run_id.is_(None),
        ).order_by(runs.c.created_at.desc(), runs.c.run_id.desc()).limit(MAX_SESSION_RUNS))).all()
        messages = own_messages([{"input": row.input, "subject": (row.principal or {}).get("subject_id"),
                                  "parent": row.parent_run_id} for row in inputs], principal.subject_id)
        pasted = [item for text in messages for item in reversed(pasted_files(text))]
        return principal, uploads, pasted, messages

    async def names(self, deps) -> str:
        """The refusal's listing of what this conversation's files are called (for a reference that is not a name)."""
        async with self.units(scope_of(deps.identity.principal)) as uow:
            try:
                _, uploads, pasted, _ = await self._catalog(uow, deps)
            except FileRefused:
                uploads, pasted = [], []
        return _names(uploads, pasted)

    async def all_files(self, deps, *, max_files: int, max_bytes: int) -> list[ConversationFile]:
        """Every file `find` can name, for the host to put into the run's code sandbox: the uploads of the conversation, then its
        pasted blocks, then the person's own messages (`message`, `message-1`, ... as `find` gives them), each kind newest first.
        At most `max_files`, and `max_bytes` of text in all; a file that does not fit is left out and the smaller ones after it
        are kept. The same authority as `find`: this run's person, client, tenant and session, so no other conversation's file is
        ever in the list. No file, or a run that is not this person's: an empty list."""
        from agentogami.kernel.dispatch.attachments import stored_text
        async with self.units(scope_of(deps.identity.principal)) as uow:
            try:
                principal, uploads, pasted, messages = await self._catalog(uow, deps)
            except FileRefused:
                return []
            held, room, count = [], max_bytes, 0
            for row in uploads:
                if count >= max_files:
                    break
                try:
                    text_row = await ArtifactRepository(uow.session, uow.scope).get(row["text_artifact_id"])
                except NotFound:
                    continue
                if text_row.owner == principal.subject_id and text_row.size <= room:
                    held.append((row, text_row))
                    room, count = room - text_row.size, count + 1
        found = [ConversationFile(row["display_name"], await stored_text(self.store, text_row), "attachment", row["artifact_id"])
                 for row, text_row in held]
        later = itertools.chain(pasted, (message_file(MESSAGE if back == 0 else f"message-{back}", text)
                                         for back, text in enumerate(messages)))
        for item in later:
            size = len(item.text.encode("utf-8"))
            if len(found) >= max_files:
                break
            if size <= room:
                found.append(item)
                room -= size
        return found

    async def find(self, deps, reference: str) -> ConversationFile:
        from agentogami.kernel.dispatch.attachments import stored_text
        reference = reference.strip() if isinstance(reference, str) else ""
        async with self.units(scope_of(deps.identity.principal)) as uow:
            principal, uploads, pasted, messages = await self._catalog(uow, deps)
            chosen = next((row for row in uploads if reference in (row["artifact_id"], row["display_name"])), None)
            if chosen is not None:
                try:
                    text_row = await ArtifactRepository(uow.session, uow.scope).get(chosen["text_artifact_id"])
                except NotFound:
                    text_row = None
                if text_row is None or text_row.owner != principal.subject_id:
                    raise FileRefused(_listing(reference, uploads, pasted))
        if chosen is not None:
            if text_row.size > MAX_FILE_INPUT_BYTES:
                raise FileTooLarge(chosen["display_name"], text_row.size)
            return ConversationFile(chosen["display_name"], await stored_text(self.store, text_row), "attachment",
                                    chosen["artifact_id"])
        found = next((item for item in pasted if item.name == reference), None)
        if found is not None:
            return found
        asked = _MESSAGE.fullmatch(reference)
        if asked is not None:
            back = int(asked.group(1) or 0)
            if back < len(messages):
                return message_file(reference, messages[back])
        # A table of a message, by its position or by a name given above it (the newest message that has it)
        placed = _TABLE_AT.fullmatch(reference)
        if placed is not None:
            back = int(placed.group(2) or 0)
            if back < len(messages):
                return table_file(reference, placed.group(1), messages[back])
        else:
            for back, text in enumerate(messages):
                if any(_named(table, reference) for table in message_tables(text)):
                    return table_file(reference, f"message-{back}" if back else MESSAGE, text)
        raise FileRefused(_listing(reference, uploads, pasted, messages[0] if messages else ""))


class FileTooLarge(FileRefused):
    def __init__(self, name: str, size: int) -> None:
        super().__init__(name, size)
        self.name, self.size = name, size


def too_large(name: str, size: int) -> str:
    return (f"The file {name!r} holds {size:,} bytes of text; a tool's file inputs take at most {MAX_FILE_INPUT_BYTES:,} bytes "
            "together, so nothing ran. Ask the person for a smaller export (one period), or read the file with read_artifact.")


def _names(uploads, pasted) -> str:
    """'Its files: a.csv, b.md.' or 'It has no file yet: ask the person to attach it.'"""
    names = list(dict.fromkeys([*(row["display_name"] for row in uploads), *(item.name for item in pasted)]))
    if not names:
        return "This conversation has no file yet: if the person pasted the data, give `message`; otherwise ask them to attach it."
    return ("Give the name of one of its files exactly as it is shown: " + ", ".join(names[:20])
            + ("" if len(names) <= 20 else f" (and {len(names) - 20} more)") + ".")


def _listing(reference: str, uploads, pasted, latest: str = "") -> str:
    # Data pasted as plain text is in a message: `message` is the person's latest one, `message-1` the one before; 
    # the table in it when it holds one among other words; with several, each by its name or position
    tables = message_tables(latest)
    held = (f" Their latest message holds {len(tables)} tables, each given by its name or position: "
            f"{_table_list(MESSAGE, tables)}."
            if len(tables) > 1 else "")
    return (f"This conversation has no file named {reference[:120]!r}, so nothing ran. Data the person pasted is in their message: "
            "`message` gives the tool their latest message, or the tables in it when it holds any among other words "
            f"(`message-1` the one before).{held} " + _names(uploads, pasted))
