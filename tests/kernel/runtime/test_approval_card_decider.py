"""Only the person who started a build, or an administrator, decides its card; a peer still reads it."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from runtime_harness import RuntimeDb
from sqlalchemy import update
from test_approval_decisions import auth_for, headers, kernel_for
from test_runtime_ask import LOOK, asking_rig

from agentogami.hosts.api import create_app
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.policy.decisions import ApprovalDecisions, DecisionRefused
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables

pytestmark = pytest.mark.postgres


def _shared_rig(runtime_db: RuntimeDb) -> tuple[Any, dict]:
    """A card u1 started that any `supervisor` or `requester` may decide by role (the build card's rule)."""
    rig = asking_rig(runtime_db)
    run_id = rig.execute().lease.run_id
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    assert approval["requested_by"] == "u1"
    rules = {**approval["reviewers"], "roles": ["supervisor", "requester"], "not_requester": False}
    runtime_db.execute(update(tables.approvals).where(tables.approvals.c.approval_id == approval["approval_id"])
                       .values(reviewers=rules))
    return rig, approval


@pytest.mark.parametrize("who", ["requester", "admin", "peer", "peer_unrestricted"])
def test_only_requester_or_admin_decides(runtime_db: RuntimeDb, who: str) -> None:
    rig, approval = _shared_rig(runtime_db)

    async def check(engine: Any) -> None:
        auth = await auth_for(rig)

        class Authority:
            async def current(self, client_id: str, tenant_id: str, subject_id: str):
                if subject_id == "admin":
                    peer = (await auth.current(client_id, tenant_id, "reviewer")).principal
                    return CurrentIdentity(peer.model_copy(update={
                        "subject_id": "admin", "scopes": peer.scopes | {"operator"}}), frozenset({"supervisor"}))
                return await auth.current(client_id, tenant_id, subject_id)

        async def callback(run: str, scope: Any) -> None:
            return None

        restricted = frozenset() if who == "peer_unrestricted" else frozenset({LOOK})
        service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), Authority(),
                                    tools=kernel_for(rig, engine).root_scope.tools, clock=rig.clock,
                                    approvals_decided=callback, requester_decides=restricted)
        user = {"requester": "u1", "admin": "admin"}.get(who, "reviewer")
        actor = (await Authority().current(rig.client_id, "t1", user)).principal
        # Everyone with the role can read the card, the peer included.
        assert [a["approval_id"] for a in (await service.list_pending(actor))[0]] == [approval["approval_id"]]
        if who == "peer":
            with pytest.raises(DecisionRefused, match=r"reviewer .*may read it but not approve or deny it"):
                await service.decide(approval["approval_id"], actor, "deny", 0)
            assert len((await service.list_pending(actor))[0]) == 1   # untouched, still pending
        else:
            decided = await service.decide(approval["approval_id"], actor, "approve", 0)
            assert decided.status.value == "approved" and decided.decided_by == actor.subject_id

    runtime_db.run(check)
    [after] = runtime_db.rows("approvals", "approval_id = :a", {"a": approval["approval_id"]})
    assert after["status"] == ("pending" if who == "peer" else "approved")


def test_build_card_route_refuses_a_peer_by_name_and_still_lists_it(
        runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch) -> None:
    """The wiring: the host's one approval service restricts brain.build_agent; the route answers 403 with the name."""
    from agentogami.hosts.approval_routes import approval_service
    rig, approval = _shared_rig(runtime_db)
    monkeypatch.setattr("agentogami.hosts.approval_routes.BUILD_TOOL", LOOK)   # the rig's tool stands in for the build

    async def check(engine: Any) -> None:
        auth = await auth_for(rig)
        kernel = kernel_for(rig, engine)
        assert approval_service(kernel, auth).requester_decides == frozenset({LOOK})
        app = create_app(kernel, auth)
        url = f"/api/approvals/{approval['approval_id']}"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            listing = await client.get("/api/approvals?status=pending", headers=headers())
            assert [a["approval_id"] for a in listing.json()] == [approval["approval_id"]]
            refused = await client.post(url, headers=headers(), json={"decision": "deny", "revision": 0})
            assert refused.status_code == 403 and "reviewer" in refused.json()["detail"]
            ok = await client.post(url, headers=headers("u1"), json={"decision": "approve", "revision": 0})
            assert ok.status_code == 200 and ok.json()["decided_by"] == "u1"

    runtime_db.run(check)


def test_the_real_build_tool_is_the_restricted_one() -> None:
    from agentogami.hosts.build_approval import BUILD_TOOL
    assert BUILD_TOOL == "brain.build_agent"


def test_the_route_names_the_same_build_tool_as_build_approval():
    """approval_routes keeps its own brain-free copy of the build tool's name (05.49); the two never drift."""
    from agentogami.hosts import approval_routes, build_approval
    assert approval_routes.BUILD_TOOL == build_approval.BUILD_TOOL
