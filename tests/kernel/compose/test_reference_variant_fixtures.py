"""03.25: reference declaration variants retain genuine callback certification."""
from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.lost_response import lost_response, registered_fixtures
from agentogami.testing.reference.act import act_client, refund_version
from agentogami.testing.reference import refund_tools as refunds
from agentogami.testing.reference.harness import CLIENT_ROOT, ENV
from agentogami.hosts.client import load_client

import pytest


@pytest.mark.postgres
def test_refund_version_variant_certifies_unchanged_callback_with_exact_version(pg_schema):
    original = refunds.refund_order
    migrate(pg_schema)
    with refund_version("2"):
        assert refunds.refund_order.fn is original.fn
        with assembled(act_client(load_client(CLIENT_ROOT, ENV)), pg_schema) as composition:
            [fixture] = registered_fixtures(composition)
            assert fixture.spec.version == "2" and fixture.spec == refunds.refund_order.spec
            assert fixture.callback is original.fn
            proof = lost_response(composition, pg_schema, fixture)
        assert proof.calls == ("send",) and proof.effects == 1 and proof.status == "unknown"
    assert refunds.refund_order is original


@pytest.mark.parametrize("change", ["effect", "schema"])
def test_refund_version_cannot_repair_preexisting_fixture_authority_drift(monkeypatch, change):
    from pydantic import BaseModel
    from agentogami.contracts import EffectClass
    from agentogami.hosts.requirements import act_requirements
    from agentogami.kernel.compose import validate

    original = refunds.refund_order

    class ChangedQuery(BaseModel):
        order_id: str
        quantity: int

    fields = {"input_model": ChangedQuery} if change == "schema" else {
        "effect": EffectClass.WRITE_IDEMPOTENT, "idempotency_window_s": 60.0}
    monkeypatch.setattr(refunds, "refund_order", original.model_copy(update={
        "spec": original.spec.model_copy(update=fields)}))
    with refund_version("2"):
        client = act_client(load_client(CLIENT_ROOT, ENV))
        report = validate(client.spec, client.deploy, act_requirements=act_requirements())
    assert [(item.rule, item.where) for item in report.refusals] == [
        ("act-requirement", "tools.refund_order.fixtures")]
