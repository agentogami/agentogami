"""The stored-format tripwire (RF-03, review finding K2; spec 01 section 4.2; design section 12.6).

    python tests/contracts/stored_format_snapshot.py --check    # exit 1 when the committed snapshot is stale
    python tests/contracts/stored_format_snapshot.py --write    # rewrite it, if STORED_FORMAT_VERSION covers the change

``golden/stored_format.json`` holds ``STORED_FORMAT_VERSION``, the append-only table
``STORED_FORMAT_OF_CONTRACT_MAJOR`` and two descriptions of what is stored, both read by ``surface_snapshot.describe``
(each field's name, type, requiredness, default and aliases, a record's scalar config, and an ``Annotated`` bound such
as ``max_length=8`` as its value):

* ``surface``: the persisted part of the contract surface, every record, enum, alias, plain class and constant of
  ``agentogami.contracts`` (records and classes without their methods), and not the ports, errors or the ``api.*``
  entries (host settings, deploy-file records and functions: what moved the contract major to 6, 7 and 8 without
  changing a stored row). Runs, segments, operations, approvals, policy revisions, grants, reservations and spec
  snapshots (``spec_snapshots.spec``) are read back as these records.
* ``event_payloads``: each event type's payload schema in ``agentogami.kernel.events.registry.PAYLOAD_SCHEMAS``
  (``outbox_events.payload``) as ``event.<type>``, and every kernel model (a pydantic ``BaseModel``, not an enum or
  an alias) a payload field reaches that is not a contract name (``WorkspaceAttribution``) as
  ``event_model.<module>.<qualname>``. A kernel enum or alias a payload reached would show only by its name; none does
  today. ``run.admitted`` is validated again when it is read back (``workspace_reads.py:_admission_payload``).

The rule is judged in the stored direction: can the new code read every row the old code wrote? ``surface_snapshot.
surface_changes`` lists the changes in either part; of those it calls MAJOR (it judges for callers), ``refusals``
accepts the ones ``stored_direction_major`` proves are a loosening, and only these:

* a field's type that only widens: a ``Literal`` that only gains values, or a union that only gains members with its old
  members kept in their order (``str`` to ``str | None``, ``A | B`` to ``A | C | B``; never ``A | B`` to ``B | A``, as
  pydantic's smart mode can settle a tie by member order), the same inside ``list[...]`` or another generic, argument
  by argument;
* a numeric or length bound that only loosens: ``le``, ``lt`` or ``max_length`` raised, ``ge``, ``gt`` or
  ``min_length`` lowered, or removed (``attachment_refs`` ``max_length`` 4 to 8, as 6.0 to 8.0 did); never one bound
  kind traded for another (``ge`` to ``gt`` stays MAJOR);
* ``strict`` removed or set to false, on a field or on a record;
* a required field made optional (it may gain a default then);
* a record's ``extra`` going from ``forbid`` to ``ignore`` or ``allow`` (never from ``ignore`` to ``allow``: a row written
  under ``ignore`` may hold keys the old model dropped);
* a member added to an enum (the surface tool calls it MAJOR for a status enum; a stored row holds an old member);
* a type alias whose value only widens, by the same rules.

Everything else the surface tool calls MAJOR stays MAJOR and needs ``STORED_FORMAT_VERSION`` raised: the opposite of
each of the above, a field removed or renamed, a required field added, a default, alias or ``exclude`` changed on a
field that was optional, any other config key, a pattern, discriminator or validator added, removed or changed, an
enum member removed or revalued, a constant such as ``DIGEST_INPUTS`` changed, a name removed or of another kind, an
event type moved to a schema that is not looser, and any type text the classifier does not follow. Raising the
version strands rows of the older format exactly as a contract major did before RF-03. A MINOR change (an optional
field with a default, a new event type) and an accepted loosening need only the snapshot rewritten. ``--write``
refuses unless that holds, and the table's committed entries stay as they were (history: a row stamped by a major
keeps the format that major wrote).

What this does NOT see includes the following; a change there that makes stored data unreadable still needs the bump
by hand:

* messages: stored as the SDK's ``ModelMessage`` JSON, not as contract records; the SDK decode check
  (``compatibility._UnreadableSDKHistory``) and the message goldens (T01.18) cover them, not this file;
* validator bodies: a ``field_validator``, ``model_validator`` or ``AfterValidator`` shows only by its class
  (``AfterValidator()``), never by its function, so a tightened validator on ``AgentSpec``, ``Run`` or a payload that
  rejects old rows passes here;
* what the payloads still registered as ``OpenPayload`` (any JSON object) hold, which no schema pins;
* ``spec_snapshots.report``, ``workspace_lifecycle.manifest`` and ``workspace_lifecycle.custodian_receipts``;
* the capability tables and their JSON (``cap_*``);
* other kernel-internal JSON: ``history_projections.source_ranges``, ``budget_scopes.recent_fingerprints``;
* opaque JSON columns: ``operations.args``, ``operations.preconditions``, ``operations.receipt``,
  ``operations.evidence``, ``runs.result`` and ``approvals.reviewers``;
* a kernel enum or alias reached by an event payload (by name only, above);
* the columns themselves, which Alembic migrates for old and new rows alike.

It also does not guard the other direction: an older release reading a run that a newer major of the same stored
format continued (a rollback). A MINOR change (an optional field) needs no bump, so an older build may meet a field it
does not know; that is the limit a minor-version rollback already has.
"""

from __future__ import annotations

import argparse
import inspect
import json
import re
import sys
import typing
from pathlib import Path
from typing import Any

from pydantic import BaseModel

import surface_snapshot as snap
from agentogami import contracts
from agentogami.kernel.events import registry
from agentogami.kernel.runtime import compatibility

SNAPSHOT = Path(__file__).resolve().parent / "golden" / "stored_format.json"
REGENERATE = "python tests/contracts/stored_format_snapshot.py --write"
PERSISTED_KINDS = frozenset({"record", "enum", "alias", "class", "constant"})


def persisted_surface(surface: dict[str, Any] | None = None) -> dict[str, Any]:
    """The persisted part of the contract surface (see the module docstring)."""
    surface = snap.contract_surface() if surface is None else surface
    kept: dict[str, Any] = {}
    for name, entry in surface.items():
        if name.startswith("api.") or name == snap.VERSION_NAME or entry["kind"] not in PERSISTED_KINDS:
            continue
        kept[name] = {key: value for key, value in entry.items() if key != "methods"}
    return kept


def _payload_record(name: str, model: type[BaseModel]) -> dict[str, Any]:
    return {key: value for key, value in snap.describe(name, model).items() if key != "methods"}


def event_payload_surface() -> dict[str, Any]:
    """Each event type's registered payload schema as ``event.<type>`` (so a type moved to another schema is a change
    of its entry), and every agentogami model a payload field reaches that is not a contract name as
    ``event_model.<module>.<qualname>`` (contract names are in the persisted surface already). Read in the same way as
    a contract record by ``surface_snapshot.describe``, without methods."""
    kept: dict[str, Any] = {}

    def visit(tp: Any) -> None:
        for arg in typing.get_args(tp):
            visit(arg)
        if (inspect.isclass(tp) and issubclass(tp, BaseModel) and tp.__module__.startswith("agentogami.")
                and getattr(contracts, tp.__name__, None) is not tp):
            key = f"event_model.{tp.__module__}.{tp.__qualname__}"
            if key not in kept:
                kept[key] = _payload_record(key, tp)
                for info in tp.model_fields.values():
                    visit(info.annotation)

    for event_type, schema in sorted(registry.PAYLOAD_SCHEMAS.items(), key=lambda item: item[0].value):
        kept[f"event.{event_type.value}"] = _payload_record(event_type.value, schema)
        for info in schema.model_fields.values():
            visit(info.annotation)
    return kept


# ---------------------------------------------------------------------------
# The stored direction (RF-03 second review, finding A)
# ---------------------------------------------------------------------------
# `surface_snapshot.surface_changes` judges a change for callers. A stored row only needs the new code to accept
# everything the old code wrote, so a MAJOR change that is provably a loosening is accepted here. Anything this reader
# cannot prove looser stays MAJOR.

_UPPER = frozenset({"le", "lt", "max_length"})   # a looser new value is larger or equal
_LOWER = frozenset({"ge", "gt", "min_length"})   # a looser new value is smaller or equal
_ABSENT = object()


def _split(text: str, sep: str) -> list[str]:
    """`text` split at `sep` outside brackets, parentheses and double-quoted strings (JSON escapes)."""
    parts, depth, start, i, quoted = [], 0, 0, 0, False
    while i < len(text):
        char = text[i]
        if quoted:
            if char == "\\":
                i += 2
                continue
            quoted = char != '"'
        elif char == '"':
            quoted = True
        elif char in "[(":
            depth += 1
        elif char in "])":
            depth -= 1
        elif depth == 0 and text.startswith(sep, i):
            parts.append(text[start:i])
            i += len(sep)
            start = i
            continue
        i += 1
    if quoted or depth:
        raise ValueError("unbalanced type text")
    parts.append(text[start:])
    return [part.strip() for part in parts]


def _parse(text: str) -> tuple:
    """A type as `render_type` writes it: ("union", members), ("literal", values), ("annotated", base, metas),
    ("generic", name, args), ("list", items) or ("name", text)."""
    members = _split(text, " | ")
    if len(members) > 1:
        return ("union", tuple(_parse(member) for member in members))
    text = members[0]
    if text.startswith("[") and text.endswith("]"):
        return ("list", tuple(_parse(item) for item in _split(text[1:-1], ",")))
    match = re.fullmatch(r"([A-Za-z_][\w.]*)\[(.*)\]", text, re.S)
    if match is None:
        return ("name", text)
    name, args = match[1], _split(match[2], ",")
    if name == "Literal":
        return ("literal", frozenset(args))
    if name == "Annotated":
        return ("annotated", _parse(args[0]), tuple(args[1:]))
    return ("generic", name, tuple(_parse(arg) for arg in args))


def _metas(metas: tuple[str, ...]) -> dict[str, str] | None:
    """`name=value` constraints by name; any other piece (a validator's class) keyed by its whole text."""
    found: dict[str, str] = {}
    for meta in metas:
        match = re.fullmatch(r"(\w+)=(.*)", meta, re.S)
        key, value = (match[1], match[2]) if match else (meta, meta)
        if key in found:
            return None
        found[key] = value
    return found


def _number(text: str) -> float | None:
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _metas_loosen(old: tuple[str, ...], new: tuple[str, ...]) -> bool:
    """Every constraint of `new` is one `old` already enforced, or a looser bound of the same kind; `strict` may go;
    any other piece (a pattern, a discriminator, a validator) stays exactly as it was."""
    was, now = _metas(old), _metas(new)
    if was is None or now is None:
        return False
    for key, value in now.items():
        if key in _UPPER or key in _LOWER:
            before, after = _number(was.get(key, "")), _number(value)
            if before is None or after is None or (after < before if key in _UPPER else after > before):
                return False
        elif key == "strict":
            if value != "False" and was.get("strict") != value:
                return False
        elif was.get(key, _ABSENT) != value:
            return False
    return all(now.get(key, _ABSENT) == value for key, value in was.items()
               if key not in _UPPER and key not in _LOWER and key != "strict")


def _annotated(node: tuple) -> tuple[tuple, tuple[str, ...]]:
    return (node[1], node[2]) if node[0] == "annotated" else (node, ())


def _members(node: tuple) -> tuple:
    return node[1] if node[0] == "union" else (node,)


def _loosens(old: tuple, new: tuple) -> bool:
    if old == new:
        return True
    if "annotated" in (old[0], new[0]):
        (old_base, old_metas), (new_base, new_metas) = _annotated(old), _annotated(new)
        if _metas_loosen(old_metas, new_metas) and _loosens(old_base, new_base):
            return True
    return _in_order(_members(old), _members(new))


def _in_order(old: tuple, new: tuple) -> bool:
    """Each old member is loosened by a new member, and those new members keep the old order (a subsequence): pydantic's
    smart mode can settle a tie by member order, so a reordered union may read an old row as another type. Matching each
    old member to the earliest new member after the previous match finds an embedding whenever one exists."""
    position = 0
    for was in old:
        while position < len(new) and not _member_loosens(was, new[position]):
            position += 1
        if position == len(new):
            return False
        position += 1
    return True


def _member_loosens(old: tuple, new: tuple) -> bool:
    if old == new:
        return True
    if "annotated" in (old[0], new[0]):
        (old_base, old_metas), (new_base, new_metas) = _annotated(old), _annotated(new)
        return _metas_loosen(old_metas, new_metas) and _loosens(old_base, new_base)
    if old[0] == new[0] == "literal":
        return old[1] <= new[1]
    if old[0] == new[0] == "generic":
        return old[1] == new[1] and len(old[2]) == len(new[2]) and all(map(_loosens, old[2], new[2]))
    return False


def type_loosens(old: str, new: str) -> bool:
    """Does every value of type text `old` also pass `new`? Only what is proven: a Literal that only grows, a union that
    only grows with its old members in their order,
    a numeric or length bound that only loosens (`le`, `lt`, `max_length` up; `ge`, `gt`, `min_length` down; never one
    kind for another), `strict` removed, and the same inside `list[...]` or any other generic, argument by argument.
    Text this reader does not follow is not proven."""
    try:
        return _loosens(_parse(old), _parse(new))
    except (ValueError, IndexError):
        return False


def _field_loosens(old: dict[str, Any], new: dict[str, Any]) -> bool:
    if not type_loosens(old["type"], new["type"]) or (new["required"] and not old["required"]):
        return False
    rest = {"type", "required"} | ({"default", "default_factory"} if old["required"] else set())
    return all(old.get(key, _ABSENT) == new.get(key, _ABSENT) for key in (old.keys() | new.keys()) - rest)


def _config_loosens(key: str, old: Any, new: Any) -> bool:
    if key == "extra":   # absent is pydantic's default, "ignore"
        # Only from forbid: a row written under "ignore" may still hold keys the old model dropped on read, which "allow"
        # would now keep (RF-03 review round 3).
        old, new = old or "ignore", new or "ignore"
        return old == "forbid" and new in ("ignore", "allow")
    return key == "strict" and old is True and new in (None, False)


def _safe_for_old_rows(was: dict[str, Any], now: dict[str, Any], path: list[str]) -> bool:
    """Is the change at `path` inside one entry a loosening for rows the old entry described?"""
    kind = was["kind"]
    if kind == "record" and len(path) >= 2 and path[0] == "fields":
        old, new = was["fields"].get(path[1]), now["fields"].get(path[1])
        return old is not None and new is not None and _field_loosens(old, new)
    if kind == "record" and len(path) == 2 and path[0] == "config":
        return _config_loosens(path[1], was["config"].get(path[1]), now["config"].get(path[1]))
    if kind == "enum" and len(path) == 2 and path[0] == "members":
        return path[1] not in was.get("members", {}) and path[1] in now["members"]
    if kind == "alias" and path == ["value"]:
        return type_loosens(was["value"], now["value"])
    return False


def stored_direction_major(old: dict[str, Any], new: dict[str, Any]) -> list[snap.Change]:
    """The MAJOR changes of `surface_changes(old, new)` that new code may not read old rows through. A change inside
    an entry both sides have (same kind) is dropped when `_safe_for_old_rows` proves it a loosening; a name removed,
    a kind changed, a constant changed, or anything else not proven, stays."""
    kept = []
    for change in snap.surface_changes(old, new):
        if change.bump != "major":
            continue
        name = next((name for name in sorted(old.keys() & new.keys(), key=len, reverse=True)
                     if change.where.startswith(name + ".")), None)
        if name is not None and old[name]["kind"] == new[name]["kind"] and _safe_for_old_rows(
                old[name], new[name], change.where[len(name) + 1:].split(".")):
            continue
        kept.append(change)
    return kept


def render(version: int | None = None, table: dict[int, int] | None = None, surface: dict[str, Any] | None = None,
           events: dict[str, Any] | None = None) -> str:
    return snap.canonical_json({
        "stored_format_version": compatibility.STORED_FORMAT_VERSION if version is None else version,
        "format_of_contract_major": {str(major): stored for major, stored in sorted(
            (compatibility.STORED_FORMAT_OF_CONTRACT_MAJOR if table is None else table).items())},
        "surface": persisted_surface() if surface is None else surface,
        "event_payloads": event_payload_surface() if events is None else events,
    })


def refusals(old: dict[str, Any], version: int, table: dict[int, int], surface: dict[str, Any],
             events: dict[str, Any] | None = None) -> list[str]:
    """Why the current state may not replace the committed snapshot `old`; empty when it may. `events` defaults to
    the registry as it is now."""
    events = event_payload_surface() if events is None else events
    problems: list[str] = []
    was = old["stored_format_version"]
    if version < was:
        problems.append(f"STORED_FORMAT_VERSION goes backwards: {was} -> {version}")
    for major, stored in old["format_of_contract_major"].items():
        if table.get(int(major)) != stored:
            problems.append(f"STORED_FORMAT_OF_CONTRACT_MAJOR[{major}] was {stored} and is {table.get(int(major))}: "
                            "the table is history, never edit or drop an entry")
    if max(table.values(), default=None) != version:
        problems.append(f"STORED_FORMAT_OF_CONTRACT_MAJOR's newest format is not STORED_FORMAT_VERSION {version}")
    # The event keys (`event.`, `event_model.`) hold a dot, which no contract name does, so the two never collide.
    major = stored_direction_major({**old["surface"], **old.get("event_payloads", {})}, {**surface, **events})
    if major and version == was:
        problems.append("a persisted record changed so rows written before may not read back; raise "
                        f"STORED_FORMAT_VERSION ({was} -> {was + 1}) with a new contract major:\n  "
                        + "\n  ".join(map(str, major)))
    return problems


def main(argv: list[str] | None = None, *, path: Path = SNAPSHOT) -> int:
    parser = argparse.ArgumentParser(description="Check the stored-format snapshot, or rewrite it when the version covers the change.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    version, table = compatibility.STORED_FORMAT_VERSION, dict(compatibility.STORED_FORMAT_OF_CONTRACT_MAJOR)
    surface, events = persisted_surface(), event_payload_surface()
    text = render(version, table, surface, events)
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"no readable stored-format snapshot at {path}: {error}", file=sys.stderr)
        return 1
    problems = refusals(old, version, table, surface, events)
    if path.read_text(encoding="utf-8") == text and not problems:
        print(f"{path.name} is current (stored format {version})")
        return 0
    for problem in problems:
        print(problem, file=sys.stderr)
    if args.check or problems:
        print(f"{path.name} was not rewritten" if args.write else f"{path.name} is stale: run `{REGENERATE}`",
              file=sys.stderr)
        return 1
    path.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {path.name} (stored format {old['stored_format_version']} -> {version})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
