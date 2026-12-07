"""D157: only the main model's real exhaustion can authorize task continuation."""
import pytest
from gateway_harness import WIRES, gateway, run_deps
from agentogami.contracts import LimitReached, LimitReason
from agentogami.kernel.gateway.context_limit import ContextExhausted
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Error, Text


@pytest.mark.postgres
@pytest.mark.parametrize("role", ["main", "summary"])
@pytest.mark.parametrize("source", ["fit", "provider"])
def test_task_context_discriminator_requires_main_role(gateway_db, role, source):
    run = gateway_db.seed_run()
    async def go(engine):
        gw = gateway(WIRES[0], [Error(413, "too large")] if source == "provider" else [Text("never")],
            SqlUnitOfWorkFactory(engine), provider_changes={"census-model": {"window": 20_000}})
        gw.model.role = role
        with pytest.raises(LimitReached) as caught:
            await gw.agent.run("x" * 60_000 if source == "fit" else "hello", deps=run_deps(run))
        assert caught.value.reason is LimitReason.CONTEXT
        assert isinstance(caught.value, ContextExhausted) is (role == "main")
        assert len(gw.transport.requests) == int(source == "provider")
    gateway_db.run(go)
