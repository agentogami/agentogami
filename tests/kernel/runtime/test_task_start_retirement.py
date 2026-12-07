"""04.42 review regressions: current task ACL and claim-only crash recovery."""
import httpx
import pytest
from sqlalchemy import select, update

from agentogami.hosts.task_schema import tasks
from agentogami.kernel.state import tables
from agentogami.kernel.state.request_keys import request_key_digest
from test_task_starter import approved_task, starter_for


@pytest.mark.postgres
@pytest.mark.parametrize("wake", ["initial", "explicit"])
@pytest.mark.parametrize("access", ["lost", "member"])
def test_task_worker_claim_checks_current_locked_task_membership(runtime_db, monkeypatch, wake, access):
    rig, authority, task = approved_task(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            run_id = await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
            if wake == "explicit":
                [lease] = await runtime.claim("before-explicit", 1)
                rig.clock.advance(runtime._lease.total_seconds() + 1)
                await runtime.recover(run_id)
                await runtime.resume(run_id, rig.principal())
            async with engine.begin() as conn:
                await conn.execute(update(tasks).where(tasks.c.task_id == task["task_id"]).values(
                    owner_subject_id="replacement-owner",
                    members=[] if access == "lost" else [rig.principal().subject_id]))
            leases = await runtime.claim("after-membership-change", 1)
            if access == "lost":
                assert leases == [], "worker claim must refuse a principal removed from the locked task ACL"
            else:
                assert len(leases) == 1 and leases[0].run_id == run_id
    runtime_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("change", ["fresh", "acl", "authority", "scope", "kind", "expected_seq", "session_run", "request"])
def test_task_claim_retirement_refuses_without_current_authority_and_absence(runtime_db, monkeypatch, change):
    from agentogami.contracts import GuardViolation, NotFound, PrincipalKind
    from agentogami.hosts.task_start_schema import starts
    rig, authority, task = approved_task(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            claim = await starter.claim(rig.principal(), task["task_id"])
            async with engine.begin() as conn:
                if change != "fresh":
                    await conn.execute(update(tasks).where(tasks.c.task_id == task["task_id"]).values(
                        revision=tasks.c.revision + 1))
                if change == "acl":
                    await conn.execute(update(tasks).where(tasks.c.task_id == task["task_id"]).values(
                        owner_subject_id="different-owner", members=[]))
            actor, seq = rig.principal(), claim.seq
            if change == "authority":
                authority.scopes = frozenset({"tasks.read"})
            elif change == "scope":
                actor = actor.model_copy(update={"tenant_id": "elsewhere"})
            elif change == "kind":
                actor = actor.model_copy(update={"kind": PrincipalKind.SERVICE})
            elif change == "expected_seq":
                seq += 1
            elif change in {"session_run", "request"}:
                # An unrelated actual admission is positive evidence, never a
                # reason to adopt or retire a pending task binding.
                await runtime.start(actor, claim.session_id if change == "session_run" else "unrelated-session",
                    "unrelated request", claim.request_key if change == "request" else "unrelated-request")
            with pytest.raises((GuardViolation, NotFound)):
                await starter.retire_pending(actor, task["task_id"], seq)
            async with engine.connect() as conn:
                row = (await conn.execute(select(starts).where(starts.c.task_id == task["task_id"]))).mappings().one()
            assert row["status"] == "pending" and row["retired_by"] is None
    runtime_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("winner", ["retirement", "admission"])
def test_task_retirement_races_atomic_admission_without_lost_ack_replay(runtime_db, monkeypatch, winner):
    import asyncio
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.task_start_schema import starts
    rig, authority, task = approved_task(runtime_db, monkeypatch)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            claim = await starter.claim(rig.principal(), task["task_id"])
            reached, release, retiring = asyncio.Event(), asyncio.Event(), asyncio.Event()
            if winner == "retirement":
                async with engine.begin() as conn:
                    await conn.execute(update(tasks).where(tasks.c.task_id == task["task_id"]).values(
                        revision=tasks.c.revision + 1))
                reserve = runtime._reserve
                async def held_reserve(*args):
                    result = await reserve(*args)
                    reached.set()
                    await release.wait()
                    return result
                runtime._reserve = held_reserve
            else:
                admitted = starter.admitted
                async def held_admitted(*args):
                    await admitted(*args)
                    reached.set()
                    await release.wait()
                starter.admitted = held_admitted
            admission = asyncio.create_task(runtime._start_task(claim))
            await asyncio.wait_for(reached.wait(), 10)
            policy = starter._policy
            async def observed_policy(*args):
                retiring.set()
                return await policy(*args)
            starter._policy = observed_policy
            retirement = asyncio.create_task(starter.retire_pending(rig.principal(), task["task_id"], claim.seq))
            await asyncio.wait_for(retiring.wait(), 10)
            if winner == "retirement":
                await asyncio.wait_for(retirement, 10)
            release.set()
            admission_result, retirement_result = await asyncio.gather(admission, retirement, return_exceptions=True)
            if winner == "retirement":
                assert isinstance(admission_result, GuardViolation) and retirement_result is None
            else:
                assert isinstance(admission_result, str) and isinstance(retirement_result, GuardViolation)
                # The acknowledgement is discarded after real atomic COMMIT.
                runtime, starter = await starter_for(rig, authority, engine, client)
                assert await runtime._start_task(claim) == admission_result
                async with engine.begin() as conn:
                    await conn.execute(update(tasks).where(tasks.c.task_id == task["task_id"]).values(
                        revision=tasks.c.revision + 1))
                with pytest.raises(GuardViolation):
                    await starter.retire_pending(rig.principal(), task["task_id"], claim.seq)
            async with engine.connect() as conn:
                stored = (await conn.execute(select(starts).where(starts.c.task_id == task["task_id"]))).mappings().one()
                requests = (await conn.execute(select(tables.run_requests.c.run_id).where(
                    tables.run_requests.c.request_key == request_key_digest(claim.request_key)))).scalars().all()
            assert stored["status"] == ("retired" if winner == "retirement" else "admitted")
            assert requests == ([] if winner == "retirement" else [admission_result])
    runtime_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("continuation", [False, True])
def test_task_stale_never_admitted_claim_is_retired_explicitly_without_rebinding(runtime_db, monkeypatch, continuation):
    import asyncio
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.scanner import Scanner
    from agentogami.hosts.task_start_schema import starts
    from execute_harness import StreamCensus, Turn
    rig, authority, task = approved_task(runtime_db, monkeypatch, spend=5_000_000)
    rig.census = StreamCensus([Turn(text="done"), Turn(text="done")])
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            abandoned = await starter.claim(rig.principal(), task["task_id"])
            if continuation:
                first = await runtime._start_task(abandoned)
                [lease] = await runtime.claim("complete-predecessor", 1)
                await runtime.execute(lease)
                assert (await runtime.result(first, rig.principal())).status.value == "completed"
                abandoned = await starter.continue_task(rig.principal(), task["task_id"], "first input", "first-input")
            # The starter dies with only the frozen claim committed; a legitimate
            # task edit then invalidates its revision before admission.
            async with engine.begin() as conn:
                before = dict((await conn.execute(select(starts).where(
                    starts.c.task_id == task["task_id"], starts.c.seq == abandoned.seq))).mappings().one())
                await conn.execute(update(tasks).where(tasks.c.task_id == task["task_id"]).values(
                    revision=tasks.c.revision + 1, max_runs=2 if continuation else 1))
            runtime, starter = await starter_for(rig, authority, engine, client)
            with pytest.raises(GuardViolation, match="state or limit"):
                await runtime._start_task(abandoned)
            await Scanner(runtime).scan_once()
            assert callable(getattr(starter, "retire_pending", None)), "stale claim needs an explicit audited retirement path"
            await starter.retire_pending(rig.principal(), task["task_id"], abandoned.seq)
            # Discard the retirement acknowledgement and reconstruct the host.
            runtime, starter = await starter_for(rig, authority, engine, client)
            with pytest.raises(GuardViolation, match="retired"):
                await starter.retire_pending(rig.principal(), task["task_id"], abandoned.seq)
            async with engine.connect() as conn:
                retired = dict((await conn.execute(select(starts).where(
                    starts.c.task_id == task["task_id"], starts.c.seq == abandoned.seq))).mappings().one())
            assert retired["status"] == "retired" and retired["run_id"] is None
            assert retired["retired_by"] == rig.principal().subject_id
            assert retired["retired_at"] == rig.clock() and retired["retirement_reason"] == "stale_task_revision"
            assert {key: retired[key] for key in before if key not in {
                "status", "retired_by", "retired_at", "retirement_reason"}} == {
                    key: value for key, value in before.items() if key not in {
                        "status", "retired_by", "retired_at", "retirement_reason"}}
            # Scanner cannot retire/rewrite/restart a retired claim. Only a fresh
            # human request creates a monotonic sequence and a new runtime key.
            await Scanner(runtime).scan_once()
            with pytest.raises(GuardViolation):
                await runtime._start_task(abandoned)
            with pytest.raises(GuardViolation, match="retired"):
                if continuation:
                    await starter.continue_task(rig.principal(), task["task_id"], "first input", "first-input")
                else:
                    await starter.claim(rig.principal(), task["task_id"])
            replacement = await starter.continue_task(rig.principal(), task["task_id"], "fresh input", "fresh-input")
            assert replacement.seq == abandoned.seq + 1 and replacement.request_key != abandoned.request_key
            left, right, _ = await asyncio.gather(runtime._start_task(replacement),
                runtime._start_task(replacement), Scanner(runtime).scan_once())
            assert left == right
            [lease] = await runtime.claim("replacement-worker", 1)
            await runtime.execute(lease)
            assert (await runtime.result(left, rig.principal())).status.value == "completed"
            with pytest.raises(GuardViolation, match="total allowance"):
                await starter.continue_task(rig.principal(), task["task_id"], "cannot refund", "over-limit")
            async with engine.connect() as conn:
                assert (await conn.execute(select(tables.run_requests.c.run_id).where(
                    tables.run_requests.c.request_key == request_key_digest(abandoned.request_key)))).first() is None
                assert len((await conn.execute(select(starts).where(
                    starts.c.task_id == task["task_id"], starts.c.status == "admitted"))).all()) == 1 + int(continuation)
    runtime_db.run(scenario)
