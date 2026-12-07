"""Lost-response evidence follows redeemed kwargs, independently of wire payload."""
from dataclasses import replace
from functools import cached_property

import pytest
from pydantic import BaseModel, Field, computed_field
from pydantic_ai import Tool
from pydantic_ai.toolsets import FunctionToolset

from agentogami.api import NEVER, EffectClass, ToolOutcome, ToolSpec, tool
from agentogami.contracts import AgentSpec, CapabilityParts, ToolsetBinding
from agentogami.kernel.dispatch import authorized_action
from agentogami.kernel.dispatch.ledger import TokenLedger
from agentogami.testing.conformance import composition as composition_module
from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.fakes.capability import FakeDescriptor
from agentogami.testing.lost_response import ToolLostResponseFixture, checked_evidence, lost_response, registered_fixtures
from agentogami.testing.reference.writes import DESTINATION, bind, fixture_client, idempotent


class CanonicalItem(BaseModel):
    asset_id: int = Field(validation_alias="incoming", serialization_alias="outgoing")

    @computed_field
    @cached_property
    def display_id(self) -> str:
        return str(self.asset_id)


class CanonicalInput(BaseModel):
    item: CanonicalItem
    tag: str = "default-tag"


class RawAliasInput(BaseModel):
    asset_id: int = Field(validation_alias="incoming", serialization_alias="outgoing")
    tag: str = "default-tag"


@pytest.mark.postgres
@pytest.mark.parametrize("mode", ["contributed", "native"])
@pytest.mark.parametrize("wrong_wire", [False, True], ids=["honest-wire", "wrong-wire"])
def test_lost_response_witness_distinguishes_canonical_kwargs_from_raw_and_wire(pg_schema, monkeypatch, mode, wrong_wire):
    checked = []
    payload = {"destination_id": "asset-99", "wire_label": "accepted"}
    if wrong_wire:
        payload["wire_label"] = "different-wire-contract"
    canonical = {"item": {"outgoing": 99, "display_id": "99"}, "tag": "default-tag"}
    raw = {"item": {"incoming": "99"}} if mode == "contributed" else {"incoming": "99"}
    expected = canonical if mode == "contributed" else raw

    async def send(action):
        assert action is not None and dict(action.prepared.args) == expected
        checked.append((action.prepared.op_id, action.idempotency_key, dict(action.prepared.args)))
        # The connector's wire contract deliberately differs from both raw
        # model input and canonical SDK kwargs; it cannot supply their oracle.
        receipt = await DESTINATION.get().send(
            {"destination_id": "asset-99", "wire_label": "accepted"}, key=action.idempotency_key)
        return ToolOutcome.success(receipt=receipt, model_result="saved")

    async def contributed(item: CanonicalItem, tag: str = "default-tag"):
        assert type(item) is CanonicalItem and type(item.asset_id) is int
        assert item.asset_id == 99 and item.display_id == "99" and tag == "default-tag"
        return await send(authorized_action())

    async def native(action, context):
        # Tool.from_schema keeps the original raw mapping, including its
        # top-level validation alias and omitted default. Do not normalize it.
        assert dict(action.prepared.args) == {"incoming": "99"}
        return await send(action)

    declaration = ToolSpec(name="canonical.write", version="1",
        input_model=CanonicalInput if mode == "contributed" else RawAliasInput,
        effect=EffectClass.WRITE_IDEMPOTENT, idempotency_window_s=60.0,
        scopes={"orders.write"}, approval=NEVER,
        resolve_resource=lambda args, ctx: "asset:" + str(args.item.asset_id if mode == "contributed" else args.asset_id))
    offered = FunctionToolset([Tool(contributed, name=declaration.name)]) if mode == "contributed" else None
    callback = offered.call_tool if offered is not None else native
    fixture = ToolLostResponseFixture(declaration, callback, raw, "asset:99", payload, bind,
                                      idempotent.fixtures[0].principal)
    parts = (CapabilityParts(toolsets=(ToolsetBinding(toolset=offered, specs=(declaration,)),), fixtures=(fixture,))
             if offered is not None else CapabilityParts(tools=(
                 tool(declaration)(native).model_copy(update={"fixtures": (fixture,)}),)))

    class Descriptor(FakeDescriptor):
        def build(self, ctx):
            return parts

    import sys
    descriptor = Descriptor("canonical-witness")
    monkeypatch.setattr(sys.modules[__name__], "descriptor", descriptor, raising=False)
    monkeypatch.setattr(composition_module, "CATALOG", {"canonical-witness": __name__ + ":descriptor"})
    client = fixture_client()
    spec = client.spec.model_dump(mode="json")
    spec.update(tools={"modules": []}, capabilities={"canonical-witness": {}}, policy={"approvals": {}})
    client = replace(client, spec=AgentSpec.model_validate(spec))
    migrate(pg_schema)
    with assembled(client, pg_schema) as composition:
        assert registered_fixtures(composition) == (fixture,)
        if offered is not None:
            assert offered.tools[declaration.name].function is contributed
        original_redeem = TokenLedger.redeem
        if wrong_wire:
            with pytest.raises(AssertionError, match="destination argument mapping differs"):
                lost_response(composition, pg_schema, fixture)
            assert TokenLedger.redeem is original_redeem
            assert checked and all(item[2] == expected for item in checked)
            return
        proof = lost_response(composition, pg_schema, fixture)
        assert TokenLedger.redeem is original_redeem
        assert checked_evidence(proof)
    assert proof.effects == 1 and proof.calls == ("send", "send") and proof.status == "succeeded"
    assert len(set(proof.attempt_ids)) == 2
    assert len(checked) == 2 and checked[0] == checked[1]
    assert fixture.args == raw and fixture.payload == payload and payload != expected
