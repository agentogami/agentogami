"""F2: typed unordered values survive canonical sorting without weakening argument binding."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, Field, create_model
from pydantic_ai import RunContext, Tool
from pydantic_ai.models.test import TestModel
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import RunUsage

from agentogami.contracts import ApprovalNever, EffectClass, GuardViolation, Principal, RunIdentity, ToolSpec
from agentogami.kernel.dispatch.guard import GuardToolset
from agentogami.kernel.dispatch.ledger import TokenBinding, TokenLedger
from agentogami.kernel.dispatch.prepare import action_digest, canonical_args, prepare, prepare_write


def _identity():
    return RunIdentity(principal=Principal(client_id="acme", tenant_id="north", subject_id="u",
        kind="user", scopes={"crm.read", "crm.write"}), acting_as=None, session_id="s", run_id="r", segment_id="seg",
        root_run_id="r", parent_run_id=None, policy_revision=1, generation=1)


@pytest.fixture(params=[EffectClass.READ, EffectClass.WRITE_IDEMPOTENT])
def effect(request):
    return request.param


def _spec(model, effect, **changes):
    name = "crm.read" if effect is EffectClass.READ else "crm.write"
    return ToolSpec(name=name, version="1", input_model=model, effect=effect,
        scopes={name}, approval=ApprovalNever(), resolve_resource=lambda typed, ctx: "crm:asset:42", **changes)


def _prepared(who, spec, args, tool_call_id="call-1"):
    if spec.effect is EffectClass.READ:
        return prepare(who, spec, tool_call_id=tool_call_id, args=args)
    return asyncio.run(prepare_write(who, spec, tool_call_id=tool_call_id, args=args, context=object()))


@pytest.fixture(scope="module")
def unordered_hash_seed_outputs():
    # Each seed exercises every case in a fresh namespace, retaining independent
    # models, specs, ledgers and guards without repeating interpreter startup.
    script = r'''
import asyncio, json, sys
from dataclasses import dataclass
from typing import Any
from pydantic import BaseModel, ConfigDict, Field, create_model
from pydantic_ai import RunContext, Tool
from pydantic_ai.models.test import TestModel
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import RunUsage
from agentogami.contracts import ApprovalNever, EffectClass, Principal, RunIdentity, ToolSpec
from agentogami.kernel.dispatch.guard import GuardToolset
from agentogami.kernel.dispatch.ledger import TokenBinding, TokenLedger
from agentogami.kernel.dispatch.prepare import action_digest, canonical_args, prepare, prepare_write

shape, kind, effect_value = _case
effect = EffectClass(effect_value)
name = "crm.read" if effect is EffectClass.READ else "crm.write"
container = set if kind == "set" else frozenset
class Plain(BaseModel):
    model_config = ConfigDict(frozen=True)
    name: str
class Nested(BaseModel):
    model_config = ConfigDict(frozen=True)
    name: str = Field(validation_alias="incoming", serialization_alias="outgoing")
    asset_id: str = Field(default="42", exclude=True)
    labels: frozenset[str]
class Wrapped(BaseModel):
    model_config = ConfigDict(frozen=True)
    nested: Nested
@dataclass(frozen=True)
class Record:
    nested: Nested
item_type = {"model": Plain, "nested_alias_model": Wrapped, "frozen_dataclass": Record}[shape]
def item(name):
    return Plain(name=name) if shape == "model" else item_type(nested=Nested(incoming=name, labels=frozenset({"amber", "blue"})))
args = {"items": container(item(name) for name in ("a", "m", "z"))}
expected = {"items": [{"name": name} if shape == "model" else
                       {"nested": {"outgoing": name, "labels": ["amber", "blue"]}}
                       for name in ("a", "m", "z")]}
assert canonical_args(args) == expected
model = create_model("Inputs", items=(container[item_type], ...))
identity = RunIdentity(principal=Principal(client_id="acme", tenant_id="north", subject_id="u",
    kind="user", scopes={name}), acting_as=None, session_id="s", run_id="r", segment_id="seg",
    root_run_id="r", parent_run_id=None, policy_revision=1, generation=1)
seen = []
def resource(typed, ctx):
    assert type(typed.items) is container and all(type(value) is item_type for value in typed.items)
    names = sorted(value.name if shape == "model" else value.nested.name for value in typed.items)
    assert names == ["a", "m", "z"]
    if shape != "model":
        assert all(value.nested.asset_id == "42" and value.nested.labels == {"amber", "blue"} for value in typed.items)
    seen.append(names)
    return "crm:asset:42"
spec = ToolSpec(name=name, version="1", input_model=model, effect=effect,
    scopes={name}, approval=ApprovalNever(), resolve_resource=resource)
if effect is EffectClass.READ:
    prepared = prepare(identity, spec, tool_call_id="call-1", args=args)
    assert seen == []
else:
    prepared = asyncio.run(prepare_write(identity, spec, tool_call_id="call-1", args=args, context=object()))
    assert seen == [["a", "m", "z"]]
assert prepared.model_dump(mode="json")["args"] == expected
assert prepared.digest == action_digest(identity.principal, tool=name, version="1", args=args,
    resource=None if effect is EffectClass.READ else "crm:asset:42", preconditions={})
binding = TokenBinding(prepared, identity.principal, model, args)
binding.check(("sdk-run", "call-1"), name, args)
# Replay must reconstruct declared types before reaching the executable guard.
reconstructed = binding._arguments.reconstruct(expected)
binding.check(("sdk-run", "call-1"), name, {"items": reconstructed.items})
ran = []
async def connector(items: Any):
    assert type(items) is container
    ran.append(True)
    return "ok"
ledger = TokenLedger()
ledger.mint(("sdk-run", "call-1"), binding)
guard = GuardToolset(FunctionToolset([Tool(connector, name=name)]), ledger)
ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage(), run_id="sdk-run", tool_call_id="call-1")
async def call():
    tools = await guard.get_tools(ctx)
    assert await guard.call_tool(name, args, ctx, tools[name]) == "ok"
asyncio.run(call())
assert ran == [True]
_result = {"canonical": expected, "digest": prepared.digest}
'''
    cases = [(shape, container, effect.value)
             for effect in (EffectClass.READ, EffectClass.WRITE_IDEMPOTENT)
             for shape in ("model", "nested_alias_model", "frozen_dataclass")
             for container in ("set", "frozenset")]
    batch = ("import json, os, sys, traceback\n"
             f"case_script = {script!r}\n"
             "outputs, failed = {}, False\n"
             "for case in json.loads(sys.argv[1]):\n"
             "    namespace = {'__name__': '__main__', '_case': case}\n"
             "    try:\n"
             "        exec(compile(case_script, '<typed-set-case>', 'exec'), namespace)\n"
             "        outputs['|'.join(case)] = namespace['_result']\n"
             "    except Exception:\n"
             "        failed = True\n"
             "        print(f'case={case!r} seed={os.environ[\"PYTHONHASHSEED\"]}', file=sys.stderr)\n"
             "        traceback.print_exc()\n"
             "print(json.dumps(outputs, sort_keys=True))\n"
             "sys.exit(1 if failed else 0)\n")
    outputs, failures = [], []
    for seed in ("1", "2", "17"):
        result = subprocess.run([sys.executable, "-B", "-c", batch, json.dumps(cases)],
            capture_output=True, text=True, env={**os.environ, "PYTHONHASHSEED": seed}, timeout=30)
        if result.returncode:
            failures.append(f"seed={seed}: {result.stdout}{result.stderr}")
        else:
            outputs.append(json.loads(result.stdout))
    assert failures == [], "\n".join(failures)
    for result in outputs:
        assert set(result) == {"|".join(case) for case in cases}, "every seed must exercise every case"
    return outputs


@pytest.mark.parametrize("container", ["set", "frozenset"])
@pytest.mark.parametrize("shape", ["model", "nested_alias_model", "frozen_dataclass"])
def test_faithful_typed_unordered_inputs_prepare_digest_and_guard_across_hash_seeds(
    container, shape, effect, unordered_hash_seed_outputs,
):
    key = "|".join((shape, container, effect.value))
    outputs = [result[key] for result in unordered_hash_seed_outputs]
    assert outputs[0] == outputs[1] == outputs[2]


class _FrozenItem(BaseModel):
    model_config = ConfigDict(frozen=True)
    name: str
    asset_id: str = Field(default="42", exclude=True)


@pytest.mark.parametrize("container", [list, tuple])
def test_typed_ordered_inputs_preserve_order_and_bind_the_guard(container, effect):
    annotation = list[_FrozenItem] if container is list else tuple[_FrozenItem, ...]
    model = create_model("OrderedInputs", items=(annotation, ...))
    args = {"items": container(_FrozenItem(name=name) for name in ("a", "m", "z"))}
    reversed_args = {"items": container(reversed(args["items"]))}
    who = _identity()
    spec = _spec(model, effect)
    first = _prepared(who, spec, args)
    other = _prepared(who, spec, reversed_args)
    assert first.model_dump(mode="json")["args"] == {"items": [{"name": name} for name in ("a", "m", "z")]}
    assert first.digest != other.digest
    TokenBinding(first, who.principal, model, args).check(("sdk-run", "call-1"), spec.name, args)
    with pytest.raises(GuardViolation, match="other arguments"):
        TokenBinding(first, who.principal, model, args).check(("sdk-run", "call-1"), spec.name, reversed_args)


@pytest.mark.parametrize("container", [set, frozenset])
def test_typed_set_lossy_mutation_still_refuses_actual_guard_without_body(container, effect):
    item = _FrozenItem(name="a")
    args = {"items": container({item})}
    model = create_model("LossySetInputs", items=(container[_FrozenItem], ...))
    who = _identity()
    spec = _spec(model, effect)
    prepared = _prepared(who, spec, args)
    binding = TokenBinding(prepared, who.principal, model, args)
    binding.check(("sdk-run", "call-1"), spec.name, args)
    object.__setattr__(item, "asset_id", "synthetic-wrong-target")
    ran = []

    async def connector(items: Any):
        ran.append(True)
        return "body ran"

    ledger = TokenLedger()
    ledger.mint(("sdk-run", "call-1"), binding)
    guard = GuardToolset(FunctionToolset([Tool(connector, name=spec.name)]), ledger)
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage(), run_id="sdk-run", tool_call_id="call-1")

    async def call():
        tools = await guard.get_tools(ctx)
        await guard.call_tool(spec.name, args, ctx, tools[spec.name])

    with pytest.raises(GuardViolation, match="other arguments") as refused:
        asyncio.run(call())
    assert ran == [] and "synthetic-wrong-target" not in str(refused.value)
    with pytest.raises(GuardViolation, match="other arguments"):
        ledger.check("sdk-run")
    with pytest.raises(GuardViolation, match="no dispatch token"):
        ledger.redeem(("sdk-run", "call-1"), spec.name, args)
    with pytest.raises((TypeError, ValueError)) as refusal:
        _prepared(who, spec, args, tool_call_id="call-2")
    assert "synthetic-wrong-target" not in str(refusal.value)
