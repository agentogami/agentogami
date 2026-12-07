"""The brain's per-run spend limit and the background-task limit in the admin panel (`hosts/admin_routes.py`), on the real
host and Postgres.

The same contract as the day caps (`test_admin_budget_caps.py`): `GET` shows each limit as the value in force, the file's value and
whether it is saved; `PUT` saves both with the day caps in one revision; a stale save is 409, a refused value 422 naming its field,
a non-operator the admin area's 404, nothing written in any of them. The effect is at the seam: a run started after the save is
admitted with the saved spend limit (its stored scope and its root budget row), a run admitted before keeps its own, `null`
returns to the file's value; a People plan change leaves both saved limits as they are.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from sqlalchemy import text
from test_admin_budget_caps import HOME_TURN, OPS, PATH, PLATFORM, RUN_FILE, capped_client, own_settings, stored
from test_api import ALICE, BOB, CAROL, Clock, api_client, api_db, fetch, no_network, on_the_host, serving, start  # noqa: F401
from test_task_capacity_held import db  # noqa: F401
from wiring_harness import new_id

from agentogami.testing.census.models import CensusTransport, Text

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]


@pytest.fixture(autouse=True)
def the_brain_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests are about the mechanism (what a save does, where it is read) on the API's example client, which is not the brain
    host: the gate that keeps the other hosts on their files' limits is turned on for them. The gate itself, on a brain host, a
    test world and a host that is neither, is `test_admin_run_limits_gate.py`."""
    import agentogami.hosts.wiring as wiring
    monkeypatch.setattr(wiring, "owns_run_limits", lambda *args, **kw: True)


def run_limits(api: Any, **change: Any) -> dict[str, Any]:
    """What the view says about the two run limits on the brain host (the gate is on here), nothing saved, this spec having no tasks
    capability (so the task limit is not used here), with `change` on top."""
    return {"per_run": RUN_FILE, "per_run_file": RUN_FILE, "per_run_saved": False, "per_run_min": HOME_TURN,
            "task_runs_max": None, "task_runs_max_file": None, "task_runs_max_saved": False,
            "task_runs_max_upper": api.host.settings.claim_limit - 1, **change}


async def current(api: Any) -> dict[str, Any]:
    return (await api.client.get(PATH, headers=OPS)).json()


def body(shown: dict[str, Any], **change: Any) -> dict[str, Any]:
    """A save from what the page read: the day caps as shown, the two run limits as saved (null = the file's)."""
    return {**{name: shown[name] for name in ("platform_day", "trial_day", "paid_day", "paid_accounts", "revision")},
            "per_run": shown["per_run"] if shown["per_run_saved"] else None, "task_runs_max": None, **change}


async def scope_of_run(api: Any, run_id: str) -> tuple[int, int]:
    """(the spend limit in the run's stored scope, the allowance of its root budget row): what it was admitted with."""
    [run] = await fetch(api.host, "SELECT scope FROM runs WHERE run_id = :run", run=run_id)
    [root] = await fetch(api.host, "SELECT allowance FROM budget_scopes WHERE kind = 'root_run' AND key = :run", run=run_id)
    return run["scope"]["limits"]["spend"], root["allowance"]


def test_the_operator_saves_the_per_run_limit_and_a_bad_or_stale_save_writes_nothing(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("runlimits")
    root = capped_client(tmp)

    async def scenario() -> None:
        async with serving(own_settings(api_db, tmp, root), root, clock=Clock()) as api:
            client = api.client
            async with api.host.engine.begin() as conn:
                await conn.execute(text("DELETE FROM budget_caps"))
            shown = await current(api)
            assert {name: shown[name] for name in run_limits(api)} == run_limits(api)
            before = await stored(api)
            for change, field in (({"per_run": 0}, "per_run"), ({"per_run": -5}, "per_run"), ({"per_run": "5"}, "per_run"),
                                  ({"per_run": 2.5}, "per_run"), ({"per_run": True}, "per_run"),
                                  ({"per_run": PLATFORM + 1}, "per_run"), ({"per_run": HOME_TURN - 1}, "per_run"),
                                  ({"task_runs_max": 3}, "task_runs_max"),   # this spec has no tasks capability: not used here
                                  ({"task_runs_max": 0}, "task_runs_max"), ({"task_runs_max": "x"}, "task_runs_max")):
                refused = await client.put(PATH, headers=OPS, json=body(shown, **change))
                assert refused.status_code == 422, (change, refused.text)
                assert isinstance(refused.json()["detail"], str) and refused.json()["detail"].startswith(field), refused.text
            assert await stored(api) == before

            saved = await client.put(PATH, headers=OPS, json=body(shown, per_run=9_000_000))
            assert saved.status_code == 200, saved.text
            assert saved.json() == {**shown, **run_limits(api, per_run=9_000_000, per_run_saved=True), "revision": 1, "source": "admin",
                                    "updated_by": "u9", "updated_at": saved.json()["updated_at"]}
            assert (await current(api)) == saved.json()
            after = await stored(api)
            stale = await client.put(PATH, headers=OPS, json=body(shown, per_run=10_000_000))   # still revision 0
            assert stale.status_code == 409 and isinstance(stale.json()["detail"], str), stale.text
            assert await stored(api) == after
            # null is the file's value again
            cleared = await client.put(PATH, headers=OPS, json=body(await current(api), per_run=None))
            assert cleared.status_code == 200 and cleared.json()["per_run"] == RUN_FILE and cleared.json()["per_run_saved"] is False

    on_the_host(root, scenario())


def test_a_non_operator_gets_the_admin_404_for_the_run_limits_and_nothing_is_written(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("runlimits")
    root = capped_client(tmp)

    async def scenario() -> None:
        async with serving(own_settings(api_db, tmp, root), root) as api:
            before = await stored(api)
            for who in (ALICE, BOB, CAROL):
                absent = await api.client.get("/api/admin/not-a-route", headers=who)
                put = await api.client.put(PATH, headers=who, json={"platform_day": 1, "trial_day": 1, "paid_day": 2, "paid_accounts": [],
                                                                    "per_run": 1_000_000, "task_runs_max": 1, "revision": 0})
                assert put.status_code == absent.status_code == 404 and put.content == absent.content
            assert await stored(api) == before

    on_the_host(root, scenario())


def test_a_run_started_after_the_save_is_admitted_with_the_saved_limit_and_an_earlier_run_keeps_its_own(api_db, tmp_path_factory, monkeypatch) -> None:
    """Behaviour, not rows: each run's worker takes its lease and the brake is asked, at the run's next admissions, for a USD 0.40
    attempt twice (the brake admits while settled + held is under the run's allowance; both fit the trial day cap of USD 2). Run A
    started under the file's USD 5, the operator then saved 1 micro-unit (the least a test may; the page's floor is USD 1), run B
    started after: A is Admitted both times, B the first time and Refused the second (its own limit is spent by the first hold).
    `null` returns the next run to the file's value."""
    monkeypatch.setattr("agentogami.hosts.home_conversation.HOME_TURN_SPEND_MICRO", 1)   # this test wants a limit one ask spends (floors it otherwise)
    tmp = tmp_path_factory.mktemp("runlimits")
    root = capped_client(tmp)

    async def asks(api: Any, lease: Any) -> list[Any]:
        from agentogami.contracts import Cost, Principal, PrincipalKind, ReservationPurpose, RunIdentity
        from agentogami.kernel.policy import scope_of
        run_id = lease.run_id
        [run] = await fetch(api.host, "SELECT principal, session_id FROM runs WHERE run_id = :run", run=run_id)
        principal = Principal.model_validate(run["principal"])
        identity = RunIdentity(principal=principal, acting_as=None, session_id=run["session_id"], run_id=run_id,
                               segment_id=lease.segment_id, root_run_id=run_id, parent_run_id=None, policy_revision=0,
                               generation=lease.generation)
        answers = []
        for _ in range(2):
            async with api.kernel.host.units(scope_of(principal)) as uow:
                answers.append(await api.kernel.budget.admit(
                    uow, new_id("attempt"), api.kernel.budget.scope_keys(identity), Cost(amount=400_000, currency="USD"),
                    ReservationPurpose.MAIN, fence=lease.fence, segment_id=lease.segment_id, role="main", model="m"))
        return answers

    async def scenario() -> None:
        from dataclasses import replace

        from agentogami.contracts import Principal, PrincipalKind
        from agentogami.hosts.admin_routes import limit_files
        from agentogami.kernel.budget import Admitted, Refused
        from agentogami.kernel.budget.caps import save_caps
        from agentogami.kernel.policy import scope_of
        async with serving(own_settings(api_db, tmp, root), root, clock=Clock()) as api:
            async with api.host.engine.begin() as conn:
                await conn.execute(text("DELETE FROM budget_caps"))
            first = (await start(api, ALICE, new_id("session"))).json()["run_id"]
            assert await scope_of_run(api, first) == (RUN_FILE, RUN_FILE), "no saved limit: the file's"
            raw = {**body(await current(api)), "per_run": 1}
            operator = Principal(client_id="t1", tenant_id="t1", subject_id="u9", kind=PrincipalKind.USER, scopes=frozenset())
            async with api.kernel.host.units(scope_of(operator)) as uow:   # the page's USD 1 floor would hide the difference
                await save_caps(uow, api.kernel.budget.allowances, raw, client_id="t1", updated_by="u9", now=api.kernel.clock(),
                                limits=replace(limit_files(api.kernel), per_run_floor=None))
            second = (await start(api, BOB, new_id("session"))).json()["run_id"]
            assert await scope_of_run(api, second) == (1, 1), "a run started after the save: no restart"
            leases = {lease.run_id: lease for lease in await api.kernel.runtime.claim("limits-worker", 5)}
            kept = await asks(api, leases[first])
            assert [type(answer) for answer in kept] == [Admitted, Admitted], "the run admitted before the save keeps its own limit"
            saved = await asks(api, leases[second])
            assert [type(answer) for answer in saved] == [Admitted, Refused], "the run started after it has the saved one: spent"
            cleared = await api.client.put(PATH, headers=OPS, json=body(await current(api), per_run=None))
            assert cleared.status_code == 200 and cleared.json()["per_run_saved"] is False
            third = (await start(api, ALICE, new_id("session2"))).json()["run_id"]
            assert await scope_of_run(api, third) == (RUN_FILE, RUN_FILE), "null: the file's value again"

    on_the_host(root, scenario())


def test_a_people_plan_change_leaves_the_saved_run_limits_as_they_are(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("runlimits")
    root = capped_client(tmp)

    async def scenario() -> None:
        async with serving(own_settings(api_db, tmp, root), root, clock=Clock()) as api:
            async with api.host.engine.begin() as conn:
                await conn.execute(text("DELETE FROM budget_caps"))
            shown = await current(api)
            assert (await api.client.put(PATH, headers=OPS, json=body(shown, per_run=9_000_000))).status_code == 200
            async with api.host.engine.connect() as conn:
                rows = (await conn.execute(text("SELECT per_run, task_runs_max, revision FROM budget_caps"))).all()
            assert [tuple(row) for row in rows] == [(9_000_000, None, 1)]
            # The People page's plan change is a caps save from the revision just read (`admin_people._set_plan`).
            from agentogami.hosts.admin_people import _set_plan
            from agentogami.contracts import Principal, PrincipalKind
            from agentogami.kernel.policy import scope_of
            operator = Principal(client_id="t1", tenant_id="t1", subject_id="u9", kind=PrincipalKind.USER, scopes=frozenset())
            async with api.kernel.host.units(scope_of(operator)) as uow:
                await _set_plan(api.kernel, uow, operator, "bolt", True, None, api.kernel.clock())
            async with api.host.engine.connect() as conn:
                rows = (await conn.execute(text("SELECT per_run, task_runs_max, revision, paid_accounts FROM budget_caps"))).all()
            assert [tuple(row) for row in rows] == [(9_000_000, None, 2, ["acme", "bolt"])], "the plan changed, the limit stayed"
            assert (await current(api))["per_run"] == 9_000_000

    on_the_host(root, scenario())


# --- the background-task limit at the claim ----------------------------------------------------------------


def test_a_saved_task_limit_refuses_the_next_claim_and_never_stops_a_running_task(api_db, tmp_path) -> None:
    """The real kernel with the Tasks capability (file limit 3): each claim reads the operator's saved limit in its own unit."""
    import dataclasses

    import httpx
    from sqlalchemy import delete, select
    from test_task_capacity_held import _id, _principal, _seed_family
    from wiring_harness import settings_for

    from agentogami.contracts import Scope
    from agentogami.hosts.admin_routes import limit_files
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.task_controls import TaskCapacityFull
    from agentogami.hosts.task_start_schema import starts
    from agentogami.hosts.wiring import open_kernel
    from agentogami.kernel.budget.caps import CapsInvalid, caps_view, save_caps
    from agentogami.kernel.state import tables
    from agentogami.testing.census.models import CensusTransport
    from agentogami.testing.conformance.composition import PlaceholderSecrets
    from agentogami.testing.db import run_async
    from agentogami.testing.tasks import fixture_client

    client = fixture_client()
    scope = Scope(client_id="c1", tenant_id="t1")
    settings = dataclasses.replace(settings_for(api_db, tmp_path, client.root), claim_limit=4)   # the bound is 3

    async def go() -> None:
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [])) as http, bootstrap(
                settings, secrets=PlaceholderSecrets()) as host:
            async with open_kernel(host, client, http_client=http) as kernel:
                controls = kernel.runtime._task_starts.controls
                assert controls.config.max_task_runs_per_deployment == 3 and limit_files(kernel).task_runs_bound == 3
                async with host.engine.begin() as conn:
                    await conn.execute(text("DELETE FROM budget_caps"))
                    await conn.execute(delete(starts).where(starts.c.client_id == "c1"))
                    running = [(await _seed_family(conn, _id("u"), status="running"))[1] for _ in range(2)]
                claimant = {"task_id": _id("task-other"), "tenant_id": "t1", "principal": _principal(_id("u"))}

                async def claim(new_claim: bool = True) -> None:
                    async with kernel.host.units(scope) as uow:
                        await controls.capacity(uow, claimant, new_claim=new_claim)

                async def save(task_runs_max: int | None) -> None:
                    async with kernel.host.units(scope) as uow:
                        view = await caps_view(uow, kernel.budget.allowances, client_id="c1", currency="USD",
                                               now=kernel.clock(), limits=limit_files(kernel))
                        raw = {name: view[name] for name in ("platform_day", "trial_day", "paid_day", "paid_accounts", "revision")}
                        await save_caps(uow, kernel.budget.allowances, {**raw, "per_run": None, "task_runs_max": task_runs_max},
                                        client_id="c1", updated_by="u9", now=kernel.clock(), limits=limit_files(kernel))

                async def statuses() -> list[str]:
                    async with host.engine.connect() as conn:
                        return [row.status for row in await conn.execute(select(tables.runs.c.status).where(
                            tables.runs.c.run_id.in_(running)).order_by(tables.runs.c.run_id))]

                await claim()                       # 2 held + this claim = 3: the file's limit holds it
                await save(2)
                with pytest.raises(TaskCapacityFull):
                    await claim()                   # 2 + 1 > 2, at the next claim, no restart
                await claim(new_claim=False)        # a task already holding a place is still checked against what it holds
                await save(1)                       # lowered under what is running now ...
                assert await statuses() == ["running", "running"], "... stops nothing"
                with pytest.raises(TaskCapacityFull):
                    await claim()
                async with kernel.host.units(scope) as uow:
                    with pytest.raises(CapsInvalid, match="task_runs_max"):
                        await save_caps(uow, kernel.budget.allowances,
                                        {"platform_day": None, "trial_day": 2_000_000, "paid_day": None, "paid_accounts": [],
                                         "per_run": None, "task_runs_max": 4, "revision": 2}, client_id="c1", updated_by="u9",
                                        now=kernel.clock(), limits=limit_files(kernel))
                await save(3)
                await claim()                       # raised: the claim fits again
                await save(None)                    # null is the file's 3
                await claim()
                async with host.engine.begin() as conn:   # a row from a host with a wider claim limit: clamped at the bound
                    await conn.execute(text("UPDATE budget_caps SET task_runs_max = 50 WHERE client_id = 'c1'"))
                    running.append((await _seed_family(conn, _id("u"), status="running"))[1])
                with pytest.raises(TaskCapacityFull):
                    await claim()                   # 3 held + 1 > min(50, claim_limit - 1) = 3
                assert await statuses() == ["running"] * 3

    run_async(go())


# --- a lowered limit and the claims and tasks already holding places (review round 1, finding 1 and 6) -------------------------


async def _occupant(conn: Any, client_id: str, tenant_id: str, subject: str) -> str:
    """Another person's task whose run is live (an admitted claim with a running root run and its ledger): it holds one place."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import insert

    from agentogami.contracts import Limits, RunScope
    from agentogami.hosts.task_schema import tasks
    from agentogami.hosts.task_start_schema import starts
    from agentogami.kernel.state import tables
    task_id, run_id, session = new_id("task"), new_id("run"), new_id("session")
    now = datetime.now(timezone.utc)
    principal = {"client_id": client_id, "tenant_id": tenant_id, "subject_id": subject, "kind": "user", "scopes": []}
    limits = Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=10_000_000)
    scope = RunScope(allowed_tools=frozenset({"search"}), limits=limits, depth=0, deadline=now + timedelta(days=30))
    await conn.execute(insert(tasks).values(
        client_id=client_id, tenant_id=tenant_id, revision=0, task_id=task_id, owner_subject_id=subject, principal=principal,
        members=[], objective="Occupy a place.", source_message={}, constraints=[], done_criteria=[], state="active",
        scope_snapshot={}, spend_limit=10_000_000, max_runs=1, auto_resume=False, resume_cap=0, task_session_id=session,
        creation_key=new_id("key"), fingerprint="f"))
    await conn.execute(insert(tables.runs).values(
        client_id=client_id, tenant_id=tenant_id, run_id=run_id, session_id=session, root_run_id=run_id, parent_run_id=None,
        status="running", limit_reason=None, spec_hash="spec-1", core_release="0.1.0", principal=principal,
        scope=scope.model_dump(mode="json"), deadline=now + timedelta(days=30), policy_revision=0, input="hello", result=None,
        active_time_s=0.0, active_since=now, cancel_requested=False, generation=1, lease_owner="occupant-worker",
        lease_expires_at=now + timedelta(days=30), revision=0, resume_requested=False, policy_denials=0))
    await conn.execute(insert(tables.budget_scopes).values(
        client_id=client_id, tenant_id=tenant_id, kind="root_run", key=run_id, period="run", currency="USD", allowance=10_000_000,
        settled=0, held=0, max_model_requests=40, max_tool_calls=80, model_requests=0, tool_calls=0))
    await conn.execute(insert(starts).values(
        client_id=client_id, tenant_id=tenant_id, task_id=task_id, seq=1, wake_key=new_id("wake"), request_key=new_id("request"),
        session_id=session, input="Occupy.", principal=principal, fingerprint="f", task_revision=0, reason="initial",
        status="admitted", run_id=run_id))
    return run_id


@pytest.mark.postgres
def test_a_lowered_limit_admits_the_claim_already_pending_refuses_a_new_one_and_stops_nothing_running(pg_schema) -> None:
    """Real chain on the reference kernel (the Tasks capability, file limit 3): a person's task has a PENDING claim and another person's
    task is running, so two places are held. The operator saves a limit of 1 (under what is held). The pending claim is still admitted
    by the real admission (before the fix `capacity` counted it against the lowered limit and refused it for good), its run executes
    to its end, a NEW claim is refused, and a scanner pass over the running task changes nothing."""
    from sqlalchemy import select

    from agentogami.contracts import Scope
    from agentogami.hosts.admin_routes import limit_files
    from agentogami.hosts.scanner import Scanner
    from agentogami.hosts.task_controls import TaskCapacityFull
    from agentogami.hosts.task_schema import tasks
    from agentogami.kernel.budget.caps import caps_view, save_caps
    from agentogami.kernel.state import tables
    from agentogami.testing.reference.harness import ReferenceKernel
    from agentogami.testing.tasks import CREATE, OBJECTIVE, fixture_client

    harness = ReferenceKernel(pg_schema, client=fixture_client())
    harness.principal = harness.principal.model_copy(update={"scopes": frozenset({"tasks.read", "tasks.write"})})
    principal = harness.principal

    async def scenario(kernel: Any) -> None:
        created = await kernel.runtime._start_authenticated(principal, "source-task", OBJECTIVE, "source-task")
        harness._scripts[created] = (("create_task", {**CREATE, "limits": {"spend": 100000, "max_runs": 1}}),)
        [lease] = await kernel.runtime.claim("source-task", 1)
        await kernel.runtime.execute(lease)
        async with kernel.host.engine.connect() as conn:
            task = dict((await conn.execute(select(tasks).where(tasks.c.client_id == harness.client_id))).mappings().one())
        starter = kernel.runtime.default._task_starts
        controls = starter.controls
        claim = await starter.claim(principal, task["task_id"])                      # pending: holds one place
        async with kernel.host.engine.begin() as conn:
            occupant = await _occupant(conn, harness.client_id, principal.tenant_id, "someone-else")   # running: holds another
        scope = Scope(client_id=harness.client_id, tenant_id=principal.tenant_id)

        async def runs_limit() -> int:
            async with kernel.host.units(scope) as uow:
                return await controls.runs_limit(uow)
        assert await runs_limit() == 3
        async with kernel.host.units(scope) as uow:
            view = await caps_view(uow, kernel.budget.allowances, client_id=harness.client_id, currency="USD", now=kernel.clock(),
                                   limits=limit_files(kernel))
            raw = {name: view[name] for name in ("platform_day", "trial_day", "paid_day", "paid_accounts", "revision")}
            await save_caps(uow, kernel.budget.allowances, {**raw, "per_run": None, "task_runs_max": 1}, client_id=harness.client_id,
                            updated_by="u9", now=kernel.clock(), limits=limit_files(kernel))
        assert await runs_limit() == 1, "two places are held under a limit of 1"
        other = {**task, "task_id": new_id("task-new"), "principal": principal.model_dump(mode="json")}
        async with kernel.host.units(scope) as uow:
            with pytest.raises(TaskCapacityFull):
                await controls.capacity(uow, other, new_claim=True)                 # a NEW claim is refused
        controls.hard_runs = 1    # a restart with a smaller claim limit (bound 1): two places held are above it, whatever was saved
        with pytest.raises(TaskCapacityFull):
            await kernel.runtime._start_task(claim)                                   # a backlog above the hard bound is not admitted
        controls.hard_runs = 3
        run_id = await kernel.runtime._start_task(claim)                              # the pending one is admitted, not stranded
        harness._scripts[run_id] = ()
        result = await Scanner(kernel.runtime, reconcile=kernel.recovery.reconcile_admitted).scan_once()
        assert not result.recovered and not result.limited, "a scanner pass finds nothing to do to the running task"
        async with kernel.host.engine.connect() as conn:
            status = (await conn.execute(select(tables.runs.c.status).where(tables.runs.c.run_id == occupant))).scalar_one()
        assert status == "running", "lowering the limit stops no running task"
        [lease] = await kernel.runtime.claim("task-worker", 1)
        assert lease.run_id == run_id
        await kernel.runtime.execute(lease)                                          # the admitted claim's run goes to its end
        async with kernel.host.engine.connect() as conn:
            assert (await conn.execute(select(tables.runs.c.status).where(tables.runs.c.run_id == run_id))).scalar_one() == "completed"
            assert (await conn.execute(select(tables.runs.c.status).where(tables.runs.c.run_id == occupant))).scalar_one() == "running"

    harness._drive(scenario)


def test_a_put_without_the_run_limits_keeps_them_and_an_explicit_null_clears(api_db, tmp_path_factory) -> None:
    """An older Studio tab (or any caller that knows only the day caps) sends no `per_run` or `task_runs_max`: an ABSENT field keeps its
    saved value, whether that was set or null; an explicit null returns it to the file's; a number sets it."""
    tmp = tmp_path_factory.mktemp("runlimits")
    root = capped_client(tmp)

    async def scenario() -> None:
        async with serving(own_settings(api_db, tmp, root), root, clock=Clock()) as api:
            async with api.host.engine.begin() as conn:
                await conn.execute(text("DELETE FROM budget_caps"))

            def days(shown: dict[str, Any], **change: Any) -> dict[str, Any]:
                return {**{name: shown[name] for name in ("platform_day", "trial_day", "paid_day", "paid_accounts", "revision")}, **change}

            async def saved() -> tuple[Any, ...]:
                async with api.host.engine.connect() as conn:
                    return tuple((await conn.execute(text("SELECT per_run, task_runs_max, revision FROM budget_caps"))).one())

            first = await api.client.put(PATH, headers=OPS, json=days(await current(api), trial_day=3_000_000))
            assert first.status_code == 200, first.text
            assert await saved() == (None, None, 1), "nothing saved, none sent: null stays null"
            assert (await api.client.put(PATH, headers=OPS, json=body(await current(api), per_run=9_000_000))).status_code == 200
            assert await saved() == (9_000_000, None, 2)
            kept = await api.client.put(PATH, headers=OPS, json=days(await current(api), trial_day=4_000_000))
            assert kept.status_code == 200 and kept.json()["per_run"] == 9_000_000 and kept.json()["per_run_saved"] is True
            assert await saved() == (9_000_000, None, 3), "the day caps moved, the saved run limit did not"
            cleared = await api.client.put(PATH, headers=OPS, json={**days(await current(api)), "per_run": None})
            assert cleared.status_code == 200 and cleared.json()["per_run_saved"] is False
            assert await saved() == (None, None, 4)

    on_the_host(root, scenario())


async def _pending(conn: Any, client_id: str, tenant_id: str, subject: str, task_id: str) -> None:
    """A task whose claim is PENDING (never admitted): it holds one place and has no run."""
    from sqlalchemy import insert

    from agentogami.hosts.task_schema import tasks
    from agentogami.hosts.task_start_schema import starts
    session = new_id("session")
    principal = {"client_id": client_id, "tenant_id": tenant_id, "subject_id": subject, "kind": "user", "scopes": []}
    await conn.execute(insert(tasks).values(
        client_id=client_id, tenant_id=tenant_id, revision=0, task_id=task_id, owner_subject_id=subject, principal=principal,
        members=[], objective="Wait.", source_message={}, constraints=[], done_criteria=[], state="active", scope_snapshot={},
        spend_limit=10_000_000, max_runs=1, auto_resume=False, resume_cap=0, task_session_id=session, creation_key=new_id("key"),
        fingerprint="f"))
    await conn.execute(insert(starts).values(
        client_id=client_id, tenant_id=tenant_id, task_id=task_id, seq=1, wake_key=new_id("wake"), request_key=new_id("request"),
        session_id=session, input="Wait.", principal=principal, fingerprint="f", task_revision=0, reason="initial", status="pending"))


@pytest.mark.postgres
def test_a_pending_backlog_above_the_hard_bound_is_admitted_one_claim_at_a_time_in_rank_order(db) -> None:
    """Review round 3: after a restart with a smaller claim limit (`hard_runs` 1 here) a backlog of PENDING claims alone holds more
    places than the bound and none of them ever frees one, so a bare count would admit none. By rank, the claim with nothing ahead of it
    is admitted, the others wait, and when it ends (its claim retired here) the next one goes. Plant: count every held place instead
    of those ahead of the claim (the oldest is refused too, and nothing is ever admitted)."""
    from types import SimpleNamespace

    from sqlalchemy import update

    from agentogami.contracts import Scope
    from agentogami.hosts.task_controls import TaskCapacityFull, TaskControls
    from agentogami.hosts.task_start_schema import starts
    from agentogami.kernel.state import SqlUnitOfWorkFactory

    client, tenant = new_id("c-rank"), "t1"
    scope = Scope(client_id=client, tenant_id=tenant)
    controls = TaskControls(authority=None, clock=lambda: None, hard_runs=1, config=SimpleNamespace(
        max_active_tasks_per_principal=2, max_task_runs_per_deployment=99))
    ids = ["rank-a", "rank-b", "rank-c"]   # the starts table's key orders them: a, b, c

    async def go(engine: Any) -> None:
        async with engine.begin() as conn:
            for task_id in ids:
                await _pending(conn, client, tenant, new_id("u"), task_id)

        async def admit(task_id: str) -> None:
            async with SqlUnitOfWorkFactory(engine)(scope) as uow:
                from sqlalchemy import select

                from agentogami.hosts.task_schema import tasks
                task = dict((await uow.session.execute(select(tasks).where(tasks.c.task_id == task_id, tasks.c.client_id == client))).mappings().one())
                await controls.admission_capacity(uow, task, SimpleNamespace(task_id=task_id, seq=1))

        await admit("rank-a")                       # nothing ahead of it
        for waiting in ("rank-b", "rank-c"):
            with pytest.raises(TaskCapacityFull):
                await admit(waiting)
        async with engine.begin() as conn:          # the oldest ends: its claim is retired, no longer a place
            await conn.execute(update(starts).where(starts.c.client_id == client, starts.c.task_id == "rank-a").values(
                status="retired", retired_by="u", retired_at=datetime.now(timezone.utc), retirement_reason="stale_task_revision"))
        await admit("rank-b")                       # the next oldest goes
        with pytest.raises(TaskCapacityFull):
            await admit("rank-c")

    db.run(go)
