"""03.30 trusted human origin and grant decisions through the authenticated host."""
import hashlib
from types import SimpleNamespace

import httpx
import pytest

from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.state import SqlUnitOfWorkFactory
from test_session_grants import grant_rig
import ask_probe_tools

pytestmark = pytest.mark.postgres


def test_session_grant_host_assigns_origin_and_decides_atomically(runtime_db, monkeypatch):
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import Authenticator
    rig, _ = grant_rig(runtime_db, monkeypatch)

    def forbidden_artifact(*args, **kwargs):
        pytest.fail("session grant host invoked the artifact store")

    async def check(engine):
        user = rig.principal()
        reviewer = user.model_copy(update={"subject_id": "reviewer"})
        tokens = {"user": "session-grant-user-0123456789", "reviewer": "session-grant-reviewer-0123456789"}
        auth = Authenticator([(hashlib.sha256(tokens[name].encode()).digest(), principal)
                              for name, principal in [("user", user), ("reviewer", reviewer)]], identities=[
            CurrentIdentity(user, frozenset()), CurrentIdentity(reviewer, frozenset({"supervisor"})),
        ])
        async with httpx.AsyncClient(transport=rig.census) as model:
            runtime = await rig.wired(engine, model)
            # The one app also constructs credential/attachment routes. Grant
            # decisions disable credentials and must never use the artifact store.
            kernel = SimpleNamespace(client=SimpleNamespace(deploy=SimpleNamespace(credentials=None)),
                host=SimpleNamespace(units=SqlUnitOfWorkFactory(engine),
                artifacts=SimpleNamespace(put=forbidden_artifact, open=forbidden_artifact,
                                          collect_unreferenced=forbidden_artifact),
                settings=SimpleNamespace(client_id=rig.client_id, max_body_bytes=1_000_000)), clock=rig.clock,
                root_scope=SimpleNamespace(tools=[ask_probe_tools.write.spec]), runtime=runtime,
                _spec_routes=None, _brain_services=None)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(kernel, auth)),
                                         base_url="http://test") as client:
                headers = {name: {"Authorization": "Bearer " + token} for name, token in tokens.items()}
                path = f"/api/sessions/{rig.session_id}/runs"
                body = {"input": "hello", "request_key": "human-host-key"}
                assert (await client.post(path, json=body)).status_code == 401
                assert (await client.post(path, json={**body, "origin": "authenticated_human"},
                                          headers=headers["user"])).status_code == 422
                started = await client.post(path, json=body, headers=headers["user"])
                assert started.status_code == 202, started.text
                run_id = started.json()["run_id"]
                from sqlalchemy import select
                from agentogami.kernel.state import tables
                async with engine.connect() as conn:
                    event = (await conn.execute(select(tables.outbox_events.c.payload).where(
                        tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == "run.admitted"
                    ))).scalar_one()
                assert event["origin"] == "authenticated_human"
                [lease] = await runtime.claim("host-grant-worker", 1)
                await runtime.execute(lease)
                pending = await client.get("/api/approvals", headers=headers["reviewer"])
                [approval] = pending.json()
                url = "/api/approvals/" + approval["approval_id"]
                decision = {"decision": "approve_for_session", "revision": approval["revision"]}
                assert (await client.post(url, json=decision, headers=headers["reviewer"])).status_code == 200
                assert (await client.post(url, json=decision, headers=headers["reviewer"])).status_code == 409
                [lease] = await runtime.claim("host-grant-worker", 1)
                await runtime.execute(lease)
                return run_id
    run_id = runtime_db.run(check)
    assert rig.result(run_id).status.value == "completed" and len(rig.probe.looked) == 2
    [grant] = runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id})
    assert grant["granted_by"] == "reviewer"
