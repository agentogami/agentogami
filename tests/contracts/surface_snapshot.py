"""The contract surface snapshot and the bump rule (work item 01.08; spec 01 section 4.2 "Versioning
and golden fixtures"; section 5 row 01.08).

    python tests/contracts/surface_snapshot.py --check    # exit 1 when the committed snapshot is stale
    python tests/contracts/surface_snapshot.py --write    # rewrite it, if the version covers the change
    python tests/contracts/surface_snapshot.py --check --base main  # also check the committed merge-base

``golden/surface.json`` holds ``{"contracts_version": CONTRACTS_VERSION, "surface": contract_surface()}``
as canonical JSON (``canonical_json``). ``contract_surface()`` describes every name in
``agentogami.contracts.__all__`` plus API-only exports under ``api.<name>`` by what a caller can depend on (no docstring, no
comment, no function body):

* a record (pydantic model): each field with its type, whether it is required, its default when it has a
  JSON form (or its default factory), its aliases, whether a dump leaves it out, the record's scalar
  config (``frozen``, ``extra``) and its public methods and properties;
* an enum: its members, each name with its value, sorted by name (a name is surface as much as a value:
  `RunStatus.WAITING_APPROVAL` renamed with its value kept breaks every caller that writes it, and no
  value changes);
* a port (``Protocol``): its attributes and each method it declares, with every parameter's name, kind,
  annotation and default, and whether it is ``async``;
* an error: its bases and its ``__init__`` signature; any other class: the same, and its public methods;
* a constant: its value (a set is written sorted); a type alias: its value as a type; a function: its signature.

A type is written by ``render_type``, never by ``str(annotation)``, whose text differs between Python
versions (``requires-python >= 3.10``) and between ``typing`` and ``typing_extensions``: ``list[int]``,
``Mapping[str, int]`` and ``Annotated[int, ge=0]`` read the same everywhere, a union keeps the order its
members are declared in, and ``Annotated`` metadata that changes validation shows as its constraint
(docs never appear). The order of a record's fields and of an enum's members is not surface: a field is
looked up by name, and a member by its name.

``required_bump`` classifies a change by spec 01 section 4.2's table, ``surface_changes`` lists the changes
that drove it, and ``check_bump`` says whether the version moved enough. ``--write`` refuses to rewrite the
snapshot unless ``check_bump`` passes, so a change cannot be recorded without its bump;
``test_contract_surface.py`` checks that the committed snapshot is current. Before 1.0.0 the golden
fixtures and this snapshot are regenerated with a progress.md line (spec 01 section 4.2).
``--base main`` also checks the bump against the merge-base's committed snapshot, even when the
working snapshot is already current. Missing or unreadable baselines refuse both modes. Only
``--write --first-write`` without ``--base`` may create an intentionally missing initial snapshot.

Pattern from hermes-agent@0a374d167 scripts/ci/check_public_surface.py:diff_surface (L107-127),
public_methods (L76-100) and _is_public_method (L72-73), with changes: Hermes parses two git revisions
of each module and lists the public names and methods the later one dropped, advisory unless
``--strict``; here the base is the committed snapshot, the surface is read from the imported module (a
field's type and a port's signature, not only a name), a removal is one change among several kinds and
each is classified, and the check is the gate. Its precautions are kept: a dropped name and a dropped
public or dunder method are caught (``fields`` and ``methods``, a port's dunders included); a method
moved to a base class in the same module is not a removal (``_methods`` walks the module's own bases);
a caller that uses ``module.attr`` breaks on a dropped name though every import still passes (the reason
for the script, its L5-10), so an enum member is a name too (``members``, which Hermes does not list);
an unreadable base refuses to report a clean diff (``load_snapshot``: L162-165); and there is no
allowlist file to maintain (``EXEMPT`` is empty).
Pattern from codex@a956835 codex-rs/app-server-protocol/src/schema_fixtures_tests.rs:
json_schema_fixtures_match_generated (L40-44), assert_schema_fixtures_match_generated (L121-139) and
assert_schema_trees_match (L159-210), with changes: Codex regenerates its schema into a temp dir,
compares it with the vendored copy and fails with the diff and the command that rewrites it; here the
generated side is ``contract_surface()``, the failure names the classified changes and the bump they
need, and the rewrite is itself gated on that bump (Codex's rewrite is an ignored test with no gate).
"""

from __future__ import annotations

import argparse
import collections.abc
import dataclasses
import inspect
import json
import math
import re
import subprocess
import sys
import types
import typing
from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, ForwardRef, Literal, NamedTuple, TypeVar, Union

from pydantic import BaseModel
from pydantic.fields import FieldInfo

from agentogami import contracts as c

SNAPSHOT = Path(__file__).resolve().parent / "golden" / "surface.json"
REPO_ROOT = Path(__file__).resolve().parents[2]
REGENERATE = "python tests/contracts/surface_snapshot.py --write"

# A name that cannot be described, with the reason. Its entry in the surface is `{"kind": "exempt",
# "reason": ...}`, so the name is still listed and removing it is seen. Every name in `__all__` is
# described today.
EXEMPT: dict[str, str] = {}

Bump = Literal["none", "patch", "minor", "major"]
RANK: dict[str, int] = {"none": 0, "patch": 1, "minor": 2, "major": 3}

# ---------------------------------------------------------------------------
# Rendering a type (never `str(annotation)`)
# ---------------------------------------------------------------------------


def _is_scalar(value: Any) -> bool:
    return value is not None and isinstance(value, (str, int, float))


def _scalar(value: Any) -> str:
    """A setting's value: a string in double quotes with JSON's escapes, anything else as Python writes it."""
    return json.dumps(value, ensure_ascii=False) if isinstance(value, str) else repr(value)


def _is_alias_type(tp: Any) -> bool:
    # `typing_extensions.TypeAliasType` (the contracts use it) and `typing.TypeAliasType` (3.12+).
    return type(tp).__name__ == "TypeAliasType" and hasattr(tp, "__value__")


def _is_type_expression(obj: Any) -> bool:
    return typing.get_origin(obj) is not None or _is_alias_type(obj) or isinstance(obj, (types.UnionType, TypeVar))


def _meta_text(meta: Any) -> str:
    """One piece of `Annotated` metadata as the constraint it sets. A bound or a flag reads as `name=value`
    (`ge=0`, `strict=True`, `pattern="..."`); a validator or serializer reads as its class and its plain
    settings (`PlainSerializer(when_used="json")`), not its function, which is code and not surface. A
    docstring (`"..."` or `Doc(...)`) is nothing."""
    if isinstance(meta, str) or type(meta).__name__ == "Doc":
        return ""
    if isinstance(meta, FieldInfo):  # a `Field(...)` inside `Annotated`
        parts = [_meta_text(item) for item in meta.metadata]
        if meta.discriminator is not None:
            parts.append(f"discriminator={_scalar(meta.discriminator) if isinstance(meta.discriminator, str) else type(meta.discriminator).__name__}")
        return ", ".join(part for part in parts if part)
    if dataclasses.is_dataclass(meta) and not isinstance(meta, type):
        attrs = {field.name: getattr(meta, field.name) for field in dataclasses.fields(meta)}
    else:
        attrs = dict(getattr(meta, "__dict__", {}))
    settings = ", ".join(f"{key}={_scalar(value)}" for key, value in sorted(attrs.items()) if _is_scalar(value))
    if not settings or any(callable(value) for value in attrs.values()):
        return f"{type(meta).__name__}({settings})"
    return settings


def _annotated(base: str, metadata: list[str]) -> str:
    parts = [text for text in metadata if text]
    return base if not parts else f"Annotated[{', '.join([base, *parts])}]"


def _literal(value: Any) -> str:
    if isinstance(value, Enum):
        return f"{type(value).__qualname__}.{value.name}"
    if value is None or isinstance(value, (bool, int, str)):
        return json.dumps(value, ensure_ascii=False)
    raise TypeError(f"cannot render the literal {value!r} canonically")


def render_type(tp: Any, _seen: tuple[int, ...] = ()) -> str:
    """A type as canonical text: the same under every Python version and for `typing`, `typing_extensions`
    and `collections.abc` alike. A class is its bare qualified name; a union keeps its declared order; the
    module's own `TypeAliasType`s are expanded (a recursive one stops at its name); another library's
    alias (`JsonValue`) is its name. Anything else raises: a guess would be a different text on another
    machine."""
    if tp is Any:
        return "Any"
    if tp is None or tp is type(None):
        return "None"
    if tp is Ellipsis:
        return "..."
    if isinstance(tp, str):  # an annotation still in text form
        return tp
    if isinstance(tp, ForwardRef):
        return tp.__forward_arg__
    if isinstance(tp, TypeVar):
        return tp.__name__
    if _is_alias_type(tp):
        if tp.__module__ != c.__name__ or id(tp) in _seen:
            return str(tp.__name__)
        value = tp.__value__
        if isinstance(value, str):  # `TypeAliasType("X", "<text>")`: the module's own text, read in its namespace
            value = eval(value, vars(c))  # noqa: S307
        return render_type(value, (*_seen, id(tp)))
    origin, args = typing.get_origin(tp), typing.get_args(tp)
    if origin is Annotated:
        return _annotated(render_type(args[0], _seen), [_meta_text(meta) for meta in args[1:]])
    if origin is Union or origin is types.UnionType:
        return " | ".join(render_type(arg, _seen) for arg in args)
    if origin is Literal:
        return f"Literal[{', '.join(_literal(arg) for arg in args)}]"
    if origin is collections.abc.Callable:
        if not args:
            return "Callable"
        params, result = args
        shown = "..." if params is Ellipsis else f"[{', '.join(render_type(arg, _seen) for arg in params)}]"
        return f"Callable[{shown}, {render_type(result, _seen)}]"
    if origin is not None:
        return f"{origin.__qualname__}[{', '.join(render_type(arg, _seen) for arg in args)}]"
    if isinstance(tp, type):
        return tp.__qualname__
    raise TypeError(f"cannot render the type {tp!r} canonically")


# ---------------------------------------------------------------------------
# Describing a name
# ---------------------------------------------------------------------------

_NO_FORM = object()


def json_form(value: Any) -> Any:
    """The JSON form of a default or a constant, or `_NO_FORM`: an enum is its value, a set is its
    elements sorted, a tuple keeps its order."""
    if isinstance(value, Enum):
        return json_form(value.value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else _NO_FORM
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [json_form(item) for item in value]
        if any(item is _NO_FORM for item in items):
            return _NO_FORM
        return sorted(items, key=lambda item: json.dumps(item, sort_keys=True)) if isinstance(value, (set, frozenset)) else items
    if isinstance(value, Mapping):
        items = {key: json_form(item) for key, item in value.items()}
        return _NO_FORM if not all(isinstance(key, str) for key in items) or _NO_FORM in items.values() else items
    return _NO_FORM


def _param(param: inspect.Parameter) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": param.name,
        "kind": param.kind.name.lower(),
        "annotation": None if param.annotation is param.empty else render_type(param.annotation),
    }
    if param.default is not param.empty:
        form = json_form(param.default)
        entry["default"] = "<no JSON form>" if form is _NO_FORM else form
    return entry


def _callable_entry(kind: str, fn: Any) -> dict[str, Any]:
    """A function, method or property by its signature. `self` and `cls` are not parameters a caller passes."""
    signature = inspect.signature(fn, eval_str=True)
    returns = None if signature.return_annotation is inspect.Signature.empty else render_type(signature.return_annotation)
    if kind == "property":
        return {"kind": "property", "returns": returns}
    params = list(signature.parameters.values())
    if kind in ("method", "classmethod"):
        params = params[1:]
    return {"kind": kind, "async": inspect.iscoroutinefunction(fn), "params": [_param(p) for p in params], "returns": returns}


def _own_bases(cls: type) -> list[type]:
    """The class and its bases defined in the same module, base first: what the module itself declares."""
    return [klass for klass in reversed(cls.__mro__) if klass.__module__ == cls.__module__]


def _methods(cls: type, *, dunders: bool) -> dict[str, Any]:
    """The public methods, class methods, static methods and properties the module declares on the class or
    on a base in the same module (moving one to a base is not removing it). A port also lists the dunders
    it declares (`__call__`, `__aenter__`): they are its protocol."""
    found: dict[str, Any] = {}
    for klass in _own_bases(cls):
        for name, raw in vars(klass).items():
            if name.startswith("_") and not (dunders and name.startswith("__") and name.endswith("__")):
                continue
            if isinstance(raw, staticmethod):
                kind, fn = "staticmethod", raw.__func__
            elif isinstance(raw, classmethod):
                kind, fn = "classmethod", raw.__func__
            elif isinstance(raw, property):
                kind, fn = "property", raw.fget
            elif inspect.isfunction(raw):
                kind, fn = "method", raw
            else:
                continue
            if fn is not None and getattr(fn, "__module__", None) == klass.__module__:
                found[name] = _callable_entry(kind, fn)
    return found


def _annotations(cls: type) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for klass in _own_bases(cls):
        found.update(inspect.get_annotations(klass, eval_str=True))
    return found


def _init(cls: type) -> dict[str, Any] | None:
    for klass in _own_bases(cls)[::-1]:
        if "__init__" in vars(klass):
            return _callable_entry("method", vars(klass)["__init__"])
    return None


def _field(info: FieldInfo) -> dict[str, Any]:
    metadata = [_meta_text(meta) for meta in info.metadata]
    if info.discriminator is not None:
        metadata.append(f"discriminator={_scalar(info.discriminator)}" if isinstance(info.discriminator, str) else "discriminator")
    entry: dict[str, Any] = {"type": _annotated(render_type(info.annotation), metadata), "required": info.is_required()}
    for attr in ("alias", "validation_alias", "serialization_alias"):
        value = getattr(info, attr)
        if value is not None and (attr == "alias" or value != info.alias):
            entry[attr] = value if isinstance(value, str) else type(value).__name__
    if info.exclude:
        entry["exclude"] = True
    if not entry["required"]:
        if info.default_factory is not None:
            entry["default_factory"] = getattr(info.default_factory, "__qualname__", type(info.default_factory).__qualname__)
        elif (form := json_form(info.default)) is not _NO_FORM:
            entry["default"] = form
    return entry


def describe(name: str, obj: Any) -> dict[str, Any]:
    """What a caller can depend on in one public name: its `kind` and the rest of the entry (see the module docstring)."""
    if inspect.isclass(obj):
        if issubclass(obj, Enum):
            # `__members__` and not iteration: an alias is a name a caller can write as well.
            return {"kind": "enum", "members": {name: member.value for name, member in sorted(obj.__members__.items())}}
        if issubclass(obj, BaseModel):
            config = {key: value for key, value in sorted(obj.model_config.items()) if _is_scalar(value)}
            fields = {field: _field(info) for field, info in obj.model_fields.items()}
            return {"kind": "record", "config": config, "fields": fields, "methods": _methods(obj, dunders=False)}
        if getattr(obj, "_is_protocol", False):
            attributes = {attr: render_type(tp) for attr, tp in sorted(_annotations(obj).items())}
            return {"kind": "port", "attributes": attributes, "methods": _methods(obj, dunders=True)}
        bases = [base.__qualname__ for base in obj.__bases__]
        if issubclass(obj, BaseException):
            return {"kind": "error", "bases": bases, "init": _init(obj)}
        return {"kind": "class", "bases": bases, "init": _init(obj), "methods": _methods(obj, dunders=False)}
    if inspect.isfunction(obj):
        return _callable_entry("function", obj)
    if _is_type_expression(obj):
        return {"kind": "alias", "value": render_type(obj)}
    form = json_form(obj.model_dump(mode="json") if isinstance(obj, BaseModel) else obj)
    if form is _NO_FORM:
        raise TypeError(f"cannot describe {name}: a {type(obj).__name__} has no JSON form (list it in EXEMPT with a reason)")
    return {"kind": "constant", "value": form}


def contract_surface() -> dict[str, Any]:
    """Contracts and API-only declarations, using the same canonical descriptions."""
    from agentogami import api

    for name in sorted(set(api.__all__) & set(c.__all__)):
        if getattr(api, name) is not getattr(c, name):
            raise ValueError(f"api.{name} must re-export agentogami.contracts.{name} unchanged")

    surface = {
        name: {"kind": "exempt", "reason": EXEMPT[name]} if name in EXEMPT else describe(name, getattr(c, name))
        for name in sorted(c.__all__)
    }
    for name in sorted(set(api.__all__) - set(c.__all__)):
        obj = getattr(api, name)
        entry = describe(name, obj)
        if inspect.isfunction(obj):
            # OpenClaw api-diff.ts: reachable declarations matter as well as the
            # exported signature. Contract types already have their own entries.
            reachable: dict[str, Any] = {}

            def visit(tp: Any) -> None:
                for arg in typing.get_args(tp):
                    visit(arg)
                if (inspect.isclass(tp) and tp.__module__.startswith("agentogami.")
                        and getattr(c, tp.__name__, None) is not tp):
                    key = tp.__module__ + "." + tp.__qualname__
                    if key not in reachable:
                        reachable[key] = describe(key, tp)
                        for annotation in typing.get_type_hints(tp, include_extras=True).values():
                            visit(annotation)

            signature = inspect.signature(obj, eval_str=True)
            for annotation in [signature.return_annotation, *(p.annotation for p in signature.parameters.values())]:
                visit(annotation)
            if reachable:
                entry["reachable"] = reachable
        surface["api." + name] = entry
    return surface


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def render_snapshot(version: str | None = None, surface: dict[str, Any] | None = None) -> str:
    """The text of the snapshot file: the version and the surface, now unless they are given."""
    return canonical_json({
        "contracts_version": c.CONTRACTS_VERSION if version is None else version,
        "surface": contract_surface() if surface is None else surface,
    })


# ---------------------------------------------------------------------------
# The bump rule (spec 01 section 4.2)
# ---------------------------------------------------------------------------

# Adding a value (a member) to these enums is a MINOR bump (a caller's input, section 4.2). Every enum whose name ends
# in `Status`, and `EffectClass`, `OutcomeKind`, `LimitReason`, `OperationResolution`, `ReservationStatus`,
# `BudgetScopeKind` and `ConflictKind`, are MAJOR (a state or case its readers must handle). An enum the
# table does not name is MAJOR as well, the conservative default, and its change says so.
MINOR_ON_NEW_VALUE = frozenset({"EventType", "Profile", "BudgetMode", "ReservationPurpose"})
MAJOR_ON_NEW_VALUE = frozenset({
    "EffectClass", "OutcomeKind", "LimitReason", "OperationResolution", "ReservationStatus", "BudgetScopeKind", "ConflictKind",
})
# The version constant is the bump itself, not a surface change.
VERSION_NAME = "CONTRACTS_VERSION"


class Change(NamedTuple):
    bump: str  # "minor" or "major"
    where: str  # the public name, then the path inside its entry
    what: str

    def __str__(self) -> str:
        return f"{self.bump.upper():5} {self.where}: {self.what}"


def enum_is_named(name: str) -> bool:
    """Does spec 01 section 4.2 say what adding a value to this enum costs?"""
    return name in MINOR_ON_NEW_VALUE or name in MAJOR_ON_NEW_VALUE or name.endswith("Status")


_ABSENT = object()


def _walk(was: Any, now: Any, path: tuple[str, ...] = ()) -> typing.Iterator[tuple[tuple[str, ...], Any, Any]]:
    """The leaves that differ between two JSON values. A key on one side only is `_ABSENT` on the other; a
    list is compared whole."""
    if isinstance(was, dict) and isinstance(now, dict):
        for key in sorted(was.keys() | now.keys()):
            yield from _walk(was.get(key, _ABSENT), now.get(key, _ABSENT), (*path, key))
    elif was != now:
        yield path, was, now


def _short(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False)
    return text if len(text) <= 120 else text[:117] + "..."


def _classify(kind: str, name: str, path: tuple[str, ...], was: Any, now: Any) -> Change:
    where = ".".join((name, *path))
    if was is _ABSENT:
        if kind in ("record", "class") and len(path) == 2 and path[0] == "methods":
            return Change("minor", where, "method added")
        if kind == "record" and len(path) == 2 and path[0] == "fields":
            if now["required"]:
                return Change("major", where, "required field added")
            return Change("minor", where, "optional field with a default added")
        return Change("major", where, "added")
    if now is _ABSENT:
        return Change("major", where, "removed")
    return Change("major", where, f"changed: {_short(was)} -> {_short(now)}")


def _enum_changes(name: str, was: dict[str, Any], now: dict[str, Any]) -> list[Change]:
    """A member removed or renamed (a rename is a removal and an addition), or one whose value changed, is
    MAJOR: callers write `Enum.NAME` and readers store the value. A member added follows the table's rule
    for a value added to this enum."""
    bump = "minor" if name in MINOR_ON_NEW_VALUE else "major"
    note = "" if enum_is_named(name) else " (this enum is not named in spec 01 section 4.2: MAJOR by default)"
    after = now["members"]
    if "members" not in was:
        # The format before member names were recorded (`values`, sorted): same surface when the value sets
        # match, so rewriting the snapshot into `members` needs no bump. With no names on the old side, only
        # values are compared, as then. Delete this branch once no branch holds a snapshot in that form.
        values = set(was["values"])
        changes = [Change("major", f"{name}.values.{value}", "value removed") for value in sorted(values - set(after.values()))]
        return changes + [
            Change(bump, f"{name}.members.{member}", "member added" + note) for member, value in sorted(after.items()) if value not in values
        ]
    before = was["members"]
    changes = [Change("major", f"{name}.members.{member}", "member removed") for member in sorted(before.keys() - after.keys())]
    changes += [
        Change("major", f"{name}.members.{member}", f"value changed: {_short(before[member])} -> {_short(after[member])}")
        for member in sorted(before.keys() & after.keys())
        if before[member] != after[member]
    ]
    return changes + [Change(bump, f"{name}.members.{member}", "member added" + note) for member in sorted(after.keys() - before.keys())]


def surface_changes(old: dict[str, Any], new: dict[str, Any]) -> list[Change]:
    """The changes from one surface to another, each with the bump it needs (spec 01 section 4.2), ordered by name.

    * MAJOR: a public name, field, enum member, method or port member removed or changed (a field or an enum
      member renamed, or a field retyped, is a removal and an addition; an enum member whose value changed is
      a change); a required field added; a member added to an enum named by the table as MAJOR, or to one it
      does not name; a port's signature or members changed; `DIGEST_INPUTS`
      or any other constant or alias changed. The table is silent on a field's default, aliases or
      requiredness, a record's config, a method's signature and an error's bases or `__init__`: they are
      MAJOR too, because a caller or a reader may depend on them.
    * MINOR: a new public name (a port, a record, an enum, an error, a constant, a function); an optional
      field with a default added; a member (a value) added to `EventType`, `Profile`, `BudgetMode` or
      `ReservationPurpose`; a method added to a record or a class. A type reachable through an api
      function's signature follows the same rules as a public name (`_reachable_changes`).
    """
    changes: list[Change] = []
    for name in sorted(old.keys() | new.keys()):
        was, now = old.get(name), new.get(name)
        if name == VERSION_NAME or was == now:
            continue
        if was is None:
            changes.append(Change("minor", name, f"new public {now['kind']}"))  # type: ignore[index]
        elif now is None:
            changes.append(Change("major", name, f"public {was['kind']} removed"))
        elif was["kind"] != now["kind"]:
            changes.append(Change("major", name, f"was a {was['kind']}, is now a {now['kind']}"))
        elif was["kind"] == "enum":
            changes += _enum_changes(name, was, now)
        else:
            outer = {key: value for key, value in was.items() if key != "reachable"}
            inner = {key: value for key, value in now.items() if key != "reachable"}
            changes += [_classify(was["kind"], name, path, before, after) for path, before, after in _walk(outer, inner)]
            changes += _reachable_changes(name, was.get("reachable", {}), now.get("reachable", {}))
    return changes


def _reachable_changes(name: str, was: dict[str, Any], now: dict[str, Any]) -> list[Change]:
    """A type reached through an api function's signature is classified like a public name of its own: a
    new one is MINOR (it can only arrive through a change the rest of the table already classifies, such
    as an optional field added), a removed one MAJOR, and a change inside one by its own kind's rules, so
    an optional field with a default added to a reachable record is MINOR as on a contract record."""
    changes: list[Change] = []
    for key in sorted(was.keys() | now.keys()):
        before, after = was.get(key), now.get(key)
        where = f"{name}.reachable.{key}"
        if before == after:
            continue
        if before is None:
            changes.append(Change("minor", where, f"new reachable {after['kind']}"))  # type: ignore[index]
        elif after is None:
            changes.append(Change("major", where, f"reachable {before['kind']} removed"))
        elif before["kind"] != after["kind"]:
            changes.append(Change("major", where, f"was a {before['kind']}, is now a {after['kind']}"))
        elif before["kind"] == "enum":
            changes += _enum_changes(where, before, after)
        else:
            changes += [_classify(before["kind"], where, path, b, a) for path, b, a in _walk(before, after)]
    return changes


def required_bump(old: dict[str, Any], new: dict[str, Any]) -> Bump:
    """The largest bump any change from `old` to `new` needs; `none` when the surface is the same."""
    return max((change.bump for change in surface_changes(old, new)), key=RANK.__getitem__, default="none")  # type: ignore[return-value]


def parse_version(text: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)", text) if isinstance(text, str) else None
    if match is None:
        raise ValueError(f"{text!r} is not a MAJOR.MINOR.PATCH version")
    return int(match[1]), int(match[2]), int(match[3])


def check_bump(old_version: str, new_version: str, required: Bump) -> str | None:
    """`None` when `new_version` covers a change that needs `required` over `old_version`, else why not.

    From 1.0.0 on the table applies exactly: a MAJOR change needs a new major version, a MINOR one a new
    minor (or major), a PATCH one any rise. Before 1.0.0 (spec 01 section 4.2: "a MINOR may break") any
    surface change needs at least a MINOR bump, whatever its class. With no surface change the version
    may stay or rise. A version that goes backwards always fails."""
    if required not in RANK:
        raise ValueError(f"{required!r} is not a bump: one of {sorted(RANK, key=RANK.__getitem__)}")
    try:
        old, new = parse_version(old_version), parse_version(new_version)
    except ValueError as error:
        return str(error)
    if new < old:
        return f"contracts_version goes backwards: {old_version} -> {new_version}"
    if required == "none":
        return None
    step = "major" if new[0] > old[0] else "minor" if new[1] > old[1] else "patch" if new[2] > old[2] else "none"
    moved = f"goes {old_version} -> {new_version}" if step != "none" else f"stays {old_version}"
    if old[0] == 0:
        if RANK[step] >= RANK["minor"]:
            return None
        return (f"before 1.0.0 any surface change needs at least a MINOR bump ({old_version} -> {old[0]}.{old[1] + 1}.0), "
                f"but contracts_version {moved}")
    if RANK[step] >= RANK[required]:
        return None
    target = {"major": f"{old[0] + 1}.0.0", "minor": f"{old[0]}.{old[1] + 1}.0", "patch": f"{old[0]}.{old[1]}.{old[2] + 1}"}[required]
    return f"this change needs a {required.upper()} bump ({old_version} -> {target}), but contracts_version {moved}"


# ---------------------------------------------------------------------------
# The writer
# ---------------------------------------------------------------------------


def load_snapshot(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """The committed snapshot, or why there is none. A snapshot that is missing or unreadable is never a
    clean pass: there is nothing to classify the surface against (Hermes check_public_surface.py L162-165)."""
    if not path.is_file():
        return None, f"missing: {path}"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        return None, f"unreadable: {path}: {error}"
    return _parse_snapshot(text, str(path))


def _parse_snapshot(text: str, source: str) -> tuple[dict[str, Any] | None, str | None]:
    try:
        data = json.loads(text)
    except ValueError as error:
        return None, f"unreadable: {source}: {error}"
    if not (isinstance(data, dict) and isinstance(data.get("contracts_version"), str) and isinstance(data.get("surface"), dict)):
        return None, f"unreadable: {source} is not {{contracts_version, surface}}"
    return data, None


# Ported from hermes-agent@0a374d167 scripts/ci/check_public_surface.py:main and _show,
# with changes: check both Git return codes and parse the committed canonical snapshot;
# an unresolved ref, unrelated history or absent snapshot is a refusal, never a clean diff.
def load_base_snapshot(base: str, path: Path) -> tuple[dict[str, Any] | None, str]:
    try:
        relative = path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return None, f"snapshot must be inside {REPO_ROOT} when using --base"
    try:
        merged = subprocess.run(
            ["git", "merge-base", base, "HEAD"], cwd=REPO_ROOT,
            capture_output=True,
        )
        revision = merged.stdout.decode("utf-8").strip()
        if merged.returncode != 0 or not revision:
            return None, f"cannot resolve merge-base of {base!r} and HEAD; refusing a clean diff"
        source = f"{revision}:{relative}"
        shown = subprocess.run(
            ["git", "show", source], cwd=REPO_ROOT,
            capture_output=True,
        )
        # Decode here: Windows subprocess text readers run in a separate thread,
        # where a decoding error cannot be caught by this refusal handler.
        text = shown.stdout.decode("utf-8")
    except (OSError, UnicodeError) as error:
        return None, f"cannot read Git baseline: {error}"
    if shown.returncode != 0:
        return None, f"missing or unreadable baseline: {source}"
    data, problem = _parse_snapshot(text, source)
    return data, problem or source


def _shown(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the contract surface snapshot, or rewrite it when the version covers the change.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="exit 1 if the committed snapshot differs from the current surface; write nothing")
    mode.add_argument("--write", action="store_true", help="rewrite the snapshot, only if contracts_version covers the change")
    parser.add_argument("--first-write", action="store_true", help="intentionally create a missing initial snapshot; requires --write")
    parser.add_argument("--base", help="also enforce the bump against the merge-base of this ref and HEAD")
    parser.add_argument("--snapshot", type=Path, default=SNAPSHOT, help="the snapshot file (a test plants faults in a copy)")
    args = parser.parse_args(argv)
    path: Path = args.snapshot

    version = c.CONTRACTS_VERSION
    try:
        surface = contract_surface()
    except ValueError as error:
        print(f"cannot capture contract surface: {error}", file=sys.stderr)
        return 1
    text = render_snapshot(version, surface)
    old, problem = load_snapshot(path)
    if args.first_write and (not args.write or old is not None or args.base):
        print("--first-write requires --write, a missing initial snapshot and no --base", file=sys.stderr)
        return 1
    if args.base:
        baseline, source = load_base_snapshot(args.base, path)
        if baseline is None:
            print(source, file=sys.stderr)
            return 1
        base_changes = surface_changes(baseline["surface"], surface)
        required = max((change.bump for change in base_changes), key=RANK.__getitem__, default="none")
        refusal = check_bump(baseline["contracts_version"], version, required)
        if refusal:
            print(f"the contract surface differs from baseline {source}:", file=sys.stderr)
            for change in base_changes:
                print(f"  {change}", file=sys.stderr)
            print(refusal, file=sys.stderr)
            return 1
    if old is None:
        if args.write and args.first_write and problem and problem.startswith("missing"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
            print(f"wrote {_shown(path)} ({len(surface)} names, contracts_version {version})")
            return 0
        print(f"{problem}" + (f": use `{REGENERATE} --first-write` only for an intentional initial snapshot" if problem and problem.startswith("missing") else ": restore a trustworthy baseline"), file=sys.stderr)
        return 1

    changes = surface_changes(old["surface"], surface)
    required = max((change.bump for change in changes), key=RANK.__getitem__, default="none")
    refusal = check_bump(old["contracts_version"], version, required)  # type: ignore[arg-type]
    current = path.read_text(encoding="utf-8") == text
    if current and args.check:
        print(f"{_shown(path)} is current ({len(surface)} names, contracts_version {version})")
        return 0
    if current:
        print(f"{_shown(path)} is already current")
        return 0

    def report() -> None:
        print(f"the contract surface differs from {_shown(path)}:", file=sys.stderr)
        for change in changes:
            print(f"  {change}", file=sys.stderr)
        if not changes and old["contracts_version"] == version:
            print("  the file is not in canonical form (same surface, same version)", file=sys.stderr)
        elif not changes:
            print(f"  contracts_version is {old['contracts_version']} in the snapshot and {version} now", file=sys.stderr)
        else:
            print(f"the changes need a {required.upper()} bump; contracts_version is {old['contracts_version']} in the snapshot and {version} now", file=sys.stderr)
        if refusal:
            print(refusal, file=sys.stderr)

    if args.check:
        report()
        print(f"run `{REGENERATE}`" + (" once contracts_version covers it" if refusal else ""), file=sys.stderr)
        return 1
    if refusal:
        report()
        print(f"{_shown(path)} was not rewritten", file=sys.stderr)
        return 1
    path.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {_shown(path)} ({len(changes)} change(s), bump {required}, contracts_version {old['contracts_version']} -> {version})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
