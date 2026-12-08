"""A write of unknown outcome anywhere in a run's tree stops the conversation as the run's own does.

Invariant 6 and design 7.1's stopping rule: `completed`, `failed` and `limit_reached` require that no write is admitted or
unknown; an unknown outcome gives `needs_reconciliation`, which holds the session (one nonterminal run, I10), so the next
start is refused (`session_busy`, `resolve_first` with supersede) until the write is resolved and the run resumed. Before
the rule read only the run's own operations. A delegated child records its writes under its own run id, in its own
session (`child_<id>`), so a child cancelled while its write was in flight (the write's outcome then `unknown`) handed the
parent a finished receipt, the parent went on, ended `failed`, and the next message in the conversation was admitted:
its model could do the write again (the review's I1, second half).

The rig: the root delegates; the child's one write blocks; the person cancels the child by its id; the write then returns
with the outcome under test; the root's next model request fails at the provider. Every request is counted by the census.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from execute_harness import Call, Rig, Turn, spec
from runtime_harness import NOW, Ports, make_runtime, new_id, principal, run_values
from sqlalchemy import select
from test_dispatch_admission import Authority
from test_failed_turn_words import ASK, FailingCensus, _user_texts

from agentogami.contracts import (
    AgentSpec, ApprovalNever, Conflict, ConflictKind, OperationResolution, OutcomeKind, ToolCost, ToolOutcome,
)
from agentogami.kernel.budget.children import ChildAdmission
from agentogami.kernel.compose.run_specs import resolve_run_spec
from agentogami.kernel.dispatch.children import ChildAdmissionAuthorization, delegate_binding
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables

pytestmark = pytest.mark.postgres

WRITE = "probe.write"


def _outcome(kind: str) -> ToolOutcome:
    if kind == "unknown":
        return ToolOutcome(kind=OutcomeKind.UNCERTAIN, receipt=None, model_result="outcome unknown", artifact_refs=(),
                           usage=None)
    if kind == "failed":
        return ToolOutcome.no_effect_failure(receipt={"written": False}, model_result="not written")
    return ToolOutcome.success(receipt={"written": True}, model_result="written")


def _tree_rig(runtime_db: Any, monkeypatch: Any, outcome: str, *, fail: set[int], after: list[Turn] = ()) -> tuple[Rig, dict]:
    """The rig and its shared state (`state['go']` drives the first turn; see the module docstring)."""
    import ask_probe_tools
    from agentogami.testing.reference.writes import DESTINATION
    from test_dispatch_admission import write_fixture

    state: dict[str, Any] = {"children": []}
    ref = None

    async def child_write(action, context):
        if DESTINATION.get() is not None:   # the reviewed fixture's transport seam
            await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt={"written": True}, model_result="written")
        state["entered"].set()
        await state["write_return"].wait()
        return _outcome(outcome)

    declaration = ask_probe_tools.write.spec.model_copy(update={"approval": ApprovalNever(), "cost": ToolCost(per_call=19)})
    monkeypatch.setattr(ask_probe_tools, "write", ask_probe_tools.write.model_copy(update={
        "spec": declaration, "fn": child_write,
        "fixtures": (write_fixture(declaration, child_write, {"key": "0"}, "probe:0", {"key": "0"}),)}))

    async def parent_turn(sent):
        return Turn(calls=(Call("delegate", {"spec_ref": ref.model_dump(mode="json"), "input": "write the note"},
                                id="tree-child"),))

    turns = [parent_turn, Turn(calls=(Call(WRITE, {"key": "child-call"}),)), Turn(text="parent done"), *after]
    rig = Rig(runtime_db, turns, allowed_tools=frozenset({"delegate", WRITE}), agent=spec(),
              scopes=frozenset({"tools.write"}))
    rig.census = FailingCensus(turns, fail)
    authority = Authority(rig)
    child_spec = spec(tools=("ask_probe_tools",), profile="act")

    async def wired(engine, client):
        nonlocal ref
        runtime = await rig.wired(engine, client, authority=authority)
        runtime._run_spec_resolver = resolve_run_spec
        composer = runtime._assembler
        raw = child_spec.model_dump(mode="json")
        raw.update(name="tree-child", version="2.0.0")
        ref = await composer.register(AgentSpec.model_validate(raw))
        built_child = await composer.assemble(ref)

        class PinnedAssemblies:
            async def assemble(self, requested):
                return built_child if requested == ref else await composer.assemble(requested)

            def __getattr__(self, name):
                return getattr(composer, name)

        runtime._assembler = PinnedAssemblies()

        async def lookup(key):
            return await runtime._lookup_child(rig.client_id, key)

        async def starter(*args):
            child = await runtime.start_child(*args)
            state["children"].append(child)
            state["created"].set()
            return child

        async def waiter(deps, child):
            await state["proceed"].wait()   # the receipt is read only once the child's write has its outcome
            return await runtime._wait_child(deps, child)

        def factory():
            def scope_for(deps, ref, action):
                return deps.scope.narrow(tools={WRITE}, depth=deps.scope.depth + 1,
                    limits=deps.scope.limits.model_copy(update={"spend": deps.scope.limits.spend * 8 // 10}))

            async def policy(uow, parent, deps, action, ref):
                return ChildAdmission(scope_for(deps, ref, action), 2)

            declaration, tool = delegate_binding(starter=starter, lookup=lookup, child_scope=scope_for, waiter=waiter)
            runtime._child_authorize = ChildAdmissionAuthorization(declaration, authority,
                allowed_specs=(ref,), max_depth=1, scope_policy=policy)
            return declaration, tool

        composer._delegate = factory   # explicit test assembly; production keeps delegation off
        return runtime

    async def first_turn(runtime) -> str:
        """The root's turn: delegate, the child's write blocks, the child is cancelled, the write returns `outcome`."""
        for name in ("created", "entered", "write_return", "proceed"):
            state[name] = asyncio.Event()
        root = await runtime.start(rig.principal(), rig.session_id, ASK, new_id("key"))
        [lease] = await runtime.claim("tree-parent-worker", 1)
        parent_task = asyncio.create_task(runtime.execute(lease))
        child_task = None
        try:
            await asyncio.wait_for(state["created"].wait(), 10)
            [child_lease] = await runtime.claim("tree-child-worker", 1)
            child_task = asyncio.create_task(runtime.execute(child_lease))
            await asyncio.wait_for(state["entered"].wait(), 10)
            await runtime.cancel(state["children"][0], rig.principal())   # the person stops the child by its id
            await asyncio.gather(child_task, return_exceptions=True)
            state["write_return"].set()

            async def settled():
                while True:
                    async with runtime._units(lease.scope) as uow:
                        statuses = (await uow.session.execute(select(tables.operations.c.status).where(
                            tables.operations.c.run_id == state["children"][0]))).scalars().all()
                    if statuses and "admitted" not in statuses:
                        return statuses
                    await asyncio.sleep(.02)

            state["child_ops"] = await asyncio.wait_for(settled(), 5)
            state["proceed"].set()
            await asyncio.wait_for(asyncio.gather(parent_task, return_exceptions=True), 10)
        finally:
            for event in ("write_return", "proceed"):
                state[event].set()
            for task in (parent_task, child_task):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(*(task for task in (parent_task, child_task) if task is not None), return_exceptions=True)
        return root

    state["wired"], state["first_turn"] = wired, first_turn
    return rig, state


async def _next_start(runtime, rig: Rig, *, supersede: bool = False) -> str | Conflict:
    try:
        return await runtime.start(rig.principal(), rig.session_id, "please continue", new_id("key"), supersede=supersede)
    except Conflict as conflict:
        return conflict


def test_a_childs_unknown_write_stops_the_next_start(runtime_db, monkeypatch) -> None:
    """The attack: the child's write ends `unknown`. The root stops at the step boundary after the receipt, before another
    model request, as `needs_reconciliation` (recorded on its row and its segment), and the next message in the conversation
    is refused, with and without supersede; nothing is sent, so the person's words are not carried either."""
    rig, state = _tree_rig(runtime_db, monkeypatch, "unknown", fail={2})

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await state["wired"](engine, client)
            root = await state["first_turn"](runtime)
            return root, await _next_start(runtime, rig), await _next_start(runtime, rig, supersede=True)

    root, plain, superseding = runtime_db.run(go)
    assert state["child_ops"] == ["unknown"]
    [child] = state["children"]
    assert runtime_db.run_row(child)["status"] == "cancelled"
    row = runtime_db.run_row(root)
    assert row["status"] == "needs_reconciliation", row["status"]
    assert [segment["end_reason"] for segment in runtime_db.segments(root)] == ["needs_reconciliation"]
    assert isinstance(plain, Conflict) and plain.kind is ConflictKind.SESSION_BUSY, plain
    assert isinstance(superseding, Conflict) and superseding.kind is ConflictKind.RESOLVE_FIRST, superseding
    assert len(rig.census.requests) == 2, "the root sent another model request after its child's unknown write"
    assert len(runtime_db.rows("runs", "session_id=:s", {"s": rig.session_id})) == 1, "a refused start wrote a run"


@pytest.mark.parametrize("outcome", ["failed", "succeeded"])
def test_a_childs_known_write_does_not_stop_the_next_start(runtime_db, monkeypatch, outcome) -> None:
    """The control: the same tree with a known outcome (`failed`: no effect; `succeeded`). The root goes on, its next request
    fails at the provider, it ends `failed`, and the next message is admitted and carries the person's words (the
    root's own `delegate` call is a write, so the caution line is there either way)."""
    rig, state = _tree_rig(runtime_db, monkeypatch, "failed" if outcome == "failed" else "succeeded", fail={2},
                           after=[Turn(text="Checked.")])

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await state["wired"](engine, client)
            root = await state["first_turn"](runtime)
            started = await _next_start(runtime, rig)
            if isinstance(started, str):
                [lease] = await runtime.claim("next-worker", 1)
                await runtime.execute(lease)
            return root, started

    root, started = runtime_db.run(go)
    assert state["child_ops"] == [outcome]
    assert runtime_db.run_row(root)["status"] == "failed"
    assert isinstance(started, str), started
    assert runtime_db.run_row(started)["status"] == "completed"
    carried = [text for text in _user_texts(rig.census.bodies()[3]) if ASK in text]
    assert len(carried) == 1, "the failed turn's words reach the next turn"


def test_resolving_the_childs_unknown_write_lets_the_conversation_go_on(runtime_db, monkeypatch) -> None:
    """The existing route: the unknown child write is resolved (dispatch's one resolution writer), the root is resumed
    explicitly and finishes its turn with one more model request; the next message is then admitted. Resuming before the
    resolution stops the root again without a model request."""
    from agentogami.hosts.auth import Authenticator
    from agentogami.kernel.dispatch.resolution import OperatorQueue
    from agentogami.kernel.policy.authority import CurrentIdentity
    from agentogami.kernel.state import SqlUnitOfWorkFactory

    rig, state = _tree_rig(runtime_db, monkeypatch, "unknown", fail=set(), after=[Turn(text="Hello again.")])
    operator = rig.principal().model_copy(update={"subject_id": "operator", "scopes": frozenset({"operator"})})

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await state["wired"](engine, client)
            root = await state["first_turn"](runtime)
            assert (await runtime.result(root, rig.principal())).status.value == "needs_reconciliation"
            # Too early: nothing resolved yet, so the resumed root stops again before any model request.
            await runtime.resume(root, rig.principal())
            [early] = await runtime.claim("early-worker", 1)
            await runtime.execute(early)
            assert (await runtime.result(root, rig.principal())).status.value == "needs_reconciliation"
            assert len(rig.census.requests) == 2
            async with runtime._units(early.scope) as uow:
                [op_id] = (await uow.session.execute(select(tables.operations.c.op_id).where(
                    tables.operations.c.run_id == state["children"][0]))).scalars().all()
            queue = OperatorQueue(SqlUnitOfWorkFactory(engine),
                                  Authenticator((), identities=[CurrentIdentity(operator, frozenset())]), clock=rig.clock)
            await queue.resolve_operation(op_id, OperationResolution.NOT_APPLIED, {"note": "checked"}, operator)
            await runtime.resume(root, rig.principal())
            [lease] = await runtime.claim("resumed-worker", 1)
            await runtime.execute(lease)
            started = await _next_start(runtime, rig)
            if isinstance(started, str):
                [lease] = await runtime.claim("next-worker", 1)
                await runtime.execute(lease)
            return root, started

    root, started = runtime_db.run(go)
    assert runtime_db.run_row(root)["status"] == "completed"
    assert isinstance(started, str), started
    assert runtime_db.run_row(started)["status"] == "completed"
    assert len(rig.census.requests) == 4


def _seeded_tree(runtime_db: Any, *, root_status: str, workspace: str | None = None) -> tuple[str, str, str, str]:
    """A root run of `u1` and its delegated child, written by hand, the child holding one write of unknown outcome; and the
    same person's root run in another conversation with an unknown write of its own (which no read of this tree may name).
    Returns (client, root, child, the child's op id)."""
    from sqlalchemy import insert
    from test_failed_turn_words import text_now

    client = new_id("client")
    attribution = {} if workspace is None else {"workspace_id": workspace, "workspace_owner_subject_id": "u1"}
    root = run_values(new_id("session"), root_status, client_id=client)
    child = {**run_values("child_x", "cancelled", client_id=client), "root_run_id": root["run_id"],
             "parent_run_id": root["run_id"]}
    child["session_id"] = "child_" + child["run_id"]
    other = run_values(new_id("session"), "needs_reconciliation", client_id=client)
    for row in (root, child, other):
        runtime_db.execute(insert(tables.runs).values({**row, **attribution}))
    op_ids = []
    for run in (child, other):
        op_ids.append("op_" + new_id("op"))
        runtime_db.execute(insert(tables.operations).values(
            client_id=client, tenant_id="t1", op_id=op_ids[-1], run_id=run["run_id"], tool_call_id="call_" + new_id("c"),
            tool="write_note", tool_version="1", effect="write_idempotent", args={"text": "the note"},
            resource_key="note:" + new_id("n"), preconditions={}, description="Write the note", digest="d" * 64,
            idempotency_key="k" + new_id("k"), status="unknown", generation=0, admitted_at=text_now(), receipt=None,
            completed_at=None))
    return client, root["run_id"], child["run_id"], op_ids[0]


def test_the_person_sees_and_resolves_the_childs_unknown_write_from_the_root_run(runtime_db) -> None:
    """'s route for the root run Studio shows (`GET /api/runs/{root}/unknown`) lists the unknown write of the root's
    delegated child, never another conversation's; the person resolves it by its op id, and the root's tree then holds no
    unresolved write. Before the list was empty, so a root stopped by its child had nothing to resolve."""
    import hashlib
    from types import SimpleNamespace

    from fastapi import FastAPI

    from agentogami.hosts.auth import Authenticator
    from agentogami.hosts.unknown_routes import unknown_router
    from agentogami.kernel.policy.authority import CurrentIdentity
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    from agentogami.kernel.state.repositories import OperationRepository

    client, root, child, op_id = _seeded_tree(runtime_db, root_status="needs_reconciliation", workspace="ws_" + new_id("w"))
    person = principal(client_id=client)
    authenticator = Authenticator([(hashlib.sha256(b"person-token").digest(), person)],
                                  identities=[CurrentIdentity(person, frozenset())])
    headers = {"Authorization": "Bearer person-token"}

    async def go(engine):
        units = SqlUnitOfWorkFactory(engine)
        app = FastAPI()
        app.include_router(unknown_router(SimpleNamespace(host=SimpleNamespace(units=units), clock=lambda: NOW),
                                          authenticator))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            listed = await api.get(f"/api/runs/{root}/unknown", headers=headers)
            async with units(scope_of(person)) as uow:
                before = await OperationRepository(uow.session, uow.scope).has_unresolved_writes(root)
            resolved = await api.post(f"/api/operations/{op_id}/resolve", headers=headers,
                                      json={"resolution": "not_applied", "digest": "d" * 64})
            async with units(scope_of(person)) as uow:
                after = await OperationRepository(uow.session, uow.scope).has_unresolved_writes(root)
        return listed, before, resolved, after

    listed, before, resolved, after = runtime_db.run(go)
    assert listed.status_code == 200, listed.text
    assert [(item["op_id"], item["run_id"]) for item in listed.json()] == [(op_id, child)]
    assert before is True
    assert resolved.status_code == 200 and resolved.json()["status"] == "resolved", resolved.text
    assert after is False


def test_a_fresh_conversation_is_refused_while_the_sources_child_holds_an_unknown_write(runtime_db) -> None:
    """The explicit fresh continuation (03.17) reads the same rule: a stopped source run whose delegated child holds a write
    of unknown outcome is `resolve_first`, and nothing is admitted."""
    client, root, _child, _op = _seeded_tree(runtime_db, root_status="failed")

    async def go(engine):
        runtime = make_runtime(engine, Ports(), client_id=client)
        try:
            await runtime._continue_fresh(root, principal(client_id=client), "go on from there", new_id("key"))
        except Conflict as conflict:
            return conflict
        return None

    refused = runtime_db.run(go)
    assert isinstance(refused, Conflict) and refused.kind is ConflictKind.RESOLVE_FIRST, refused
    assert runtime_db.rows("runs", "input=:i", {"i": "go on from there"}) == []
