"""03.25: refund certification stays outside the faithfully copied client."""
from pathlib import Path

import pytest


def test_complete_copied_refund_client_passes_unchanged_scan(tmp_path):
    from test_cli_test import _copy_release_client
    from agentogami.hosts.client import load_client
    from agentogami.testing.conformance.test_composition import test_conformance_client_code_passes_the_scan
    from agentogami.testing.reference.harness import CLIENT_ROOT

    selected = _copy_release_client(CLIENT_ROOT, tmp_path / "refund-client")
    assert {path.relative_to(selected): path.read_bytes() for path in selected.rglob("*.py")} == {
        path.relative_to(CLIENT_ROOT): path.read_bytes() for path in CLIENT_ROOT.rglob("*.py")}
    test_conformance_client_code_passes_the_scan(load_client(selected, "dev"))


@pytest.mark.postgres
def test_refund_registered_once_uses_public_callback_and_original_service_seam(pg_schema):
    from agentogami.hosts.client import load_client
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import lost_response, registered_fixtures
    from agentogami.testing.reference.act import act_client
    from agentogami.testing.reference.harness import CLIENT_ROOT, ENV

    migrate(pg_schema)
    with assembled(act_client(load_client(CLIENT_ROOT, ENV)), pg_schema) as composition:
        from agentogami.testing.reference import refund_tools
        from agentogami.testing.reference.client import refunds
        from agentogami.testing.reference.client.orders import ORDER_DESK

        assert Path(refund_tools.__file__).resolve().parent == CLIENT_ROOT.resolve().parent
        assert sum(binding.name == "refund_order" for binding in composition.bindings) == 1
        [fixture] = registered_fixtures(composition)
        assert fixture.spec is refunds.refund_order.spec and fixture.callback is refunds.refund_order.fn
        original_desk = ORDER_DESK.get()
        proof = lost_response(composition, pg_schema, fixture)
        assert ORDER_DESK.get() is original_desk
    assert proof.calls == ("send",) and proof.effects == 1 and proof.status == "unknown"


def test_refund_fixture_service_binding_delegates_reads_and_restores_context():
    from agentogami.testing.fakes import FakeConnector
    from agentogami.testing.reference.client.orders import ORDER_DESK
    from agentogami.testing.reference.refund_tools import bind

    reads = []

    class Desk:
        def lookup(self, action):
            reads.append(action)

    original = Desk()
    token = ORDER_DESK.set(original)
    try:
        with pytest.raises(RuntimeError, match="leave bound desk"):
            with bind(FakeConnector("WRITE_UNSAFE")):
                ORDER_DESK.get().lookup("original-read")
                raise RuntimeError("leave bound desk")
        assert ORDER_DESK.get() is original and reads == ["original-read"]
    finally:
        ORDER_DESK.reset(token)


@pytest.mark.postgres
@pytest.mark.parametrize("failure", ["formatter_raises", "artifact_store_down_at_spill", "omitted_result", "known_failure"])
def test_refund_presentation_variants_keep_faults_and_honest_certification(pg_schema, monkeypatch, failure):
    from unittest.mock import patch
    from agentogami.hosts.client import load_client
    from agentogami.testing.conformance import presentation
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import lost_response, registered_fixtures
    from agentogami.testing.red_board import reference_kernel
    from agentogami.testing.reference import refund_tools
    from agentogami.testing.reference.act import act_client
    from agentogami.testing.reference.harness import CLIENT_ROOT, ENV

    variants = []

    class CaptureVariant:
        def object(self, target, attribute, value):
            if target is refund_tools and attribute == "refund_order":
                variants.append(value)
            return patch.object(target, attribute, value)

    monkeypatch.setattr(presentation, "patch", CaptureVariant())
    # Run the original fault/receipt/replay assertions, then inspect the exact
    # callback actually registered by that controlled variant.
    presentation.check_presentation_failure(reference_kernel(pg_schema, profile="act"), failure)
    if failure not in {"formatter_raises", "known_failure"}:
        return
    [binding] = variants
    monkeypatch.setattr(refund_tools, "refund_order", binding)
    migrate(pg_schema)
    with assembled(act_client(load_client(CLIENT_ROOT, ENV)), pg_schema) as composition:
        [fixture] = registered_fixtures(composition)
        assert fixture.callback is binding.fn and fixture.spec == binding.spec
        if failure == "known_failure":
            with pytest.raises(AssertionError, match="registered tool did not exercise declared F3 recovery"):
                lost_response(composition, pg_schema, fixture)
        else:
            proof = lost_response(composition, pg_schema, fixture)
            assert proof.calls == ("send",) and proof.effects == 1 and proof.status == "unknown"
