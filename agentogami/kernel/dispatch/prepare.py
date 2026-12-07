"""Dispatch's preparation: canonical arguments, resource, preconditions, digest and server `op_id`
(02.71, 03.02; spec 03 sections 4.3-4.4; design sections 5, 7.3 steps 1-2, 7.4 and 8.3).

- The canonical args are the args the SDK validated, read in JSON mode (`pydantic_core.
  to_jsonable_python`): a datetime, date, UUID, Decimal, enum, nested model, set or tuple becomes its
  JSON value, so the args stored and digested are plain JSON. The tool is handed the validated args
  themselves (Python objects, what its own schema validated), and the guard digests them the same
  way, so whatever runs is bound to what was prepared. A value with no JSON form (an unknown type,
  NaN, infinity) is refused, never given a fallback text that two values could share: there is no
  `fallback` and no `serialize_unknown`, and `canonical_json` refuses NaN.
- The digest is sha256 over `DIGEST_INPUTS` as canonical JSON (`sort_keys`, compact separators,
  `ensure_ascii=False`, `allow_nan=False`), never a Python-mode dump. One function computes it, for
  the prepared action and for a guard checking the call it is handed against the dispatch token
  (`ledger.TokenBinding`), so the two cannot disagree.
- `op_id` is derived from the call key `(run_id, tool_call_id)`, where `run_id` is the logical run
  (`RunIdentity.run_id`, which survives pauses and restarts), so a retry or a replay after a resume
  gets the same one. It is not the digest: two calls with the same arguments are two operations.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
from types import MemberDescriptorType
from typing import Any

from pydantic import AliasPath, BaseModel, Secret, SecretBytes, SecretStr, TypeAdapter
from pydantic_core import PydanticUndefined, SchemaValidator, to_jsonable_python

from agentogami.contracts import DIGEST_INPUTS, PreparedAction, Principal, RunIdentity, ToolContext, ToolSpec


# Shared READ fidelity copied from reviewed agentogami@c9de04e597af366b1770ce520c659e2d52df9998.
# Ported from hermes-agent@0a374d167 agent/tool_guardrails.py:_canonical_json (L207), with changes:
# Hermes passes `default=str`, which writes any value as its text, so two values can share a digest;
# here there is no fallback, and `allow_nan=False` refuses NaN and infinity (spec 02 §5 row 02.71).
def canonical_json(value: Any) -> str:
    """Sorted, compact JSON with non-ASCII kept. Raises `TypeError` for a value JSON has no form for,
    and `ValueError` for NaN or infinity."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


# Ported from hermes-agent@0a374d167 plugins/hermes-achievements/dashboard/plugin_api.py:_json_safe
# (L191-198), with changes: retain the SDK's JSON serialization (including model serializers),
# sort both set types by canonical JSON so mixed JSON types work, and preserve ordered arrays.
def _order_sets(source: Any, serialized: Any) -> Any:
    if isinstance(source, BaseModel):
        source = source.model_dump(mode="python", by_alias=True)
    elif is_dataclass(source) and not isinstance(source, type):
        source = {field.name: getattr(source, field.name) for field in fields(source)}
    if isinstance(source, Mapping) and isinstance(serialized, dict):
        if any(not isinstance(key, str) for key in source):
            raise TypeError("JSON object keys must be strings")
        return {key: _order_sets(source.get(key), item) for key, item in serialized.items()}
    if isinstance(source, (list, tuple, set, frozenset)) and isinstance(serialized, list):
        if len(source) == len(serialized):
            serialized = [_order_sets(item, converted) for item, converted in zip(source, serialized)]
        if isinstance(source, (set, frozenset)):
            serialized = sorted(serialized, key=canonical_json)
    return serialized


def _argument_storage(value: Any) -> tuple[Any, ...]:
    """Read supported instance storage without consulting mutable field maps or getters.

    Detached snapshots keep the original dictionary keys and slot values even if a hook
    removes model_fields/__dataclass_fields__ entries. Custom equality and compare=False
    cannot erase that authority. Slot descriptors read storage directly, including inherited
    slots; properties and other executable descriptors are never enumerated or evaluated.
    """
    try:
        dictionary = object.__getattribute__(value, "__dict__")
    except AttributeError:
        dictionary = None
    # Pydantic's fields-set tracks how validation populated values, not body-bound state.
    # Extras/private storage is included explicitly below; avoid traversing it twice.
    bookkeeping = {"__pydantic_fields_set__", "__pydantic_extra__", "__pydantic_private__"}
    slots = tuple(
        tuple((name, descriptor.__get__(value, type(value)))
              for name, descriptor in vars(owner).items()
              if isinstance(descriptor, MemberDescriptorType)
              and not (isinstance(value, BaseModel) and name in bookkeeping))
        for owner in type(value).__mro__
    )
    if isinstance(value, BaseModel):
        return (dictionary, slots, object.__getattribute__(value, "__pydantic_extra__"),
                object.__getattribute__(value, "__pydantic_private__"))
    return dictionary, slots


def _refuse_secret_holders(value: Any, seen: set[int] | None = None) -> None:
    """Refuse masked holders before any serializer/getter can read them, including exclusions."""
    if isinstance(value, (Secret, SecretStr, SecretBytes)):
        raise ValueError("tool arguments cannot contain secret holders")
    if seen is None:
        seen = set()
    if id(value) in seen:
        return  # the existing Pydantic serializer refuses cycles
    seen.add(id(value))
    if isinstance(value, BaseModel) or (is_dataclass(value) and not isinstance(value, type)):
        children = _argument_storage(value)
    elif isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("JSON object keys must be strings")
        children = value.values()
    elif isinstance(value, (list, tuple, set, frozenset)):
        children = value
    elif isinstance(value, Enum):
        children = [value.value]
    else:
        return
    for child in children:
        _refuse_secret_holders(child, seen)


def _same_arguments(left: Any, right: Any) -> bool:
    """Compare captured storage; custom equality and mutable declarations are not authority."""
    if type(left) is not type(right):
        return False
    if isinstance(left, BaseModel) or (is_dataclass(left) and not isinstance(left, type)):
        return _same_arguments(_argument_storage(left), _argument_storage(right))
    if isinstance(left, Mapping):
        return left.keys() == right.keys() and all(_same_arguments(value, right[key])
                                                   for key, value in left.items())
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(_same_arguments(a, b) for a, b in zip(left, right))
    if isinstance(left, (set, frozenset)):
        remaining = list(right)
        for value in left:
            for index, other in enumerate(remaining):
                if _same_arguments(value, other):
                    remaining.pop(index)
                    break
            else:
                return False
        return not remaining
    if isinstance(left, Enum):
        return left.name == right.name and _same_arguments(left.value, right.value)
    return bool(left == right)


def _faithful_value(source: Any, serialized: Any) -> Any:
    """Check reconstruction through Pydantic; return typed children for declared validation.

    This is a fidelity guard, not a serializer: JSON still comes only from the existing
    Pydantic seam. Serialization aliases are translated to field names for validation,
    including nested models/dataclasses. Missing fields must reconstruct their actual value.
    """
    if isinstance(source, BaseModel) or (is_dataclass(source) and not isinstance(source, type)):
        model = isinstance(source, BaseModel)
        if model and getattr(type(source), "__pydantic_root_model__", False):
            data = _faithful_value(source.root, serialized)
        else:
            if not isinstance(serialized, dict):
                raise ValueError("tool arguments cannot be represented faithfully")
            metadata = type(source).model_fields if model else getattr(type(source), "__pydantic_fields__", {})
            names = metadata if model else (field.name for field in fields(source))
            data = dict(serialized)
            for name in names:
                value = getattr(source, name)
                info = metadata.get(name)
                alias = (getattr(info, "serialization_alias", None) or getattr(info, "alias", None) or name)
                if alias in serialized:
                    if alias != name:
                        data.pop(alias, None)
                    data[name] = _faithful_value(value, serialized[alias])
                else:
                    # Exclusion cannot conceal an unsupported value, including a nested model.
                    _faithful_value(value, to_jsonable_python(value))
            if model:
                for name, value in (source.model_extra or {}).items():
                    if name in serialized:
                        data[name] = _faithful_value(value, serialized[name])
        try:
            restored = (type(source).model_validate(data, by_alias=False, by_name=True) if model else
                        TypeAdapter(type(source)).validate_python(data, by_alias=False, by_name=True))
            # The source's existing JSON serialization may populate computed cached fields.
            # Give its reconstruction the same lifecycle before comparing every stored value.
            _refuse_secret_holders(restored)
            to_jsonable_python(restored)
            _refuse_secret_holders(restored)
            same = _same_arguments(source, restored)
        except Exception:
            raise ValueError("tool arguments cannot be represented faithfully") from None
        if not same:
            raise ValueError("tool arguments cannot be represented faithfully")
        return restored
    if isinstance(source, Mapping):
        if any(not isinstance(key, str) for key in source):
            raise TypeError("JSON object keys must be strings")
        if not isinstance(serialized, dict) or source.keys() != serialized.keys():
            raise ValueError("tool arguments cannot be represented faithfully")
        return {key: _faithful_value(value, serialized[key]) for key, value in source.items()}
    if isinstance(source, (list, tuple, set, frozenset)):
        if not isinstance(serialized, list) or len(source) != len(serialized):
            raise ValueError("tool arguments cannot be represented faithfully")
        if isinstance(source, (set, frozenset)):
            # Canonical JSON sorts sets; source iteration need not have that order.
            # Align one-to-one through the existing serializer/order seam, then check
            # every child's typed fields. Matching JSON alone never proves fidelity.
            remaining = list(serialized)
            restored = []
            for value in source:
                key = canonical_json(_order_sets(value, to_jsonable_python(value)))
                for index, item in enumerate(remaining):
                    if canonical_json(_order_sets(value, item)) == key:
                        restored.append(_faithful_value(value, item))
                        remaining.pop(index)
                        break
                else:
                    raise ValueError("tool arguments cannot be represented faithfully")
            return restored
        return [_faithful_value(value, item) for value, item in zip(source, serialized)]
    return serialized


def canonical_args(args: Mapping[str, Any]) -> dict[str, Any]:
    """One strict JSON representation for preparation and the arguments the guard actually sees.

    The SDK's typed values keep their JSON serializers; unordered sets become sorted arrays.
    Reconstruct Python arguments on resume by validating this JSON through the tool schema.
    """
    if not isinstance(args, Mapping):
        raise TypeError(f"tool args must be a mapping, got {type(args).__name__}")
    _refuse_secret_holders(args)
    serialized = to_jsonable_python(args)
    _faithful_value(args, serialized)
    canonical = _order_sets(args, serialized)
    canonical_json(canonical).encode("utf-8")  # refuse nonfinite numbers and malformed text
    return canonical


def _mutable_argument_ids(value: Any, seen: set[int] | None = None) -> set[int]:
    """Only supported argument state that must detach; immutable containers still visit children."""
    if seen is None:
        seen = set()
    if id(value) in seen:
        return set()
    seen.add(id(value))
    mutable = isinstance(value, (BaseModel, Mapping, list, set)) or is_dataclass(value)
    found = {id(value)} if mutable else set()
    if isinstance(value, BaseModel) or (is_dataclass(value) and not isinstance(value, type)):
        children = _argument_storage(value)
    elif isinstance(value, Mapping):
        children = value.values()
    elif isinstance(value, (list, tuple, set, frozenset)):
        children = value
    elif isinstance(value, Enum):
        children = (value.value,)
    else:
        children = ()
    for child in children:
        found.update(_mutable_argument_ids(child, seen))
    return found


def _snapshot_arguments(args: Mapping[str, Any]) -> Mapping[str, Any]:
    """A faithful detached snapshot, shared by preparation and ephemeral executable bindings."""
    try:
        _refuse_secret_holders(args)
        snapshot = deepcopy(args)
        _refuse_secret_holders(snapshot)
        if (not _same_arguments(args, snapshot)
                or _mutable_argument_ids(args) & _mutable_argument_ids(snapshot)):
            raise ValueError
        return snapshot
    except Exception:
        raise ValueError("tool arguments cannot be represented faithfully") from None


def _alias_paths(alias: Any) -> list[list[str | int]]:
    if isinstance(alias, str):
        return [[alias]]
    if isinstance(alias, list):
        return alias if alias and isinstance(alias[0], list) else [alias]
    return []


def _canonical_validator(input_model: type[BaseModel]) -> SchemaValidator:
    """Validate existing JSON through the declared schema, accepting its serialization aliases.

    No upstream alias adapter is copied: the pinned SDK uses Pydantic's SchemaValidator
    (_function_schema.py:function_schema). Only declared field lookup/discriminator aliases are
    adapted here; the serializer, model classes, validators and union selection remain Pydantic's.
    This detached schema never receives runtime argument classes or alters a class's schema.
    """
    schema = input_model.__pydantic_core_schema__
    nodes: list[dict[str, Any]] = []

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            node = isinstance(value.get("type"), str)
            if node:
                nodes.append(value)
                if value["type"] == "default" and "default" in value:
                    # Copying or compiling a default may hash a Secret key and extract its value.
                    _refuse_secret_holders(value["default"])
                if value["type"] == "model":
                    for private in value["cls"].__private_attributes__.values():
                        _refuse_secret_holders(private.default)
            for key, child in value.items():
                if not node or key not in ("metadata", "config", "serialization", "default", "default_factory"):
                    visit(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                visit(child)

    visit(schema)
    schema = deepcopy(schema)  # only after getter-free declared-default preflight
    nodes.clear()
    visit(schema)
    definitions = {node["ref"]: node for node in nodes if "ref" in node}
    for node in nodes:
        if node.get("type") in ("model-field", "dataclass-field", "typed-dict-field"):
            alias = node.get("serialization_alias")
            if alias is not None:
                paths = [[alias], *_alias_paths(node.get("validation_alias"))]
                node["validation_alias"] = [path for index, path in enumerate(paths) if path not in paths[:index]]

    for node in nodes:
        if node.get("type") != "tagged-union" or callable(node["discriminator"]):
            continue
        paths = _alias_paths(node["discriminator"])
        canonical_paths: list[list[str | int]] = []
        for choice in node["choices"].values():
            seen: set[int] = set()
            while isinstance(choice, dict) and id(choice) not in seen:
                seen.add(id(choice))
                if choice.get("type") == "definition-ref":
                    choice = definitions.get(choice["schema_ref"])
                elif "schema" in choice:
                    choice = choice["schema"]
                else:
                    break
            if not isinstance(choice, dict):
                continue
            declared_fields = choice.get("fields", {})
            if isinstance(declared_fields, list):  # dataclass-args
                declared_fields = {field["name"]: field for field in declared_fields}
            for name, field in declared_fields.items():
                alias = field.get("serialization_alias")
                if alias is not None:
                    for path in paths:
                        if path == [name] or path in _alias_paths(field.get("validation_alias")):
                            canonical_paths.append([alias])
        paths = [*canonical_paths, *paths]
        node["discriminator"] = [path for index, path in enumerate(paths) if path not in paths[:index]]
    # Otherwise Pydantic may reuse nested classes' original prebuilt validators, bypassing
    # this alias view. This rebuild flag is part of the pinned SchemaValidator constructor.
    return SchemaValidator(schema, _use_prebuilt=False)


@dataclass(frozen=True)
class _DeclaredArguments:
    """Compiled declared authority; a token never re-resolves a registry or mutable class schema."""

    actual: SchemaValidator
    canonical: SchemaValidator
    lookups: tuple[tuple[str, tuple[tuple[str | int, ...], ...]], ...] | None

    @classmethod
    def for_model(cls, input_model: type[BaseModel]) -> _DeclaredArguments:
        try:
            lookups = []
            for name, field in input_model.model_fields.items():
                alias = field.validation_alias
                if alias is not None and not isinstance(alias, str):
                    alias = alias.convert_to_aliases()
                paths = [*_alias_paths(alias), [name]]  # both validation aliases and SDK kwargs names
                lookups.append((name, tuple(tuple(path) for path in paths)))
            return cls(input_model.__pydantic_validator__, _canonical_validator(input_model),
                       None if input_model.__pydantic_root_model__ else tuple(lookups))
        except Exception:
            raise ValueError("tool arguments cannot be represented faithfully") from None

    def reconstruct(self, canonical: Mapping[str, Any]) -> BaseModel:
        """The single declared canonical reconstruction seam for eventual replay (03.05/03.06)."""
        try:
            value = self.canonical.validate_python(deepcopy(canonical), by_alias=True, by_name=True)
            _refuse_secret_holders(value)
            return value
        except Exception:
            raise ValueError("tool arguments cannot be represented faithfully") from None

    def _check_discarded(self, args: Mapping[str, Any], canonical: Mapping[str, Any], actual: BaseModel) -> None:
        if self.lookups is None:  # RootModel's root already represents the complete input mapping
            return
        discarded, json_discarded = deepcopy(args), deepcopy(canonical)
        for name, paths in self.lookups:
            if name not in actual.model_fields_set:
                continue
            for path in paths:
                lookup = AliasPath(*path)
                value = lookup.search_dict_for_path(args)
                if value is PydanticUndefined:
                    continue
                json_value = lookup.search_dict_for_path(canonical)
                if json_value is PydanticUndefined:
                    raise ValueError
                # A typed SDK value must survive normal declared validation as well as JSON.
                if not _same_arguments(value, json_value) and not _same_arguments(value, getattr(actual, name)):
                    raise ValueError
                # Mask only the selected leaf in detached comparison views. AliasPath siblings
                # and shadowed name/alias inputs stay visible; no callback or serializer changes.
                for remaining in (discarded, json_discarded):
                    parent = remaining
                    for key in path[:-1]:
                        parent = parent[key]
                    parent[path[-1]] = None
                break
        if not _same_arguments(discarded, json_discarded):
            raise ValueError

    def validate(self, args: Mapping[str, Any], canonical: Mapping[str, Any]) -> BaseModel:
        try:
            sdk_snapshot = _snapshot_arguments(args)
            actual = self.actual.validate_python(_snapshot_arguments(sdk_snapshot), by_alias=True, by_name=True)
            _refuse_secret_holders(actual)  # validation can materialize excluded/private defaults
            self._check_discarded(args, canonical, actual)
            restored = self.reconstruct(canonical)  # plain JSON, never runtime typed children
            # Both detached declared views must have the same serialized cache lifecycle.
            # Keep secret checks around serialization; never omit cache/storage keys.
            to_jsonable_python(actual)
            _refuse_secret_holders(actual)
            to_jsonable_python(restored)
            _refuse_secret_holders(restored)
            if not _same_arguments(actual, restored) or not _same_arguments(args, sdk_snapshot):
                raise ValueError
            return restored
        except Exception:
            raise ValueError("tool arguments cannot be represented faithfully") from None


# Copied from hermes-agent@0a374d167 agent/tool_guardrails.py:_sha256 (L657).
def _sha256(value: str) -> str:
    # surrogatepass: web-scraped results can carry unpaired UTF-16 surrogates; a
    # strict encode would raise and take down the conversation loop.
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


# Ported from hermes-agent@0a374d167 agent/tool_guardrails.py:ToolCallSignature.from_call (L173: the
# sha256 of a tool name and its canonical args), with changes: the digest covers the seven inputs
# `DIGEST_INPUTS` names (design §7.4 L680), the args are read in JSON mode first, and the canonical
# JSON is strict (`canonical_json`).

# (L118–126): sha256 over one canonical JSON object of named parts.
def action_digest(
    principal: Principal, *, tool: str, version: str, args: Any, resource: str | None, preconditions: Any
) -> str:
    """The digest of a call: sha256 over `DIGEST_INPUTS`, as one canonical JSON object. `client` is
    the principal's client, and `principal` the whole principal as JSON. `args` are read in JSON
    mode (`to_jsonable_python`), so the validated args a guard is handed and the canonical args
    prepared are digested the same way; doing it again on JSON values changes nothing.
    `preconditions` is a plain JSON value (a record's frozen one is read through
    `model_dump(mode="json")`). Raises `TypeError` or `ValueError` for args with no JSON form."""
    values = (
        principal.client_id,
        principal.model_dump(mode="json"),
        tool,
        version,
        canonical_args(args),
        resource,
        preconditions,
    )
    return _sha256(canonical_json(dict(zip(DIGEST_INPUTS, values, strict=True))))


# Pattern from hermes-agent@0a374d167 gateway/run_turn.py:_hmwa_prepare_turn (L2134): an ID that must
# be the same for the same event is `uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(namespace))` over the
# names that identify it. Here they are the call key, after a kind name.
def op_id_for(call_key: tuple[str, str]) -> str:
    """The operation ID of the call `call_key` names: the same on every retry and resume."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(["op", *call_key])))


def prepare(identity: RunIdentity, spec: ToolSpec, *, tool_call_id: str, args: Mapping[str, Any]) -> PreparedAction:
    """A READ call prepared (§7.3 step 2): canonical args (the validated args in JSON mode), no
    resource key and no preconditions, the digest and the `op_id`. Raises `TypeError` or
    `ValueError` for args that are not a mapping, or hold a value JSON has no form for.
    `prepare_write` resolves a write's declared resource and preconditions."""
    if not isinstance(args, Mapping):
        raise TypeError(f"tool args must be a mapping, got {type(args).__name__}")
    # JSON mode: the args stored are the args digested, and the guard reads the args it is handed the
    # same way. The digest below is where NaN and infinity are refused (`canonical_json`).
    canonical = canonical_args(args)
    _DeclaredArguments.for_model(spec.input_model).validate(args, canonical)
    return _prepared(identity, spec, tool_call_id=tool_call_id, args=canonical, resource=None,
                     preconditions={}, description="")


def _prepared(
    identity: RunIdentity, spec: ToolSpec, *, tool_call_id: str, args: Mapping[str, Any],
    resource: str | None, preconditions: Mapping[str, Any], description: str,
) -> PreparedAction:
    call_key = (identity.run_id, tool_call_id)
    digest = action_digest(
        identity.principal, tool=spec.name, version=spec.version, args=args, resource=resource, preconditions=preconditions
    )
    return PreparedAction(
        op_id=op_id_for(call_key),
        call_key=call_key,
        tool=spec.name,
        tool_version=spec.version,
        effect=spec.effect,
        args=args,
        resource_key=resource,
        preconditions=preconditions,
        description=description,
        digest=digest,
    )


# Ported from hermes-agent@0a374d167 agent/gemini_native_adapter.py:AsyncGeminiNativeClient._create_chat_completion
# (L905-906), with changes: bridge synchronous client preparation callbacks, never connector execution.
async def prepare_write(
    identity: RunIdentity, spec: ToolSpec, *, tool_call_id: str, args: Mapping[str, Any], context: ToolContext,
) -> PreparedAction:
    """Prepare a write without authorization or a durable row (03.02; design section 7.3 steps 1-2).

    Callbacks receive typed validated arguments and the client's SDK-free context. Preconditions
    are read only from the optional declared callback, captured before hashing, and immutable on
    the returned proposal. Sync client I/O runs in threads.
    """
    canonical = canonical_args(args)
    args_snapshot = _snapshot_arguments(args)
    validated = _DeclaredArguments.for_model(spec.input_model).validate(args_snapshot, canonical)
    if not _same_arguments(args, args_snapshot):
        raise ValueError("preparation validation changed the tool arguments")
    # Compare the typed model itself as well as the actual SDK args. A serializer may exclude
    # a field, so comparing only JSON would miss a callback changing that field's target.
    validated_snapshot = _snapshot_arguments({"validated": validated})["validated"]

    async def resolve(callback: Callable[..., Any], *context_args: Any) -> Any:
        value = await asyncio.to_thread(callback, validated, *context_args)
        if (not _same_arguments(args, args_snapshot) or not _same_arguments(validated, validated_snapshot)
                or canonical_args(args) != canonical):
            raise ValueError("preparation callback changed the tool arguments")
        return value

    if spec.resolve_resource is None:
        raise ValueError("a write needs a declared resource resolver")
    resource = await resolve(spec.resolve_resource, context)
    if not isinstance(resource, str) or not resource.strip() or "\x00" in resource:
        raise ValueError("a write needs a nonblank resource key")
    resource.encode("utf-8")
    preconditions = ({} if spec.resolve_preconditions is None else
                     await resolve(spec.resolve_preconditions, context))
    preconditions = canonical_args(preconditions)
    prepared = _prepared(identity, spec, tool_call_id=tool_call_id, args=canonical, resource=resource,
                         preconditions=preconditions, description="")
    if spec.describe_context is not None:
        description = await resolve(spec.describe_context, prepared.preconditions, context)
        if prepared.model_dump(mode="json")["preconditions"] != preconditions:
            raise ValueError("description callback changed captured preconditions")
    else:
        description = "" if spec.describe is None else await resolve(spec.describe)
    if not isinstance(description, str):
        raise TypeError("a tool description must be text")
    description.encode("utf-8")
    return prepared.model_copy(update={"description": description})
