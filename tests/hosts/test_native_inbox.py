"""T05.28a: native Inbox is a scoped read of canonical existing state."""
import pytest
import asyncio
import json
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
from sqlalchemy import insert, select, update
from test_api import ALICE, BOB, CAROL, Clock, api_client, api_db, no_network, on_the_host, serving, start
from wiring_harness import edit_yaml, settings_for

from agentogami.kernel.state import tables
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.approval_routes import approval_service
from agentogami.hosts.inbox import read_inbox
from agentogami.hosts.product import ProductServices
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]
QUESTION = {"questions": [{"question": "Which report?", "choices": ["Short", "Detailed"], "multi_select": False}]}


def approval_client(tmp_path):
    root = api_client(tmp_path)
    edit_yaml(root / "agent.yaml", lambda agent: agent.update(profile="act", policy={
        "roles": {"supervisor": ["text.read"]},
        "approvals": {"text.word_count": {"reviewers": {"role": "supervisor"}, "expires_after": "1h"}},
    }))
    def roles(deploy):
        for entry in deploy["identity"]["tokens"]:
            if entry["user"] == "u1":
                entry["roles"] = ["supervisor"]
    edit_yaml(root / "deploy/dev.yaml", roles)
    return root


async def complete(api, who, session, worker):
    response = await start(api, who, session, mode="chat")
    assert response.status_code == 202, response.text
    [lease] = await api.kernel.runtime.claim(worker, 1)
    await api.kernel.runtime.execute(lease)
    return response.json()["run_id"]


def propose_inbox_name(products, actor, workspace, title, key):
    # Reuse test_brain_proposal_title's real governed destination/action pattern;
    # title publication needs no model call and never writes person metadata.
    from brain.build import BrainBuildDestination
    from brain.proposal import BrainProposalDestination
    store = products.owned(actor, workspace)
    destination = BrainProposalDestination(BrainBuildDestination(store, None,
        tenant_id=actor.tenant_id, workspace_id=workspace, principal=actor, budget_ceiling=0.5))
    destination.execute(SimpleNamespace(idempotency_key=key, prepared=SimpleNamespace(
        tool="propose_spec", tool_version="1", resource_key=f"brain:workspace:{workspace}:proposal",
        args={"spec": json.dumps({"v": 1, "toggles": {}, "system_prompt": "Answer briefly.",
            "dials": {"max_cost_usd": 0.5}}), "design_title": title})))
    assert store.proposal_title(workspace) == title


def test_inbox_reads_scoped_to_principal(api_db, tmp_path):
    root = api_client(tmp_path)
    model = CensusTransport("anthropic", [ToolCall("final_result", QUESTION)] * 3)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=model, clock=Clock()) as api:
            mine = await complete(api, ALICE, "inbox-mine", "inbox-mine-worker")
            await complete(api, BOB, "inbox-other-subject", "inbox-bob-worker")
            await complete(api, CAROL, "inbox-other-tenant", "inbox-carol-worker")
            response = await api.client.get("/api/inbox?subject_id=u2&tenant_id=t2", headers=ALICE)
            assert response.status_code == 200, "the principal needs the native Inbox read"
            body = response.json()
            assert body["count"] == 1
            assert body["approvals"] == []
            [question] = body["questions"]
            assert question == {"agent_name": "Agent", "workspace_id": None, "context": {
                "run_id": mine, "session_id": "inbox-mine", "mode": "chat", "output": QUESTION,
                "answerable": True, "continuation_run_id": None}}
            assert (await api.client.get("/api/inbox")).status_code == 401
            assert "inbox-other" not in response.text
    on_the_host(root, scenario())


def test_native_inbox_approvals_reuse_current_eligibility_expiry_and_complete_count(api_db, tmp_path):
    root = approval_client(tmp_path)
    clock = Clock()
    model = CensusTransport("anthropic", [ToolCall("text.word_count", {"text": "private words"})] * 2)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=model, clock=clock) as api:
            mine = await complete(api, ALICE, "inbox-approval", "inbox-approval-worker")
            await complete(api, CAROL, "inbox-foreign-approval", "inbox-foreign-approval-worker")
            # Real dispatch created the canonical rows. More stored approvals
            # exercise the existing 100-row page boundary without extra models.
            async with api.host.engine.begin() as connection:
                operation = dict((await connection.execute(select(tables.operations).where(
                    tables.operations.c.run_id == mine))).mappings().one())
                approval = dict((await connection.execute(select(tables.approvals).where(
                    tables.approvals.c.run_id == mine))).mappings().one())
                for n in range(100):
                    op_id, approval_id = f"inbox-page-op-{n}", f"inbox-page-approval-{n}"
                    await connection.execute(insert(tables.operations).values(**{**operation, "op_id": op_id,
                        "tool_call_id": f"inbox-page-call-{n}"}))
                    await connection.execute(insert(tables.approvals).values(**{**approval,
                        "op_id": op_id, "approval_id": approval_id}))
            response = await api.client.get("/api/inbox", headers=ALICE)
            assert response.status_code == 200, "Inbox must reuse the actual paged reviewer list"
            body = response.json()
            assert body["count"] == len(body["approvals"]) == 101
            assert {row["approval"]["run_id"] for row in body["approvals"]} == {mine}
            assert all(row["agent_name"] == "Agent" and row["workspace_id"] is None for row in body["approvals"])
            assert all("allow_for_session" in row["approval"] for row in body["approvals"])
            assert (await api.client.get("/api/inbox", headers=BOB)).json()["count"] == 0
            assert (await api.client.get("/api/inbox", headers=CAROL)).json()["count"] == 1
            clock.now = approval["expires_at"]
            assert (await api.client.get("/api/inbox", headers=ALICE)).json()["count"] == 0
            refused = await api.client.post(f"/api/approvals/{approval['approval_id']}", headers=ALICE,
                json={"decision": "approve", "revision": approval["revision"]})
            assert refused.status_code == 409
    on_the_host(root, scenario())


def test_native_inbox_latest_ordinary_question_disappears_on_lost_reply_admission(api_db, tmp_path):
    root = api_client(tmp_path)
    model = CensusTransport("anthropic", [ToolCall("final_result", QUESTION), Text("Report saved.")])

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=model, clock=Clock()) as api:
            source = await complete(api, ALICE, "inbox-lost-reply", "inbox-question-worker")
            listing = await api.client.get("/api/inbox", headers=ALICE)
            assert listing.status_code == 200, "the Inbox must read the latest ordinary question"
            assert listing.json()["questions"][0]["context"]["run_id"] == source
            admitted = await api.client.post("/api/sessions/inbox-lost-reply/runs", headers=ALICE, json={
                "input": "Short", "mode": "chat", "request_key": f"question:{source}"})
            assert admitted.status_code == 202, admitted.text
            # Even if the 202 never reached the browser, admission answered it.
            successor = admitted.json()["run_id"]
            assert (await api.client.get("/api/inbox", headers=ALICE)).json()["count"] == 0
            context = (await api.client.get(f"/api/runs/{source}/question-context", headers=ALICE)).json()
            assert context["continuation_run_id"] == successor
            [lease] = await api.kernel.runtime.claim("inbox-reply-worker", 1)
            await api.kernel.runtime.execute(lease)
            assert (await api.client.get("/api/inbox", headers=ALICE)).json()["questions"] == []
    on_the_host(root, scenario())


def test_native_inbox_names_only_verified_owned_workspaces_and_excludes_foreign_kind_children(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("ib")
    root = api_client(tmp_path)
    model = CensusTransport("anthropic", [ToolCall("final_result", QUESTION)] * 2)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=model, clock=Clock()) as api:
            owned = (await api.client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
            foreign = (await api.client.post("/api/workspaces", headers=BOB, json={})).json()["workspace_id"]
            products = ProductServices(root / "workspaces")
            def name():
                store = products.store()
                version = store.write_spec_version(owned, {"v": 1, "toggles": {}, "name": "Report helper"})
                store.set_current(owned, version, reason="build")
                version = store.write_spec_version(foreign, {"v": 1, "toggles": {}, "name": "Foreign name canary"})
                store.set_current(foreign, version, reason="build")
            await asyncio.to_thread(name)
            renamed = await api.client.put(f"/api/workspaces/{owned}/name", headers=ALICE,
                json={"name": "My report helper"})
            assert renamed.status_code == 200, renamed.text
            assert (await api.client.put(f"/api/workspaces/{foreign}/name", headers=BOB,
                json={"name": "Foreign person name canary"})).status_code == 200
            mine = await complete(api, ALICE, f"brain:{owned}", "inbox-owned-name-worker")
            actor = (await (await authenticator_for(api.kernel)).current(api.host.settings.client_id, "t1", "u1")).principal
            await asyncio.to_thread(propose_inbox_name, products, actor, owned, "Later proposal title", "inbox-title")
            # A direct native run with no attribution is still an ordinary run;
            # its spelling must never authorize reading the foreign workspace.
            # The routed selector would 404 the foreign brain:<wid> name before this
            # unattributed-run case; base admission is the path under test (b28c934b).
            generic = await api.kernel.runtime.default._start_authenticated(actor, f"brain:{foreign}", "Question", "unbound-key", mode="chat")
            [lease] = await api.kernel.runtime.claim("inbox-unbound-name-worker", 1)
            await api.kernel.runtime.execute(lease)
            async with api.host.engine.begin() as connection:
                original = dict((await connection.execute(select(tables.runs).where(tables.runs.c.run_id == mine))).mappings().one())
                for mismatch in ("client", "kind", "child"):
                    run_id = "inbox-forbidden-" + mismatch
                    principal = {**original["principal"]}
                    if mismatch == "kind":
                        principal["kind"] = "service"
                    if mismatch == "client":
                        principal["client_id"] = "foreign-client"
                    await connection.execute(insert(tables.runs).values(**{**original, "run_id": run_id,
                        "root_run_id": mine if mismatch == "child" else run_id,
                        "parent_run_id": mine if mismatch == "child" else None,
                        "session_id": "inbox-forbidden-session-" + mismatch, "principal": principal,
                        "client_id": "foreign-client" if mismatch == "client" else original["client_id"]}))
            response = await api.client.get("/api/inbox", headers=ALICE)
            assert response.status_code == 200, response.text
            assert response.json()["count"] == 2
            rows = {row["context"]["run_id"]: row for row in response.json()["questions"]}
            assert rows[mine]["agent_name"] == "My report helper" and rows[mine]["workspace_id"] == owned
            assert rows[generic]["agent_name"] == "Agent" and rows[generic]["workspace_id"] is None
            assert "Foreign name canary" not in response.text and "Foreign person name canary" not in response.text
            assert "inbox-forbidden" not in response.text
            renamed = await api.client.put(f"/api/workspaces/{owned}/name", headers=ALICE,
                json={"name": "Updated report helper"})
            assert renamed.status_code == 200, renamed.text
            polled = await api.client.get("/api/inbox", headers=ALICE)
            assert polled.json()["count"] == 2
            rows = {row["context"]["run_id"]: row for row in polled.json()["questions"]}
            assert rows[mine]["agent_name"] == "Updated report helper"
            assert rows[generic]["agent_name"] == "Agent" and rows[generic]["workspace_id"] is None
            assert len(model.requests) == 2
    on_the_host(root, scenario())


async def record_self_test_session(api, workspace, session, owner="u1"):
    """What a self-test writes before its first turn: its job and the attempt that owns the conversation (evaluation_rows)."""
    from agentogami.capabilities.quality.tables import evaluation_attempts, evaluation_jobs, workspaces
    scope = {"client_id": api.host.settings.client_id, "tenant_id": "t1", "workspace_id": workspace}
    async with api.host.engine.begin() as conn:
        await conn.execute(insert(workspaces).values(**scope, owner_subject_id=owner, revision=0, state="active"))
        await conn.execute(insert(evaluation_jobs).values(**scope, op_id="op-" + session, evaluation_id="ev-" + session, idempotency_key="k",
                                                          digest="d", claim={}, claim_sha256="c", revision=1, phase="admitted"))
        await conn.execute(insert(evaluation_attempts).values(**scope, attempt_id="at-" + session, op_id="op-" + session,
            evaluation_id="ev-" + session, job_sha256="c", job_revision=0, claim={}, claim_sha256="a", session_id=session,
            request_key="r", phase="pending"))


def test_a_self_tests_question_never_reaches_the_owner_and_a_real_one_still_does(api_db, tmp_path):
    """A self-test talks to an invented customer in the owner's name. Its agent's question was listed under "Needs you", 3 and 4 at a
    time, and stayed: nobody can answer it. Told apart by the attempt that owns the conversation, never by how it is spelled."""
    root = api_client(tmp_path)
    model = CensusTransport("anthropic", [ToolCall("final_result", QUESTION)] * 2)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=model, clock=Clock()) as api:
            tested = await complete(api, ALICE, "eval_0123456789abcdef0123456789abcdef", "self-test-worker")
            real = await complete(api, ALICE, "eval_plans_for_2027", "real-worker")
            listed = (await api.client.get("/api/inbox", headers=ALICE)).json()
            assert {item["context"]["run_id"] for item in listed["questions"]} == {tested, real}, "no attempt owns either yet"
            await record_self_test_session(api, "ws_tested", "eval_0123456789abcdef0123456789abcdef")
            listed = (await api.client.get("/api/inbox", headers=ALICE)).json()
            assert [item["context"]["run_id"] for item in listed["questions"]] == [real] and listed["count"] == 1
    on_the_host(root, scenario())


def test_a_self_tests_paused_call_is_not_an_approval_for_the_owner(api_db, tmp_path):
    root = approval_client(tmp_path)
    model = CensusTransport("anthropic", [ToolCall("text.word_count", {"text": "a b"})] * 2)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=model, clock=Clock()) as api:
            for session, worker in (("tested", "one"), ("real", "two")):
                response = await start(api, ALICE, session)
                assert response.status_code == 202, response.text
                [lease] = await api.kernel.runtime.claim(worker, 1)
                await api.kernel.runtime.execute(lease)
            before = (await api.client.get("/api/inbox", headers=ALICE)).json()
            assert len(before["approvals"]) == 2, before
            await record_self_test_session(api, "ws_tested", "tested")
            after = (await api.client.get("/api/inbox", headers=ALICE)).json()
            assert len(after["approvals"]) == 1 and after["count"] == 1, after
    on_the_host(root, scenario())


@pytest.fixture
def inbox_name_root():
    # Reuse test_agent_home_title's short native snapshot root on Windows.
    # This harness also adds client/workspaces: one-character prefix keeps the
    # fixed snapshot + atomic-temp suffix below MAX_PATH even with a 5-digit PID.
    with TemporaryDirectory(prefix="f") as folder:
        yield Path(folder)


def test_native_inbox_approval_follows_canonical_default_proposal_and_person_names(api_db, inbox_name_root):
    tmp_path = inbox_name_root
    root = approval_client(tmp_path)
    model = CensusTransport("anthropic", [ToolCall("text.word_count", {"text": "private words"})])

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=model, clock=Clock()) as api:
            workspace = (await api.client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
            run_id = await complete(api, ALICE, f"brain:{workspace}", "inbox-approval-name-worker")
            products = ProductServices(root / "workspaces")
            actor = (await (await authenticator_for(api.kernel)).current(api.host.settings.client_id, "t1", "u1")).principal

            async def displayed():
                response = await api.client.get("/api/inbox", headers=ALICE)
                assert response.status_code == 200, response.text
                assert response.json()["count"] == 1 and response.json()["questions"] == []
                [row] = response.json()["approvals"]
                assert row["approval"]["run_id"] == run_id and row["workspace_id"] == workspace
                return row["agent_name"]

            assert await displayed() == "New agent"
            await asyncio.to_thread(propose_inbox_name, products, actor, workspace, "Proposed report helper", "inbox-approval-title")
            assert await displayed() == "Proposed report helper"
            renamed = await api.client.put(f"/api/workspaces/{workspace}/name", headers=ALICE,
                json={"name": "My approval helper"})
            assert renamed.status_code == 200, renamed.text
            await asyncio.to_thread(propose_inbox_name, products, actor, workspace, "Later proposal title", "inbox-approval-later")
            def built_name():
                store = products.store()
                version = store.write_spec_version(workspace, {"v": 1, "toggles": {}, "name": "Spec name override"})
                store.set_current(workspace, version, reason="build")
            await asyncio.to_thread(built_name)
            assert await displayed() == "My approval helper"
            renamed = await api.client.put(f"/api/workspaces/{workspace}/name", headers=ALICE,
                json={"name": "Updated approval helper"})
            assert renamed.status_code == 200, renamed.text
            assert await displayed() == "Updated approval helper"
            assert (await api.client.get("/api/inbox", headers=BOB)).json()["count"] == 0
            assert (await api.client.get("/api/inbox", headers=CAROL)).json()["count"] == 0
            assert len(model.requests) == 1
    on_the_host(root, scenario())


def test_native_inbox_keyset_keeps_remaining_pending_after_concurrent_earlier_decision(api_db, tmp_path):
    root = approval_client(tmp_path)
    model = CensusTransport("anthropic", [ToolCall("text.word_count", {"text": "private words"})])

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=model, clock=Clock()) as api:
            run_id = await complete(api, ALICE, "inbox-concurrent-page", "inbox-concurrent-worker")
            async with api.host.engine.begin() as connection:
                operation = dict((await connection.execute(select(tables.operations).where(
                    tables.operations.c.run_id == run_id))).mappings().one())
                approval = dict((await connection.execute(select(tables.approvals).where(
                    tables.approvals.c.run_id == run_id))).mappings().one())
                ids = {approval["approval_id"]}
                for n in range(100):
                    op_id, approval_id = f"inbox-concurrent-op-{n:03}", f"inbox-concurrent-approval-{n:03}"
                    ids.add(approval_id)
                    await connection.execute(insert(tables.operations).values(**{**operation,
                        "op_id": op_id, "tool_call_id": f"inbox-concurrent-call-{n}"}))
                    await connection.execute(insert(tables.approvals).values(**{**approval,
                        "op_id": op_id, "approval_id": approval_id}))
            auth = await authenticator_for(api.kernel)
            actor = (await auth.current(api.host.settings.client_id, "t1", "u1")).principal

            class ConcurrentAuthority:
                """CurrentAuthority port: deliver a real other-client decision
                while the reader checks the first candidate beyond 100 rows.
                No database/session/listing/decision implementation is mocked.
                """
                lookups = 0
                decided = False

                async def current(self, client_id, tenant_id, subject_id):
                    self.lookups += 1
                    # Each eligible candidate checks reviewer then requester.
                    if self.lookups == 201:
                        response = await api.client.post(f"/api/approvals/{min(ids)}", headers=ALICE,
                            json={"decision": "deny", "revision": 0})
                        assert response.status_code == 200, response.text
                        self.decided = True
                    return await auth.current(client_id, tenant_id, subject_id)

            authority = ConcurrentAuthority()
            service = approval_service(api.kernel, auth)
            service.authority = authority
            result = await read_inbox(api.kernel, ProductServices(root / "workspaces"), service, actor)
            assert authority.decided, "the concurrent native decision must commit across the page boundary"
            listed = {row.approval.approval_id for row in result.approvals}
            assert ids - {min(ids)} <= listed, "deciding an earlier page must not skip a remaining pending approval"
            assert result.count == len(result.approvals)
    on_the_host(root, scenario())


FAILED = [{"id": "a" * 64, "name": "Where is my order?", "result": "failed", "tile": "answers"},
          {"id": "b" * 64, "name": "Can I return a gift?", "result": "failed", "tile": "answers"}]


def weekly_events(products, actor, workspace, failing, *, alerted=FAILED):
    """A recorded weekly check and its alert through the 04.99 ledger writers (what the weekly job writes)."""
    from agentogami.capabilities.quality.triggers import FailedCaseRef, WeeklyAlert, WeeklyCheck
    from agentogami.hosts import quality_weekly
    store = products.owned(actor, workspace)
    evaluation = "eval-" + "".join(sorted(failing)).encode().hex()[:24]
    quality_weekly.record_check(store, workspace, WeeklyCheck(evaluation_id=evaluation, report_sha256="c" * 64, failing=tuple(failing)))
    if alerted:
        quality_weekly.record_alert(store, workspace, WeeklyAlert(evaluation_id=evaluation, report_sha256="c" * 64,
            new_failures=tuple(FailedCaseRef(**item) for item in alerted), findings={"findings": []}))


async def register_quality_workspaces(api, *owned):
    """The quality root a feedback origin points at (what a set's publication writes)."""
    from agentogami.capabilities.quality.tables import workspaces
    async with api.host.engine.begin() as conn:
        for workspace, owner in owned:
            await conn.execute(insert(workspaces).values(client_id=api.host.settings.client_id, tenant_id="t1",
                workspace_id=workspace, owner_subject_id=owner, revision=0, state="active"))


async def rate_answer(api, run, rating, workspace, owner, state="new"):
    from agentogami.capabilities.quality import feedback_rows
    async with api.host.engine.begin() as conn:
        row = await feedback_rows.record(conn, client_id=api.host.settings.client_id, tenant_id="t1", run_id=run,
            spec_hash="h", subject_id="visitor", giver_kind="end_user", rating=rating, comment="c", workspace_id=workspace,
            workspace_owner_subject_id=owner)
        if state != "new":
            await conn.execute(update(feedback_rows.feedback).where(feedback_rows.feedback.c.feedback_id == row["feedback_id"])
                .values(state=state))


def test_native_inbox_lists_only_the_principals_weekly_alerts_and_comments_to_review(api_db, tmp_path_factory):
    """T05.28c / 04.99 F6 / 05.55: the Inbox reads the owner's weekly alerts and review-set count; a foreign workspace never shows."""
    tmp_path = tmp_path_factory.mktemp("ibw")
    root = api_client(tmp_path)

    def staff(deploy):
        for entry in deploy["identity"]["tokens"]:
            if entry["user"] == "u1":
                entry["client_staff"] = True   # alice is client staff; bob (u2) is not
    edit_yaml(root / "deploy/dev.yaml", staff)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=CensusTransport("anthropic", []), clock=Clock()) as api:
            owned = (await api.client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
            quiet = (await api.client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
            foreign = (await api.client.post("/api/workspaces", headers=BOB, json={})).json()["workspace_id"]
            products = ProductServices(root / "workspaces")
            auth = await authenticator_for(api.kernel)
            alice = (await auth.current(api.host.settings.client_id, "t1", "u1")).principal
            bob = (await auth.current(api.host.settings.client_id, "t1", "u2")).principal
            await asyncio.to_thread(weekly_events, products, alice, owned, [item["name"] for item in FAILED])
            await asyncio.to_thread(weekly_events, products, bob, foreign, ["Foreign canary question"], alerted=[
                {**FAILED[0], "name": "Foreign canary question"}])

            await register_quality_workspaces(api, (owned, "u1"), (foreign, "u2"))
            rate = lambda *args, **more: rate_answer(api, *args, **more)
            await rate("run-1", "down", owned, "u1")
            await rate("run-2", "flag", owned, "u1")
            await rate("run-3", "up", owned, "u1")                     # a thumbs-up is not a comment to review
            await rate("run-4", "down", owned, "u1", state="dropped")  # already decided
            await rate("run-5", "down", foreign, "u2")
            await rate("run-6", "down", None, None)                    # the deployment's ownerless chats: not this owner's workspace

            badge = (await api.client.get("/api/inbox", headers=ALICE)).json()   # the shell badge's poll: no scans
            assert badge["weekly_alerts"] == [] and badge["comments_to_review"] == []
            body = (await api.client.get("/api/inbox?checks=true", headers=ALICE)).json()
            assert body["count"] == 0, "weekly checks and comments inform; the badge still counts only what must be answered"
            [alert] = body["weekly_alerts"]
            assert alert == {"agent_name": "New agent", "workspace_id": owned,
                             "failed_questions": ["Where is my order?", "Can I return a gift?"]}
            assert body["comments_to_review"] == [{"agent_name": "New agent", "workspace_id": owned, "comments_to_review": 2}]
            text = json.dumps(body)
            assert foreign not in text and "Foreign canary" not in text and quiet not in text

            # bob owns the foreign workspace and is not client staff: his own agent's alert and review-set count show, and
            # nothing of alice's
            theirs = (await api.client.get("/api/inbox?checks=true", headers=BOB)).json()
            assert [row["workspace_id"] for row in theirs["weekly_alerts"]] == [foreign]
            assert theirs["comments_to_review"] == [{"agent_name": "New agent", "workspace_id": foreign, "comments_to_review": 1}]
            assert owned not in json.dumps(theirs)

            # a later check that fails only one of the alerted questions narrows the alert; a clean check retires it
            await asyncio.to_thread(weekly_events, products, alice, owned, ["Where is my order?"], alerted=[])
            narrowed = (await api.client.get("/api/inbox?checks=true", headers=ALICE)).json()["weekly_alerts"]
            assert narrowed[0]["failed_questions"] == ["Where is my order?"]
            await asyncio.to_thread(weekly_events, products, alice, owned, [], alerted=[])
            assert (await api.client.get("/api/inbox?checks=true", headers=ALICE)).json()["weekly_alerts"] == []
            # Home reads the same function without the extra sources
            assert (await api.client.get("/api/home", headers=ALICE)).status_code == 200
    on_the_host(root, scenario())
