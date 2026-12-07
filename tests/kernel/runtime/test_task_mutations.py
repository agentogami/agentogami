"""04.43: execute the shipped mutations through real dispatch and PostgreSQL."""
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from agentogami.capabilities.tasks.descriptor import TasksConfig, descriptor
from agentogami.hosts.task_schema import task_tables
from execute_harness import Call, StreamCensus, Turn
import test_tasks as task_test

pytestmark = pytest.mark.postgres
MUTATIONS = frozenset({"revise_task", "set_task_state", "todo_write"})


def mutation_rig(db, monkeypatch):
    monkeypatch.setattr(task_test, "TOOLS", task_test.TOOLS | MUTATIONS)
    rig, authority = task_test.task_rig(db, monkeypatch)
    task_test.task_start(rig)
    [task] = task_test.task_rows(rig)
    return rig, authority, task


def mutate_many(rig, calls, *, text="Change the constraint to Use Unicode café. because source corrected.", authenticated=True):
    args = [{} for _ in calls]
    rig.turns[:] = [Turn(calls=tuple(Call(tool, value) for (tool, _), value in zip(calls, args))), Turn(text="done")]
    rig.census = StreamCensus(rig.turns)
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            start = runtime._start_authenticated if authenticated else runtime.start
            run_id = await start(rig.principal(), rig.session_id, text, "mutation-"+uuid4().hex)
            for (_, arguments), value in zip(calls, args):
                value.update(arguments(run_id) if callable(arguments) else arguments)
            [lease] = await runtime.claim("mutation-worker", 1)
            assert lease.run_id == run_id
            await runtime.execute(lease)
            return run_id
    return rig.db.run(go)


def mutate(rig, tool, arguments, **kwargs):
    return mutate_many(rig, [(tool, arguments)], **kwargs)


def capability_rows(rig, name):
    async def go(engine):
        table = task_tables()[name].table
        async with engine.connect() as conn:
            return (await conn.execute(select(table).where(table.c.client_id == rig.client_id))).mappings().all()
    return rig.db.run(go)


def test_revise_task_conflicts_and_needs_user_source(runtime_db, monkeypatch):
    # Declaration-only probe; execution below uses the guarded runtime fixture.
    parts = descriptor.build(SimpleNamespace(store=object(), _task_artifacts=object(),
                                           config=SimpleNamespace(idempotency_window_s=600.0,
                                                                  # The real model's default (todo_write offered)
                                                                  todo_tool=TasksConfig.model_fields['todo_tool'].default)))
    assert MUTATIONS <= {binding.spec.name for binding in parts.tools}, "04.43 needs all three real mutation callbacks"
    rig, _, task = mutation_rig(runtime_db, monkeypatch)
    def proposal(run):
        return {"task": task["task_id"], "expected_revision": 0, "constraints": ["Use Unicode café."],
            "reason": "source corrected", "source_message": {"run_id": run, "idx": 0, "part": 0}}
    run = mutate(rig, "revise_task", proposal)
    [changed] = task_test.task_rows(rig)
    assert changed["constraints"] == ["Use Unicode café."] and changed["revision"] == 1
    assert changed["objective"] == task["objective"] and changed["source_message"] == task["source_message"]
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run})
    assert operation["status"] == "succeeded" and operation["args"]["reason"] == "source corrected"
    assert operation["args"]["source_message"]["run_id"] == run
    stale = mutate(rig, "revise_task", proposal)
    assert task_test.task_rows(rig)[0]["revision"] == 1
    assert all(row["status"] != "succeeded" for row in runtime_db.rows("operations", "run_id=:r", {"r": stale}))
    forged = mutate(rig, "revise_task", lambda run: {**proposal(run), "expected_revision": 1,
        "source_message": {"run_id": "forged", "idx": 0, "part": 0}})
    assert runtime_db.rows("operations", "run_id=:r", {"r": forged}) == []
    assert len(capability_rows(rig, "mutation_receipts")) == 1


def test_task_todo_native_reads_replaces_merges_and_preserves_noop_revision(runtime_db, monkeypatch):
    rig, _, task = mutation_rig(runtime_db, monkeypatch)
    task_id = task["task_id"]
    items = [{"id": "a", "content": " café ", "status": "pending"},
             {"id": "b", "content": "build", "status": "in_progress"}]
    first = mutate(rig, "todo_write", {"task": task_id, "todos": items})
    [todos] = capability_rows(rig, "todos")
    assert todos["revision"] == 1 and todos["items"] == [items[1], {**items[0], "content": "café"}], "native todo must use the approved Hermes normalization"
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": first})
    assert operation["receipt"]["destination"]["revision"] == 1 and operation["receipt"]["destination"]["summary"]["total"] == 2
    for arguments in ({"task": task_id}, {"task": task_id, "todos": [], "merge": True}):
        run = mutate(rig, "todo_write", arguments)
        [op] = runtime_db.rows("operations", "run_id=:r", {"r": run})
        assert op["status"] == "succeeded" and op["receipt"]["destination"]["revision"] == 1
        assert capability_rows(rig, "todos")[0]["revision"] == 1
    assert len(capability_rows(rig, "mutation_receipts")) == 2, "equivalent same-base noops share one truthful receipt"
    merged = mutate(rig, "todo_write", {"task": task_id, "merge": True,
        "todos": [{"id": "a", "content": "café", "status": "completed", "parent": "b"}]})
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": merged})
    assert op["receipt"]["destination"]["revision"] == 2 and op["receipt"]["destination"]["todos"][-1]["parent"] == "b"
    cleared = mutate(rig, "todo_write", {"task": task_id, "todos": []})
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": cleared})
    assert op["receipt"]["destination"]["todos"] == [] and op["receipt"]["destination"]["revision"] == 3
    assert capability_rows(rig, "todos")[0]["items"] == []
    assert task_test.task_rows(rig)[0]["revision"] == 0
    restored = mutate(rig, "todo_write", {"task": task_id, "todos": items})
    [restored_op] = runtime_db.rows("operations", "run_id=:r", {"r": restored})
    assert restored_op["receipt"]["destination"]["todos"] == operation["receipt"]["destination"]["todos"]
    assert restored_op["idempotency_key"] != operation["idempotency_key"], "ABA must bind the new base revision"
    assert restored_op["receipt"]["destination"]["revision"] == 4


def test_task_revision_accepts_authenticated_history_and_semantic_changes(runtime_db, monkeypatch):
    rig, _, task = mutation_rig(runtime_db, monkeypatch)
    run = mutate(rig, "revise_task", {"task": task["task_id"], "expected_revision": 0,
        "constraints": ["A semantic clarification authorized by the original user."],
        "done_criteria": ["A report satisfying that clarification."],
        "reason": "Clarify the requested report", "source_message": task["source_message"]})
    [changed] = task_test.task_rows(rig)
    assert changed["revision"] == 1, "an earlier authentic user source remains valid without a verbatim substring rule"
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run})
    assert op["status"] == "succeeded" and op["preconditions"]["source_message"] == task["source_message"]


@pytest.mark.parametrize("revoked", ["requester", "policy", "cancel"])
def test_task_receipt_retry_rechecks_current_authority_before_return(runtime_db, monkeypatch, revoked):
    from contextlib import asynccontextmanager
    from agentogami.kernel.compose import Composer
    from agentogami.kernel.dispatch.capability import authorized_action
    from agentogami.testing.fakes.connector import ResponseLost
    rig, authority, task = mutation_rig(runtime_db, monkeypatch)
    original = Composer.__init__
    state = {"sends": 0, "lost": False}
    def wired(self, **kwargs):
        real_units = kwargs["units"]
        @asynccontextmanager
        async def losing_units(scope):
            action = authorized_action()
            target = action is not None and action.prepared.tool == "todo_write"
            if target:
                state["sends"] += 1
                if state["sends"] == 2:
                    if revoked == "requester":
                        authority.scopes = frozenset()
                    elif revoked == "policy":
                        from agentogami.contracts import PolicySpec
                        from agentogami.kernel.policy.revisions import record_revision
                        async with real_units(scope) as policy_unit:
                            await record_revision(policy_unit, rig.client_id,
                                PolicySpec(controls=[{"mode": "read_only", "tool": "todo_write"}]),
                                author="policy-test", effective_at=rig.clock())
                    else:
                        from agentogami.kernel.state import tables
                        async with rig.probe.engine.begin() as conn:
                            await conn.execute(tables.runs.update().where(tables.runs.c.run_id == action.prepared.call_key[0]).values(cancel_requested=True))
            async with real_units(scope) as unit:
                yield unit
            if target and not state["lost"]:
                state["lost"] = True
                raise ResponseLost("receipt committed before reply was lost")
        kwargs["units"] = losing_units
        original(self, **kwargs)
    monkeypatch.setattr(Composer, "__init__", wired)
    run = mutate(rig, "todo_write", {"task": task["task_id"], "todos": []})
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run})
    assert state["sends"] == 2 and len(capability_rows(rig, "mutation_receipts")) == 1
    assert op["status"] == "unknown", "receipt access must recheck current authority after followup admission"
    assert rig.result(run).status.value == "needs_reconciliation"


def test_task_state_lifecycle_requires_cas_and_refuses_unverified_completion(runtime_db, monkeypatch):
    rig, _, task = mutation_rig(runtime_db, monkeypatch)
    task_id = task["task_id"]
    for expected, state, reason in ((0, "active", "begin"), (1, "waiting", "input"),
                                    (2, "active", "input received"), (3, "verifying", "check evidence")):
        run = mutate(rig, "set_task_state", {"task": task_id, "expected_revision": expected,
            "state": state, "reason": reason})
        [changed] = task_test.task_rows(rig)
        assert changed["state"] == state and changed["revision"] == expected+1, "task lifecycle must persist a CAS transition"
        [op] = runtime_db.rows("operations", "run_id=:r", {"r": run})
        assert op["status"] == "succeeded"
    for state in ("done", "partial", "recovering", "open"):
        run = mutate(rig, "set_task_state", {"task": task_id, "expected_revision": 4,
            "state": state, "reason": "the model says verified"})
        assert task_test.task_rows(rig)[0]["state"] == "verifying"
        assert all(op["status"] != "succeeded" for op in runtime_db.rows("operations", "run_id=:r", {"r": run}))
    assert len(capability_rows(rig, "mutation_receipts")) == 4


@pytest.mark.parametrize("equivalent", [False, True])
def test_task_native_concurrent_preparations_cas_once_and_dedupe_normalized_todos(runtime_db, monkeypatch, equivalent):
    import asyncio
    from agentogami.hosts.tasks import TaskPreflight
    rig, _, task = mutation_rig(runtime_db, monkeypatch)
    original = TaskPreflight.prepare
    arrived = 0
    both = asyncio.Event()
    tool = "todo_write" if equivalent else "revise_task"
    async def prepare(self, identity, spec, context, registry, args=None):
        nonlocal arrived
        result = await original(self, identity, spec, context, registry, args=args)
        if spec.name == tool:
            arrived += 1
            if arrived == 2:
                both.set()
            await asyncio.wait_for(both.wait(), timeout=10)
        return result
    monkeypatch.setattr(TaskPreflight, "prepare", prepare)
    def arguments(value):
        def given(run):
            if equivalent:
                return {"task": task["task_id"], "todos": [{"id": "a", "content": value, "status": "pending"}]}
            return {"task": task["task_id"], "expected_revision": 0, "constraints": [value],
                "reason": "concurrent edit", "source_message": {"run_id": run, "idx": 0, "part": 0}}
        return given
    run = mutate_many(rig, [(tool, arguments(" first " if equivalent else "first")),
                            (tool, arguments("first" if equivalent else "second"))])
    ops = runtime_db.rows("operations", "run_id=:r", {"r": run})
    assert arrived == 2 and len(ops) == 2
    assert sum(op["status"] == "succeeded" for op in ops) == (2 if equivalent else 1)
    assert len({op["idempotency_key"] for op in ops}) == (1 if equivalent else 2)
    assert len(capability_rows(rig, "mutation_receipts")) == 1
    row = capability_rows(rig, "todos")[0] if equivalent else task_test.task_rows(rig)[0]
    assert row["revision"] == 1


def test_task_continuation_retains_ended_authenticated_origin_attribution(runtime_db, monkeypatch):
    rig, _, task = mutation_rig(runtime_db, monkeypatch)
    async def end(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime._end_session(rig.principal(), rig.session_id)
    runtime_db.run(end)
    rig.session_id = task["task_session_id"]
    run = mutate(rig, "revise_task", {"task": task["task_id"], "expected_revision": 0,
        "done_criteria": ["The clarified report is complete."], "reason": "Continue the original request",
        "source_message": task["source_message"]})
    assert task_test.task_rows(rig)[0]["revision"] == 1
    [op] = runtime_db.rows("operations", "run_id=:r", {"r": run})
    assert op["status"] == "succeeded" and op["preconditions"]["source_message"] == task["source_message"]


def test_task_revision_cannot_attribute_service_kind_to_same_named_human(runtime_db, monkeypatch):
    from agentogami.contracts import PrincipalKind
    rig, _, task = mutation_rig(runtime_db, monkeypatch)
    service = rig.principal().model_copy(update={"kind": PrincipalKind.SERVICE})
    monkeypatch.setattr(rig, "principal", lambda: service)
    rig.session_id = task["task_session_id"]
    run = mutate(rig, "revise_task", {"task": task["task_id"], "expected_revision": 0,
        "constraints": ["service attribution"], "reason": "claim the human's request",
        "source_message": task["source_message"]})
    assert runtime_db.rows("operations", "run_id=:r", {"r": run}) == [], "same subject text cannot turn a service into its historical human author"
    assert task_test.task_rows(rig)[0]["revision"] == 0


@pytest.mark.parametrize("attack", ["agent_origin", "assistant_part", "missing_part", "unlinked_session", "other_subject", "blank_reason", "objective", "caller_facts"])
def test_task_revision_source_and_immutable_boundaries_reject_without_effect(runtime_db, monkeypatch, attack):
    rig, _, task = mutation_rig(runtime_db, monkeypatch)
    source = dict(task["source_message"])
    if attack in {"agent_origin", "unlinked_session", "other_subject"}:
        session, principal = rig.session_id, rig.principal()
        if attack == "unlinked_session":
            rig.session_id += "-unlinked"
        if attack == "other_subject":
            rig.session_id += "-member-source"
            member = principal.model_copy(update={"subject_id": "member"})
            async def grant(engine):
                table = task_tables()["tasks"].table
                async with engine.begin() as conn:
                    await conn.execute(table.update().where(table.c.task_id == task["task_id"]).values(members=["member"]))
            runtime_db.run(grant)
            monkeypatch.setattr(rig, "principal", lambda: member)
        previous = mutate(rig, "todo_write", {"task": task["task_id"]}, authenticated=attack != "agent_origin")
        source = {"run_id": previous, "idx": 0, "part": 0}
        rig.session_id = session
        monkeypatch.setattr(rig, "principal", lambda: principal)
    elif attack == "assistant_part":
        source["idx"] = 1
    elif attack == "missing_part":
        source["part"] = 100
    args = {"task": task["task_id"], "expected_revision": 0, "constraints": ["changed"],
        "reason": "clarify", "source_message": source}
    if attack == "blank_reason":
        args["reason"] = "  "
    if attack == "objective":
        args["objective"] = "forged replacement"
    if attack == "caller_facts":
        args["base_hash"] = "0"*64
    run = mutate(rig, "revise_task", args)
    assert runtime_db.rows("operations", "run_id=:r", {"r": run}) == []
    [current] = task_test.task_rows(rig)
    assert current["revision"] == 0 and current["constraints"] == []
    assert current["objective"] == task["objective"] and current["source_message"] == task["source_message"]


@pytest.mark.parametrize("relation", ["member", "stranger", "foreign_tenant", "revoked_member"])
def test_task_mutation_current_acl_scopes_each_native_callback(runtime_db, monkeypatch, relation):
    from agentogami.hosts.auth import Authenticator
    from agentogami.kernel.policy.authority import CurrentIdentity

    rig, authority, task = mutation_rig(runtime_db, monkeypatch)
    principal = rig.principal()
    if relation in {"member", "revoked_member"}:
        async def members(engine):
            table = task_tables()["tasks"].table
            async with engine.begin() as conn:
                await conn.execute(table.update().where(table.c.task_id == task["task_id"]).values(
                    members=["member"] if relation == "member" else []))
        runtime_db.run(members)
    caller = principal.model_copy(update={"tenant_id": "foreign"} if relation == "foreign_tenant" else
        {"subject_id": "member" if relation in {"member", "revoked_member"} else "stranger"})
    # Switching callers must retain the creator's independent current identity:
    # activating the task rechecks its creator as well as the member requester.
    authenticator = Authenticator((), identities=(CurrentIdentity(principal, frozenset()),
                                                 CurrentIdentity(caller, frozenset())))
    monkeypatch.setattr(authority, "current", authenticator.current)
    monkeypatch.setattr(rig, "principal", lambda: caller)
    async def identities(engine):
        for actor in (principal, caller):
            current = await authority.current(actor.client_id, actor.tenant_id, actor.subject_id)
            assert current is not None and current.principal == actor
    runtime_db.run(identities)
    rig.session_id += "-"+relation
    for tool, fields in (("revise_task", {"constraints": ["member clarification"], "reason": "clarify"}),
                         ("set_task_state", {"state": "active", "reason": "begin"}),
                         ("todo_write", {"todos": [{"id": "a", "content": "member work", "status": "pending"}]})):
        expected = task_test.task_rows(rig)[0]["revision"]
        def args(run):
            result = {"task": task["task_id"], **fields}
            if tool != "todo_write": result["expected_revision"] = expected
            if tool == "revise_task": result["source_message"] = {"run_id": run, "idx": 0, "part": 0}
            return result
        run = mutate(rig, tool, args)
        operations = runtime_db.rows("operations", "run_id=:r", {"r": run})
        assert bool(operations) == (relation == "member")
        assert all(op["status"] == "succeeded" for op in operations), (tool, operations)
    assert len(capability_rows(rig, "mutation_receipts")) == (3 if relation == "member" else 0)


def test_task_member_activation_requires_current_creator_identity(runtime_db, monkeypatch):
    from agentogami.hosts.auth import Authenticator
    from agentogami.kernel.policy.authority import CurrentIdentity

    rig, authority, task = mutation_rig(runtime_db, monkeypatch)
    creator = rig.principal()
    member = creator.model_copy(update={"subject_id": "member"})
    async def grant(engine):
        table = task_tables()["tasks"].table
        async with engine.begin() as conn:
            await conn.execute(table.update().where(table.c.task_id == task["task_id"]).values(members=["member"]))
    runtime_db.run(grant)
    authenticator = Authenticator((), identities=(CurrentIdentity(member, frozenset()),))
    monkeypatch.setattr(authority, "current", authenticator.current)
    monkeypatch.setattr(rig, "principal", lambda: member)
    rig.session_id += "-member-revoked-creator"
    async def identities(engine):
        assert await authority.current(creator.client_id, creator.tenant_id, creator.subject_id) is None
        current = await authority.current(member.client_id, member.tenant_id, member.subject_id)
        assert current is not None and current.principal == member
    runtime_db.run(identities)
    run = mutate(rig, "set_task_state", {"task": task["task_id"], "expected_revision": 0,
        "state": "active", "reason": "member requests activation"})
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run})
    assert operation["status"] == "failed"
    assert operation["receipt"]["model_result"] == "Task authorization or revision changed; read and propose again."
    [stored] = task_test.task_rows(rig)
    assert stored["state"] == "open" and stored["revision"] == 0
    assert capability_rows(rig, "mutation_receipts") == []


def test_task_mutation_meeting_a_held_policy_lock_is_a_busy_no_effect_failure(runtime_db, monkeypatch):
    """reference run 9's hang fix bounds the policy lock (wait 2 s, then a retryable busy). The mutation fence
    (`TaskPreflight.mutation_fence` -> `current_revision`) meets a publisher holding it EXCLUSIVE before any write: the
    refusal provably did nothing, so todo_write is a no-effect failure the model may retry, never an UNKNOWN operation
    that stops the run needs_reconciliation (design 7.6). Plant: the busy refusal escapes the tool as a raw error."""
    import agentogami.hosts.tasks as hosts_tasks
    from agentogami.testing.lock_busy import contended
    rig, _, task = mutation_rig(runtime_db, monkeypatch)
    seen = []
    monkeypatch.setattr(hosts_tasks, "current_revision", contended(hosts_tasks.current_revision, rig.client_id, seen=seen))
    run = mutate(rig, "todo_write", {"task": task["task_id"], "todos": [{"id": "a", "content": "x", "status": "pending"}]})
    assert len(seen) == 1 and seen[0] is not None, "the fence never met the held lock"
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run})
    assert operation["status"] == "failed", operation["status"]
    assert "busy" in operation["receipt"]["model_result"]
    assert rig.result(run).status.value == "completed"
    assert capability_rows(rig, "todos")[0]["revision"] == 0 and capability_rows(rig, "mutation_receipts") == []
