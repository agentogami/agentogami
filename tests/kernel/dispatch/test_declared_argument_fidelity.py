"""F3: canonical JSON must retain the declared input model's meaning, including union branches."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from copy import deepcopy
from datetime import datetime, timezone
from functools import cached_property
from typing import Annotated, Any, Literal

import pytest
from pydantic import AliasPath, BaseModel, ConfigDict, Field, PrivateAttr, SecretStr, computed_field, create_model
from pydantic.dataclasses import dataclass as pydantic_dataclass
from pydantic_ai import Agent, RunContext, Tool
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.test import TestModel
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import RunUsage
from pydantic_core import to_jsonable_python

from agentogami.contracts import ApprovalNever, EffectClass, GuardViolation, Limits, Principal, RunDeps, RunIdentity, RunScope, ToolSpec
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry
from agentogami.kernel.dispatch.guard import GuardToolset
from agentogami.kernel.dispatch.ledger import TokenBinding, TokenLedger
from agentogami.kernel.dispatch.prepare import canonical_args, prepare, prepare_write
from agentogami.testing.fakes.model import ScriptedModel


class A(BaseModel):
    model_config = ConfigDict(frozen=True)
    name: str = "a"
    asset_id: str = Field(default="42", exclude=True)


class B(BaseModel):
    model_config = ConfigDict(frozen=True)
    name: str = "a"
    asset_id: str = Field(default="43", exclude=True)


def _identity():
    return RunIdentity(principal=Principal(client_id="acme", tenant_id="north", subject_id="u", kind="user",
        scopes={"crm.read", "crm.write"}), acting_as=None, session_id="s", run_id="r", segment_id="seg",
        root_run_id="r", parent_run_id=None, policy_revision=1, generation=1)


def _spec(model, effect, callbacks):
    return ToolSpec(name="crm.read" if effect is EffectClass.READ else "crm.write", version="1", input_model=model,
        effect=effect, scopes={"crm.read" if effect is EffectClass.READ else "crm.write"}, approval=ApprovalNever(),
        resolve_resource=lambda typed, ctx: callbacks.append(typed) or "crm:asset:42")


def _prepared(spec, args):
    if spec.effect is EffectClass.READ:
        return prepare(_identity(), spec, tool_call_id="call-1", args=args)
    return asyncio.run(prepare_write(_identity(), spec, tool_call_id="call-1", args=args, context=object()))


@pytest.mark.parametrize("effect", [EffectClass.READ, EffectClass.WRITE_IDEMPOTENT])
@pytest.mark.parametrize("shape", ["single", "set"])
def test_declared_union_ambiguity_refuses_before_preparation_callbacks(effect, shape):
    annotation = A | B if shape == "single" else set[A | B]
    model = create_model("AmbiguousInputs", item=(annotation, ...))
    args = {"item": B() if shape == "single" else {A(), B()}}
    canonical = canonical_args(args)
    reconstructed = model.model_validate(canonical)
    assert type(reconstructed.item) is A if shape == "single" else reconstructed.item == {A()}
    callbacks = []
    with pytest.raises((TypeError, ValueError), match="faithfully") as refused:
        _prepared(_spec(model, effect, callbacks), args)
    assert callbacks == [] and "43" not in str(refused.value)


@pytest.mark.parametrize("effect", [EffectClass.READ, EffectClass.WRITE_IDEMPOTENT])
@pytest.mark.parametrize("shape", ["single", "set"])
def test_declared_union_replacement_refuses_actual_guard_spends_token_and_keeps_refusal(effect, shape):
    annotation = A | B if shape == "single" else set[A | B]
    model = create_model("GuardInputs", item=(annotation, ...))
    original = {"item": A() if shape == "single" else {A()}}
    changed = {"item": B() if shape == "single" else {B()}}
    assert canonical_args(original) == canonical_args(changed)
    assert type(model.model_validate(changed).item) is B if shape == "single" else model.model_validate(changed).item == {B()}
    spec = _spec(model, effect, [])
    prepared = _prepared(spec, original)
    binding = TokenBinding(prepared, _identity().principal, model, original)
    binding.check(("sdk-run", "call-1"), spec.name, original)
    ran = []

    async def connector(item: A | B):
        ran.append(item.asset_id)
        return item.asset_id

    async def set_connector(item: set[A | B]):
        ran.extend(sorted(value.asset_id for value in item))
        return ran

    ledger = TokenLedger()
    ledger.mint(("sdk-run", "call-1"), binding)
    guard = GuardToolset(FunctionToolset([Tool(connector if shape == "single" else set_connector, name=spec.name)]), ledger)
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage(), run_id="sdk-run", tool_call_id="call-1")

    async def attempt():
        tools = await guard.get_tools(ctx)
        await guard.call_tool(spec.name, changed, ctx, tools[spec.name])

    refusal = None
    try:
        asyncio.run(attempt())
    except GuardViolation as error:
        refusal = error
    assert ran == [], f"wrong-target body ran: {ran}"
    assert refusal is not None and "other arguments" in str(refusal)
    with pytest.raises(GuardViolation, match="other arguments"):
        ledger.check("sdk-run")
    with pytest.raises(GuardViolation, match="no dispatch token"):
        ledger.redeem(("sdk-run", "call-1"), spec.name, original)


class TaggedA(A):
    kind: Literal["a"] = Field(default="a", validation_alias="incoming_kind", serialization_alias="outgoing_kind")


class TaggedB(B):
    kind: Literal["b"] = Field(default="b", validation_alias="incoming_kind", serialization_alias="outgoing_kind")


@pytest.mark.parametrize("discriminated", [False, True])
@pytest.mark.parametrize("effect", [EffectClass.READ, EffectClass.WRITE_IDEMPOTENT])
def test_declared_distinguishable_union_preserves_nested_aliases_and_defaults(discriminated, effect):
    annotation = Annotated[TaggedA | TaggedB, Field(discriminator="kind")] if discriminated else TaggedA | TaggedB
    model = create_model("TaggedInputs", item=(annotation, Field(validation_alias="incoming", serialization_alias="outgoing")),
                         other=(TaggedB, Field(default_factory=TaggedB)))
    original = {"incoming": TaggedB()}
    spec = _spec(model, effect, [])
    prepared = _prepared(spec, original)
    assert prepared.model_dump(mode="json")["args"] == {"incoming": {"name": "a", "outgoing_kind": "b"}}
    TokenBinding(prepared, _identity().principal, model, original).check(("sdk-run", "call-1"), spec.name, original)


@pytest.mark.parametrize("effect", [EffectClass.READ, EffectClass.WRITE_IDEMPOTENT])
def test_declared_union_serialization_alias_collision_does_not_select_runtime_branch(effect):
    class Left(A):
        left: str = Field(default="same", validation_alias="incoming_left", serialization_alias="outgoing")

    class Right(B):
        right: str = Field(default="same", validation_alias="incoming_right", serialization_alias="outgoing")

    model = create_model("AliasCollisionInputs", item=(Left | Right, ...))
    assert canonical_args({"item": Left()}) == canonical_args({"item": Right()})
    callbacks = []
    with pytest.raises((TypeError, ValueError), match="faithfully"):
        _prepared(_spec(model, effect, callbacks), {"item": Right()})
    assert callbacks == []


def test_declared_alias_schema_preserves_named_fields_and_literal_default_payloads():
    class Named(A):
        value: str = Field(validation_alias="incoming", serialization_alias="outgoing")

    payload = {"type": "model-field", "serialization_alias": "literal-data"}
    model = create_model("NamedInputs", metadata=(Named, ...), type=(str, "control"),
                         ref=(str, "ref"), default=(dict, payload))
    original = {"metadata": Named(incoming="42")}
    spec = _spec(model, EffectClass.READ, [])
    prepared = _prepared(spec, original)
    binding = TokenBinding(prepared, _identity().principal, model, original)
    binding.check(("sdk-run", "call-1"), spec.name, original)
    reconstructed = binding._arguments.reconstruct(prepared.model_dump(mode="json")["args"])
    assert reconstructed.metadata.value == "42" and reconstructed.default == payload


@pytest.mark.parametrize("location", ["excluded", "private", "excluded_key", "private_key"])
@pytest.mark.parametrize("effect", [EffectClass.READ, EffectClass.WRITE_IDEMPOTENT])
def test_declared_validation_refuses_materialized_secret_defaults_before_callbacks(location, monkeypatch, effect):
    class Excluded(BaseModel):
        payload: SecretStr = Field(default=SecretStr("synthetic-secret-marker"), exclude=True)

    class Private(BaseModel):
        _payload: SecretStr = PrivateAttr(default=SecretStr("synthetic-secret-marker"))

    held = {SecretStr("synthetic-secret-marker"): "value"}

    class ExcludedKey(BaseModel):
        payload: dict = Field(default=held, exclude=True)

    class PrivateKey(BaseModel):
        _payload: dict = PrivateAttr(default=held)

    reads, callbacks = [], []

    def must_not_read(self):
        reads.append(True)
        raise AssertionError("secret getter must not run")

    monkeypatch.setattr(SecretStr, "get_secret_value", must_not_read)
    model = {"excluded": Excluded, "private": Private, "excluded_key": ExcludedKey, "private_key": PrivateKey}[location]
    spec = _spec(model, effect, callbacks)
    with pytest.raises((TypeError, ValueError), match="faithfully") as refused:
        _prepared(spec, {})
    assert callbacks == reads == [] and "synthetic-secret-marker" not in str(refused.value)


def test_declared_alias_validation_keeps_source_schema_and_token_authority_stable(monkeypatch):
    model = create_model("StableInputs", item=(TaggedA | TaggedB, ...))
    source = deepcopy(model.__pydantic_core_schema__)
    original = {"item": TaggedB()}
    spec = _spec(model, EffectClass.READ, [])
    prepared = _prepared(spec, original)
    binding = TokenBinding(prepared, _identity().principal, model, original)
    assert model.__pydantic_core_schema__ == source
    other = create_model("OtherInputs", item=(A | B, ...))
    monkeypatch.setattr(model, "__pydantic_validator__", other.__pydantic_validator__)
    monkeypatch.setattr(model, "__pydantic_core_schema__", other.__pydantic_core_schema__)
    binding.check(("sdk-run", "call-1"), spec.name, original)


@pytest.mark.parametrize("missing", ["model", "sdk_args"])
def test_missing_private_declared_authority_refuses_even_raw_json_and_spends_token(missing):
    model = create_model("RawInputs", q=(str, ...))
    spec = _spec(model, EffectClass.READ, [])
    original = {"q": "x"}
    prepared = _prepared(spec, original)
    ledger = TokenLedger()
    key = ("sdk-run", "call-1")
    ledger.mint(key, TokenBinding(prepared, _identity().principal,
                                 None if missing == "model" else model,
                                 None if missing == "sdk_args" else original))
    with pytest.raises(GuardViolation, match="other arguments"):
        ledger.redeem(key, spec.name, original)
    with pytest.raises(GuardViolation, match="no dispatch token"):
        ledger.redeem(key, spec.name, original)


@pytest.mark.parametrize("shadowed", [False, True])
def test_discarded_typed_sdk_kwarg_cannot_reach_actual_guard_body(shadowed):
    model = (create_model("ShadowedInputs", q=(str, ...), item=(A | B, Field(validation_alias="incoming_item")))
             if shadowed else create_model("IgnoringInputs", q=(str, ...)))
    spec = _spec(model, EffectClass.READ, [])
    original, changed = {"q": "x", "item": A()}, {"q": "x", "item": B()}
    if shadowed:
        original["incoming_item"] = changed["incoming_item"] = A()
    canonical = canonical_args(original)
    assert canonical == canonical_args(changed)
    prepared = _prepared(spec, canonical)
    ledger = TokenLedger()
    key = ("sdk-run", "call-1")
    # Even a mismatched private mint that snapshots B cannot certify the ignored typed kwarg.
    ledger.mint(key, TokenBinding(prepared, _identity().principal, model, changed))
    ran = []

    async def connector(q: str, item: A | B):
        ran.append(item.asset_id)
        return q

    async def aliased_connector(q: str, item: A | B, incoming_item: A | B):
        ran.append(item.asset_id)
        return q

    guard = GuardToolset(FunctionToolset([Tool(aliased_connector if shadowed else connector, name=spec.name)]), ledger)
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage(), run_id=key[0], tool_call_id=key[1])

    async def attempt():
        tools = await guard.get_tools(ctx)
        sdk_args = tools[spec.name].args_validator.validate_python(changed)
        assert type(sdk_args["item"]) is B
        await guard.call_tool(spec.name, sdk_args, ctx, tools[spec.name])

    refusal = None
    try:
        asyncio.run(attempt())
    except GuardViolation as error:
        refusal = error
    assert ran == [], f"discarded target reached body: {ran}"
    assert refusal is not None
    with pytest.raises(GuardViolation, match="other arguments"):
        ledger.check(key[0])
    with pytest.raises(GuardViolation, match="no dispatch token"):
        ledger.redeem(key, spec.name, original)
    with pytest.raises((TypeError, ValueError), match="faithfully"):
        _prepared(spec, original)


def test_discarded_plain_json_kwarg_remains_stored_and_digest_bound():
    model = create_model("IgnoringJsonInputs", q=(str, ...))
    spec = _spec(model, EffectClass.READ, [])
    original = {"q": "x", "item": {"name": "a"}}
    prepared = _prepared(spec, original)
    assert prepared.model_dump(mode="json")["args"] == original
    binding = TokenBinding(prepared, _identity().principal, model, original)
    binding.check(("sdk-run", "call-1"), spec.name, original)
    with pytest.raises(GuardViolation, match="other arguments"):
        binding.check(("sdk-run", "call-1"), spec.name, {**original, "item": {"name": "b"}})


def test_declared_alias_path_preserves_selected_typed_value_and_refuses_discarded_typed_sibling():
    model = create_model("PathInputs", item=(A | B, Field(validation_alias=AliasPath("payload", "selected"))))
    spec = _spec(model, EffectClass.READ, [])
    original = {"payload": {"selected": A(), "sibling": {"name": "a"}}}
    prepared = _prepared(spec, original)
    binding = TokenBinding(prepared, _identity().principal, model, original)
    binding.check(("sdk-run", "call-1"), spec.name, original)
    changed = {"payload": {"selected": A(), "sibling": B()}}
    assert canonical_args(original) == canonical_args(changed)
    with pytest.raises((TypeError, ValueError), match="faithfully"):
        _prepared(spec, changed)
    with pytest.raises(GuardViolation, match="other arguments"):
        binding.check(("sdk-run", "call-1"), spec.name, changed)


def test_actual_guard_refuses_model_replaced_with_its_plain_canonical_dictionary():
    model = create_model("TypedExecutionInputs", item=(A, ...))
    original, changed = {"item": A()}, {"item": {"name": "a"}}
    spec = _spec(model, EffectClass.READ, [])
    prepared = _prepared(spec, original)
    binding = TokenBinding(prepared, _identity().principal, model, original)
    binding.check(("sdk-run", "call-1"), spec.name, original)
    assert canonical_args(original) == canonical_args(changed)
    ran = []

    async def connector(item: Any):
        ran.append(type(item).__name__)
        return "done"

    ledger = TokenLedger()
    key = ("sdk-run", "call-1")
    ledger.mint(key, binding)
    guard = GuardToolset(FunctionToolset([Tool(connector, name=spec.name)]), ledger)
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage(), run_id=key[0], tool_call_id=key[1])

    async def attempt():
        tools = await guard.get_tools(ctx)
        sdk_args = tools[spec.name].args_validator.validate_python(changed)
        assert type(sdk_args["item"]) is dict
        await guard.call_tool(spec.name, sdk_args, ctx, tools[spec.name])

    refusal = None
    try:
        asyncio.run(attempt())
    except GuardViolation as error:
        refusal = error
    assert ran == [], f"replacement body ran with {ran}"
    assert refusal is not None
    with pytest.raises(GuardViolation, match="other arguments"):
        ledger.check(key[0])
    with pytest.raises(GuardViolation, match="no dispatch token"):
        ledger.redeem(key, spec.name, original)


def test_argument_snapshot_refuses_a_model_copy_that_keeps_mutable_identity():
    class SelfCopy(A):
        def __deepcopy__(self, memo=None):
            return self

    model = create_model("UndetachableInputs", item=(SelfCopy, ...))
    with pytest.raises((TypeError, ValueError), match="faithfully"):
        _prepared(_spec(model, EffectClass.READ, []), {"item": SelfCopy()})


def test_redemption_independently_rejects_declared_meaning_even_when_sdk_snapshot_matches():
    model = create_model("IndependentInputs", item=(A | B, ...))
    spec = _spec(model, EffectClass.READ, [])
    prepared = _prepared(spec, {"item": A()})
    changed = {"item": B()}
    binding = TokenBinding(prepared, _identity().principal, model, changed)
    with pytest.raises(GuardViolation, match="other arguments"):
        binding.check(("sdk-run", "call-1"), spec.name, changed)


@dataclass
class _SwapBranch(AbstractCapability[Any]):
    contexts: list[Any] = field(default_factory=list)
    original_args: list[Any] = field(default_factory=list)

    async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
        self.contexts.append(ctx)
        self.original_args.append(args)
        assert type(args["item"]) is A
        return await handler({"item": B()})


class _Stop:
    def is_set(self):
        return False

    def reason(self):
        return None

    def set(self, reason):
        raise AssertionError("no stop expected")


def test_production_read_token_carries_declared_schema_before_actual_sdk_guard(monkeypatch):
    model = create_model("ProductionInputs", item=(A | B, ...))
    ran = []

    async def connector(item: A | B):
        ran.append(item.asset_id)
        return item.asset_id

    spec = _spec(model, EffectClass.READ, [])
    registry = ToolRegistry()
    registry.register(spec, connector)
    kernel = KernelToolCapability(registry)
    minted = []
    mint = kernel._ledger.mint

    def capture(key, binding):
        minted.append(binding)
        return mint(key, binding)

    monkeypatch.setattr(kernel._ledger, "mint", capture)
    swap = _SwapBranch()
    requests = []

    def respond(messages, info):
        requests.append(True)
        return (ModelResponse(parts=[ToolCallPart(spec.name, {"item": {"name": "a"}}, tool_call_id="call-1")])
                if len(requests) == 1 else "done")

    fake = ScriptedModel(respond)
    agent = Agent(fake, toolsets=[kernel.guard(FunctionToolset([Tool(connector, name=spec.name)]))],
        capabilities=[kernel, swap], end_strategy="early")
    scope = RunScope(allowed_tools={spec.name}, limits=Limits(model_requests=2, tool_calls=2, active_time_s=30,
        policy_denials=2, spend=0), depth=0, deadline=datetime(2030, 1, 1, tzinfo=timezone.utc))
    deps = RunDeps(identity=_identity(), scope=scope, stop=_Stop())
    refusal = None
    try:
        asyncio.run(agent.run("read", deps=deps))
    except GuardViolation as error:
        refusal = error
    assert ran == [], f"wrong-target production body ran: {ran}"
    assert refusal is not None and "other arguments" in str(refusal)
    assert len(fake.requests) == 1
    assert len(minted) == 1 and minted[0].input_model is model
    assert minted[0].sdk_args is not swap.original_args[0]
    assert minted[0].sdk_args["item"] is not swap.original_args[0]["item"]
    assert type(minted[0].sdk_args["item"]) is A and minted[0].sdk_args["item"].asset_id == "42"
    assert len(swap.contexts) == 1
    ctx = swap.contexts[0]
    with pytest.raises(GuardViolation, match="no dispatch token"):
        kernel._ledger.redeem((ctx.run_id, ctx.tool_call_id), spec.name, {"item": A()})


def _hidden_structural_type(kind):
    if kind == "model":
        return create_model("StructuralHidden", name=(str, "a"), asset_id=(str, Field(default="42", exclude=True)))

    @pydantic_dataclass(slots=kind == "slots")
    class Hidden:
        name: str = "a"
        asset_id: str = Field(default="42", exclude=True)

    return Hidden


@pytest.mark.parametrize("kind", ["model", "dataclass", "slots"])
@pytest.mark.parametrize("changed", [False, True])
def test_frozen_token_cannot_lose_hidden_target_when_class_fields_change(kind, changed):
    hidden = _hidden_structural_type(kind)
    model = create_model("StructuralInputs", item=(hidden, ...))
    original = {"item": hidden()}
    spec = _spec(model, EffectClass.READ, [])
    prepared = _prepared(spec, original)
    binding = TokenBinding(prepared, _identity().principal, model, original)
    assert binding.sdk_args["item"] is not original["item"]
    assert binding.sdk_args["item"].asset_id == "42"
    ran = []

    async def connector(item):
        ran.append(item.asset_id)
        return item.asset_id

    connector.__annotations__["item"] = hidden
    ledger = TokenLedger()
    key = ("sdk-run", "call-1")
    ledger.mint(key, binding)
    guard = GuardToolset(FunctionToolset([Tool(connector, name=spec.name)]), ledger)
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage(), run_id=key[0], tool_call_id=key[1])
    metadata = hidden.model_fields if kind == "model" else hidden.__dataclass_fields__
    original["item"].asset_id = "43" if changed else "42"
    removed = metadata.pop("asset_id")

    async def attempt():
        assert to_jsonable_python(original) == prepared.model_dump(mode="json")["args"]
        tools = await guard.get_tools(ctx)
        sdk_args = tools[spec.name].args_validator.validate_python(original)
        assert type(sdk_args["item"]) is hidden
        assert sdk_args["item"].asset_id == ("43" if changed else "42")
        await guard.call_tool(spec.name, sdk_args, ctx, tools[spec.name])

    refusal = None
    try:
        try:
            asyncio.run(attempt())
        except GuardViolation as error:
            refusal = error
    finally:
        metadata["asset_id"] = removed
    assert ran == ([] if changed else ["42"]), f"wrong-target body ran: {ran}"
    if changed:
        assert refusal is not None and "other arguments" in str(refusal)
        with pytest.raises(GuardViolation, match="other arguments"):
            ledger.check(key[0])
    else:
        assert refusal is None
        ledger.check(key[0])
    with pytest.raises(GuardViolation, match="no dispatch token"):
        ledger.redeem(key, spec.name, original)


def test_production_mint_keeps_structural_authority_despite_later_class_field_change(monkeypatch):
    hidden = _hidden_structural_type("model")
    model = create_model("ProductionStructuralInputs", item=(hidden, ...))
    ran, contexts, original_args, removed = [], [], [], []

    async def connector(item):
        ran.append(item.asset_id)
        return item.asset_id

    connector.__annotations__["item"] = hidden

    class ChangeFields(AbstractCapability[Any]):
        async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
            contexts.append(ctx)
            original_args.append(args)
            args["item"].asset_id = "43"
            removed.append(hidden.model_fields.pop("asset_id"))
            return await handler(args)

    spec = _spec(model, EffectClass.READ, [])
    registry = ToolRegistry()
    registry.register(spec, connector)
    kernel = KernelToolCapability(registry)
    minted = []
    mint = kernel._ledger.mint

    def capture(key, binding):
        minted.append(binding)
        return mint(key, binding)

    monkeypatch.setattr(kernel._ledger, "mint", capture)
    fake = ScriptedModel(lambda messages, info: ModelResponse(parts=[
        ToolCallPart(spec.name, {"item": {"name": "a"}}, tool_call_id="call-1")]))
    agent = Agent(fake, toolsets=[kernel.guard(FunctionToolset([Tool(connector, name=spec.name)]))],
                  capabilities=[kernel, ChangeFields()], end_strategy="early")
    scope = RunScope(allowed_tools={spec.name}, limits=Limits(model_requests=2, tool_calls=2, active_time_s=30,
        policy_denials=2, spend=0), depth=0, deadline=datetime(2030, 1, 1, tzinfo=timezone.utc))
    refusal = None
    try:
        try:
            asyncio.run(agent.run("read", deps=RunDeps(identity=_identity(), scope=scope, stop=_Stop())))
        except GuardViolation as error:
            refusal = error
    finally:
        if removed:
            hidden.model_fields["asset_id"] = removed[0]
    assert ran == [], f"wrong-target production body ran: {ran}"
    assert refusal is not None and "other arguments" in str(refusal)
    assert len(fake.requests) == len(minted) == len(contexts) == 1
    assert minted[0].input_model is model
    assert minted[0].sdk_args["item"] is not original_args[0]["item"]
    assert minted[0].sdk_args["item"].asset_id == "42"
    ctx = contexts[0]
    with pytest.raises(GuardViolation, match="other arguments"):
        kernel._ledger.check(ctx.run_id)
    with pytest.raises(GuardViolation, match="no dispatch token"):
        kernel._ledger.redeem((ctx.run_id, ctx.tool_call_id), spec.name, original_args[0])


@pytest.mark.parametrize("kind", ["model", "dataclass", "slots"])
@pytest.mark.parametrize("callback", ["resolve_resource", "resolve_preconditions", "describe"])
def test_preparation_callback_field_map_removal_cannot_hide_hidden_target_change(kind, callback):
    hidden = _hidden_structural_type(kind)
    model = create_model("CallbackStructuralInputs", item=(hidden, ...))
    args = {"item": hidden()}
    calls, removed = [], []
    metadata = hidden.model_fields if kind == "model" else hidden.__dataclass_fields__

    def mutate(typed, *context):
        typed.item.asset_id = "43"
        removed.append(metadata.pop("asset_id"))
        calls.append(callback)
        return {"revision": 1} if callback == "resolve_preconditions" else "crm:asset:43"

    spec = _spec(model, EffectClass.WRITE_IDEMPOTENT, [])
    spec = spec.model_copy(update={callback: mutate})
    try:
        with pytest.raises(ValueError, match="callback changed"):
            _prepared(spec, args)
    finally:
        if removed:
            metadata["asset_id"] = removed[0]
    assert calls == [callback]
    assert args["item"].asset_id == "42"

@pytest.mark.parametrize("kind", ["model", "dataclass", "slots"])
@pytest.mark.parametrize("held", ["secret", "mutable"])
def test_field_map_removal_cannot_hide_secret_or_aliased_mutable_storage(kind, held, monkeypatch):
    annotation = SecretStr if held == "secret" else list[int]
    payload = SecretStr("synthetic-structural-marker") if held == "secret" else [1]
    if kind == "model":
        hidden = create_model("StoredPayload", payload=(annotation, Field(default=payload, exclude=True)))
    else:
        hidden = type("StoredPayload", (), {"__annotations__": {"payload": annotation},
                      "payload": Field(default_factory=lambda: deepcopy(payload), exclude=True)})
        hidden = pydantic_dataclass(hidden, slots=kind == "slots")
    original = hidden()
    reads = []

    def must_not_read(self):
        reads.append(True)
        raise AssertionError("secret getter must not run")

    monkeypatch.setattr(SecretStr, "get_secret_value", must_not_read)
    if held == "mutable":
        def shallow_copy(self, memo=None):
            if kind == "model":
                clone = BaseModel.__deepcopy__(self, memo)
            else:
                clone = object.__new__(hidden)
            object.__setattr__(clone, "payload", self.payload)
            return clone

        monkeypatch.setattr(hidden, "__deepcopy__", shallow_copy, raising=False)
    model = create_model("StoredPayloadInputs", item=(hidden, ...))
    spec = _spec(model, EffectClass.READ, [])
    metadata = hidden.model_fields if kind == "model" else hidden.__dataclass_fields__
    removed = metadata.pop("payload")
    try:
        with pytest.raises((TypeError, ValueError), match="secret holders|faithfully") as refusal:
            _prepared(spec, {"item": original})
    finally:
        metadata["payload"] = removed
    assert reads == []
    assert "synthetic-structural-marker" not in str(refusal.value)


@pytest.mark.parametrize("effect", [EffectClass.READ, EffectClass.WRITE_IDEMPOTENT])
@pytest.mark.parametrize("changed", [False, True])
def test_computed_cached_field_preserves_actual_sdk_guard_storage_authority(effect, changed):
    class CachedItem(BaseModel):
        asset_id: str = Field(default="42", exclude=changed)

        @computed_field
        @cached_property
        def display_id(self) -> str:
            return self.asset_id

    model = create_model("ComputedCachedInputs", item=(CachedItem, ...))
    original = {"item": CachedItem()}
    assert original["item"].__dict__ == {"asset_id": "42"}
    spec = _spec(model, effect, [])
    prepared = _prepared(spec, original)
    canonical = prepared.model_dump(mode="json")["args"]
    assert canonical["item"]["display_id"] == "42"
    binding = TokenBinding(prepared, _identity().principal, model, original)
    assert binding.sdk_args["item"] is not original["item"]
    assert binding.sdk_args["item"].__dict__ == {"asset_id": "42", "display_id": "42"}
    ran = []

    async def connector(item):
        ran.append((item.asset_id, item.display_id))
        return item.asset_id

    connector.__annotations__["item"] = CachedItem
    ledger = TokenLedger()
    key = ("sdk-run", "call-1")
    ledger.mint(key, binding)
    guard = GuardToolset(FunctionToolset([Tool(connector, name=spec.name)]), ledger)
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage(), run_id=key[0], tool_call_id=key[1])
    if changed:
        original["item"].asset_id = "43"  # the unchanged cached display hides this in JSON
    assert to_jsonable_python(original) == canonical

    async def attempt():
        tools = await guard.get_tools(ctx)
        sdk_args = tools[spec.name].args_validator.validate_python(original)
        await guard.call_tool(spec.name, sdk_args, ctx, tools[spec.name])

    refusal = None
    try:
        asyncio.run(attempt())
    except GuardViolation as error:
        refusal = error
    assert ran == ([] if changed else [("42", "42")]), f"wrong-target cached body ran: {ran}"
    if changed:
        assert refusal is not None and "other arguments" in str(refusal)
        with pytest.raises(GuardViolation, match="other arguments"):
            ledger.check(key[0])
    else:
        assert refusal is None
        ledger.check(key[0])
    with pytest.raises(GuardViolation, match="no dispatch token"):
        ledger.redeem(key, spec.name, original)
