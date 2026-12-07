"""Shared READ preparation/digest/guard fidelity; independent of write callbacks (F1)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, get_origin
from uuid import UUID

from pydantic.dataclasses import dataclass as pydantic_dataclass

import pytest
from pydantic import BaseModel, Field, Secret, SecretStr, SecretBytes, create_model
from pydantic_ai import RunContext, Tool
from pydantic_ai.models.test import TestModel
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import RunUsage

from agentogami.contracts import ApprovalNever, EffectClass, GuardViolation, Principal, RunIdentity, ToolSpec
from agentogami.kernel.dispatch.guard import GuardToolset
from agentogami.kernel.dispatch.ledger import TokenBinding, TokenLedger
from agentogami.kernel.dispatch.prepare import action_digest, canonical_args, prepare




class EqualityHidden(BaseModel):
    asset_id: str = Field(default="42", exclude=True)

    def __eq__(self, other):
        return True


@pydantic_dataclass
class IgnoredHidden:
    asset_id: Annotated[str, Field(exclude=True)] = field(default="42", compare=False)


class Hidden(BaseModel):
    asset_id: str = Field(default="42", exclude=True)


def identity():
    return RunIdentity(principal=Principal(client_id="acme", tenant_id="north", subject_id="u",
                        kind="user", scopes={"crm.read"}), acting_as=None, session_id="s", run_id="r",
                       segment_id="seg", root_run_id="r", parent_run_id=None, policy_revision=1, generation=1)


def spec(model=Hidden):
    return ToolSpec(name="crm.read", version="1", input_model=model, effect=EffectClass.READ,
                    scopes={"crm.read"}, approval=ApprovalNever())


def test_shared_read_prepare_refuses_lossy_sdk_model():
    model = create_model("HiddenInputs", nested=(Hidden, ...))
    with pytest.raises((TypeError, ValueError)) as refused:
        prepare(identity(), spec(model), tool_call_id="call-1", args={"nested": Hidden(asset_id="synthetic-wrong-target")})
    assert "synthetic-wrong-target" not in str(refused.value)


@pytest.mark.parametrize("holder", [SecretStr, SecretBytes, Secret[str]])
def test_shared_digest_refuses_secret_holders_without_extraction(holder, monkeypatch):
    value = holder(b"synthetic-secret-marker" if holder is SecretBytes else "synthetic-secret-marker")

    reads = []

    def must_not_read(self):
        reads.append(True)
        raise AssertionError("secret extraction is forbidden")

    monkeypatch.setattr(get_origin(holder) or holder, "get_secret_value", must_not_read)  # an alias cannot undo a patch
    with pytest.raises((TypeError, ValueError)) as refused:
        action_digest(identity().principal, tool="crm.read", version="1", args={"payload": value},
                      resource=None, preconditions={})
    assert reads == []
    assert "synthetic-secret-marker" not in str(refused.value)


@pytest.mark.parametrize("change", ["hidden", "equality_hidden", "ignored_hidden", "secret_str", "secret_bytes"])
def test_actual_guard_refuses_later_lossy_arguments_before_body_and_keeps_refusal(change):
    shapes = {"hidden": Hidden, "equality_hidden": EqualityHidden, "ignored_hidden": IgnoredHidden}
    args = {"nested": shapes[change]()} if change in shapes else {"nested": "**********"}
    model = create_model("GuardInputs", nested=(shapes[change] if change in shapes else str, ...))
    who = identity()
    prepared = prepare(who, spec(model), tool_call_id="call-1", args=args)
    binding = TokenBinding(prepared, who.principal, model, args)
    binding.check(("sdk-run", "call-1"), "crm.read", args)
    if change in shapes:
        args["nested"].asset_id = "synthetic-wrong-target"
    else:
        args["nested"] = SecretStr("synthetic-secret-marker") if change == "secret_str" else SecretBytes(b"synthetic-secret-marker")
    ran = []

    async def connector(nested: Any):
        ran.append(nested)
        return "body ran"

    ledger = TokenLedger()
    ledger.mint(("sdk-run", "call-1"), binding)
    guard = GuardToolset(FunctionToolset([Tool(connector, name="crm.read")]), ledger)
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage(), run_id="sdk-run", tool_call_id="call-1")

    async def attempt():
        tools = await guard.get_tools(ctx)
        await guard.call_tool("crm.read", args, ctx, tools["crm.read"])

    with pytest.raises(GuardViolation, match="other arguments") as refused:
        asyncio.run(attempt())
    assert ran == []
    assert "synthetic-" not in str(refused.value)
    with pytest.raises(GuardViolation, match="other arguments"):
        ledger.check("sdk-run")
    with pytest.raises(GuardViolation, match="no dispatch token"):
        ledger.redeem(("sdk-run", "call-1"), "crm.read", args)


class Colour(str, Enum):
    BLUE = "blue"


class Aliased(BaseModel):
    value: str = Field(validation_alias="incoming", serialization_alias="outgoing")
    labels: set[str]


@dataclass
class Envelope:
    nested: Aliased


def test_shared_fidelity_preserves_supported_typed_values_and_aliases():
    nested = Aliased(incoming="42", labels={"blue", "amber"})
    args = {"model": nested, "dataclass": Envelope(nested), "uuid": UUID(int=1),
            "date": date(2026, 10, 13), "decimal": Decimal("1.20"), "enum": Colour.BLUE,
            "tuple": (2, 1), "list": [2, 1], "set": {"blue", "amber"}}
    canonical = canonical_args(args)
    assert canonical["model"] == {"outgoing": "42", "labels": ["amber", "blue"]}
    assert canonical["dataclass"] == {"nested": canonical["model"]}
    assert canonical["tuple"] == canonical["list"] == [2, 1]
    assert canonical["set"] == ["amber", "blue"]
    assert canonical["uuid"] == str(UUID(int=1))
    assert canonical["date"] == "2026-10-13" and canonical["decimal"] == "1.20" and canonical["enum"] == "blue"
    # The declared model must represent these kwargs; an unrelated Hidden schema erased them.
    model = create_model("TypedInputs", **{"model": (Aliased, ...), "dataclass": (Envelope, ...),
        "uuid": (UUID, ...), "date": (date, ...), "decimal": (Decimal, ...), "enum": (Colour, ...),
        "tuple": (tuple[int, ...], ...), "list": (list[int], ...), "set": (set[str], ...)})
    prepared = prepare(identity(), spec(model), tool_call_id="call-1", args=args)
    TokenBinding(prepared, identity().principal, model, args).check(("sdk-run", "call-1"), "crm.read", args)


@pytest.mark.parametrize("shape", [EqualityHidden, IgnoredHidden])
def test_shared_read_refuses_excluded_fields_hidden_by_python_equality(shape):
    model = create_model("EqualityInputs", nested=(shape, ...))
    with pytest.raises((TypeError, ValueError)) as refused:
        prepare(identity(), spec(model), tool_call_id="call-1", args={"nested": shape(asset_id="synthetic-wrong-target")})
    assert "synthetic-wrong-target" not in str(refused.value)
