"""03.11 x 04.03: contributed idempotent tools declare destination retention."""

from dataclasses import replace

import httpx
import pytest
from pydantic_ai import Tool
from pydantic_ai.toolsets import FunctionToolset

from compose_harness import EXAMPLE, ToolCallCensus, composer
from test_capability_assembly import PartsDescriptor, _catalog, _spec, _tool_spec
from agentogami.contracts import AgentSpec, CapabilityParts, EffectClass, Profile, SpecRejected, ToolBinding, ToolOutcome, ToolsetBinding
from agentogami.kernel.dispatch import authorized_action
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Text
from agentogami.testing.conformance import composition
from agentogami.testing.lost_response import ToolLostResponseFixture, lost_response, registered_fixtures
from agentogami.testing.reference.writes import DESTINATION, bind, fixture_client, idempotent


@pytest.mark.postgres
@pytest.mark.parametrize("source", ["native", "toolset"])
@pytest.mark.parametrize("window", [None, 60.0])
def test_contributed_idempotent_tools_require_retention_before_assembly(
    compose_db, monkeypatch, source, window,
):
    effects = []
    declaration = _tool_spec(effect=EffectClass.WRITE_IDEMPOTENT,
        scopes=idempotent.spec.scopes,
        idempotency_window_s=window, resolve_resource=lambda args, context: "asset:42")

    # Reuse test_lost_response_canonical's real destination seam for both callback kinds.
    async def body(action, context):
        effects.append(source)
        receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
        return ToolOutcome.success(receipt=receipt, model_result="saved")

    async def sdk_body():
        return await body(authorized_action(), None)

    offered = FunctionToolset([Tool(sdk_body, name=declaration.name)]) if source == "toolset" else None
    callback = offered.call_tool if offered is not None else body
    fixture = ToolLostResponseFixture(declaration, callback, {}, "asset:42", {}, bind,
                                      idempotent.fixtures[0].principal)
    parts = (CapabilityParts(tools=(ToolBinding(spec=declaration, fn=body, fixtures=(fixture,)),))
             if source == "native" else CapabilityParts(
                 toolsets=(ToolsetBinding(toolset=offered, specs=(declaration,)),), fixtures=(fixture,)))
    descriptor = PartsDescriptor("alpha", lambda context: parts)
    catalog = _catalog(monkeypatch, alpha=descriptor)
    spec = _spec("alpha").model_copy(update={"profile": Profile.ACT})
    census = ToolCallCensus("anthropic", [Text("must not request")])

    async def go(engine):
        async with httpx.AsyncClient(transport=census) as http:
            made = composer(SqlUnitOfWorkFactory(engine), catalog=catalog, client_root=EXAMPLE, http_client=http)
            reference = await made.register(spec)
            if window is None:
                with pytest.raises(SpecRejected) as refused:
                    await made.assemble(reference)
                # The build names the rule (it said "invalid build or capability parts" before)
                [item] = refused.value.report["refusals"]
                assert item["rule"] == "idempotency-window" and item["message"] == (
                    "capability alpha: cap.lookup is write_idempotent but declares no idempotency_window_s"), item
                with pytest.raises(SpecRejected, match="unavailable or mismatched"):
                    made._assembled_tools(reference)
            else:
                assembled = await made.assemble(reference)
                assert assembled.spec_hash == reference.spec_hash
            assert descriptor.calls == 1 and effects == [] and census.requests == []

    compose_db.run(go)
    if window is not None:
        # Certify these exact callbacks, after proving assembly executed neither body nor model.
        client = fixture_client()
        raw = client.spec.model_dump(mode="json")
        raw.update(tools={"modules": []}, capabilities={"alpha": {}}, policy={"approvals": {}})
        client = replace(client, spec=AgentSpec.model_validate(raw))
        monkeypatch.setattr(composition, "CATALOG", catalog)
        with composition.assembled(client, compose_db.schema) as made:
            assert effects == [] and made.census.requests == []
            assert registered_fixtures(made) == (fixture,)
            proof = lost_response(made, compose_db.schema, fixture)
        assert proof.effects == 1 and proof.calls == ("send", "send") and proof.status == "succeeded"
        assert effects == [source, source]
