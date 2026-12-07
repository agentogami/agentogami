"""03.25/03.27: captured callback certification refuses stale binding metadata."""

import pytest

from agentogami.kernel.compose import spec_hash
from agentogami.testing.conformance import migrations
from agentogami.testing.conformance.migrations import _captured_refund_fixture
from agentogami.testing.reference.act import act_client
from agentogami.testing.reference.harness import CLIENT_ROOT, ENV
from agentogami.hosts.client import load_client
from agentogami.testing.reference import refund_tools
from agentogami.testing.reference.client import refunds


@pytest.mark.parametrize("replacement", ["spec", "callback"])
def test_captured_refund_fixture_refuses_replaced_binding(monkeypatch, replacement):
    original = refunds.refund_order

    async def foreign_callback(action, context):
        raise AssertionError("a foreign callback must never be certified")

    changed = original.model_copy(update={
        "spec": original.spec.model_copy() if replacement == "spec" else original.spec,
        "fn": foreign_callback if replacement == "callback" else original.fn,
    })
    assert changed.spec == original.spec  # even an equal-looking replacement is not the checked object
    monkeypatch.setattr(refunds, "refund_order", changed)
    with pytest.raises(ValueError, match="reviewed fixture"):
        with _captured_refund_fixture():
            pytest.fail("a stale binding acquired fixture metadata")
    assert refunds.refund_order is changed
    assert changed.fixtures == ()


def test_captured_refund_fixture_restores_exact_binding_after_exception():
    original, reviewed = refunds.refund_order, refund_tools.refund_order
    assert original.fixtures == ()
    with pytest.raises(RuntimeError, match="captured context exit"):
        with _captured_refund_fixture():
            bound = refunds.refund_order
            assert bound is not original
            assert bound.spec is original.spec is reviewed.spec
            assert bound.fn is original.fn is reviewed.fn
            assert bound.fixtures is reviewed.fixtures
            [fixture] = bound.fixtures
            assert fixture.spec is bound.spec and fixture.callback is bound.fn
            raise RuntimeError("captured context exit")
    assert refunds.refund_order is original
    assert original.fixtures == ()


@pytest.mark.parametrize("replacement", ["snapshot-client", "run-client", "hash", "duplicate"])
def test_captured_host_spec_refuses_wrong_authority(replacement):
    data = migrations._fixture(stamped=True)
    [run] = next(entry["rows"] for entry in data["tables"] if entry["table"] == "runs")
    snapshots = next(entry["rows"] for entry in data["tables"] if entry["table"] == "spec_snapshots")
    [snapshot] = snapshots
    if replacement == "snapshot-client":
        snapshot["client_id"] = "another-client"
    elif replacement == "run-client":
        run["client_id"] = "another-client"
    elif replacement == "hash":
        snapshot["spec"]["name"] = "different-authority"
    else:
        snapshots.append(dict(snapshot))
    with pytest.raises(ValueError, match="captured spec authority"):
        migrations._captured_spec(data)


def test_captured_host_keeps_original_spec_and_current_deployment(pg_schema):
    data = migrations._fixture(stamped=True)
    captured = migrations._captured_spec(data)
    current = act_client(load_client(CLIENT_ROOT, ENV))
    driver = migrations.ReleaseKernel(pg_schema, captured_spec=captured)
    try:
        actual = driver._reference_client()
        [run] = next(entry["rows"] for entry in data["tables"] if entry["table"] == "runs")
        assert actual.spec is captured
        assert spec_hash(actual.spec) == run["spec_hash"]
        assert actual.spec.tools.modules == (
            "agentogami.testing.reference.client.refunds", "agentogami.testing.reference.client.orders")
        assert actual.spec != current.spec
        assert actual.deploy == current.deploy
        assert actual.deploy.identity == current.deploy.identity
        assert (actual.root, actual.env) == (current.root, current.env)
    finally:
        driver.close()
