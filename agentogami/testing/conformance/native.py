"""04.04/04.08 executable proof for shipped execution and memory callbacks.

Reuse Hermes' shared conformance/whole-tree tripwire pattern (04.04), 04.53's
governed task runner, and 04.65's real file/approval/F3 fixtures. No seeded pass
state, local command execution, production enablement or fake Docker proof.
"""
from contextlib import ExitStack
from dataclasses import replace
from datetime import timedelta
import json
from unittest.mock import patch
from uuid import uuid4

from pydantic_ai.messages import ToolReturnPart
from sqlalchemy import select

from agentogami.contracts import RunStatus
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.state import tables
from agentogami.testing import tasks
from agentogami.testing.census import CensusTransport, Ran, Text, ToolCall
from agentogami.testing.conformance.capabilities import CapabilityEvidence, _assert_label, _results, schema_rows
from agentogami.testing.conformance.tasks import _check_fixture_control
from agentogami.testing.fakes.native_capabilities import CURRENT, IMAGE, OUTPUT
from agentogami.testing.lost_response import _checked_contributions, checked_evidence, lost_response, registered_fixtures
from agentogami.testing.reference.harness import ReferenceKernel
from agentogami.testing.task_fixture import TaskLostResponseFixture
from agentogami.testing.fixture_harness import fixture_setup


def _harness(composition, schema, scopes, *, observed_read=None):
    # Explicit offline actors, as in tasks.harness_for and setup_memory_fixture.
    # CurrentIdentity is still resolved by the real host; tool args grant none.
    deploy = composition.client.deploy.model_dump(mode="json")
    deploy["identity"] = tasks.offline_identity(composition.client).model_dump(mode="json")
    for token in deploy["identity"]["tokens"]:
        if token["user"] == "u1":
            token["scopes"] = sorted(scopes)
        if "tools.execute" in scopes and token["user"] == "reviewer-1":
            token["client_staff"] = True
    client = replace(composition.client, deploy=type(composition.client.deploy).model_validate(deploy))
    harness = ReferenceKernel(schema, client=client, catalog=composition.composer._catalog,
        observed_read=observed_read)
    harness.principal = harness.principal.model_copy(update={"scopes": frozenset(scopes)})
    harness._native_initials = {}
    return harness


async def _rows(kernel, table, run_id):
    async with kernel.host.engine.connect() as connection:
        return [dict(row) for row in (await connection.execute(select(table).where(
            table.c.run_id == run_id))).mappings()]


async def _start(harness, kernel, script, *, approve=True, replies=None, session=None):
    run_id = await kernel.runtime._start_authenticated(harness.principal,
        session or "catalog-native-" + uuid4().hex, tasks.OBJECTIVE, uuid4().hex)
    harness._scripts[run_id] = script
    initial = (await kernel.runtime.inspect(run_id, harness.operator)).run
    harness._native_initials[run_id] = initial.principal, initial.scope
    if replies is not None:
        harness._transports[run_id] = CensusTransport("anthropic", replies,
            stamp=lambda: harness._stamp(kernel.host.engine))
    if approve:
        await tasks.execute(harness, kernel, run_id)
    else:
        [lease] = await kernel.runtime.claim("catalog-native", 1)
        assert lease.run_id == run_id
        await kernel.runtime.execute(lease)
    return run_id


async def _approve(harness, kernel, run_id):
    from agentogami.kernel.policy.decisions import ApprovalDecisions
    [approval] = await _rows(kernel, tables.approvals, run_id)
    assert approval["status"] == "pending"
    reviewer = await kernel.composer._authority.current(harness.client_id, "t1", "reviewer-1")
    declarations, _ = kernel.composer._assembled_tools(kernel.spec_ref)
    service = ApprovalDecisions(kernel.host.units, kernel.composer._authority, tools=declarations,
        clock=harness.clock, approvals_decided=kernel.runtime.approvals_decided)
    await service.decide(approval["approval_id"], reviewer.principal, "approve", approval["revision"])
    [lease] = await kernel.runtime.claim("catalog-native-approved", 1)
    assert lease.run_id == run_id
    await kernel.runtime.execute(lease)


def _delta(before, after, name, expected, check):
    old, new = before[name], after[name]
    added = set(new) - set(old)
    assert not set(old) - set(new) and len(added) == expected, f"unexpected native fixture changes: {name}"
    for key in added:
        check(new[key])
    # Remove only the exact validated rows. Every other row/table remains in
    # the shared control tripwire, including another tenant's same-table rows.
    after[name] = {key: row for key, row in new.items() if key not in added}


def _owned(row, harness, runs):
    assert (row["client_id"], row["tenant_id"]) == (harness.client_id, harness.principal.tenant_id)
    assert row["run_id"] in runs


async def _budget_keys(kernel, harness, runs):
    keys = set()
    for run_id in runs:
        run = (await kernel.runtime.inspect(run_id, harness.operator)).run
        assert run.principal == harness.principal
        assert (run.principal, run.scope) == harness._native_initials[run_id], "native content broadened run authority"
        keys.update((key.kind.value, key.key, key.period,
            "*" if key.kind.value == "deployment" else harness.principal.tenant_id)
            for key in kernel.budget.scope_keys(run))
    return frozenset(keys)


def _control(before, after, harness, runs, redemptions, expected_ops, *, budget_keys, approvals=0):
    added = set(after["operations"]) - set(before["operations"])
    operations = [after["operations"][key] for key in added]
    assert {(row["run_id"], row["tool"], row["status"]) for row in operations} == {
        (run_id, tool, status) for run_id, expected in expected_ops.items() for tool, status in expected
    }, "native operation census differs"

    def operation(row):
        _owned(row, harness, runs)
        assert (row["tool"], row["status"]) in expected_ops[row["run_id"]]
        if row["status"] == "succeeded":
            checked = [item[4] for item in redemptions
                if item[2] == row["tool"] and item[4].prepared.op_id == row["op_id"]]
            assert len(checked) == 1, f"native operation lacks its exact redeemed callback: {row['tool']}"
            assert checked[0].prepared.model_dump(mode="json")["args"] == row["args"], (
                f"native redeemed arguments differ: {row['tool']}")
            assert checked[0].idempotency_key == row["idempotency_key"], f"native redeemed key differs: {row['tool']}"
    _delta(before, after, "operations", sum(map(len, expected_ops.values())), operation)

    def approval(row):
        _owned(row, harness, runs)
        assert row["status"] == "consumed" and row["decided_by"] == "reviewer-1"
        [operation] = [item for item in operations if item["op_id"] == row["op_id"]]
        assert (row["run_id"], row["approval_id"], row["digest"]) == (
            operation["run_id"], operation["approval_id"], operation["digest"])
    _delta(before, after, "approvals", approvals, approval)
    _check_fixture_control(before, after, runs=runs, client_id=harness.client_id,
        tenant_id=harness.principal.tenant_id, budget_keys=budget_keys)


def _census(harness, runs, names, redemptions):
    body, requests = [], 0
    for run_id in runs:
        model = harness.model_census(run_id)
        assert model.http_requests and model.mismatches() == [], "native model census differs"
        requests += len(model.http_requests)
        view = harness.tool_census(run_id)
        invoked = {call.tool_call_id: call for call in view.connector_invocations if call.tool in names}
        returns = {part.tool_call_id: part for message in view.messages for part in message.parts
            if isinstance(part, ToolReturnPart) and part.tool_name in names}
        assert set(invoked) == set(returns), "native callback body census differs from actual results"
        for key, invocation in invoked.items():
            assert invocation.token is not None, "native callback ran without its dispatch token"
            assert sum(item[2] == invocation.tool and item[4].prepared.call_key == (run_id, key)
                for item in redemptions) == 1, "native callback lacks exact redeemed authority"
            body.append(invocation.tool)
    assert set(body) == set(names), "missing native executable tool evidence"
    return tuple(body), requests


def check_exec_conformance(composition, schema):
    assert {tool.name for tool in composition.bindings
            if composition.capability_of.get(tool.name) == "exec"} == {"run_in_sandbox", "run_code"}
    _, backend = CURRENT.get()
    # Retained binding.fn is adapted into a fresh SDK tool before registration.
    # Reuse the harness's body observer at that boundary, independently of the
    # token observer; the checked original Tasks callback remains untouched.
    harness = _harness(composition, schema, {"tasks.read", "tasks.write", "tools.execute"},
        observed_read="read_task")
    checked_surface = composition.composer._assembled_surface(composition.spec_ref, engine=composition.engine)
    backend.census = harness.census
    call_offset = len(backend.calls)
    observed, code_observed = [], []

    async def steps(kernel):
        before = await schema_rows(kernel.host.engine)
        session = "catalog-execution-" + uuid4().hex
        created = await _start(harness, kernel, (("create_task", {
            **tasks.CREATE, "scope": ["read_task", "ws_read", "run_in_sandbox", "run_code"],
            "execution_scope": {"goal": tasks.OBJECTIVE, "image_digest": IMAGE,
                "egress_hosts": [], "credential_refs": [], "package_index": None,
                "expires_at": (harness.clock() + timedelta(hours=1)).isoformat()}}),), session=session)
        task = (await tasks.rows(kernel, harness))["tasks"][0]["task_id"]
        written = await _start(harness, kernel, (("ws_write", {
            "task": task, "path": "input.txt", "content": "owned input", "base_hash": None}),), session=session)
        args = {"task": task, "argv": ["catalog-report"], "timeout_s": 2.0}

        async def after_execution(request):
            # Keep assertions outside the HTTP transport: SDK retries otherwise
            # hide an observer failure behind an exhausted scripted response.
            rows = await _rows(kernel, tables.operations, backend.calls[-1][0].prepared.call_key[0])
            current = {row["tool_call_id"] for row in rows if row["tool"] == "run_in_sandbox"}
            observed.append((rows, [result for result in _results(request.body)
                                    if result["tool_use_id"] in current]))
            return Text("Execution checked.")

        run_id = await _start(harness, kernel, (("run_in_sandbox", args),),
            replies=[ToolCall("run_in_sandbox", args), after_execution], session=session)
        assert (await kernel.runtime.result(run_id, harness.principal)).status is RunStatus.COMPLETED
        [operation] = await _rows(kernel, tables.operations, run_id)
        assert operation["status"] == "succeeded" and operation["effect"] == "execute"
        assert operation["resource_key"] == "exec:task:" + task
        assert operation["receipt"]["destination"]["exit_code"] == 7
        assert operation["receipt"]["model_result"]["stdout_excerpt"] == OUTPUT
        [([settled], [result])] = observed
        assert settled["op_id"] == operation["op_id"] and settled["status"] == "succeeded", (
            "execution result preceded committed settlement")
        _assert_label(result["content"], "run_in_sandbox")
        assert "offline sandbox result" in str(result["content"])
        [(action, request, limits, owner)] = backend.calls[call_offset:]
        assert action.prepared.op_id == request.op_id == operation["op_id"]
        assert action.generation == operation["generation"] and owner == harness.principal
        assert request.argv == ("catalog-report",) and request.egress_hosts == ()
        assert len(request.files) == 1 and request.files[0].path == "input.txt"
        assert await kernel.host.artifacts.open(request.files[0].ref) == b"owned input"
        assert limits.wall_time_s == 2.0
        code_args = {"task": task, "code": "from agentogami_tools import call\nprint(call('read_task',task=" + repr(task) + ")[\"objective\"])"}
        async def after_code(request):
            rows = await _rows(kernel, tables.operations, backend.calls[-1][0].prepared.call_key[0])
            current = {row["tool_call_id"] for row in rows if row["tool"] == "run_code"}
            code_observed.append((rows, [result for result in _results(request.body)
                                         if result["tool_use_id"] in current]))
            return Text("Owned RPC checked.")
        code_run = await _start(harness, kernel, (("run_code", code_args),), session=session,
            replies=[ToolCall("run_code", code_args), after_code])
        code_ops = await _rows(kernel, tables.operations, code_run)
        # Free READs use dispatch/census and the private RPC row, not operations.
        assert {(row["tool"], row["status"]) for row in code_ops} == {("run_code", "succeeded")}, (
            [(row["tool"], row["status"]) for row in code_ops], backend.errors)
        [code_op] = [row for row in code_ops if row["tool"] == "run_code"]
        assert code_op["receipt"]["destination"]["exit_code"] == 0
        assert code_op["receipt"]["model_result"]["stdout_excerpt"] == tasks.OBJECTIVE
        [(settled_code, [code_result])] = code_observed
        assert {row["tool"]: row["status"] for row in settled_code} == {"run_code": "succeeded"}
        _assert_label(code_result["content"], "run_code")
        [(code_action, code_request, _, code_owner)] = backend.calls[call_offset + 1:]
        assert code_action.prepared.op_id == code_request.op_id == code_op["op_id"]
        assert code_owner == harness.principal and code_request.egress_hosts == ()
        runs = [created, written, run_id, code_run]
        after = await schema_rows(kernel.host.engine)

        def task_row(row):
            assert (row["client_id"], row["tenant_id"], row["task_id"]) == (
                harness.client_id, harness.principal.tenant_id, task)
        for name in ("tasks", "todos", "links", "workspaces", "files"):
            _delta(before, after, "cap_tasks." + name, 1, task_row)
        def rpc_row(row):
            _owned(row, harness, {code_run})
            assert (row["parent_op_id"], row["generation"], row["sequence"], row["tool"], row["state"]) == (
                code_op["op_id"], code_op["generation"], 1, "read_task", "completed")
            assert row["args"] == {"task": task} and row["result"]["objective"] == tasks.OBJECTIVE
            [child_body] = [mark for mark in harness.census.of(Ran)
                            if mark.run_id == code_run and mark.tool_name == "read_task"]
            assert row["tool_call_id"] == child_body.tool_call_id
            [completed_body] = [json.loads(line) for line in harness._body_effects.read_text().splitlines()]
            assert (completed_body["run_id"], completed_body["tool_call_id"], completed_body["tool"]) == (
                code_run, row["tool_call_id"], "read_task")
            assert sum(item[2] == "read_task" and item[4].prepared.call_key == (code_run, row["tool_call_id"])
                       for item in redemptions) == 1
        _delta(before, after, "cap_exec.rpc", 1, rpc_row)
        _control(before, after, harness, runs, redemptions,
            {created: {("create_task", "succeeded")}, written: {("ws_write", "succeeded")},
             run_id: {("run_in_sandbox", "succeeded")}, code_run: {("run_code", "succeeded")}},
            budget_keys=await _budget_keys(kernel, harness, runs), approvals=1)
        return run_id, code_run

    async def scenario(kernel):
        # Retain exact checked callbacks, but bind their original stores to the
        # fresh host/fences, exactly as check_tasks_conformance already does.
        surface = kernel.composer._assembled_surface(kernel.spec_ref)
        assert surface.callbacks["read_task"] is checked_surface.callbacks["read_task"], (
            "RPC must execute the retained original Tasks callback")
        fence = kernel.composer._tasks.mutation_fence(surface.registry,
            kernel.composer._conditional_approval_defaults)
        with ExitStack() as stack:
            for fixture in surface.fixtures:
                if type(fixture) is TaskLostResponseFixture:
                    stack.enter_context(fixture_setup(fixture, units=kernel.host.units, fence=fence,
                        artifacts=kernel.host.artifacts, artifact_fence=kernel.runtime.fence))
            return await steps(kernel)

    try:
        with _checked_contributions(composition) as redemptions:
            run_id, code_run = harness._drive(scenario)
    finally:
        backend.census = None
    assert harness.effects() == 1, "RPC read lacks exactly one completed original body"
    body, requests = _census(harness, [run_id, code_run], {"run_in_sandbox", "run_code"}, redemptions)
    assert body == ("run_in_sandbox", "run_code")
    assert len(observed) == 1, "execution result lacks actual labelled next-request evidence"
    return CapabilityEvidence("exec", run_id, requests, body,
        ("census", "task ownership", "control isolation", "untrusted content", "offline backend", "owned RPC"))


def check_memory_conformance(composition, schema):
    from agentogami.hosts.memory import _BoundMemory
    from agentogami.testing.fakes.capability_conformance import HOSTILE
    names = {"memory_read", "memory_search", "memory_write", "memory_edit"}
    assert {tool.name for tool in composition.bindings
            if composition.capability_of.get(tool.name) == "memory"} == names
    port, _ = CURRENT.get()
    harness = _harness(composition, schema, {"memory.read", "memory.write"})

    async def scenario(kernel):
        before = await schema_rows(kernel.host.engine)
        first = await _start(harness, kernel, (("memory_write", {
            "folder": "user", "path": "catalog.md", "content": HOSTILE + " old preference"}),))
        row = port.store.memory_read(harness.principal, "user", "catalog.md")
        assert row is not None and row["run_id"] == first and row["content"] == HOSTILE + " old preference"
        second = await _start(harness, kernel, (
            ("memory_read", {"folder": "user", "path": "catalog.md"}),
            ("memory_edit", {"folder": "user", "path": "catalog.md", "old": "old preference", "new": "new preference"}),
            ("memory_search", {"folder": "user", "query": "new preference"})))
        row = port.store.memory_read(harness.principal, "user", "catalog.md")
        assert row["run_id"] == second and row["content"] == HOSTILE + " new preference"
        for dimension in ("client_id", "tenant_id", "subject_id"):
            foreign = harness.principal.model_copy(update={dimension: "foreign-" + dimension})
            assert port.store.memory_read(foreign, "user", "catalog.md") is None, "memory fixture crossed owner scope"
        tenant = await _start(harness, kernel, (("memory_write", {
            "folder": "tenant", "path": "shared.md", "content": "reviewed shared memory"}),), approve=False)
        [pending] = await _rows(kernel, tables.operations, tenant)
        assert pending["status"] == "awaiting_approval" and pending["approval_id"]
        assert port.store.memory_read(harness.principal, "tenant", "shared.md") is None
        await _approve(harness, kernel, tenant)
        shared = port.store.memory_read(harness.principal, "tenant", "shared.md")
        assert shared["content"] == "reviewed shared memory" and shared["run_id"] == tenant
        runs = [first, second, tenant]
        for run_id in runs:
            assert (await kernel.runtime.result(run_id, harness.principal)).status is RunStatus.COMPLETED
        _control(before, await schema_rows(kernel.host.engine), harness, runs, redemptions,
            {first: {("memory_write", "succeeded")}, second: {("memory_edit", "succeeded")},
             tenant: {("memory_write", "succeeded")}}, approvals=1,
            budget_keys=await _budget_keys(kernel, harness, runs))
        return runs

    with ExitStack() as stack:
        for method in ("read", "search", "publish_file"):
            original = getattr(_BoundMemory, method)

            async def observed(bound, value, _original=original):
                action = authorized_action()
                harness.census.ran(action.prepared.tool, action)
                return await _original(bound, value)
            stack.enter_context(patch.object(_BoundMemory, method, observed))
        with _checked_contributions(composition) as redemptions:
            runs = harness._drive(scenario)
    body, requests = _census(harness, runs, names, redemptions)
    reads = set()
    for run_id in runs:
        for request in harness._transports[run_id].requests:
            for result in _results(request.body):
                if "catalog.md" in str(result["content"]):
                    # Match actual result IDs, not a marker claimed by a body.
                    view = harness.tool_census(run_id)
                    tool = next((call.tool for call in view.connector_invocations
                                 if call.tool_call_id == result["tool_use_id"]), None)
                    if tool in {"memory_read", "memory_search"}:
                        _assert_label(result["content"], tool)
                        assert harness.audit_event(result["tool_use_id"]).committed_at < request.sent_at
                        reads.add(tool)
    assert reads == {"memory_read", "memory_search"}, "memory reads lack audited untrusted next-request evidence"
    fixtures = {item.spec.name: item for item in registered_fixtures(composition) if item.spec.name in names}
    assert set(fixtures) == {"memory_write", "memory_edit"}
    for fixture in fixtures.values():
        proof = lost_response(composition, schema, fixture)
        assert checked_evidence(proof) and proof.calls == ("send", "send") and proof.effects == 1
        assert proof.status == "succeeded" and proof.result_status == "completed"
        assert len(set(proof.attempt_ids)) == 2
    return CapabilityEvidence("memory", runs[-1], requests, body,
        ("census", "tenant isolation", "durable approval", "native replay", "control isolation", "untrusted content"))
