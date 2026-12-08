"""03.04: authenticated reviewer decisions on durable asks, through the one ASGI host."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from runtime_harness import RuntimeDb, wait_until_one_waits_on_a_lock
from test_runtime_ask import asking_rig
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agentogami.adapters.secrets import EnvSecretResolver, variable_for
from agentogami.contracts import PolicySpec, SecretRef, Scope, StateUnavailable
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import Authenticator
from agentogami.kernel.compose import TokenSpec
from agentogami.kernel.compose.tools import collect_bindings
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables

pytestmark = pytest.mark.postgres


async def auth_for(rig: Any, *, omit: str = "", reviewer_staff: bool = False) -> Authenticator:
    records = [("u1", "t1", ("requester",)), ("reviewer", "t1", ("supervisor",)),
               ("impostor", "t1", ("reader",)), ("reviewer", "t2", ("supervisor",))]
    tokens, values = [], {}
    for user, tenant, roles in records:
        if user == omit:
            continue
        ref = SecretRef(secret=f"test/{tenant}/{user}")
        values[variable_for(ref)] = f"test-bearer-{tenant}-{user}-abcdef0123456789"
        tokens.append(TokenSpec(token=ref, account=tenant, user=user, scopes=("tools.read",), roles=roles,
                                client_staff=reviewer_staff and user == "reviewer" and tenant == "t1"))
    policy = PolicySpec.model_validate({"roles": {
        "requester": ["tools.read"], "supervisor": ["tools.read"], "reader": ["tools.read"],
    }})
    return await Authenticator.resolve(tokens, secrets=EnvSecretResolver(values), client_id=rig.client_id, policy=policy)


def headers(user: str = "reviewer", tenant: str = "t1") -> dict[str, str]:
    return {"Authorization": f"Bearer test-bearer-{tenant}-{user}-abcdef0123456789"}


def kernel_for(rig: Any, engine: Any) -> Any:
    def forbidden_artifact(*args, **kwargs):
        pytest.fail("approval decisions invoked the artifact store")

    # The one app also constructs credential/attachment routes. Approval
    # decisions disable credentials and must never use the artifact store.
    return SimpleNamespace(client=SimpleNamespace(deploy=SimpleNamespace(credentials=None)),
                           host=SimpleNamespace(units=SqlUnitOfWorkFactory(engine),
                           artifacts=SimpleNamespace(put=forbidden_artifact, open=forbidden_artifact,
                                                     collect_unreferenced=forbidden_artifact),
                           settings=SimpleNamespace(client_id=rig.client_id, max_body_bytes=1_000_000)), clock=rig.clock,
                           root_scope=SimpleNamespace(tools=tuple(b.spec for b in collect_bindings(rig.agent.tools.modules))),
                           runtime=SimpleNamespace(), _spec_routes=None, _brain_services=None)


def test_decide_checks_authority_pending_revision_expiry(runtime_db: RuntimeDb) -> None:
    rig = asking_rig(runtime_db)
    outcome = rig.execute()
    assert outcome.error is None
    run_id = outcome.lease.run_id
    [before] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    operations = runtime_db.rows("operations", "run_id = :r", {"r": run_id})

    async def check(engine: Any) -> None:
        auth = await auth_for(rig)
        assert (await auth.current(rig.client_id, "t1", "reviewer")).principal.scopes == (await auth.current(rig.client_id, "t1", "impostor")).principal.scopes
        app = create_app(kernel_for(rig, engine), auth)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            url = f"/api/approvals/{before['approval_id']}"
            listing = await client.get("/api/approvals?status=pending", headers=headers())
            assert listing.status_code == 200
            assert [a["approval_id"] for a in listing.json()] == [before["approval_id"]]
            assert listing.json()[0]["args"] == {"key": "0"}
            for user, tenant in [("impostor", "t1"), ("reviewer", "t2")]:
                assert (await client.get("/api/approvals?status=pending", headers=headers(user, tenant))).json() == []
                assert (await client.post(url, headers=headers(user, tenant), json={"decision": "approve", "revision": 0})).status_code == 404
            for extra in ("args", "override_args", "history", "roles", "subject_id"):
                assert (await client.post(url, headers=headers(), json={"decision": "approve", "revision": 0, extra: {}})).status_code == 422
            for body in ({"decision": "approve", "revision": 9}, {"decision": "approve_for_session", "revision": 0}):
                assert (await client.post(url, headers=headers(), json=body)).status_code == 409
            reply = await client.post(url, headers=headers(), json={"decision": "approve", "revision": 0})
            assert reply.status_code == 200
            assert reply.json()["status"] == "approved" and reply.json()["revision"] == 1
            for decision in ("approve", "deny"):
                assert (await client.post(url, headers=headers(), json={"decision": decision, "revision": 0})).status_code == 409
            assert (await client.post(url, headers=headers(), json={"decision": "deny", "revision": 1})).status_code == 409
            assert (await client.get("/api/approvals?status=pending", headers=headers())).json() == []

    runtime_db.run(check)
    [after] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    assert after["status"] == "approved" and after["revision"] == 1 and after["decided_by"] == "reviewer"
    assert after["digest"] == before["digest"]
    assert runtime_db.rows("operations", "run_id = :r", {"r": run_id}) == operations
    assert len([e for e in rig.events(run_id) if e["type"] == "approval.decided"]) == 1
    assert rig.probe.looked == [] and len(rig.census.requests) == 1
    assert runtime_db.run_row(run_id)["status"] == "waiting_approval"  # default callback explicitly refuses until 03.05


@pytest.mark.parametrize("case", ["expired", "requester_missing", "reviewer_missing", "lookup_error",
                                  "lost_required_scope", "unrelated_scope_removed", "tool_missing", "tool_version",
                                  "not_requester", "multiple_votes", "no_progress", "other_client"])
def test_decision_uses_current_exact_authority(runtime_db: RuntimeDb, case: str) -> None:
    rig = asking_rig(runtime_db)
    rig.scopes = frozenset({"tools.read", "unrelated.scope"})
    outcome = rig.execute()
    assert outcome.error is None
    run_id = outcome.lease.run_id
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    if case == "expired":
        rig.clock.now = approval["expires_at"]
    if case in {"not_requester", "multiple_votes", "no_progress"}:
        rules = dict(approval["reviewers"])
        if case == "not_requester":
            rules.update(roles=["requester"], not_requester=True)
        elif case == "multiple_votes":
            rules["count"] = 2
        else:
            # The real no-progress rule (test_runtime_ask: roles [], count 1, subject_id, not_requester False): the asking rig's
            # role rule now carries not_requester (fc68635c), which an exact-person rule never has.
            rules.update(roles=[], subject_id="u1", not_requester=False)
            runtime_db.execute(update(tables.operations).where(tables.operations.c.op_id == approval["op_id"]).values(reason="no_progress"))
        runtime_db.execute(update(tables.approvals).where(tables.approvals.c.approval_id == approval["approval_id"]).values(reviewers=rules))
    before = runtime_db.snapshot()

    async def check(engine: Any) -> None:
        from agentogami.kernel.policy.authority import CurrentIdentity
        from agentogami.kernel.policy.decisions import ApprovalDecisions, DecisionConflict
        from agentogami.contracts import NotFound

        auth = await auth_for(rig)
        tools = kernel_for(rig, engine).root_scope.tools
        if case == "tool_missing":
            tools = ()
        elif case == "tool_version":
            tools = tuple(tool.model_copy(update={"version": "changed"}) for tool in tools)
        class Authority:
            async def current(self, client_id: str, tenant_id: str, subject_id: str):
                if case == "lookup_error":
                    raise RuntimeError("authority unavailable")
                if (case == "requester_missing" and subject_id == "u1") or (case == "reviewer_missing" and subject_id == "reviewer"):
                    return None
                current = await auth.current(client_id, tenant_id, subject_id)
                if current and case == "lost_required_scope" and subject_id == "u1":
                    return CurrentIdentity(current.principal.model_copy(update={"scopes": frozenset()}), current.roles)
                return current
        called = []
        async def callback(run: str, scope: Scope):
            called.append(run)
        service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), Authority(), tools=tools,
                                    clock=rig.clock, approvals_decided=callback)
        actor = (await auth.current(rig.client_id, "t1", "u1" if case == "not_requester" else "reviewer")).principal
        if case == "other_client":
            actor = actor.model_copy(update={"client_id": "alien"})
        if case == "unrelated_scope_removed":
            assert (await service.decide(approval["approval_id"], actor, "approve", 0)).status.value == "approved"
            assert called == [run_id]
            return
        assert (await service.list_pending(actor))[0] == []
        with pytest.raises(DecisionConflict if case == "expired" else NotFound):
            await service.decide(approval["approval_id"], actor, "approve", 0)
        assert called == []
        if case == "no_progress":
            requester = (await auth.current(rig.client_id, "t1", "u1")).principal
            assert len((await service.list_pending(requester))[0]) == 1
            assert (await service.decide(approval["approval_id"], requester, "approve", 0)).decided_by == "u1"

    runtime_db.run(check)
    if case not in {"unrelated_scope_removed", "no_progress"}:
        assert runtime_db.snapshot() == before
    assert rig.probe.looked == []


@pytest.mark.parametrize("same_row", [False, True])
def test_decision_concurrency_notifies_last_pending_once_after_commit(runtime_db: RuntimeDb, same_row: bool) -> None:
    rig = asking_rig(runtime_db, calls=1 if same_row else 2)
    run_id = rig.execute().lease.run_id
    approvals = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    notifications = []

    async def check(engine: Any) -> None:
        from agentogami.kernel.policy.decisions import ApprovalDecisions, DecisionConflict
        auth = await auth_for(rig)
        entered = asyncio.Event()
        tag = runtime_db.new_id("decision-contender")
        first = True
        class Authority:
            async def current(self, client_id, tenant_id, subject_id):
                nonlocal first
                if first:
                    first = False
                    entered.set()  # First decision has acquired the run row.
                    await second_started.wait()
                    await wait_until_one_waits_on_a_lock(engine, tag)
                return await auth.current(client_id, tenant_id, subject_id)
        async def callback(run: str, scope: Scope):
            async with engine.connect() as connection:
                rows = (await connection.execute(select(tables.approvals).where(tables.approvals.c.run_id == run))).mappings().all()
                events = (await connection.execute(select(tables.outbox_events).where(tables.outbox_events.c.run_id == run, tables.outbox_events.c.type == "approval.decided"))).all()
            assert all(row["status"] != "pending" for row in rows)
            assert len(events) == len(approvals)
            notifications.append((run, scope))
            raise RuntimeError("notification failed after visible COMMIT")
        service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), Authority(), tools=kernel_for(rig, engine).root_scope.tools,
                                    clock=rig.clock, approvals_decided=callback)
        actor = (await auth.current(rig.client_id, "t1", "reviewer")).principal
        second_started = asyncio.Event()
        async def second():
            await entered.wait()
            second_started.set()
            contender_engine = runtime_db.engine(tag)
            contender = ApprovalDecisions(SqlUnitOfWorkFactory(contender_engine), auth,
                tools=kernel_for(rig, engine).root_scope.tools, clock=rig.clock, approvals_decided=callback)
            try:
                return await contender.decide(approvals[-1]["approval_id"], actor, "deny", 0)
            finally:
                await contender_engine.dispose()
        results = await asyncio.wait_for(asyncio.gather(
            service.decide(approvals[0]["approval_id"], actor, "approve", 0), second(), return_exceptions=True), 20)
        if same_row:
            assert sum(isinstance(result, DecisionConflict) for result in results) == 1
        else:
            assert all(not isinstance(result, BaseException) for result in results)
            assert {result.status.value for result in results} == {"approved", "denied"}
    runtime_db.run(check)
    assert notifications == [(run_id, Scope(client_id=rig.client_id, tenant_id="t1"))]
    assert len([e for e in rig.events(run_id) if e["type"] == "approval.decided"]) == len(approvals)
    assert all(row["revision"] == 1 for row in runtime_db.rows("approvals", "run_id = :r", {"r": run_id}))
    assert rig.probe.looked == []


@pytest.mark.parametrize("point", ["outbox", "commit_ack"])
def test_decision_transaction_failure_never_guesses_resume(runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, point: str) -> None:
    rig = asking_rig(runtime_db)
    run_id = rig.execute().lease.run_id
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    before = runtime_db.snapshot()
    notified = []

    async def check(engine: Any) -> None:
        from agentogami.kernel.policy import decisions
        auth = await auth_for(rig)
        real_emit = decisions.emit
        real_commit = AsyncSession.commit
        async def fail_before_commit():
            raise RuntimeError("outbox transaction failure")
        def outbox_failure(uow, draft):
            real_emit(uow, draft)
            uow.before_commit(fail_before_commit)  # after the real outbox insert, before COMMIT
        async def ack_failure(session):
            await real_commit(session)
            raise OSError("lost COMMIT acknowledgment")
        async def callback(run, scope):
            notified.append(run)
        service = decisions.ApprovalDecisions(SqlUnitOfWorkFactory(engine), auth, tools=kernel_for(rig, engine).root_scope.tools,
                                             clock=rig.clock, approvals_decided=callback)
        if point == "outbox":
            monkeypatch.setattr(decisions, "emit", outbox_failure)
        else:
            monkeypatch.setattr(AsyncSession, "commit", ack_failure)
        actor = (await auth.current(rig.client_id, "t1", "reviewer")).principal
        with pytest.raises(RuntimeError if point == "outbox" else StateUnavailable) as error:
            await service.decide(approval["approval_id"], actor, "approve", 0)
        if point == "commit_ack":
            assert error.value.commit_unknown is True
        monkeypatch.undo()
    runtime_db.run(check)
    assert notified == []
    if point == "outbox":
        assert runtime_db.snapshot() == before
    else:
        [after] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
        assert after["status"] == "approved" and after["revision"] == 1
        assert len([e for e in rig.events(run_id) if e["type"] == "approval.decided"]) == 1
    assert rig.probe.looked == []


def test_reviewer_changes_note_is_durable_and_invalid_text_refused(runtime_db: RuntimeDb) -> None:
    rig = asking_rig(runtime_db)
    run_id = rig.execute().lease.run_id
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    before = runtime_db.snapshot()
    async def check(engine: Any) -> None:
        app = create_app(kernel_for(rig, engine), await auth_for(rig))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            url = f"/api/approvals/{approval['approval_id']}"
            assert (await client.post(url, content=b"bad JSON")).status_code == 401
            for query in ("status=approved", "limit=101", "limit=0", "offset=-1"):
                assert (await client.get("/api/approvals?" + query, headers=headers())).status_code == 422
            for note in ("x" * 501, "\x00", "\ud800"):
                import json
                response = await client.post(url, headers={**headers(), "Content-Type": "application/json"},
                    content=json.dumps({"decision": "request_changes", "revision": 0, "note": note}))
                assert response.status_code == 422
            assert (await client.post("/api/approvals/%00", headers=headers(), json={"decision": "approve", "revision": 0})).status_code == 422
    runtime_db.run(check)
    assert runtime_db.snapshot() == before
    async def decide(engine: Any) -> None:
        app = create_app(kernel_for(rig, engine), await auth_for(rig))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/approvals/{approval['approval_id']}", headers=headers(),
                                        json={"decision": "request_changes", "revision": 0, "note": "Use the reviewed destination."})
            assert response.status_code == 200 and response.json()["status"] == "superseded"
    runtime_db.run(decide)
    [after] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    assert after["note"] == "Use the reviewed destination." and after["status_reason"] == "request_changes"
    assert rig.probe.looked == []


@pytest.mark.parametrize("effect", ["execute", "write_unsafe", "unknown", "write_idempotent", "write_reconcilable"])
def test_session_approval_never_silently_becomes_approve_once(runtime_db: RuntimeDb, effect: str) -> None:
    rig = asking_rig(runtime_db)
    run_id = rig.execute().lease.run_id
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    runtime_db.execute(update(tables.operations).where(tables.operations.c.op_id == approval["op_id"]).values(effect=effect, resource_key="test:resource"))
    before = runtime_db.snapshot()
    if effect == "execute":
        # EXECUTE approvals are hidden from nonstaff before grant eligibility.
        async def nonstaff(engine: Any) -> None:
            app = create_app(kernel_for(rig, engine), await auth_for(rig))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                hidden = await client.post(f"/api/approvals/{approval['approval_id']}", headers=headers(),
                                           json={"decision": "approve_for_session", "revision": 0})
                assert hidden.status_code == 404
        runtime_db.run(nonstaff)
        assert runtime_db.snapshot() == before
        assert rig.probe.looked == []
    async def check(engine: Any) -> None:
        app = create_app(kernel_for(rig, engine), await auth_for(rig, reviewer_staff=effect == "execute"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            result = await client.post(f"/api/approvals/{approval['approval_id']}", headers=headers(),
                                      json={"decision": "approve_for_session", "revision": 0})
            assert result.status_code == 409
    runtime_db.run(check)
    assert runtime_db.snapshot() == before
    assert rig.probe.looked == []


def test_reviewer_pagination_counts_only_eligible_rows_across_fetch_chunks(runtime_db: RuntimeDb) -> None:
    # More than one production fetch chunk, with hidden rows before, between and after visible asks.
    rigs = [asking_rig(runtime_db, calls=count) for count in [8] * 13 + [2]]
    rig = rigs[0]
    for sibling in rigs:
        sibling.client_id = rig.client_id  # Sequential turns keep setup below Postgres's connection limit.
    selections = ((1, 0), (1, 1), (1, 2), (1, 3), (2, 0), (2, 2), (3, 0), (4, 0))

    async def pages(engine: Any) -> list[tuple[Any, Any]]:
        app = create_app(kernel_for(rig, engine), await auth_for(rig))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            result = []
            for limit, offset in selections:
                response = await client.get(f"/api/approvals?status=pending&limit={limit}&offset={offset}", headers=headers())
                assert response.status_code == 200 and len(response.json()) <= limit
                result.append((response.json(), response.headers.get("link")))
            alien = await client.get("/api/approvals?limit=1", headers=headers(tenant="t2"))
            assert alien.json() == [] and "next" not in alien.links
            assert (await client.get("/api/approvals?limit=101", headers=headers())).status_code == 422
            return result

    empty = runtime_db.run(pages)
    assert empty == [([], None)] * len(selections)
    for sibling in rigs:
        assert sibling.execute().error is None
    approvals = sorted(runtime_db.rows("approvals", "client_id = :c", {"c": rig.client_id}), key=lambda row: row["approval_id"])
    assert len(approvals) == 106
    # Ensure expiry remains the primary ordering key and ID breaks equal-expiry ties.
    runtime_db.execute(update(tables.approvals).where(tables.approvals.c.approval_id.in_(
        [row["approval_id"] for row in approvals[50:]])).values(expires_at=approvals[0]["expires_at"] - timedelta(seconds=1)))
    approvals = sorted(runtime_db.rows("approvals", "client_id = :c", {"c": rig.client_id}),
                       key=lambda row: (row["expires_at"], row["approval_id"]))
    runtime_db.execute(update(tables.approvals).where(tables.approvals.c.client_id == rig.client_id).values(
        reviewers={"roles": ["reader"], "count": 1, "not_requester": False, "subject_id": None}))
    before = runtime_db.snapshot()
    assert runtime_db.run(pages) == empty, "hidden pending rows disclosed their count through pagination"
    assert runtime_db.snapshot() == before

    visible = [approvals[index]["approval_id"] for index in (1, 100, 103)]
    hidden = [row["approval_id"] for row in approvals if row["approval_id"] not in visible]
    runtime_db.execute(update(tables.approvals).where(tables.approvals.c.approval_id.in_(visible)).values(
        reviewers={"roles": ["supervisor"], "count": 1, "not_requester": False, "subject_id": None}))
    runtime_db.execute(update(tables.approvals).where(tables.approvals.c.approval_id.in_(hidden)).values(status="superseded"))
    expected = runtime_db.run(pages)
    for (limit, offset), (body, link) in zip(selections, expected):
        assert [row["approval_id"] for row in body] == visible[offset:offset + limit]
        next_offset = offset + limit
        assert link == (f'</api/approvals?status=pending&limit={limit}&offset={next_offset}>; rel="next"'
                        if next_offset < len(visible) else None)
    runtime_db.execute(update(tables.approvals).where(tables.approvals.c.approval_id.in_(hidden)).values(status="pending"))
    before = runtime_db.snapshot()
    assert runtime_db.run(pages) == expected, "hidden rows changed visible contents, offsets or continuation"
    assert runtime_db.snapshot() == before
    assert all(sibling.probe.looked == [] and len(sibling.census.requests) == 1 for sibling in rigs)


def test_a_decision_meeting_a_held_policy_lock_answers_503_retry_and_decides_nothing(runtime_db: RuntimeDb) -> None:
    """Re-look I-3 of reference run 9's hang fix: a session approval's decision unit takes the client's policy lock
    (`current_revision`, bounded by 's 2 s) to issue its grant. Held EXCLUSIVE by a publisher, the wait runs out
    (`LockBusy`): the route answers 503 with a short retry message, never an unhandled 500, and the approval is still
    pending at its revision. Plant: no handler for LockBusy (the guard's last-error 500)."""
    from agentogami.testing.lock_busy import policy_lock_held
    rig = asking_rig(runtime_db)
    run_id = rig.execute().lease.run_id
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})

    async def check(engine: Any) -> None:
        app = create_app(kernel_for(rig, engine), await auth_for(rig))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            async with policy_lock_held(engine, rig.client_id):
                reply = await client.post(f"/api/approvals/{approval['approval_id']}", headers=headers(),
                                          json={"decision": "approve_for_session", "revision": 0})
        assert reply.status_code == 503, (reply.status_code, reply.text)
        assert reply.json()["detail"] == "The workspace is busy; try again shortly.", reply.json()   # F6: no "nothing was changed" claim

    runtime_db.run(check)
    [after] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    assert after["status"] == "pending" and after["revision"] == 0
