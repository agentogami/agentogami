"""T03.02: complete, deterministic preparation binding (spec 03 sections 4.3-4.4;
design sections 7.3 steps 1-2, 7.4 and 8.3). No preparation authorizes an effect.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
from datetime import datetime, timezone
from importlib import import_module
from typing import Annotated, Any, get_origin
from dataclasses import dataclass, field

from pydantic.dataclasses import dataclass as pydantic_dataclass

import pytest
from pydantic import BaseModel, Field, create_model, Secret, SecretStr, SecretBytes

from agentogami.contracts import ApprovalNever, EffectClass, Principal, RunIdentity, ToolSpec
from agentogami.kernel.dispatch.prepare import action_digest
from agentogami.kernel.dispatch.ledger import TokenBinding

preparation = import_module("agentogami.kernel.dispatch.prepare")


def _principal(**changes: Any) -> Principal:
    return Principal(**{
        "client_id": "acme", "tenant_id": "north", "subject_id": "requester", "kind": "user",
        "scopes": {"crm.write"}, **changes,
    })


@pytest.mark.parametrize("field,change", [
    ("client_id", "other-client"), ("tenant_id", "other-tenant"), ("subject_id", "other-user"),
    ("kind", "service"), ("scopes", {"crm.write", "crm.read"}),
    ("tool", "crm.other"), ("version", "2"), ("args", {"nested": {"value": "other"}}),
    ("resource", "crm:asset:other"), ("preconditions", {"etag": "other"}),
])
def test_digest_binds_every_bound_field(field: str, change: Any) -> None:
    principal = _principal()
    inputs = dict(tool="crm.write", version="1", args={"nested": {"value": "original"}},
                  resource="crm:asset:42", preconditions={"etag": "original"})
    original = action_digest(principal, **inputs)
    if field in Principal.model_fields:
        principal = _principal(**{field: change})
    else:
        inputs[field] = change
    assert action_digest(principal, **inputs) != original, field


def test_prepare_digest_preserves_object_order_independence_and_meaningful_list_order() -> None:
    principal = _principal()
    inputs = dict(tool="crm.write", version="1", resource="crm:asset:42", preconditions={})
    first = action_digest(principal, args={"a": {"x": 1, "y": 2}, "b": [1, 2]}, **inputs)
    assert action_digest(principal, args={"b": [1, 2], "a": {"y": 2, "x": 1}}, **inputs) == first
    assert action_digest(principal, args={"a": {"x": 1, "y": 2}, "b": [2, 1]}, **inputs) != first


def test_prepare_sets_are_stable_across_process_hash_seeds() -> None:
    script = """
import json
from dataclasses import dataclass
from pydantic import BaseModel, Field
from agentogami.contracts import Principal
from agentogami.kernel.dispatch.prepare import action_digest
class Nested(BaseModel):
    labels: frozenset[str]
class Aliased(BaseModel):
    labels: set[str] = Field(serialization_alias='names')
@dataclass
class Record:
    labels: frozenset[str]
principal = Principal(client_id='acme', tenant_id='north', subject_id='u', kind='user',
                      scopes={'crm.write', 'crm.read'})
args = {'labels': {'amber', 'blue', 'copper', 'dark', 'emerald', 'fuchsia'},
        'nested': Nested(labels=frozenset({'amber', 'blue', 'copper', 'dark'})),
        'alias': Aliased(labels={'amber', 'blue', 'copper', 'dark'}),
        'record': Record(labels=frozenset({'amber', 'blue', 'copper', 'dark'}))}
print(action_digest(principal, tool='crm.write', version='1', args=args,
                    resource='crm:asset:42', preconditions={}))
"""
    outputs = []
    for seed in ("1", "2", "17"):
        result = subprocess.run([sys.executable, "-c", script], check=True, capture_output=True,
                                text=True, env={**os.environ, "PYTHONHASHSEED": seed})
        outputs.append(result.stdout.strip())
    assert len(set(outputs)) == 1, outputs


class WriteArgs(BaseModel):
    asset_id: str
    labels: set[str]
    at: datetime


def _identity(**changes: Any) -> RunIdentity:
    return RunIdentity(**{
        "principal": _principal(), "acting_as": None, "session_id": "session", "run_id": "logical-run",
        "segment_id": "segment", "root_run_id": "logical-run", "parent_run_id": None,
        "policy_revision": 1, "generation": 7, **changes,
    })


def _spec(**changes: Any) -> ToolSpec:
    return ToolSpec(**{
        "name": "crm.write", "version": "1", "input_model": WriteArgs, "effect": EffectClass.WRITE_UNSAFE,
        "scopes": {"crm.write"}, "approval": ApprovalNever(),
        "resolve_resource": lambda args, ctx: f"crm:asset:{args.asset_id}", **changes,
    })


def _args() -> dict[str, Any]:
    return {"asset_id": "42", "labels": {"blue", "amber"}, "at": datetime(2026, 10, 13, tzinfo=timezone.utc)}


@pytest.mark.parametrize("mutation", [None, "arguments", "preconditions"])
def test_context_description_receives_frozen_captured_preconditions_off_loop(mutation):
    assert "describe_context" in ToolSpec.model_fields, "tenant-safe contextual description missing"
    from types import SimpleNamespace
    captured = {"etag": {"value": "before"}}
    context = SimpleNamespace(deps=object())
    seen = []
    def describe(args, preconditions, ctx):
        assert ctx is context
        assert threading.get_ident() != threading.main_thread().ident
        captured["etag"]["value"] = "after"
        assert preconditions["etag"]["value"] == "before"
        if mutation == "arguments":
            args.asset_id = "other"
        if mutation == "preconditions":
            preconditions["etag"]["value"] = "other"
        seen.append(preconditions)
        return "Review asset 42 against before"
    tool = _spec(resolve_preconditions=lambda args, ctx: captured, describe_context=describe,
                 describe=lambda args: pytest.fail("legacy hook must not override explicit context hook"))
    coro = preparation.prepare_write(_identity(), tool, tool_call_id="context", args=_args(), context=context)
    if mutation is not None:
        with pytest.raises((TypeError, ValueError)):
            asyncio.run(coro)
    else:
        prepared = asyncio.run(coro)
        assert prepared.description == "Review asset 42 against before"
        assert prepared.preconditions["etag"]["value"] == "before"
        assert seen[0] == prepared.preconditions


def test_write_preparation_resolves_declared_fields_off_loop_without_authority() -> None:
    seen: list[tuple[str, int]] = []
    deps = object()
    etag = {"etag": {"value": "v1"}}

    class Context:
        pass

    context = Context()
    context.deps = deps

    def resource(args: WriteArgs, ctx: Any) -> str:
        assert ctx.deps is deps
        assert isinstance(args.at, datetime) and args.labels == {"amber", "blue"}
        seen.append(("resource", threading.get_ident()))
        return f"crm:asset:{args.asset_id}"

    def preconditions(args: WriteArgs, ctx: Any) -> dict[str, Any]:
        assert ctx.deps is deps and args.asset_id == "42"
        seen.append(("preconditions", threading.get_ident()))
        return etag

    def describe(args: WriteArgs) -> str:
        seen.append(("describe", threading.get_ident()))
        return f"Change asset {args.asset_id}"

    spec = _spec(resolve_resource=resource, resolve_preconditions=preconditions, describe=describe)
    prepared = asyncio.run(preparation.prepare_write(_identity(), spec, tool_call_id="call-1",
                                                     args=_args(), context=context))
    assert [name for name, _ in seen] == ["resource", "preconditions", "describe"]
    assert all(thread_id != threading.get_ident() for _, thread_id in seen)
    assert prepared.resource_key == "crm:asset:42" and prepared.description == "Change asset 42"
    assert prepared.model_dump(mode="json")["args"] == {
        "asset_id": "42", "labels": ["amber", "blue"], "at": "2026-10-13T00:00:00Z",
    }
    assert prepared.model_dump(mode="json")["preconditions"] == etag
    assert prepared.digest == action_digest(_principal(), tool="crm.write", version="1", args=_args(),
                                            resource="crm:asset:42", preconditions=etag)
    etag["etag"]["value"] = "changed later"
    assert prepared.preconditions["etag"]["value"] == "v1"
    with pytest.raises(TypeError):
        prepared.preconditions["etag"]["value"] = "mutate"
    with pytest.raises(TypeError):
        prepared.args["asset_id"] = "other"


def test_preparation_noninputs_do_not_change_digest_or_logical_operation_id() -> None:
    identity, spec, args = _identity(), _spec(), _args()

    class Context:
        deps = None

    async def go() -> None:
        first = await preparation.prepare_write(identity, spec, tool_call_id="call-1", args=args, context=Context())
        resumed = await preparation.prepare_write(
            _identity(policy_revision=99, generation=8, segment_id="new-segment"),
            _spec(describe=lambda args: "different reviewer text"), tool_call_id="call-1", args=args, context=Context(),
        )
        separate = await preparation.prepare_write(identity, spec, tool_call_id="call-2", args=args, context=Context())
        supplied = await preparation.prepare_write(identity, spec, tool_call_id="call-1",
                                                   args={**args, "op_id": "model-invented"}, context=Context())
        assert first.digest == resumed.digest == separate.digest
        assert first.op_id == resumed.op_id != separate.op_id
        assert supplied.op_id == first.op_id != "model-invented"
        assert dict(first.preconditions) == {} and spec.resolve_preconditions is None
        assert WriteArgs.model_validate(first.model_dump(mode="json")["args"]).labels == {"amber", "blue"}

    asyncio.run(go())


def test_prepare_digest_binds_sensitive_argument_values_without_redaction() -> None:
    common = dict(tool="crm.write", version="1", resource="crm:asset:42", preconditions={})
    original = action_digest(_principal(), args={"authorization": "synthetic-a", "password": "synthetic-a"}, **common)
    assert action_digest(_principal(), args={"authorization": "synthetic-b", "password": "synthetic-a"}, **common) != original
    assert action_digest(_principal(), args={"authorization": "synthetic-a", "password": "synthetic-b"}, **common) != original


@pytest.mark.parametrize("callback", ["resolve_resource", "resolve_preconditions", "describe"])
def test_preparation_refuses_callbacks_that_mutate_the_validated_arguments(callback: str) -> None:
    class Context:
        deps = None

    def mutate(args: WriteArgs, *rest: Any) -> Any:
        args.asset_id = "wrong-target"
        return {} if callback == "resolve_preconditions" else "crm:asset:42"

    with pytest.raises(ValueError, match="changed"):
        asyncio.run(preparation.prepare_write(_identity(), _spec(**{callback: mutate}), tool_call_id="call-1",
                                             args=_args(), context=Context()))


def test_preparation_refuses_argument_changes_during_resource_lookup() -> None:
    args = _args()

    class Context:
        deps = None

    def mutate(validated: WriteArgs, ctx: Any) -> str:
        args["asset_id"] = "wrong-target"
        return f"crm:asset:{validated.asset_id}"

    with pytest.raises(ValueError, match="changed"):
        asyncio.run(preparation.prepare_write(_identity(), _spec(resolve_resource=mutate), tool_call_id="call-1",
                                             args=args, context=Context()))


def test_preparation_callback_cannot_mutate_an_argument_excluded_by_its_serializer() -> None:
    class Hidden(WriteArgs):
        asset_id: str = Field(exclude=True)

    class Context:
        deps = None

    def mutate(args: Hidden, ctx: Any) -> str:
        args.asset_id = "changed-target"
        return "crm:asset:changed-target"

    with pytest.raises(ValueError, match="changed"):
        asyncio.run(preparation.prepare_write(_identity(), _spec(input_model=Hidden, resolve_resource=mutate),
                                             tool_call_id="call-1", args=_args(), context=Context()))


@pytest.mark.parametrize("copy_method", ["deepcopy", "model_copy"])
def test_preparation_validated_snapshot_cannot_hide_callback_mutation(copy_method: str) -> None:
    class UnfaithfulCopy(WriteArgs):
        def __deepcopy__(self, memo=None):
            return self if copy_method == "deepcopy" else super().__deepcopy__(memo)

        def model_copy(self, *, update=None, deep=False):
            return self if copy_method == "model_copy" else super().model_copy(update=update, deep=deep)

    args = {"asset_id": "42", "labels": ["amber", "blue"], "at": "2026-10-13T00:00:00Z"}
    seen = []

    def mutate(validated: WriteArgs, ctx: Any) -> str:
        validated.asset_id = "43"
        seen.append(validated.asset_id)
        return "crm:asset:43"

    prepared, refusal = None, None
    try:
        prepared = asyncio.run(preparation.prepare_write(_identity(), _spec(input_model=UnfaithfulCopy, resolve_resource=mutate),
                                                        tool_call_id="call-1", args=args, context=object()))
    except ValueError as error:
        refusal = error
    assert prepared is None, f"accepted resource {prepared.resource_key} after callback targets {seen}, SDK target {args['asset_id']}"
    assert refusal is not None and ("faithfully" in str(refusal) or "changed" in str(refusal))
    assert args["asset_id"] == "42"
    assert seen == ([] if copy_method == "deepcopy" else ["43"])


@pytest.mark.parametrize("custom_copy", [False, True])
def test_preparation_preserves_faithful_validated_snapshot_with_custom_model_copy(custom_copy: bool) -> None:
    class CustomCopy(WriteArgs):
        def model_copy(self, *, update=None, deep=False):
            return self

    model = CustomCopy if custom_copy else WriteArgs
    args = {"asset_id": "42", "labels": ["amber", "blue"], "at": "2026-10-13T00:00:00Z"}
    seen = []

    def resource(validated: WriteArgs, ctx: Any) -> str:
        seen.append((type(validated), validated.asset_id))
        return f"crm:asset:{validated.asset_id}"

    prepared = asyncio.run(preparation.prepare_write(_identity(), _spec(input_model=model, resolve_resource=resource),
                                                     tool_call_id="call-1", args=args, context=object()))
    assert seen == [(model, "42")] and prepared.resource_key == "crm:asset:42"
    assert prepared.model_dump(mode="json")["args"] == args


@pytest.mark.parametrize("invalid", [object(), float("nan"), float("inf"), "\ud800", {1: "bad-key"}])
def test_preparation_refuses_nonjson_arguments_before_resource_callbacks(invalid: Any) -> None:
    seen = []

    class Context:
        deps = None

    with pytest.raises((TypeError, ValueError)):
        asyncio.run(preparation.prepare_write(
            _identity(), _spec(resolve_resource=lambda args, ctx: seen.append(args) or "crm"),
            tool_call_id="call-1", args={**_args(), "unexpected": invalid}, context=Context(),
        ))
    assert seen == []


def test_prepared_write_guard_binds_the_actual_typed_arguments() -> None:
    class Context:
        deps = None

    args = _args()
    prepared = asyncio.run(preparation.prepare_write(_identity(), _spec(), tool_call_id="call-1",
                                                     args=args, context=Context()))
    binding = TokenBinding(prepared, _principal(), WriteArgs, args)
    binding.check(("sdk-run", "call-1"), "crm.write", args)
    # Stored JSON is input to declared reconstruction, not executable typed SDK kwargs.
    reconstructed = binding._arguments.reconstruct(prepared.model_dump(mode="json")["args"])
    binding.check(("sdk-run", "call-1"), "crm.write", {name: getattr(reconstructed, name) for name in WriteArgs.model_fields})
    args["labels"].add("changed")
    from agentogami.contracts import GuardViolation

    with pytest.raises(GuardViolation, match="other arguments"):
        binding.check(("sdk-run", "call-1"), "crm.write", args)


class _BindingHidden(BaseModel):
    asset_id: str = Field(default="42", exclude=True)


@dataclass
class _BindingEnvelope:
    value: _BindingHidden


@pytest.mark.parametrize("container", ["model", "dataclass"])
def test_prepare_refuses_lossy_actual_sdk_arguments_before_any_callback(container):
    """F1: reconstructed declared values must match actual SDK-typed args before preparation."""
    original = _BindingHidden(asset_id="synthetic-wrong-target")
    nested = original if container == "model" else _BindingEnvelope(original)
    model = create_model("BindingInputs", nested=(type(nested), ...))
    callbacks = []
    spec = _spec(input_model=model, resolve_resource=lambda typed, ctx: callbacks.append(typed) or "crm:asset:42")
    with pytest.raises((TypeError, ValueError)) as refused:
        asyncio.run(preparation.prepare_write(_identity(), spec, tool_call_id="call-1",
                                             args={"nested": nested}, context=object()))
    assert callbacks == []
    assert "synthetic-wrong-target" not in str(refused.value)


@pytest.mark.parametrize("callback", ["resolve_resource", "resolve_preconditions", "describe"])
def test_prepare_detects_original_excluded_argument_mutation_at_each_callback(callback):
    original = _BindingHidden()
    model = create_model("OriginalBindingInputs", nested=(_BindingHidden, ...))
    args = {"nested": original}
    seen = []

    def mutate(typed, *rest):
        assert typed.nested is not original and typed.nested.asset_id == "42"
        original.asset_id = "synthetic-wrong-target"
        seen.append(callback)
        return {} if callback == "resolve_preconditions" else "crm:asset:42"

    spec = _spec(input_model=model, resolve_resource=lambda typed, ctx: "crm:asset:42",
                 **({callback: mutate} if callback != "resolve_resource" else {}))
    if callback == "resolve_resource":
        spec = _spec(input_model=model, resolve_resource=mutate)
    with pytest.raises(ValueError, match="changed") as refused:
        asyncio.run(preparation.prepare_write(_identity(), spec, tool_call_id="call-1",
                                             args=args, context=object()))
    assert seen == [callback]
    assert "synthetic-wrong-target" not in str(refused.value)


@pytest.mark.parametrize("holder", [SecretStr, SecretBytes, Secret[str]])
@pytest.mark.parametrize("container", ["direct", "excluded_model", "dataclass"])
def test_prepare_refuses_secret_holders_without_reading_them(holder, container, monkeypatch):
    value = holder(b"synthetic-secret-marker" if holder is SecretBytes else "synthetic-secret-marker")
    if container == "excluded_model":
        hidden = create_model("SecretBindingHidden", payload=(Any, Field(default=None, exclude=True)))
        value = hidden(payload=value)
    elif container == "dataclass":
        value = _BindingEnvelope(value=value)
    model = create_model("SecretBindingInputs", payload=(Any, ...))
    seen = []

    reads = []

    def must_not_read(self):
        reads.append(True)
        raise AssertionError("secret extraction is forbidden")

    monkeypatch.setattr(get_origin(holder) or holder, "get_secret_value", must_not_read)  # an alias cannot undo a patch
    with pytest.raises((TypeError, ValueError)) as refused:
        asyncio.run(preparation.prepare_write(_identity(),
            _spec(input_model=model, resolve_resource=lambda typed, ctx: seen.append(typed) or "crm:asset:42"),
            tool_call_id="call-1", args={"payload": value}, context=object()))
    assert seen == []
    assert reads == []
    assert "synthetic-secret-marker" not in str(refused.value)


class _BindingAliased(BaseModel):
    asset_id: str = Field(validation_alias="incoming", serialization_alias="outgoing")
    labels: set[str]


def test_prepare_reconstructs_declared_nested_aliases_faithfully():
    nested = _BindingAliased(incoming="42", labels={"blue", "amber"})
    model = create_model("AliasedBindingInputs", nested=(_BindingAliased, ...))
    seen = []

    def resource(typed, ctx):
        assert typed.nested == nested and typed.nested is not nested
        seen.append(typed.nested.asset_id)
        return "crm:asset:" + typed.nested.asset_id

    prepared = asyncio.run(preparation.prepare_write(_identity(), _spec(input_model=model, resolve_resource=resource),
        tool_call_id="call-1", args={"nested": nested}, context=object()))
    assert seen == ["42"] and prepared.resource_key == "crm:asset:42"
    assert prepared.model_dump(mode="json")["args"] == {"nested": {"outgoing": "42", "labels": ["amber", "blue"]}}
    TokenBinding(prepared, _principal(), model, {"nested": nested}).check(("sdk-run", "call-1"), "crm.write", {"nested": nested})


class EqualityHidden(BaseModel):
    asset_id: str = Field(default="42", exclude=True)

    def __eq__(self, other):
        return True


@pydantic_dataclass
class IgnoredHidden:
    asset_id: Annotated[str, Field(exclude=True)] = field(default="42", compare=False)


@pytest.mark.parametrize("shape", [EqualityHidden, IgnoredHidden])
def test_prepare_refuses_lossy_fields_hidden_by_python_equality(shape):
    original = shape(asset_id="synthetic-wrong-target")
    model = create_model("EqualityBindingInputs", nested=(shape, ...))
    seen = []
    with pytest.raises((TypeError, ValueError)) as refused:
        asyncio.run(preparation.prepare_write(_identity(),
            _spec(input_model=model, resolve_resource=lambda typed, ctx: seen.append(typed) or "crm:asset:42"),
            tool_call_id="call-1", args={"nested": original}, context=object()))
    assert seen == [] and "synthetic-wrong-target" not in str(refused.value)


@pytest.mark.parametrize("shape", [EqualityHidden, IgnoredHidden])
@pytest.mark.parametrize("callback", ["resolve_resource", "resolve_preconditions", "describe"])
def test_prepare_detects_original_mutation_hidden_by_python_equality(shape, callback):
    original = shape()
    model = create_model("EqualityMutationInputs", nested=(shape, ...))

    def mutate(typed, *rest):
        assert typed.nested is not original and typed.nested.asset_id == "42"
        original.asset_id = "synthetic-wrong-target"
        return {} if callback == "resolve_preconditions" else "crm:asset:42"

    callbacks = {"resolve_resource": lambda typed, ctx: "crm:asset:42", callback: mutate}
    with pytest.raises(ValueError, match="changed") as refused:
        asyncio.run(preparation.prepare_write(_identity(), _spec(input_model=model, **callbacks),
            tool_call_id="call-1", args={"nested": original}, context=object()))
    assert "synthetic-wrong-target" not in str(refused.value)


@pytest.mark.parametrize("shape", [EqualityHidden, IgnoredHidden])
def test_prepare_preserves_faithful_structured_values_despite_python_equality(shape):
    original = shape()
    model = create_model("EqualityControlInputs", nested=(shape, ...))
    seen = []

    def resource(typed, ctx):
        assert typed.nested is not original and typed.nested.asset_id == "42"
        seen.append(typed.nested.asset_id)
        return "crm:asset:42"

    prepared = asyncio.run(preparation.prepare_write(_identity(), _spec(input_model=model, resolve_resource=resource),
        tool_call_id="call-1", args={"nested": original}, context=object()))
    assert seen == ["42"] and prepared.resource_key == "crm:asset:42"
    TokenBinding(prepared, _principal(), model, {"nested": original}).check(("sdk-run", "call-1"), "crm.write", {"nested": original})
