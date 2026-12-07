"""04.39: first attachment/start ownership is one atomic scoped decision."""

import asyncio

import pytest
from runtime_harness import Ports, make_runtime, principal
from sqlalchemy import text

from agentogami.contracts import Conflict, ConflictKind, EventDraft, EventType, NotFound
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.kernel.state.request_keys import request_key_digest

pytestmark = pytest.mark.postgres


def test_attachment_first_commit_reserves_conversation_owner(runtime_db):
    async def go(engine):
        from agentogami.kernel.policy import conversation
        check = getattr(conversation, "check_conversation_owner", None)
        assert check is not None, "04.39 requires shared first-message ownership check"
        units = SqlUnitOfWorkFactory(engine)
        owner, other = principal("attachment-owner"), principal("other-owner")
        async with units(scope_of(owner)) as uow:
            await check(uow, owner, "attachment-first")
            await uow.session.execute(text("""
                INSERT INTO attachment_sources
                (client_id,tenant_id,session_id,owner,artifact_id,text_artifact_id,index_artifact_id,
                 display_name,source_key,converter_version,tokens)
                VALUES ('c1','t1','attachment-first','attachment-owner',:ref,:txt,:idx,
                        'first.txt',:hash,'v1',5)
            """), {"ref": "a" * 32, "txt": "b" * 32, "idx": "c" * 32, "hash": "d" * 64})
        runtime = make_runtime(engine, Ports())
        with pytest.raises(NotFound):
            await runtime.start(other, "attachment-first", "steal", "denied")
        admitted = await runtime.start(owner, "attachment-first", "mine", "accepted")
        assert admitted
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT count(*) FROM run_requests WHERE subject_id='other-owner'"))).scalar() == 0

    # Importing the existing package succeeds before implementation; missing feature is an assertion.
    import agentogami.kernel.policy as policy
    assert hasattr(policy, "__path__")
    import importlib.util
    assert importlib.util.find_spec("agentogami.kernel.policy.conversation") is not None, (
        "04.39 requires shared first-message ownership check")
    runtime_db.run(go)


def test_attachment_refs_bound_to_admission(runtime_db):
    import inspect
    from agentogami.kernel.runtime import Runtime, request_fingerprint
    assert "attachment_refs" in inspect.signature(Runtime.start).parameters, "attachment references must bind admission"

    async def go(engine):
        runtime = make_runtime(engine, Ports())
        owner = principal("attachment-owner")
        ref = "a" * 32
        async with engine.begin() as conn:
            await conn.execute(text("""INSERT INTO attachment_sources
                (client_id,tenant_id,session_id,owner,artifact_id,text_artifact_id,index_artifact_id,
                 display_name,source_key,converter_version,tokens)
                VALUES ('c1','t1','ref-admission','attachment-owner',:ref,:txt,:idx,'first.txt',:key,'1',5)"""),
                {"ref": "e" * 32, "txt": "8"*32, "idx": "9"*32, "key": "f" * 64})
        ref = "e" * 32
        run_id = await runtime.start(owner, "ref-admission", "unaltered input", "refs", attachment_refs=[ref])
        assert await runtime.start(owner, "ref-admission", "unaltered input", "refs", attachment_refs=[ref]) == run_id
        with pytest.raises(Conflict) as conflict:
            await runtime.start(owner, "ref-admission", "unaltered input", "refs", attachment_refs=[])
        assert conflict.value.kind is ConflictKind.REQUEST_KEY_REUSED
        async with engine.connect() as conn:
            payload = (await conn.execute(text("SELECT payload FROM outbox_events WHERE run_id=:run AND type='run.admitted'"), {"run": run_id})).scalar_one()
            assert payload["attachment_refs"] == [ref]
            assert (await conn.execute(text("SELECT input FROM runs WHERE run_id=:run"), {"run": run_id})).scalar_one() == "unaltered input"
        for session, refs, error in (("foreign-session", [ref], NotFound), ("ref-admission", [ref]*9, ValueError),
                                      ("ref-admission", ["invalid"], ValueError)):
            with pytest.raises(error):
                await runtime.start(owner, session, "bad", "bad-key", attachment_refs=refs)

    runtime_db.run(go)
    assert request_fingerprint("s", "x", False) == request_fingerprint("s", "x", False, attachment_refs=[])
    assert request_fingerprint("s", "x", False, attachment_refs=["a"*32, "b"*32]) != request_fingerprint(
        "s", "x", False, attachment_refs=["b"*32, "a"*32])


def test_attachment_admitted_payload_is_strict_and_omits_empty():
    from agentogami.kernel.events.outbox import prepare_payload
    payload = {"session_id": "s", "spec_hash": "h", "core_release": "v", "policy_revision": 1}
    def prepared(refs):
        return prepare_payload(EventDraft(type=EventType.RUN_ADMITTED, run_id="r", segment_id=None,
                                         op_id=None, attempt_id=None, payload={**payload, **refs}))
    assert "attachment_refs" not in prepared({})
    assert prepared({"attachment_refs": ["a"*32]})["attachment_refs"] == ["a"*32]
    for refs in (["a"*32]*9, [42], ["invalid"], "a"*32):
        with pytest.raises(ValueError):
            prepared({"attachment_refs": refs})


def test_attachment_lock_timeout_restored(runtime_db):
    from agentogami.kernel.policy.conversation import check_conversation_owner
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(scope_of(principal())) as uow:
            await uow.session.execute(text("SET LOCAL lock_timeout = '1379ms'"))
            await check_conversation_owner(uow, principal(), "timeout-restoration")
            assert (await uow.session.execute(text("SHOW lock_timeout"))).scalar_one() == "1379ms"
    runtime_db.run(go)


def test_attachment_ownership_timeout_rolls_back_request(runtime_db):
    # Live uc08 (N1): the refusal is the typed `LockBusy` (a route's 503 "try again"), raised from the store's 55P03 after
    # admission tried again within 's bound; the raw lock timeout reached the route as a 500 before.
    from agentogami.kernel.policy.conversation import check_conversation_owner
    from agentogami.kernel.state.advisory import LockBusy
    from sqlalchemy.exc import DBAPIError
    async def go(engine):
        units = SqlUnitOfWorkFactory(engine)
        async with units(scope_of(principal())) as holder:
            await check_conversation_owner(holder, principal(), "locked-session")
            runtime = make_runtime(engine, Ports())
            with pytest.raises(LockBusy) as refused:
                await asyncio.wait_for(runtime.start(principal(), "locked-session", "wait", "timeout-key"), 20)
            assert isinstance(refused.value.__cause__, DBAPIError) and refused.value.__cause__.orig.sqlstate == "55P03"
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT count(*) FROM run_requests WHERE request_key=:k"),
                {"k": request_key_digest("timeout-key")})).scalar_one() == 0
            assert (await conn.execute(text("SELECT count(*) FROM runs WHERE session_id='locked-session'"))).scalar_one() == 0
    runtime_db.run(go)
