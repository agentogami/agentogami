"""04.41: explicit offline actors and requests for the shipped Tasks tools."""
from dataclasses import replace

from agentogami.contracts import AgentSpec
from agentogami.kernel.compose import DeploySpec
from agentogami.testing.reference.writes import fixture_client as write_client

OBJECTIVE = "Prepare the requested quarterly report."
CREATE = {"objective": OBJECTIVE, "constraints": ["Use the supplied source."],
          "done_criteria": ["The report covers the requested quarter."],
          "limits": {"spend": 1, "max_runs": 1}}


def fixture_client():
    client = write_client()
    raw = client.spec.model_dump(mode="json")
    raw.update(name="tasks-fixture", tools={"modules": []}, capabilities={"tasks": {
        "idempotency_window_s": 600.0, "max_active_tasks_per_principal": 2,
        "max_task_runs_per_deployment": 3}})
    raw["policy"]["approvals"] = {}
    deploy = client.deploy.model_dump(mode="json")
    deploy["budget"] = {**deploy.get("budget", {}),
                        "principal_day": {"amount": 50_000_000, "currency": "USD"}}
    deploy["identity"]["tokens"][0]["scopes"] = ["tasks.read", "tasks.write"]
    return replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))


def offline_identity(client):
    """The fixture's requester and reviewer actors, with the shipped client role when the spec defines it."""
    identity = fixture_client().deploy.identity
    if "client" in client.spec.policy.roles:
        # Fixed offline actors for the shipped client-role ceiling, never roles
        # inferred from arbitrary policy or extra granted scopes. The standalone
        # task composition retains its original requester/supervisor actors.
        requester, reviewer = identity.tokens
        identity = identity.model_copy(update={"tokens": (
            requester.model_copy(update={"roles": ("client",)}),
            reviewer.model_copy(update={"roles": ("client", "supervisor")}))})
    return identity


def harness_for(composition, schema, *, approve_auto_resume=False):
    from agentogami.testing.reference.harness import ReferenceKernel
    # Explicit offline actors, as the existing native fixture identity override.
    # This proves callbacks, never a customer's deployment permission activation.
    identity = offline_identity(composition.client)
    client = replace(composition.client, deploy=composition.client.deploy.model_copy(
        update={"identity": identity}))
    if approve_auto_resume:
        from agentogami.contracts import PolicyApprovalSpec
        # Explicit offline reviewer, never production or model-supplied authority.
        # Existing configured approval restrictions retain precedence.
        approvals = {"set_auto_resume": PolicyApprovalSpec(reviewers={"role": "supervisor"}),
                     **client.spec.policy.approvals}
        client = replace(client, spec=client.spec.model_copy(update={
            "policy": client.spec.policy.model_copy(update={"approvals": approvals})}))
    harness = ReferenceKernel(schema, client=client, catalog=composition.composer._catalog)
    harness.principal = harness.principal.model_copy(update={"scopes": frozenset({"tasks.read", "tasks.write"})})
    return harness


async def admit(harness, kernel, script, *, session, key):
    run_id = await kernel.runtime._start_authenticated(harness.principal, session, OBJECTIVE, key)
    harness._scripts[run_id] = script
    return run_id


async def execute(harness, kernel, run_id):
    from sqlalchemy import select
    from agentogami.kernel.state import tables
    from agentogami.kernel.policy.decisions import ApprovalDecisions
    [lease] = await kernel.runtime.claim("tasks-fixture", 1)
    assert lease.run_id == run_id
    await kernel.runtime.execute(lease)
    async with kernel.host.engine.connect() as conn:
        approvals = (await conn.execute(select(tables.approvals).where(
            tables.approvals.c.run_id == run_id, tables.approvals.c.status == "pending"))).mappings().all()
    if approvals:
        reviewer = await kernel.composer._authority.current(harness.client_id, "t1", "reviewer-1")
        declarations, _ = kernel.composer._assembled_tools(kernel.spec_ref)
        service = ApprovalDecisions(kernel.host.units, kernel.composer._authority, tools=declarations,
            clock=harness.clock, approvals_decided=kernel.runtime.approvals_decided)
        for approval in approvals:
            await service.decide(approval["approval_id"], reviewer.principal, "approve", approval["revision"])
        [lease] = await kernel.runtime.claim("tasks-fixture", 1)
        await kernel.runtime.execute(lease)


async def rows(kernel, harness):
    from sqlalchemy import select
    from agentogami.hosts.task_schema import task_tables
    async with kernel.host.engine.connect() as conn:
        result = {}
        for name, item in task_tables().items():
            table = item.table
            result[name] = [dict(row) for row in (await conn.execute(select(table).where(
                table.c.client_id == harness.client_id, table.c.tenant_id == harness.principal.tenant_id))).mappings()]
        return result
