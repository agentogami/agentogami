"""04.41: certify the actual scoped-store callbacks, never a fake connector."""
from dataclasses import replace

import pytest

from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.lost_response import registered_fixtures, lost_response, checked_evidence
from agentogami.testing.tasks import fixture_client
from test_native_fixture_identity import native_brain_operator_sandbox


@pytest.mark.parametrize("fault", [None, "foreign_run", "foreign_tenant", "foreign_client",
                                  "operation", "budget", "schema"])
def test_task_fixture_control_boundary_only_allows_two_actual_runs(fault):
    from agentogami.testing.conformance.tasks import _check_fixture_control
    from copy import deepcopy
    row = {"client_id": "fixture", "tenant_id": "tenant", "run_id": "first", "delivered": False}
    before = {"outbox_events": {"old": row}, "operations": {}, "budget_scopes": {}}
    after = deepcopy(before)
    after["outbox_events"] = {"first-new": dict(row, delivered=True),
                              "second-new": dict(row, run_id="second")}
    if fault == "foreign_run":
        after["outbox_events"]["foreign"] = dict(row, run_id="foreign")
    elif fault in {"foreign_tenant", "foreign_client"}:
        field = "tenant_id" if fault == "foreign_tenant" else "client_id"
        after["outbox_events"]["first-new"][field] = "foreign"
    elif fault == "operation":
        after["operations"]["unexpected"] = row
    elif fault == "budget":
        after["budget_scopes"]["unexpected"] = dict(row, kind="root_run", key="foreign", period="all")
    elif fault == "schema":
        after["unknown"] = {}
    def check():
        _check_fixture_control(before, after, runs=("first", "second"), client_id="fixture",
                               tenant_id="tenant", budget_keys=frozenset())
    if fault is None:
        check()
    else:
        with pytest.raises(AssertionError, match="forbidden control write|schema changed"):
            check()


def test_offline_actors_hold_the_client_role_only_when_the_spec_defines_it():
    """The native checkers' requester and reviewer need the brain's `client` role to reach its create_task approval."""
    from agentogami.hosts.client import load_client
    from agentogami.testing.tasks import offline_identity
    from test_native_fixture_identity import BRAIN

    requester, reviewer = offline_identity(load_client(BRAIN, "dev")).tokens
    assert (requester.roles, reviewer.roles) == (("client",), ("client", "supervisor"))
    plain = offline_identity(fixture_client())
    assert plain == fixture_client().deploy.identity and all("client" not in token.roles for token in plain.tokens)


@pytest.mark.postgres
@pytest.mark.parametrize('cancel',[False,True],ids=['live','cancelled'])
def test_shipped_brain_attach_task_fixture_creates_real_owned_task_before_reply_loss(
        pg_schema,monkeypatch,native_brain_operator_sandbox,cancel):
    from agentogami.hosts.client import load_client
    from agentogami.hosts import wiring
    from agentogami.testing.reference import harness
    from test_native_fixture_identity import BRAIN, _observe_runtime, _unchanged_except_fixture_actors
    # The task driver's cancellation host imports this wiring port directly.
    # Give that real host the same explicit inert backend as the other hosts.
    monkeypatch.setattr(wiring,'open_kernel',harness.open_kernel)
    observations = _observe_runtime(monkeypatch)
    selected = load_client(BRAIN,'dev')
    migrate(pg_schema)
    with assembled(selected,pg_schema) as composition:
        [fixture] = [item for item in registered_fixtures(composition) if item.spec.name=='attach_task']
        try:
            proof = lost_response(composition,pg_schema,fixture,cancel=cancel)
        except AssertionError as error:
            outcomes = [dict(operations=[{key:row[key] for key in ('tool','status','receipt')} for row in item['operations']],
                denials=[event['payload'] for event in item['outbox_events'] if event['type']=='tool.denied'],
                approvals=[{key:row[key] for key in ('status','reviewers')} for row in item['approvals']])
                for item in observations]
            raise AssertionError(('attach_task native fixture/setup outcomes',outcomes)) from error
        assert checked_evidence(proof) and proof._fixture is fixture and proof._composition is composition
        assert proof.effects==1 and proof.cancelled is cancel
        assert proof.calls==(('send',) if cancel else ('send','send'))
        assert proof.status==('unknown' if cancel else 'succeeded')
        assert proof.result_status==('needs_reconciliation' if cancel else 'completed')
    [record] = observations
    _unchanged_except_fixture_actors(record['client'],selected)
    requester,reviewer = record['client'].deploy.identity.tokens
    assert requester.scopes==('tasks.read','tasks.write') and requester.roles==('client',)
    assert reviewer.scopes==() and reviewer.roles==('client','supervisor')
    [creation] = [operation for operation in record['operations'] if operation['tool']=='create_task']
    [attachment] = [operation for operation in record['operations'] if operation['tool']=='attach_task']
    assert creation['status']=='succeeded' and creation['approval_id'] is not None
    [approval] = [item for item in record['approvals'] if item['approval_id']==creation['approval_id']]
    assert approval['status']=='consumed' and approval['decided_by']=='reviewer-1'
    assert approval['reviewers']['roles']==['client']
    assert attachment['run_id']==proof.run_id and attachment['status']==proof.status
    assert not [event for event in record['outbox_events'] if event['type']=='tool.denied']


@pytest.mark.postgres
@pytest.mark.parametrize("name", ["create_task", "attach_task", "revise_task", "set_task_state", "todo_write", "set_auto_resume"])
@pytest.mark.parametrize("cancel", [False, True])
def test_task_real_store_lost_reply_keeps_exactly_one_effect(pg_schema, monkeypatch, name, cancel):
    from agentogami.testing import lost_response as driver
    def no_fake(*args, **kwargs):
        raise AssertionError("task proof cannot use a connector stand-in")
    monkeypatch.setattr(driver, "FakeConnector", no_fake)
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        fixture = next(item for item in registered_fixtures(composition) if item.spec.name == name)
        proof = lost_response(composition, pg_schema, fixture, cancel=cancel)
        assert checked_evidence(proof)
        assert proof.effects == 1 and proof.calls == (("send",) if cancel else ("send", "send"))
        assert proof.status == ("unknown" if cancel else "succeeded")
        assert not checked_evidence(replace(proof, effects=2)), "caller-modified evidence must lose its seal"
        assert not checked_evidence(replace(proof, _seal=None)), "caller-authored facts must not certify a callback"
        if name == "set_auto_resume":
            from sqlalchemy import select
            from agentogami.hosts.task_schema import tasks
            from agentogami.kernel.state import tables
            from agentogami.testing.db import run_async
            from agentogami.testing.reference.harness import _store_for
            async def enabled_effect():
                engine = _store_for(pg_schema).engine()
                try:
                    async with engine.connect() as conn:
                        operation = (await conn.execute(select(tables.operations).where(
                            tables.operations.c.run_id == proof.run_id))).mappings().one()
                        task = (await conn.execute(select(tasks).where(
                            tasks.c.auto_resume_operation == operation["op_id"]))).mappings().first()
                    assert task is not None and task["auto_resume"] is True, "native fixture must commit an actual approved enable"
                    assert task["resume_cap"] == 1 and task["revision"] == 1
                    assert operation["approval_id"] is not None and operation["grant_id"] is None
                finally:
                    await engine.dispose()
            run_async(enabled_effect())


@pytest.mark.postgres
def test_task_cards_require_all_actual_tools_and_bound_write_proofs(pg_schema):
    from agentogami.testing.conformance.capabilities import check_capability_conformance
    from agentogami.testing.conformance.cards import render_cards, check_write_fixtures
    import json
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        evidence = check_capability_conformance(composition, pg_schema, "tasks")
        assert set(evidence.body_tools) == {"create_task", "attach_task", "read_task", "list_tasks",
                                             "ws_write", "ws_read", "ws_list", "ws_edit", "ws_grep", "ws_glob",
                                             "revise_task", "set_task_state", "todo_write", "set_auto_resume"}
        with pytest.raises(AssertionError, match="not exercised"):
            check_write_fixtures(composition)
        card = json.loads(render_cards(composition, [evidence]))
        cards = {item["name"]: item for item in card["cards"]}
        assert set(cards) == set(evidence.body_tools)
        assert all(item["body_executed"] is True for item in cards.values())
        assert cards["create_task"]["approval"] == "when"
        assert cards["create_task"]["fixtures"] == []  # no caller-authored proof invents certification


@pytest.mark.postgres
@pytest.mark.parametrize("todo_tool", [True, False])
def test_d622_the_kit_follows_the_tasks_configuration_for_todo_write(pg_schema, todo_tool):
    """The conformance kit's exact tool set is the capability's own: with `todo_tool` false (the brain at p13) every task tool
    but todo_write, whose phase and lost-response proof then do not run; with it true, exactly as before."""
    from agentogami.contracts import AgentSpec
    from agentogami.testing.conformance.capabilities import check_capability_conformance
    from agentogami.testing.conformance.tasks import tasks_tool_names
    migrate(pg_schema)
    client = fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw["capabilities"]["tasks"] = {**raw["capabilities"]["tasks"], "todo_tool": todo_tool}
    client = replace(client, spec=AgentSpec.model_validate(raw))
    with assembled(client, pg_schema) as composition:
        evidence = check_capability_conformance(composition, pg_schema, "tasks")
        assert set(evidence.body_tools) == tasks_tool_names(todo=todo_tool)
        assert ("todo_write" in {item.spec.name for item in registered_fixtures(composition)}) is todo_tool
    assert tasks_tool_names(todo=True) - tasks_tool_names(todo=False) == {"todo_write"}


@pytest.mark.postgres
def test_task_census_includes_unregistered_namespace_rows_without_write_exemption(pg_schema):
    from sqlalchemy import Column, MetaData, Table, Text, insert
    from agentogami.testing.conformance.capabilities import schema_rows, check_control_changes
    from agentogami.testing.db import run_async
    migrate(pg_schema)
    async def scenario():
        engine = pg_schema.engine()
        probe = Table("task_census_probe", MetaData(), Column("client_id", Text), Column("tenant_id", Text),
                      Column("run_id", Text), schema="cap_tasks")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(probe.create)
            before = await schema_rows(engine)
            assert "cap_tasks.task_census_probe" in before, "whole-schema census omitted a capability table"
            async with engine.begin() as conn:
                await conn.execute(insert(probe).values(client_id="foreign", tenant_id="other", run_id="victim"))
            after = await schema_rows(engine)
            with pytest.raises(AssertionError, match="forbidden control write: cap_tasks.task_census_probe"):
                check_control_changes(before, after, run_id="caller", client_id="fixture", tenant_id="t1")
        finally:
            await engine.dispose()
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("fault", ["callback", "spec", "subclass", "store"])
def test_task_fixture_rejects_mismatched_or_executable_substitute(pg_schema, monkeypatch, fault):
    from agentogami.capabilities.tasks.descriptor import descriptor
    from agentogami.testing.task_fixture import TaskLostResponseFixture
    original = descriptor.build
    invoked = []
    async def substitute(*args):
        invoked.append(True)
        raise AssertionError("substitute fixture must never execute")
    class Malicious(TaskLostResponseFixture):
        def setup(self, **kwargs):
            invoked.append(True)
            raise AssertionError("unregistered setup must never execute")
    def build(ctx):
        parts = original(ctx)
        bindings = []
        for binding in parts.tools:
            if binding.spec.name == "create_task":
                [fixture] = binding.fixtures
                if fault == "callback":
                    fixture = replace(fixture, callback=substitute)
                elif fault == "spec":
                    fixture = replace(fixture, spec=fixture.spec.model_copy(update={"version": "forged"}))
                elif fault == "subclass":
                    fixture = Malicious(fixture.spec, fixture.callback, fixture.store)
                else:
                    fixture = replace(fixture, store=object())
                binding = binding.model_copy(update={"fixtures": (fixture,)})
            bindings.append(binding)
        return parts.model_copy(update={"tools": tuple(bindings)})
    monkeypatch.setattr(descriptor, "build", build)
    migrate(pg_schema)
    if fault in {"callback", "spec"}:
        from agentogami.contracts import SpecRejected
        with pytest.raises(SpecRejected, match="exact declaration and callback"):
            with assembled(fixture_client(), pg_schema):
                pass
        assert invoked == []
        return
    with assembled(fixture_client(), pg_schema) as composition:
        if fault == "store":
            fixture = next(item for item in registered_fixtures(composition) if item.spec.name == "create_task")
            with pytest.raises(AssertionError):
                lost_response(composition, pg_schema, fixture)
        else:
            with pytest.raises(AssertionError, match="fixture"):
                registered_fixtures(composition)
    assert invoked == []


@pytest.mark.postgres
def test_task_expanded_exact_approval_survives_actual_lost_response_resend(pg_schema, monkeypatch):
    from contextlib import asynccontextmanager
    from sqlalchemy import select
    from agentogami.contracts import PolicyApprovalSpec
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.db import run_async
    from agentogami.testing.reference import harness
    original = harness.open_kernel
    @asynccontextmanager
    async def host_bound(*args, **kwargs):
        kwargs["_conditional_approval_defaults"] = {
            "create_task": PolicyApprovalSpec(reviewers={"role": "supervisor"})}
        async with original(*args, **kwargs) as kernel:
            yield kernel
    monkeypatch.setattr(harness, "open_kernel", host_bound)
    monkeypatch.setattr(tasks, "CREATE", {**tasks.CREATE, "auto_resume": True, "resume_cap": 1})
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        fixture = next(item for item in registered_fixtures(composition) if item.spec.name == "create_task")
        proof = lost_response(composition, pg_schema, fixture)
        assert checked_evidence(proof) and proof.calls == ("send", "send") and proof.effects == 1
        async def committed():
            # ReferenceKernel executes in its isolated sibling schema, as its
            # existing census does; the static composition schema has no runs.
            engine = harness._store_for(pg_schema).engine()
            try:
                async with engine.connect() as conn:
                    operation = (await conn.execute(select(tables.operations).where(
                        tables.operations.c.run_id == proof.run_id))).mappings().one()
                    approval = (await conn.execute(select(tables.approvals).where(
                        tables.approvals.c.approval_id == operation["approval_id"]))).mappings().one()
                assert operation["status"] == "succeeded" and operation["grant_id"] is None
                assert approval["status"] == "consumed" and approval["digest"] == operation["digest"]
            finally:
                await engine.dispose()
        run_async(committed())
