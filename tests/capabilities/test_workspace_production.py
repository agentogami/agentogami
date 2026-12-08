"""04.45: shipped workspace tools, actual native authority and lost replies."""
import pytest

from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
from agentogami.testing.tasks import fixture_client
from agentogami.testing.fixture_harness import fixture_setup


@pytest.mark.postgres
def test_workspace_shipped_composition_retains_private_guard_and_original_callback(pg_schema):
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts
    from agentogami.kernel.state.namespaces import NamespaceStore
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        assert {tool.name for tool in composition.bindings} >= {"ws_write", "ws_read", "ws_list"}
        fixture = next(f for f in registered_fixtures(composition) if f.spec.name == "ws_write")
        assert type(fixture.store) is NamespaceStore
        assert type(fixture.workspace._artifacts) is GuardedTaskArtifacts
        assert fixture.workspace._store is fixture.store
        assert any(cell.cell_contents is fixture.workspace for cell in fixture.callback.__closure__)
        with pytest.raises(GuardViolation):
            fixture.workspace._artifacts._live(write=True)


@pytest.mark.postgres
@pytest.mark.parametrize("cancel", [False, True])
def test_workspace_native_lost_reply_after_file_commit_reuses_exact_receipt(pg_schema, monkeypatch, cancel):
    from agentogami.testing import lost_response as driver
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts
    from agentogami.kernel.runtime.lifecycle import Runtime
    def no_fake(*args, **kwargs):
        raise AssertionError("workspace proof cannot use a connector stand-in")
    monkeypatch.setattr(driver, "FakeConnector", no_fake)
    original_put = GuardedTaskArtifacts.put
    observed_fences = []
    async def observe_fence(guard, *args):
        observed_fences.append(getattr(guard._fence, "__func__", None) is Runtime.fence)
        return await original_put(guard, *args)
    monkeypatch.setattr(GuardedTaskArtifacts, "put", observe_fence)
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        fixture = next(f for f in registered_fixtures(composition) if f.spec.name == "ws_write")
        proof = lost_response(composition, pg_schema, fixture, cancel=cancel)
        assert checked_evidence(proof) and proof.effects == 1
        assert proof.calls == (("send",) if cancel else ("send", "send"))
        assert proof.status == ("unknown" if cancel else "succeeded")
        assert observed_fences and all(observed_fences), "native artifact fixture must use the runtime run-only fence"


@pytest.mark.postgres
def test_workspace_native_revoked_member_retry_preserves_unknown_without_access(pg_schema):
    from agentogami.testing.task_lost_response import task_lost_response
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        fixture = next(f for f in registered_fixtures(composition) if f.spec.name == "ws_write")
        proof = task_lost_response(composition, pg_schema, fixture, cancel=False, revoke=True)
        assert checked_evidence(proof) and proof.effects == 1
        assert proof.calls == ("send", "send") and proof.status == "unknown"


@pytest.mark.postgres
@pytest.mark.parametrize("bad", ["malformed", "credential"])
def test_workspace_native_validation_refuses_before_preparation_or_blob_io(pg_schema, monkeypatch, bad):
    from contextlib import ExitStack
    from uuid import uuid4
    from sqlalchemy import select
    from agentogami.kernel.dispatch import capability as preparation
    from pydantic_ai.messages import RetryPromptPart
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.task_fixture import TaskLostResponseFixture
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        harness = tasks.harness_for(composition, pg_schema)
        async def scenario(kernel):
            fixtures, _ = kernel.composer._assembled_fixtures(kernel.spec_ref)
            surface = kernel.composer._assembled_surface(kernel.spec_ref)
            fence = kernel.composer._tasks.mutation_fence(surface.registry, kernel.composer._conditional_approval_defaults)
            prepared = []
            original = preparation.prepare
            def observe(*args, **kwargs):
                prepared.append(True)
                return original(*args, **kwargs)
            monkeypatch.setattr(preparation, "prepare", observe)
            with ExitStack() as stack:
                for fixture in fixtures:
                    if type(fixture) is TaskLostResponseFixture:
                        stack.enter_context(fixture_setup(fixture, units=kernel.host.units, fence=fence,
                                                         artifacts=kernel.host.artifacts, artifact_fence=kernel.runtime.fence))
                content = "0" * 32 + "." + "A" * 16  # synthetic benchmark credential shape
                args = {"task": "absent", "path": "note.txt", "content": content}
                if bad == "malformed":
                    args["task"] = [content]
                before = set(kernel.host.artifacts.root.glob("*"))
                run = await tasks.admit(harness, kernel, (("ws_write", args),),
                                        session="workspace-invalid", key=uuid4().hex)
                await tasks.execute(harness, kernel, run)
                async with kernel.host.engine.connect() as conn:
                    rows = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run))).mappings().all()
                assert rows == [] and prepared == [], "invalid workspace input reached durable preparation"
                assert set(kernel.host.artifacts.root.glob("*")) == before
                return run
        with _checked_contributions(composition):
            run = harness._drive(scenario)
        retries = [part for message in harness.tool_census(run).messages for part in message.parts
                   if isinstance(part, RetryPromptPart)]
        assert len(retries) == 1
        for part in retries:
            assert "0" * 32 + "." + "A" * 16 not in str(part.content), "safe retry echoed credential input"
            # B2-02: a credential value is refused with its reason (the line); any other bad input with its cause too (it
            # was the fixed sentence "Workspace request refused", which named none), never the input
            assert ("line 1 looks like a credential value; read it from a credential ref instead" if bad == "credential"
                    else "task is the task id create_task returned") in str(part.content)


def test_workspace_private_injection_refuses_custom_same_name_descriptor(tmp_path):
    from dataclasses import replace
    from agentogami.contracts import CapabilityParts
    from agentogami.kernel.compose.capabilities import check_capabilities
    from agentogami.kernel.compose.parts import build_parts
    from agentogami.capabilities.catalog import CATALOG
    client = fixture_client()
    checked, failed = check_capabilities(CATALOG, client.spec.capabilities)
    assert not failed
    contexts = []
    class Lookalike:
        def build(self, ctx):
            contexts.append(ctx)
            return CapabilityParts()
    checked["tasks"] = replace(checked["tasks"], descriptor=Lookalike())
    build_parts(checked, spec=client.spec, deploy=client.deploy, models={}, secrets=object(),
                root=tmp_path, task_artifacts=object())
    assert len(contexts) == 1 and contexts[0]._task_artifacts is None
    from agentogami.contracts import BuildContext
    assert "_task_artifacts" not in BuildContext.__annotations__


@pytest.mark.parametrize("table", ["tasks", "workspaces", "files"])
def test_workspace_fixture_census_never_exempts_foreign_task_rows(table):
    from agentogami.testing.conformance.tasks import _check_fixture_control
    name = "cap_tasks." + table
    before = {name: {}}
    after = {name: {"foreign": {"client_id": "other", "tenant_id": "foreign", "task_id": "victim"}}}
    with pytest.raises(AssertionError, match="forbidden control write"):
        _check_fixture_control(before, after, runs=("first", "second"), client_id="fixture", tenant_id="t1",
                               budget_keys=frozenset())


@pytest.mark.postgres
@pytest.mark.parametrize("fault", ["workspace", "artifacts"])
def test_workspace_native_fixture_rejects_substituted_retained_services(pg_schema, fault):
    from dataclasses import replace
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        fixture = next(f for f in registered_fixtures(composition) if f.spec.name == "ws_write")
        if fault == "workspace":
            from agentogami.capabilities.tasks.workspace import Workspace
            fixture = replace(fixture, workspace=Workspace(fixture.store, artifacts=fixture.workspace._artifacts))
        else:
            fixture.workspace._artifacts = object()
        entered = []
        with pytest.raises(AssertionError):
            with fixture_setup(fixture, units=object(), fence=object(), artifacts=object(), artifact_fence=object()):
                entered.append(True)
        assert entered == [], "substitute must be rejected before any fixture effect"


@pytest.mark.postgres
def test_workspace_production_census_cards_and_host_retention_cover_history(pg_schema):
    import json
    from agentogami.testing.conformance.capabilities import check_capability_conformance
    from agentogami.testing.conformance.cards import render_cards
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        evidence = check_capability_conformance(composition, pg_schema, "tasks")
        assert set(evidence.body_tools) == {"create_task", "attach_task", "read_task", "list_tasks",
                                             "ws_write", "ws_read", "ws_list", "ws_edit", "ws_grep", "ws_glob",
                                             "revise_task", "set_task_state", "todo_write", "set_auto_resume"}
        cards = {item["name"]: item for item in json.loads(render_cards(composition, [evidence]))["cards"]}
        assert set(cards) == set(evidence.body_tools)
        assert all(item["body_executed"] for item in cards.values())


@pytest.mark.postgres
def test_workspace_native_initial_denial_commits_no_logical_or_blob_effect(pg_schema):
    from contextlib import ExitStack
    from uuid import uuid4
    from sqlalchemy import select
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.task_fixture import TaskLostResponseFixture
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        harness = tasks.harness_for(composition, pg_schema)
        async def scenario(kernel):
            surface = kernel.composer._assembled_surface(kernel.spec_ref)
            fence = kernel.composer._tasks.mutation_fence(surface.registry, kernel.composer._conditional_approval_defaults)
            with ExitStack() as stack:
                for fixture in surface.fixtures:
                    if type(fixture) is TaskLostResponseFixture:
                        stack.enter_context(fixture_setup(fixture, units=kernel.host.units, fence=fence,
                                                         artifacts=kernel.host.artifacts, artifact_fence=kernel.runtime.fence))
                run = await tasks.admit(harness, kernel, (("ws_write", {"task": "foreign-or-absent",
                    "path": "note.txt", "content": "Safe note."}),), session="workspace-denied", key=uuid4().hex)
                await tasks.execute(harness, kernel, run)
                async with kernel.host.engine.connect() as conn:
                    operations = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run))).mappings().all()
                assert operations == [], "unowned task must refuse during trusted preparation before admission"
                assert not (await tasks.rows(kernel, harness))["files"]
                assert not list(kernel.host.artifacts.root.glob("*"))
        with _checked_contributions(composition):
            harness._drive(scenario)


@pytest.mark.postgres
def test_workspace_native_blob_phase_allows_policy_publication_then_refuses_metadata(pg_schema, monkeypatch):
    from contextlib import ExitStack
    from datetime import timedelta
    from uuid import uuid4
    from sqlalchemy import select, text
    from agentogami.contracts import PolicyControlSpec, Scope
    from agentogami.kernel.policy.revisions import lock_name, record_revision
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.advisory import advisory_key
    from agentogami.testing import tasks
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.task_fixture import TaskLostResponseFixture
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        harness = tasks.harness_for(composition, pg_schema)
        async def scenario(kernel):
            surface = kernel.composer._assembled_surface(kernel.spec_ref)
            mutation = kernel.composer._tasks.mutation_fence(surface.registry, kernel.composer._conditional_approval_defaults)
            workspace = next(f for f in surface.fixtures if f.spec.name == "ws_write")
            guard = workspace.workspace._artifacts
            previous = (workspace.store._units, workspace.store._fence, guard._units, guard._fence, guard._raw)
            raw = kernel.host.artifacts
            put = raw.put
            phases = []
            async def put_and_publish(scope, data, media_type):
                ref = await put(scope, data, media_type)
                if data == b"Native policy-fence proof.":
                    phases.append("bytes")
                    assert guard._fence == kernel.runtime.fence and workspace.store._fence is mutation
                    assert not (await tasks.rows(kernel, harness))["files"]
                    # A different real connection must publish while the blob
                    # unit still holds its run fence, without waiting on policy.
                    async with kernel.host.units(Scope.system(harness.client_id)) as uow:
                        free = (await uow.session.execute(text(
                            "SELECT pg_try_advisory_xact_lock(CAST(:key AS bigint))"),
                            {"key": advisory_key(lock_name(harness.client_id))})).scalar_one()
                        assert free, "artifact byte phase held the namespace policy lock"
                        policy = kernel.client.spec.policy.model_copy(update={"controls": (
                            PolicyControlSpec(mode="read_only", tool="ws_write"),)})
                        await record_revision(uow, harness.client_id, policy, author="workspace-fence-proof",
                                              effective_at=harness.clock())
                    phases.append("policy")
                return ref
            with ExitStack() as stack:
                for fixture in surface.fixtures:
                    if type(fixture) is TaskLostResponseFixture:
                        stack.enter_context(fixture_setup(fixture, units=kernel.host.units, fence=mutation,
                            artifacts=raw, artifact_fence=kernel.runtime.fence))
                assert workspace.store._fence is mutation and guard._fence == kernel.runtime.fence
                seed = await tasks.admit(harness, kernel, (("create_task", dict(tasks.CREATE)),),
                                         session="fence-seed", key=uuid4().hex)
                await tasks.execute(harness, kernel, seed)
                task = (await tasks.rows(kernel, harness))["tasks"][0]["task_id"]
                monkeypatch.setattr(raw, "put", put_and_publish)
                run = await tasks.admit(harness, kernel, (("ws_write", {"task": task, "path": "note.txt",
                    "content": "Native policy-fence proof."}),), session="fence-write", key=uuid4().hex)
                await tasks.execute(harness, kernel, run)
                async with kernel.host.engine.connect() as conn:
                    operation = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run))).mappings().one()
                assert phases == ["bytes", "policy"]
                assert operation["status"] == "failed" and operation["receipt"]["destination"] is None
                data = await tasks.rows(kernel, harness)
                assert data["files"] == data["workspaces"] == [], "new policy must refuse metadata after byte I/O"
                assert len(list(raw.root.iterdir())) == 1, "failed metadata leaves only collectable orphan bytes"
                assert await raw.collect_unreferenced(harness.clock() + timedelta(days=1)) == 1
            assert (workspace.store._units, workspace.store._fence, guard._units, guard._fence, guard._raw) == previous
        with _checked_contributions(composition):
            harness._drive(scenario)
