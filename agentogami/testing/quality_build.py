"""Offline fixture: commit one real build for a workspace through the production build destination.

Shared by the 04.98 admission and 04.99 candidate fixtures, which both need the owned committed build that
an evaluation target (or a candidate's base) must be. It still runs the real `build_agent` write path.
"""
import asyncio
import hashlib
import json

from agentogami.contracts import AuthorizedAction, RunIdentity


async def commit_build(kernel, products, principal, wid, run_id, *, prompt='Ask the client for an order identifier.',
                       profile=None, register=True):
    """Commit `design/proposed-spec.json` as the workspace build, authorised by the existing run `run_id`.

    `register=False` commits the same build record without composing the built spec (a proof that runs no case, such as
    the 04.95 lost-response publication proofs, whose harness admits only the composition under test)."""
    from brain.build import build_agent
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
    from agentogami.kernel.dispatch.prepare import prepare_write
    from agentogami.kernel.dispatch.tool_context import ClientToolContext
    from agentogami.kernel.policy import scope_of
    async with kernel.host.units(scope_of(principal)) as uow:
        run = await uow.runs.get(run_id)
    store = products.owned(principal, wid)
    if profile is not None:
        from agentogami.hosts.product import principal_binding
        store.set_build_profile(wid, expected_revision=store.build_profile(wid)['revision'], profile=profile,
                                principal=principal_binding(principal))
    content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': prompt})
    store.write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    destination = _KernelBuildDestination(products, kernel._spec_routes, principal, wid, client=kernel.client)
    from agentogami.hosts.auth import authenticator_for
    destination._loop = asyncio.get_running_loop()
    destination._card_authority = await authenticator_for(kernel)   # as the host binding sets it (owner-card projections)
    identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
        run_id=run.run_id, root_run_id=run.root_run_id, parent_run_id=None, segment_id='candidate-base',
        generation=run.generation, policy_revision=run.policy_revision)
    prepared = await prepare_write(identity, build_agent.spec, tool_call_id='candidate-base',
        args={'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()},
        context=ClientToolContext(destination))
    approval_id = await record_build_approval(kernel, principal, run, prepared, idempotency_key='fixture-build')
    routes = kernel._spec_routes
    if not register:
        from agentogami.contracts import SpecRef
        from agentogami.kernel.compose import spec_hash
        async def offline(spec):
            return SpecRef(client_id=principal.client_id, name=spec.name, version=spec.version, spec_hash=spec_hash(spec))
        routes.register = offline
    try:
        outcome = await destination.execute_async(AuthorizedAction(prepared=prepared, approval_id=approval_id,
            reservation_id=None, generation=run.generation, idempotency_key='fixture-build'))
    finally:
        routes.__dict__.pop('register', None)
    assert outcome.receipt is not None, (outcome.kind, outcome.model_result)
    return store


async def record_build_approval(kernel, principal, run, prepared, *, idempotency_key):
    """The rows dispatch leaves for a build the client approved on its card: the succeeded `brain.build_agent`
    operation and its consumed approval, decided by the owner with a role they hold. The quality host reads that approval
    as the authority for the workspace's quality set and self-test (hosts/build_approval.py). Written through the
    kernel's own row writers; one per prepared call (a second commit of the same call replays its receipt)."""
    from datetime import timedelta
    from uuid import uuid4
    from agentogami.contracts import ApprovalStatus, OperationStatus, ReviewerRule
    from agentogami.hosts.auth import authenticator_for
    from agentogami.kernel.dispatch.operation_rows import insert_operation
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.approval_rows import insert_approval, set_approval_status
    from agentogami.kernel.state.repositories import OperationRepository
    reviewer = await (await authenticator_for(kernel)).current(principal.client_id, principal.tenant_id,
                                                               principal.subject_id)
    if reviewer is None or not reviewer.roles:
        # An owner who could never review a card has no build approval: the build commits as before, and anything
        # the build approval would authorize (a set, a fixture, a self-test) is refused for this fixture.
        return 'fixture-build'
    now = kernel.clock()
    async with kernel.host.units(scope_of(principal)) as uow:
        try:
            existing = await OperationRepository(uow.session, uow.scope).get(prepared.op_id)
        except Exception:
            existing = None
        if existing is not None:
            return existing.approval_id
        approval_id = uuid4().hex
        await insert_operation(uow, prepared, status=OperationStatus.SUCCEEDED, approval_id=approval_id,
                               idempotency_key=idempotency_key, generation=run.generation, admitted_at=now)
        pending = await insert_approval(uow, op_id=prepared.op_id, run_id=run.run_id, tool=prepared.tool,
            tool_version=prepared.tool_version, digest=prepared.digest, requested_by=principal.subject_id,
            reviewers=ReviewerRule(roles={sorted(reviewer.roles)[0]}, count=1, not_requester=False),
            policy_revision=run.policy_revision, expires_at=now + timedelta(hours=1), approval_id=approval_id)
        approved = await set_approval_status(uow, approval_id, expected_revision=pending.revision,
            status=ApprovalStatus.APPROVED, decided_by=principal.subject_id, decided_at=now)
        await set_approval_status(uow, approval_id, expected_revision=approved.revision,
            status=ApprovalStatus.CONSUMED, consumed_at=now)
    return approval_id
