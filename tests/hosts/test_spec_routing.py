"""05.18: native pinned runtime isolation and policy-preserving registration."""

import pytest
import asyncio
from test_api import ALICE, api_client, api_db, no_network, on_the_host, serving
from wiring_harness import settings_for

from agentogami.contracts import GuardViolation, PolicySpec, Scope, SpecRejected
from agentogami.kernel.policy.revisions import current_revision


def test_0520_operator_routing_preserves_the_trusted_profile_and_resource_ceiling():
    from agentogami.contracts import Profile
    from agentogami.hosts.spec_routing import _SpecRoutes
    from agentogami.testing.tasks import fixture_client
    spec = fixture_client().spec.model_copy(update={'profile':Profile.OPERATOR})
    routes = object.__new__(_SpecRoutes)
    routes.spec, routes._research_plan = spec, None
    routes.bounded(spec)
    routes.bounded(spec.model_copy(update={'profile':Profile.ACT}))
    excessive = spec.model_copy(update={'limits':spec.limits.model_copy(update={
        'per_run':spec.limits.per_run.model_copy(update={
            'model_requests':spec.limits.per_run.model_requests+1})})})
    with pytest.raises(SpecRejected, match='ceiling'):
        routes.bounded(excessive)
    with pytest.raises(SpecRejected, match='ceiling'):
        routes.bounded(excessive.model_copy(update={'profile':Profile.ACT, 'capabilities':{}}),
                       _persisted_run=True)
    controls = spec.model_dump(mode='json')['capabilities']['tasks']
    altered = spec.model_copy(update={'capabilities':{'tasks':{**controls,
        'max_active_tasks_per_principal':1}}})
    with pytest.raises(SpecRejected, match='task controls'):
        routes.bounded(altered, _persisted_run=True)
    routes.spec = spec.model_copy(update={'profile':Profile.RESEARCH})
    with pytest.raises(SpecRejected, match='ceiling'):
        routes.bounded(spec)


@pytest.mark.postgres
def test_0520_old_brain_history_survives_operator_upgrade_without_task_authority(pg_schema, tmp_path, monkeypatch):
    from dataclasses import replace
    from pathlib import Path
    import yaml
    from agentogami.contracts import AgentSpec, ExecLimits
    from agentogami.hosts.client import load_client
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    from agentogami.kernel.compose import DeploySpec
    from agentogami.kernel.compose.load import spec_hash
    from agentogami.testing import tasks
    from agentogami.testing.reference.harness import ReferenceKernel
    import agentogami.testing.reference.harness as reference

    client = load_client(Path(__file__).resolve().parents[2] / 'clients/brain', 'dev')
    deploy = client.deploy.model_dump(mode='json')
    deploy['budget'] = tasks.fixture_client().deploy.budget.model_dump(mode='json')
    deploy['identity'] = tasks.fixture_client().deploy.identity.model_dump(mode='json')
    for token in deploy['identity']['tokens']:
        token.update(scopes=list(client.spec.policy.roles['client']), roles=['client'], client_staff=True)
    client = replace(client, deploy=DeploySpec.model_validate(deploy))
    # Frozen ec9f189:clients/brain/agent.yaml, including its historical prompt.
    # Current prompt edits must never silently rewrite a retained snapshot.
    raw = yaml.safe_load((Path(__file__).parent / 'fixtures/brain_ec9f189.yaml').read_text(encoding='utf-8'))
    old = AgentSpec.model_validate(raw)
    assert spec_hash(old) == '26a355ca5e9426e6a208c7703c55615be973b63d1d5a5276eff21e7cee76119c'
    # 05.49 moved the brain's tool module (core package ext.brain.kernel -> `brain.kernel`). The frozen snapshot, whose hash is
    # pinned, still names the old path: resolve it through an alias here. A deployed database holding specs that name the old
    # path needs the same alias or a migration (the 05.49 report).
    import sys
    import brain.kernel
    monkeypatch.setitem(sys.modules, 'agentogami' + '.ext.brain.kernel', brain.kernel)  # (split: the rewrite must not touch it)
    # The frozen snapshot predates a customer-audience `brain.build_agent` whose reviewer rule lets the
    # requester approve. Its hash is pinned, so the snapshot cannot be edited; the rule is off for this test only.
    from agentogami.kernel.compose import validation
    monkeypatch.setattr(validation, '_RULES', tuple(
        rule for rule in validation._RULES if rule[0] != 'write-without-reviewer'))
    harness = ReferenceKernel(pg_schema, client=replace(client, spec=old))
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset(client.spec.policy.roles['client'])})
    products = ProductServices(tmp_path / 'workspaces')
    digest = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'
    sandbox = TaskSandboxHost(image_digest=digest, image='python@'+digest, staging_root=tmp_path,
        limits=ExecLimits(cpus=1.0, memory_bytes=64*1024*1024, max_processes=24,
            wall_time_s=20.0, output_bytes=4096), scratch_quota_bytes=5*1024*1024,
        manifest_limit_bytes=65536, sandbox_python='python')
    opened = reference.open_kernel
    monkeypatch.setattr(reference, 'open_kernel', lambda *a, **kw: opened(*a, **{**kw,
        '_task_sandbox': sandbox, 'products': products}))
    saved = {}
    # Admit lost before queued so FIFO claims cannot select the queued run.
    # The terminal historical row alone must already be safe at new startup.
    async def old_runs(kernel):
        for name in ('terminal', 'lost', 'queued'):
            rid = await kernel.runtime._start_authenticated(harness.principal, name, name, name)
            harness._scripts[rid] = ()
            saved[name] = rid
            if name != 'queued':
                [lease] = await kernel.runtime.claim('old-worker', 1)
                assert lease.run_id == rid
                if name == 'terminal':
                    await kernel.runtime.execute(lease)
                else:
                    saved['lease'] = lease
        return kernel.spec_ref
    old_ref = harness._drive(old_runs)
    harness._client = client
    harness.clock.advance(31)
    async def after(kernel):
        routes = kernel.runtime
        with pytest.raises(SpecRejected, match='task controls'):
            await routes.register(old.model_copy(update={'policy':client.spec.policy}))
        historical = await routes._for_run(saved['terminal'])
        with pytest.raises(SpecRejected, match='task controls'):
            await routes.runtime_for(old_ref)
        assert historical._spec_ref == old_ref and historical._task_starts is None
        tools, _ = kernel.composer._assembled_tools(old_ref)
        assert not {'create_task', 'run_in_sandbox', 'test_scaffold'} & {tool.name for tool in tools}
        assert await kernel.composer._snapshot(old_ref) == old
        assert saved['lost'] in await routes.expired_leases()
        assert await routes.recover(saved['lost']) is not None
        await routes.resume(saved['lost'], harness.principal)
        for _ in range(2):
            [lease] = await routes.claim('new-worker', 1)
            assert lease.run_id in {saved['lost'], saved['queued']}
            await routes.execute(lease)
        assert (await routes.result(saved['lost'], harness.principal)).status.value == 'completed'
        replay = await routes._start_authenticated(harness.principal, 'queued', 'queued', 'queued')
        assert replay == saved['queued']
        fresh = await routes._start_authenticated(harness.principal, 'new-session', 'new', 'new')
        harness._scripts[fresh] = ()
        assert (await routes._for_run(fresh))._spec_ref == kernel.spec_ref
        [lease] = await routes.claim('new-worker', 1)
        assert lease.run_id == fresh
        await routes.execute(lease)
        await routes.sweep_approvals()
        await routes.sweep_deadlines()
        assert not await routes.reconciliation_candidates()
    harness._drive(after)


@pytest.mark.postgres
def test_0520_taskless_approval_wait_resumes_its_original_surface_after_upgrade(pg_schema, tmp_path, monkeypatch):
    from dataclasses import replace
    from sqlalchemy import select
    from agentogami.contracts import ExecLimits, Profile
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    from agentogami.kernel.policy.decisions import ApprovalDecisions
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.fakes.connector import FakeConnector
    from agentogami.testing.reference import writes
    from agentogami.testing.reference.harness import ReferenceKernel
    import agentogami.testing.reference.harness as reference

    old_client = writes.fixture_client()
    old_client = replace(old_client, deploy=old_client.deploy.model_copy(update={
        'budget':tasks.fixture_client().deploy.budget}))
    new_spec = old_client.spec.model_copy(update={'profile':Profile.OPERATOR,
        'capabilities':tasks.fixture_client().spec.capabilities})
    harness = ReferenceKernel(pg_schema, client=old_client)
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({'orders.read','orders.write'})})
    digest = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'
    sandbox = TaskSandboxHost(image_digest=digest, image='python@'+digest, staging_root=tmp_path,
        limits=ExecLimits(cpus=1.0, memory_bytes=64*1024*1024, max_processes=24,
            wall_time_s=20.0, output_bytes=4096), scratch_quota_bytes=5*1024*1024,
        manifest_limit_bytes=65536, sandbox_python='python')
    opened = reference.open_kernel
    monkeypatch.setattr(reference, 'open_kernel', lambda *a, **kw:opened(*a, **kw, _task_sandbox=sandbox))
    saved = {}
    async def pending(kernel):
        rid = await kernel.runtime._start_authenticated(harness.principal, 'old-approval', 'write', 'old-write')
        harness._scripts[rid] = (('records.write_idempotent', {'record_id':'r-1'}),)
        [lease] = await kernel.runtime.claim('old-worker', 1)
        await kernel.runtime.execute(lease)
        assert (await kernel.runtime.result(rid,harness.principal)).status.value == 'waiting_approval'
        saved.update(run=rid, ref=kernel.spec_ref)
    harness._drive(pending)
    harness._client = replace(old_client, spec=new_spec)
    destination = FakeConnector('WRITE_IDEMPOTENT')
    async def resumed(kernel):
        routes = kernel.runtime
        historical = await routes._for_run(saved['run'])
        assert historical._spec_ref == saved['ref'] and historical._task_starts is None
        async with kernel.host.engine.connect() as conn:
            [approval] = (await conn.execute(select(tables.approvals).where(
                tables.approvals.c.run_id == saved['run']))).mappings().all()
        reviewer = await kernel.composer._authority.current(harness.client_id,'t1','reviewer-1')
        service = ApprovalDecisions(kernel.host.units,kernel.composer._authority,
            tools=kernel.composer._assembled_tools(saved['ref'])[0],
            clock=harness.clock,approvals_decided=routes.approvals_decided)
        await service.decide(approval['approval_id'],reviewer.principal,'approve',approval['revision'])
        [lease] = await routes.claim('new-worker',1)
        assert lease.run_id == saved['run']
        with writes.bind(destination):
            await routes.execute(lease)
        assert (await routes.result(saved['run'],harness.principal)).status.value == 'completed'
        assert len(destination.effects) == 1
        async with kernel.host.engine.connect() as conn:
            [operation] = (await conn.execute(select(tables.operations).where(
                tables.operations.c.run_id == saved['run']))).mappings().all()
        assert operation['approval_id'] == approval['approval_id'] and operation['status'] == 'succeeded'
    harness._drive(resumed)


@pytest.mark.postgres
def test_t0518_distinct_native_specs_claim_and_recover_only_their_own_runs(api_db, tmp_path, monkeypatch):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            routes = api.kernel._spec_routes
            first = routes.default
            candidate = api.kernel.spec.model_copy(update={"name": "designed-second"})
            ref = await routes.register(candidate)
            second = await routes.runtime_for(ref)
            response = await api.client.post("/api/sessions/designer/runs", headers=ALICE,
                json={"input": "first", "request_key": "first-key"})
            assert response.status_code == 202, response.text
            first_id = response.json()["run_id"]
            async with api.host.units(Scope.system(ref.client_id)) as uow:
                principal = (await uow.runs.get(first_id)).principal
            second_id = await second._start_authenticated(principal, "designed", "second", "second-key")
            leases = await first.claim("first-worker", 10)
            assert [lease.run_id for lease in leases] == [first_id]
            [second_lease] = await second.claim("second-worker", 10)
            assert second_lease.run_id == second_id
            ended = []
            original_end = first._deltas.end
            def observe_end(*args, **kwargs):
                ended.append(args)
                return original_end(*args, **kwargs)
            monkeypatch.setattr(first._deltas, "end", observe_end)
            with pytest.raises(GuardViolation, match="spec"):
                await first.execute(second_lease)
            assert ended == [], "wrong-spec execution must not close the selected runtime's preview"
            await second.release(second_lease)
            assert second_id not in await first.expired_leases()
            assert second_id in await second.expired_leases()
            assert await first.recover(second_id) is None
            assert await second.recover(second_id) is not None
            assert second is await routes.runtime_for(ref)
            assert second._budget is first._budget
            assert second._assembler is first._assembler

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_two_versions_side_by_side_leave_each_others_runs_alone_until_nobody_took_them(api_db, tmp_path, monkeypatch):
    """While a live agent moves to another version, both hosts claim from one database. A run of the other version is that version's to
    answer (the new one may still fail its checks and go); after the wait nobody else took it, so it is claimed and never lost."""
    from datetime import timedelta

    from sqlalchemy import update

    from agentogami.kernel.state import tables
    root = api_client(tmp_path)
    monkeypatch.setenv('AGENTOGAMI_OTHER_VERSION_WAIT_S', '10')

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            routes = api.kernel._spec_routes
            assert routes._other_version_wait_s == 10.0, 'the host setting reaches the claims'
            ref = await routes.register(api.kernel.spec.model_copy(update={"name": "other-version"}))
            other = await routes.runtime_for(ref)
            response = await api.client.post("/api/sessions/own/runs", headers=ALICE, json={"input": "mine", "request_key": "mine-key"})
            own_id = response.json()["run_id"]
            async with api.host.units(Scope.system(ref.client_id)) as uow:
                principal = (await uow.runs.get(own_id)).principal
            other_id = await other._start_authenticated(principal, "theirs", "second", "second-key")
            assert [lease.run_id for lease in await routes.claim("new", 10)] == [own_id], 'its own at once, the other version\'s not'
            async with api.host.units(Scope.system(ref.client_id)) as uow:
                await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == other_id).values(
                    created_at=tables.runs.c.created_at - timedelta(seconds=11)))
            assert [lease.run_id for lease in await routes.claim("new", 10)] == [other_id]

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0518_register_cannot_publish_a_candidate_policy(api_db, tmp_path, monkeypatch):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            routes = api.kernel._spec_routes
            async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
                before = await current_revision(uow)
            # A draft cannot replace trusted deployment policy, even if the
            # supplied policy itself would be valid for Composer.register.
            changed = api.kernel.spec.model_copy(update={"name": "forbidden-policy",
                "policy": PolicySpec.model_validate({"controls": [{"mode": "emergency_stop"}]})})
            with pytest.raises(SpecRejected, match="policy"):
                await routes.register(changed)
            await routes.register(api.kernel.spec.model_copy(update={"name": "same-policy"}))
            async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
                after = await current_revision(uow)
            assert after == before
            # A trusted-looking but unregistered deployment policy cannot use
            # candidate registration to publish that new policy for the client.
            from agentogami.hosts.spec_routing import _SpecRoutes
            unknown = _SpecRoutes(routes.default, routes.composer, changed, routes.units)
            with pytest.raises(SpecRejected, match="not already registered"):
                await unknown.register(changed)

            # Publication wins after the route's existence check but before
            # Composer's exclusive registration lock. Reusing the old policy
            # hash must not append or make that old revision current again.
            reached, published = asyncio.Event(), asyncio.Event()
            original = routes.composer.register
            async def delayed(spec):
                reached.set()
                await asyncio.wait_for(published.wait(), 10)
                return await original(spec)
            monkeypatch.setattr(routes.composer, "register", delayed)
            task = asyncio.create_task(routes.register(api.kernel.spec.model_copy(update={"name": "after-publication"})))
            await asyncio.wait_for(reached.wait(), 10)
            await original(changed)
            async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
                newer = await current_revision(uow)
            published.set()
            await asyncio.wait_for(task, 10)
            async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
                assert await current_revision(uow) == newer
            assert newer.revision > before.revision

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_p26_finished_runs_of_a_spec_that_no_longer_composes_never_block_the_sweeps(api_db, tmp_path, monkeypatch):
    """P26 (live stack, 2026-10-19): an upgrade changed a skill the old brain spec pinned, and the host refused to start,
    because the startup sweeps composed the spec of every run ever stored. Only specs with work left are composed: a
    finished run's spec stays out of the sweeps, while a run with work left still composes its spec, which refuses by
    name (a cancelled run with an operation of unknown outcome counts as work: Runtime.reconciliation_candidates)."""
    from sqlalchemy import update
    from agentogami.kernel.state import tables
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            routes = api.kernel._spec_routes
            old = await routes.register(api.kernel.spec.model_copy(update={"name": "designed-before-upgrade"}))
            response = await api.client.post("/api/sessions/designer/runs", headers=ALICE,
                json={"input": "first", "request_key": "p26-key"})
            assert response.status_code == 202, response.text
            async with api.host.units(Scope.system(old.client_id)) as uow:
                principal = (await uow.runs.get(response.json()["run_id"])).principal
            finished = await (await routes.runtime_for(old))._start_authenticated(principal, "designed", "old", "p26-old")
            async with api.host.units(Scope.system(old.client_id)) as uow:
                await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == finished).values(
                    status="completed", lease_owner=None, lease_expires_at=None))
            # After the upgrade the old spec no longer composes (its pinned skill changed).
            routes._runtimes.pop(old, None)
            composed = routes._runtime_for
            async def refusing(ref, **kw):
                if ref == old:
                    raise SpecRejected("skills.1: pinned skill changed")
                return await composed(ref, **kw)
            monkeypatch.setattr(routes, "_runtime_for", refusing)
            await routes.sweep_deadlines()
            await routes.sweep_approvals()
            await routes.expired_leases()
            assert finished not in await routes.reconciliation_candidates()
            await routes.claim("p26-worker", 10)
            # P113: a run with work left whose spec no longer composes is left as it is and named, not a reason to refuse.
            async with api.host.units(Scope.system(old.client_id)) as uow:
                await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == finished).values(
                    status="interrupted"))
            assert await routes.sweep_deadlines() == []
            assert [run for entry in routes.unassemblable.values() for run in entry["runs"]] == [finished]

    on_the_host(root, scenario())


def _skilled_old_spec(root, spec, name):
    """`spec` under `name`, pinning a real skill at the client root (the way the old brain pinned its playbooks)."""
    from agentogami.contracts import LocalSkillSpec
    from agentogami.kernel.compose.skill_pins import skill_tree_pin
    skill = root / "skills" / "p113"
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text("---\nname: p113\ndescription: Use when testing.\n---\nOld steps.\n", encoding="utf-8")
    pin = LocalSkillSpec(path="skills/p113", hash=skill_tree_pin(skill), listed=True)
    return skill, spec.model_copy(update={"name": name, "skills": (pin,)})


async def _orphan(api, routes, ref, who, key, status="running"):
    """A run of `ref`'s spec whose worker died: `status`, its lease expired hours ago, nobody holds it."""
    from datetime import timedelta
    from sqlalchemy import update
    from agentogami.kernel.state import tables
    async with api.host.units(Scope.system(ref.client_id)) as uow:
        principal = (await uow.runs.get(who)).principal
    run_id = await (await routes.runtime_for(ref))._start_authenticated(principal, "p113-" + key, "go", key)
    async with api.host.units(Scope.system(ref.client_id)) as uow:
        await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(
            status=status, lease_owner="dead-worker", lease_expires_at=api.kernel.clock() - timedelta(hours=5)))
    return run_id


async def _row(host, client_id, run_id):
    from sqlalchemy import select
    from agentogami.kernel.state import tables
    async with host.units(Scope.system(client_id)) as uow:
        return (await uow.session.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()


@pytest.mark.postgres
def test_p113_a_running_run_whose_pinned_skill_changed_never_blocks_startup(api_db, tmp_path):
    """P113 (live stack 1, 2026-10-22): after a deploy that changed a SKILL.md, one orphaned `running` run whose spec
    snapshot pinned the old skill hash made the whole host refuse to start ("the spec is refused at skills.0"). Design
    12.6 (active runs): a run resumes only on a compatible release, so a run this build cannot assemble is not resumed;
    it never takes the other runs or the host down with it. It stays as it is (not deleted, not replayed), is named
    in a warning and in `routes.unassemblable`, and a run whose spec still assembles is unaffected."""
    from agentogami.kernel.state import tables
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)  # one client id across the restart
    kept = {}

    async def before_the_deploy():
        async with serving(settings, root) as api:
            routes = api.kernel._spec_routes
            skill, spec = _skilled_old_spec(root, api.kernel.spec, "designed-before-upgrade")
            old = await routes.register(spec)
            first = await api.client.post("/api/sessions/designer/runs", headers=ALICE,
                json={"input": "first", "request_key": "p113-key"})
            assert first.status_code == 202, first.text
            kept["old"] = await _orphan(api, routes, old, first.json()["run_id"], "old")
            kept["current"] = first.json()["run_id"]
            kept["skill"], kept["client"] = skill, old.client_id

    on_the_host(root, before_the_deploy())
    # The deploy: the shipped skill changed, so the old snapshot's pin no longer matches the bytes at the client root.
    (kept["skill"] / "SKILL.md").write_text("---\nname: p113\ndescription: Use when testing.\n---\nNew steps.\n", encoding="utf-8")

    async def after_the_deploy():
        async with serving(settings, root) as api:  # refused here before the fix
            routes = api.kernel._spec_routes
            assert kept["old"] in await routes.expired_leases()  # the scanner recovers it, spec-free (F4); nobody claims it
            claimed = [lease.run_id for lease in await routes.claim("p113-worker", 10)]
            assert kept["current"] in claimed and kept["old"] not in claimed  # the current spec's work goes on
            held = await _row(api.host, kept["client"], kept["old"])
            assert (held["status"], held["lease_owner"]) == ("running", "dead-worker")  # untouched until a scanner pass, never deleted
            assert [run for hashes in routes.unassemblable.values() for run in hashes["runs"]] == [kept["old"]]
            assert "skills.0" in next(iter(routes.unassemblable.values()))["reason"]
            assert (await _row(api.host, kept["client"], kept["current"]))["status"] == "running"  # claimed, as usual

    on_the_host(root, after_the_deploy())


@pytest.mark.postgres
def test_p113_a_quarantined_run_keeps_its_uncertain_write_and_other_failures_still_stop_startup(api_db, tmp_path, monkeypatch):
    """P113 with I7: the quarantined run holds a write whose outcome is unknown. Nothing resends it, resolves it or
    ends the run (design 8.5, 12.6): the operation row and the run row are byte for byte what they were. Only a
    spec refusal is quarantined: a database that does not answer still stops the host (a retry could help)."""
    from sqlalchemy import select
    from agentogami.contracts import StateUnavailable
    from agentogami.kernel.state import tables
    from tests.kernel.state.conftest import StateDb
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    kept = {}

    async def before_the_deploy():
        async with serving(settings, root) as api:
            routes = api.kernel._spec_routes
            skill, spec = _skilled_old_spec(root, api.kernel.spec, "designed-before-upgrade")
            old = await routes.register(spec)
            first = await api.client.post("/api/sessions/designer/runs", headers=ALICE,
                json={"input": "first", "request_key": "p113-op-key"})
            run_id = await _orphan(api, routes, old, first.json()["run_id"], "op")
            async with api.host.units(Scope.system(old.client_id)) as uow:
                row = (await uow.session.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()
                await uow.session.execute(tables.operations.insert().values(**StateDb.operation_row(
                    client_id=old.client_id, tenant_id=row["tenant_id"], op_id="op-p113-unknown", run_id=run_id,
                    status="unknown")))
            kept.update(skill=skill, client=old.client_id, run=run_id)
            kept["op_before"] = await _operation(api.host, old.client_id)

    on_the_host(root, before_the_deploy())
    (kept["skill"] / "SKILL.md").write_text("---\nname: p113\ndescription: Use when testing.\n---\nNew steps.\n", encoding="utf-8")

    async def after_the_deploy():
        async with serving(settings, root) as api:
            routes = api.kernel._spec_routes
            assert kept["run"] in [run for entry in routes.unassemblable.values() for run in entry["runs"]]
            assert kept["run"] not in await routes.reconciliation_candidates()  # no reconciliation under another spec
            assert await _operation(api.host, kept["client"]) == kept["op_before"]  # still unknown, nothing resent
            assert (await _row(api.host, kept["client"], kept["run"]))["status"] == "running"

            async def down(*args, **kwargs):
                raise StateUnavailable(commit_unknown=False)
            monkeypatch.setattr(routes.composer, "resolve_run_spec", down)
            routes._refused.clear()  # a fresh view of the same runs
            with pytest.raises(StateUnavailable):
                await routes.sweep_deadlines()

    on_the_host(root, after_the_deploy())


async def _operation(host, client_id):
    from sqlalchemy import select
    from agentogami.kernel.state import tables
    async with host.units(Scope.system(client_id)) as uow:
        return dict((await uow.session.execute(select(tables.operations).where(
            tables.operations.c.op_id == "op-p113-unknown"))).mappings().one())


async def _claimed_orphan(api, routes, ref, who, key, *, write=None, workspace=None):
    """A run of `ref`'s spec that a worker really claimed (so it holds an open segment) and then died: `running`, its lease
    expired hours ago. `write="admitted"` also leaves one admitted write (its operation and attempt event) at the claim's
    generation, as a worker that died between the send and its receipt does."""
    from datetime import timedelta
    from sqlalchemy import select, update
    from agentogami.contracts import EventDraft
    from agentogami.kernel.events.outbox import emit
    from agentogami.kernel.state import tables
    from tests.kernel.state.conftest import StateDb
    async with api.host.units(Scope.system(ref.client_id)) as uow:
        principal = (await uow.runs.get(who)).principal
    runtime = await routes.runtime_for(ref)
    run_id = await runtime._start_authenticated(principal, "p113-" + key, "go", key)
    [lease] = [found for found in await runtime.claim("dead-worker", 10) if found.run_id == run_id]
    async with api.host.units(Scope.system(ref.client_id)) as uow:
        if write is not None:
            row = (await uow.session.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()
            await uow.session.execute(tables.operations.insert().values(**StateDb.operation_row(
                client_id=ref.client_id, tenant_id=row["tenant_id"], op_id="op-" + key, run_id=run_id, tool_call_id="call-" + key,
                generation=lease.generation, status="admitted", effect="write_reconcilable")))
            for kind in ("operation.admitted", "operation.attempt"):
                emit(uow, EventDraft(type=kind, run_id=run_id, segment_id=lease.segment_id, op_id="op-" + key,
                                     attempt_id="att-" + key, payload={"tool": "workorders.create", "generation": lease.generation}))
        values = {"lease_expires_at": api.kernel.clock() - timedelta(hours=5)}
        if workspace is not None:
            values.update(workspace_id=workspace, workspace_owner_subject_id=principal.subject_id)
        await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(**values))
    return run_id


WORKSPACE = "ws_0123456789ab"


def _deploy_changes_the_skill(kept):
    (kept["skill"] / "SKILL.md").write_text("---\nname: p113\ndescription: Use when testing.\n---\nNew steps.\n", encoding="utf-8")


@pytest.mark.postgres
def test_p113_a_quarantined_run_with_an_expired_lease_is_recovered_and_never_resends_its_write(api_db, tmp_path):
    """P113 F4 (root decision 2026-10-22, see ): a `running` run whose pinned spec this build cannot assemble and whose
    lease ran out was never recovered, so it was stuck for good (its session answered SESSION_BUSY, supersede was refused,
    cancel only flagged it, workspace deletion refused). The scanner now recovers it through the spec-free path
    (`Runtime.recover`: generation + 1, fencing a stale worker, `interrupted`). Its admitted write is marked `unknown`
    with no lookup and no resend (I7); the run then ends `needs_reconciliation`. Without a write it stays `interrupted`."""
    from agentogami.hosts.scanner import Scanner
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    kept = {}

    async def before_the_deploy():
        async with serving(settings, root) as api:
            routes = api.kernel._spec_routes
            skill, spec = _skilled_old_spec(root, api.kernel.spec, "designed-before-upgrade")
            old = await routes.register(spec)
            first = await api.client.post("/api/sessions/designer/runs", headers=ALICE,
                json={"input": "first", "request_key": "p113-r-key"})
            who = first.json()["run_id"]
            kept["plain"] = await _claimed_orphan(api, routes, old, who, "plain")
            kept["written"] = await _claimed_orphan(api, routes, old, who, "written", write="admitted")
            kept.update(skill=skill, client=old.client_id)
            kept["before"] = {name: (await _row(api.host, old.client_id, kept[name]))["generation"] for name in ("plain", "written")}

    on_the_host(root, before_the_deploy())
    _deploy_changes_the_skill(kept)

    async def after_the_deploy():
        async with serving(settings, root) as api:
            routes = api.kernel._spec_routes
            assert set(await routes.expired_leases()) == {kept["plain"], kept["written"]}
            await Scanner(routes, reconcile=api.kernel.recovery.reconcile_admitted).scan_once()
            plain = await _row(api.host, kept["client"], kept["plain"])
            written = await _row(api.host, kept["client"], kept["written"])
            assert (plain["status"], plain["lease_owner"]) == ("interrupted", None)
            assert plain["generation"] == kept["before"]["plain"] + 1  # a stale worker is fenced
            assert (written["status"], written["lease_owner"]) == ("needs_reconciliation", None)
            from sqlalchemy import select
            from agentogami.kernel.state import tables
            async with api.host.units(Scope.system(kept["client"])) as uow:
                op = (await uow.session.execute(select(tables.operations).where(
                    tables.operations.c.op_id == "op-written"))).mappings().one()
                attempts = (await uow.session.execute(select(tables.outbox_events.c.attempt_id).where(
                    tables.outbox_events.c.op_id == "op-written", tables.outbox_events.c.type == "operation.attempt"))).all()
            assert op["status"] == "unknown"
            assert len(attempts) == 1, "no lookup and no resend: the original attempt is the only one"
            assert await routes.expired_leases() == []  # nothing is left for the next pass

    on_the_host(root, after_the_deploy())


@pytest.mark.postgres
def test_p113_a_recovered_quarantined_run_can_be_cancelled_and_answers_409_to_a_resume(api_db, tmp_path):
    """P113 F4: once recovered, cancel ends the run (`cancelled`, which frees its session), workspace deletion no longer
    counts it as busy work, and a resume answers 409 `incompatible_contract` like a run of another contract (not a raw
    `SpecRejected`: its pinned spec cannot be assembled on this build, design 12.6)."""
    from agentogami.hosts.scanner import Scanner
    from agentogami.kernel.events.registry import WorkspaceAttribution
    from agentogami.kernel.runtime.run_erasure import RunErasureRefused, run_census
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    kept = {}

    async def before_the_deploy():
        async with serving(settings, root) as api:
            routes = api.kernel._spec_routes
            skill, spec = _skilled_old_spec(root, api.kernel.spec, "designed-before-upgrade")
            old = await routes.register(spec)
            first = await api.client.post("/api/sessions/designer/runs", headers=ALICE,
                json={"input": "first", "request_key": "p113-c-key"})
            who = first.json()["run_id"]
            kept["cancelled"] = await _claimed_orphan(api, routes, old, who, "cancelled")
            kept["resumed"] = await _claimed_orphan(api, routes, old, who, "resumed")
            row = await _row(api.host, old.client_id, kept["cancelled"])
            kept.update(skill=skill, client=old.client_id, tenant=row["tenant_id"], subject=row["principal"]["subject_id"])

    on_the_host(root, before_the_deploy())
    _deploy_changes_the_skill(kept)

    async def after_the_deploy():
        async with serving(settings, root) as api:
            routes = api.kernel._spec_routes
            await Scanner(routes, reconcile=api.kernel.recovery.reconcile_admitted).scan_once()
            resume = await api.client.post(f"/api/runs/{kept['resumed']}/resume", headers=ALICE)
            assert (resume.status_code, resume.json()) == (409, {"kind": "incompatible_contract"}), resume.text
            assert (await _row(api.host, kept["client"], kept["resumed"]))["status"] == "interrupted"  # nothing was written
            async def census():
                # The workspace attribution is set only for the census (cancel's publication guard wants a real workspace row).
                from sqlalchemy import update
                from agentogami.kernel.state import tables
                async def attribute(workspace, subject):
                    async with api.host.units(Scope.system(kept["client"])) as uow:
                        await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == kept["cancelled"]).values(
                            workspace_id=workspace, workspace_owner_subject_id=subject))
                await attribute(WORKSPACE, kept["subject"])
                try:
                    async with api.host.units(Scope(client_id=kept["client"], tenant_id=kept["tenant"])) as uow:
                        return await run_census(uow, WorkspaceAttribution(workspace_id=WORKSPACE, client_id=kept["client"],
                            tenant_id=kept["tenant"], subject_id=kept["subject"], kind="user"))
                finally:
                    await attribute(None, None)
            with pytest.raises(RunErasureRefused) as busy:   # recovered, but not ended: still not erasable
                await census()
            assert busy.value.busy == (kept["cancelled"],)
            cancel = await api.client.post(f"/api/runs/{kept['cancelled']}/cancel", headers=ALICE)
            assert cancel.status_code == 202, cancel.text
            assert (await _row(api.host, kept["client"], kept["cancelled"]))["status"] == "cancelled"
            assert kept["cancelled"] in (await census()).closure.run_ids  # workspace deletion is no longer blocked by it

    on_the_host(root, after_the_deploy())


@pytest.mark.postgres
def test_p113_a_quarantined_run_whose_snapshot_no_longer_validates_still_reaches_needs_reconciliation(api_db, tmp_path):
    """Review F1 of P113 (I7): when the quarantined run's stored snapshot no longer even validates, recovery's spec
    resolver refuses it. That refusal must not repeat on every scanner pass for ever (its admitted write never became
    `unknown` and the run never reached `needs_reconciliation`): the write is recorded `unknown` with no lookup and no
    resend, exactly as for a snapshot that validates but does not compose."""
    from sqlalchemy import select, update
    from agentogami.hosts.scanner import Scanner
    from agentogami.kernel.state import tables
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    kept = {}

    async def before_the_upgrade():
        async with serving(settings, root) as api:
            routes = api.kernel._spec_routes
            old = await routes.register(api.kernel.spec.model_copy(update={"name": "designed-before-upgrade"}))
            first = await api.client.post("/api/sessions/designer/runs", headers=ALICE,
                json={"input": "first", "request_key": "p113-f1-key"})
            kept["written"] = await _claimed_orphan(api, routes, old, first.json()["run_id"], "f1", write="admitted")
            kept.update(client=old.client_id, digest=old.spec_hash)
            async with api.host.units(Scope.system(old.client_id)) as uow:  # the stored snapshot no longer validates
                await uow.session.execute(update(tables.spec_snapshots).where(
                    tables.spec_snapshots.c.spec_hash == old.spec_hash).values(spec={"name": "designed-before-upgrade"}))

    on_the_host(root, before_the_upgrade())

    async def after_the_upgrade():
        async with serving(settings, root) as api:
            routes = api.kernel._spec_routes
            assert kept["digest"] in routes.unassemblable
            for _ in range(2):  # a second pass finds nothing left to do
                await Scanner(routes, reconcile=api.kernel.recovery.reconcile_admitted).scan_once()
            written = await _row(api.host, kept["client"], kept["written"])
            assert (written["status"], written["lease_owner"]) == ("needs_reconciliation", None)
            async with api.host.units(Scope.system(kept["client"])) as uow:
                op = (await uow.session.execute(select(tables.operations).where(
                    tables.operations.c.op_id == "op-f1"))).mappings().one()
                attempts = (await uow.session.execute(select(tables.outbox_events.c.attempt_id).where(
                    tables.outbox_events.c.op_id == "op-f1", tables.outbox_events.c.type == "operation.attempt"))).all()
            assert op["status"] == "unknown"
            assert len(attempts) == 1, "no lookup and no resend, on either pass"
            assert await routes.expired_leases() == []

    on_the_host(root, after_the_upgrade())


@pytest.mark.postgres
def test_d393_recovery_of_a_taskless_run_after_an_upgrade_to_tasks_still_looks_up_its_write(pg_schema, tmp_path, monkeypatch):
    """Review F2 of P113: the scanner calls `reconcile_admitted` outside `_retained`, so recovery's assembly of a historical
    taskless ACT run on a deployment that now has `tasks` lost the persisted-run allowance and was refused ("task controls
    differ"); with that refusal no longer swallowed as a quarantine, the write would never be looked up. Recovery assembles
    the run's own stored spec as the persisted run it is: its reconcilable write is looked up (I7: never resent blind)."""
    from dataclasses import replace
    from sqlalchemy import select
    from agentogami.contracts import ExecLimits, Profile, StateUnavailable
    from agentogami.hosts.scanner import Scanner
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    from agentogami.kernel.dispatch.admission import Admission
    from agentogami.kernel.policy.decisions import ApprovalDecisions
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.fakes.connector import FakeConnector
    from agentogami.testing.reference import writes
    from agentogami.testing.reference.harness import ReferenceKernel
    import agentogami.testing.reference.harness as reference

    old_client = writes.fixture_client()
    old_client = replace(old_client, deploy=old_client.deploy.model_copy(update={
        'budget': tasks.fixture_client().deploy.budget}))
    new_spec = old_client.spec.model_copy(update={'profile': Profile.OPERATOR,
        'capabilities': tasks.fixture_client().spec.capabilities})
    harness = ReferenceKernel(pg_schema, client=old_client)
    harness.principal = harness.principal.model_copy(update={'scopes': frozenset({'orders.read', 'orders.write'})})
    digest = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'
    sandbox = TaskSandboxHost(image_digest=digest, image='python@'+digest, staging_root=tmp_path,
        limits=ExecLimits(cpus=1.0, memory_bytes=64*1024*1024, max_processes=24,
            wall_time_s=20.0, output_bytes=4096), scratch_quota_bytes=5*1024*1024,
        manifest_limit_bytes=65536, sandbox_python='python')
    opened = reference.open_kernel
    monkeypatch.setattr(reference, 'open_kernel', lambda *a, **kw: opened(*a, **kw, _task_sandbox=sandbox))
    destination = FakeConnector('WRITE_RECONCILABLE')
    saved = {}

    async def lost_write(kernel):
        rid = await kernel.runtime._start_authenticated(harness.principal, 'old-write', 'write', 'old-write')
        harness._scripts[rid] = (('records.write_reconcilable', {'record_id': 'r-1'}),)
        [lease] = await kernel.runtime.claim('old-worker', 1)
        await kernel.runtime.execute(lease)
        assert (await kernel.runtime.result(rid, harness.principal)).status.value == 'waiting_approval'
        async with kernel.host.engine.connect() as conn:
            [approval] = (await conn.execute(select(tables.approvals).where(
                tables.approvals.c.run_id == rid))).mappings().all()
        reviewer = await kernel.composer._authority.current(harness.client_id, 't1', 'reviewer-1')
        await ApprovalDecisions(kernel.host.units, kernel.composer._authority,
            tools=kernel.composer._assembled_tools(kernel.spec_ref)[0], clock=harness.clock,
            approvals_decided=kernel.runtime.approvals_decided).decide(
                approval['approval_id'], reviewer.principal, 'approve', approval['revision'])
        [lease] = await kernel.runtime.claim('old-worker', 1)
        original = Admission.admit

        async def lost(service, *args, **kwargs):  # the worker dies after the write was admitted, before it was sent
            await original(service, *args, **kwargs)
            raise StateUnavailable(commit_unknown=True)
        with monkeypatch.context() as fault, writes.bind(destination):
            fault.setattr(Admission, 'admit', lost)
            with pytest.raises(StateUnavailable):
                await kernel.runtime.execute(lease)
        async with kernel.host.engine.connect() as conn:
            [operation] = (await conn.execute(select(tables.operations).where(
                tables.operations.c.run_id == rid))).mappings().all()
        assert operation['status'] == 'admitted' and destination.calls == []
        saved['run'] = rid
    harness._drive(lost_write)
    harness.clock.advance(31)
    harness._client = replace(old_client, spec=new_spec)

    async def recovered(kernel):
        with writes.bind(destination):
            await Scanner(kernel.runtime, reconcile=kernel.recovery.reconcile_admitted).scan_once()
        async with kernel.host.engine.connect() as conn:
            [operation] = (await conn.execute(select(tables.operations).where(
                tables.operations.c.run_id == saved['run']))).mappings().all()
        assert [call.kind for call in destination.calls][:1] == ['lookup'], destination.calls
        assert operation['status'] not in ('admitted', 'unknown')
        assert len(destination.effects) <= 1
    harness._drive(recovered)
