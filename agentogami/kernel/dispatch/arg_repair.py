"""Dispatch's one repair of a tool call's arguments before they are refused (step 1 of `capability.py`).

A model writes JSON, and a careful caller still sends forms a declared type refuses although nothing about the value is wrong:
a bare value where a list is declared, a list encoded as a JSON string, a JSON array where a tuple is declared (a strict model),
a whole number where a float is declared (strict). The reference harnesses repair these instead of refusing them. Here the repair
is run only on arguments the tool's own `input_model` refused, it is guided by that refusal (Pydantic names the declared type at
each place, so no second reading of the schema can disagree with the model's), and its result is used only when the
`input_model` accepts it. Otherwise the original refusal stands. The repaired arguments are the call's arguments from then on:
prepared, digested, approved, tokenized and executed as one value, so an approval always binds to what runs.

A repair never changes what a value means: a string is never split (it becomes a one-item list, or the list it encodes as
JSON, nothing else), a number is never rounded (a float where an integer is declared stays refused; an integer becomes a float
only when the float is the same number), an unknown field is never dropped (`extra_forbidden` is not repaired), and None is never
made a list (the tool's default decides between "left out" and "empty"). A place under a union of several models is not repaired:
which branch the caller meant is not lossless to guess.

Only a plain read is repaired (`repair_applies`; the 2026-11-25 kernel review, finding 1): a call that is not an MCP call and
asks for no approval. The arguments of a write, of an MCP call and of a call a person approves are never altered by the
platform: admission's frontier check and the approval binding compare them with the call the model sent, and such a call gets
the refusal as a counted retry, so the model corrects it.
"""
# Ported from hermes-agent@0a374d167 tools/arg_coercion.py:coerce_tool_args (with changes): Hermes's repairs of a bare value
# where an array is declared (wrapped in a one-item list) and of a JSON-encoded array or object where one is declared (parsed only
# when its kind matches), applied to the places Pydantic's refusal names instead of a walk of the JSON schema, plus two lossless
# ones a strict model needs (a JSON array for a tuple, an exact integer for a float). Not taken: Hermes's numeric and boolean
# strings ("42", "true"), which a lax model already accepts and a strict one refuses on purpose; its schema-key unrenaming.
from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ValidationError

from agentogami.contracts import EffectClass

__all__ = ["repair_applies", "repaired_arguments"]

# PROPOSED (docs/REFERENCE-PARAMETERS.md "argument repair passes"): a repair can uncover a refusal nested inside the value it
# repaired (a list whose items are then checked); four rounds cover a list of objects holding a list, and each round is one
# validation of the arguments
MAX_REPAIR_PASSES = 4

_SEQUENCES = {"list_type": list, "tuple_type": tuple}
_OBJECTS = {"dict_type", "model_type", "model_attributes_type"}


def repair_applies(effect: EffectClass, *, mcp: bool, asks: bool) -> bool:
    """Whether a refused call may be repaired: only a read that is not an MCP call (its server decides what its arguments mean)
    and does not ask for approval (`asks`: its policy decision is an ask, or it already has a stored operation)."""
    return effect is EffectClass.READ and not mcp and not asks


def _decoded(text: str, kind: type) -> Any:
    """`text` parsed as JSON when it holds exactly a `kind` (a JSON array for list, an object for dict), else None."""
    stripped = text.strip()
    if not stripped.startswith("[" if kind is list else "{"):
        return None
    try:
        parsed = json.loads(stripped)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, kind) else None


def _repair(kind: str, value: Any) -> tuple[bool, Any]:
    """(whether `value` has a lossless repair for a refusal of `kind`, the repaired value)."""
    if kind in _SEQUENCES:
        wanted = _SEQUENCES[kind]
        if isinstance(value, list) and wanted is tuple:
            return True, tuple(value)
        if isinstance(value, str):
            parsed = _decoded(value, list)
            return True, wanted(parsed) if parsed is not None else wanted([value])
        if isinstance(value, (int, float, dict)):      # bool is an int; None is never wrapped
            return True, wanted([value])
        return False, value
    if kind in _OBJECTS and isinstance(value, str):
        parsed = _decoded(value, dict)
        return parsed is not None, parsed
    if kind == "float_type" and type(value) is int and float(value) == value:
        return True, float(value)
    return False, value


def _place(root: Any, loc: tuple[Any, ...]) -> tuple[Any, Any] | None:
    """(the container that holds the value at `loc`, its key) when every step of `loc` is a key or an index of the arguments.
    A union of models names each branch as a step of its own (`("u", "A")`), which is no key of the arguments, so such a place
    is never repaired; an Optional field is one place (Pydantic names no branch for it)."""
    parent, key, node = None, None, root
    for step in loc:
        if isinstance(node, dict) and isinstance(step, str) and step in node:
            parent, key, node = node, step, node[step]
        elif isinstance(node, list) and type(step) is int and 0 <= step < len(node):
            parent, key, node = node, step, node[step]
        else:
            return None
    return (parent, key) if parent is not None else None


def repaired_arguments(input_model: type[BaseModel], args: Any) -> dict[str, Any] | None:
    """`args` with every lossless repair the refusal of `input_model` names, when `input_model` then accepts them; None when
    there is nothing to repair or the repaired arguments are still refused (the original refusal stands). `args` is not changed."""
    if not isinstance(args, Mapping):
        return None
    value: dict[str, Any] = copy.deepcopy(dict(args))
    changed = False
    for _ in range(MAX_REPAIR_PASSES):
        try:
            input_model.model_validate(value)
        except ValidationError as error:
            errors = error.errors(include_url=False, include_context=False)
        else:
            return value if changed else None
        progressed = False
        for item in errors:
            loc = tuple(item["loc"])
            place = _place(value, loc)
            if place is None:
                continue
            parent, key = place
            done, repaired = _repair(item["type"], parent[key])
            if done:
                parent[key] = repaired
                progressed = changed = True
        if not progressed:
            return None
    try:
        input_model.model_validate(value)
    except ValidationError:
        return None
    return value
