"""04.54 / brain-growth 4.2: private admitted GitHub publication boundary.

Hermes review_create_pr supplies publish-before-PR ordering, not authority or
retry policy. reference approvals/reap_stale_run supply exact scoped binding and the
rule that a begun send without a receipt remains unknown. Core operation state
is exclusively dispatch-owned; only PrPhases writes the private phase journal.
"""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass

from sqlalchemy import select

from agentogami.adapters.github_pr import GitHubPrLookup, PrTarget, operator_observation_matches
from agentogami.adapters.github_pr_plan import plan_commit, plan_tree
from agentogami.adapters.github_pr_publish import publication_steps
from agentogami.adapters.http.connector import DestinationContract, HeaderAuth, HttpConnector
from agentogami.contracts import (ApprovalStatus, Ask, EffectClass, GuardViolation,
    LookupFound, LookupIndeterminate, LookupResumable, OperationStatus, OutcomeKind, PolicySpec,
    PrincipalKind, RunFence, RunStatus, ToolOutcome)
from agentogami.hosts.pr_phases import PrPhases, phases
from agentogami.hosts.pr_snapshot import verified_snapshot
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.frontier import check_frontier
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.dispatch.prepare import canonical_json, op_id_for
from agentogami.kernel.dispatch.replay import stored_action
from agentogami.kernel.dispatch.tool_context import ClientToolContext
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.consume import current_requester
from agentogami.kernel.policy.evaluation import _evaluate
from agentogami.kernel.policy.revisions import current_revision, lock_exclusive
from agentogami.kernel.state.advisory import busy
from agentogami.kernel.state.repositories import ApprovalRepository, OperationRepository, in_scope


@dataclass(frozen=True)
class _PrContext(ClientToolContext):
    _pr_facts: object


class _FencedClient:
    """One request's final check after credential resolution, inside host locks.

HttpConnector invokes send in its bounded child task. The captured dispatch call
must still be live; it cannot be replaced by a child's ambient call authority.
No client, credential or callback is given to a capability or sandbox.
"""
    def __init__(self, client, check):
        self.client, self.check = client, check

    async def send(self, request, **kwargs):
        await self.check(request)
        return await self.client.send(request, **kwargs)


class PrService:
    def __init__(self, *, units, fence, recovered_fence, authority, verification,
                 source, http_client, secret, clock):
        if source is None or verification is None or recovered_fence is None:
            raise ValueError('PR requires explicit trusted provisioning and runtime fences')
        self.units, self.fence, self.recovered_fence = units, fence, recovered_fence
        self.authority, self.verification, self.source = authority, verification, source
        self.http_client, self.secret, self.clock = http_client, secret, clock
        self.phases = PrPhases()

    def bind(self, registry, spec_ref):
        return _BoundPr(self, registry, spec_ref)


@dataclass(frozen=True)
class _BoundPr:
    service: object
    registry: object
    spec_ref: object

    def _live(self, action=None, *, preparation=False, observation=False):
        authority, call = namespace_context()
        if observation and (action is not None or authorized_action() is not None
                or authority is None or authority.effect is not EffectClass.READ):
            raise GuardViolation('PR observation requires its read-only lookup authority')
        if (authority is None or not authority.active or authority.capability != 'exec'
                or (authority.cancelled() and not observation)
                or authority.deps.identity.principal.client_id != self.spec_ref.client_id):
            raise GuardViolation('PR requires its current spec dispatch authority')
        # RunIdentity has no SpecRef. _run reads the exact spec_hash under the
        # authoritative Runtime fence BEFORE provisioning, artifacts or HTTP.
        if not preparation and (call is None or not call.active or call.authority is not authority
                or call.task is not asyncio.current_task()):
            raise GuardViolation('PR requires its active same-task guarded call')
        if action is not None and (authorized_action() is not action
                or action.prepared.tool != 'open_pr' or action.prepared.effect is not EffectClass.WRITE_RECONCILABLE
                or action.prepared.call_key != (authority.deps.identity.run_id, authority.key[1])
                or action.generation != authority.deps.identity.generation):
            raise GuardViolation('PR action differs from current dispatch authority')
        return authority, call

    async def _run(self, uow, identity, *, recovery=False, observation=False):
        check = self.service.recovered_fence if recovery else self.service.fence
        run = await check(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
        if (run.principal != identity.principal or run.session_id != identity.session_id
                or run.spec_hash != self.spec_ref.spec_hash or (run.cancel_requested and not observation)):
            raise GuardViolation('PR run owner, spec, session or cancellation changed')
        return run

    async def _record(self, identity):
        record = await asyncio.to_thread(self.service.source.read)
        if (record.client_id, record.tenant_id) != (identity.principal.client_id, identity.principal.tenant_id):
            raise GuardViolation('PR provisioning belongs to another tenant')
        return record

    def _http(self, uow, identity, record, authority, call, *, recovery=False, publication=None, observation=False):
        async def check(request):
            # Runs inside HttpConnector's bounded transport child, after secrets.
            # The parent's exact call object and current run fence remain binding.
            if observation and (publication is not None or request.method != 'GET'
                    or authority.effect is not EffectClass.READ or authorized_action() is not None):
                raise GuardViolation('PR observation transport is GET-only without write authority')
            if (not authority.active or namespace_context() != (authority, call)
                    or (authority.cancelled() and not observation) or (call is not None and not call.active)):
                raise GuardViolation('PR request outlived dispatch authority')
            if await self._record(identity) != record:
                raise GuardViolation('PR provisioning changed before send')
            run = await self._run(uow, identity, recovery=recovery, observation=observation)
            await self._requester(run)
            if publication is not None:
                action, operation, snapshot = publication
                if authorized_action() is not action or action.generation != identity.generation:
                    raise GuardViolation('PR transport lost its exact action')
                await self._approval(uow, run, identity, action, operation, snapshot)
                await self._run(uow, identity, recovery=recovery)
        return HttpConnector(_FencedClient(self.service.http_client, check),
            DestinationContract(scheme='https', host='api.github.com',
                auth=HeaderAuth(ref=record.credential), idempotency_header=None),
            secret=self.service.source.secret_resolver(self.service.secret, record), env='production')

    async def _requester(self, run):
        tool = self.registry.resolve('open_pr')
        if (tool is None or tool.name not in run.scope.allowed_tools
                or not tool.scopes <= run.principal.scopes):
            raise GuardViolation('PR is outside the admitted run scope')
        return await current_requester(self.service.authority, run.principal, tool)

    async def _snapshot(self, uow, run, task_id):
        snapshot = await verified_snapshot(self.service.verification, uow, run.principal, task_id,
            spec_ref=self.spec_ref)
        task, _ = await self.service.verification.snapshot(uow, run, task_id, locked=True)
        if (task['state'] not in {'open', 'active', 'verifying'}
                or 'open_pr' not in task['scope_snapshot']['allowed_tools']):
            raise GuardViolation('PR is outside the current task scope')
        return snapshot

    async def prepare(self, identity, spec, context, registry, args):
        authority, call = self._live(preparation=True)
        if spec.name != 'open_pr' or registry is not self.registry or authority.deps.identity != identity:
            raise GuardViolation('PR preparation binding changed')
        async with self.service.units(scope_of(identity.principal)) as uow:
            run = await self._run(uow, identity)
            await self._requester(run)
            record = await self._record(identity)
            snapshot = await self._snapshot(uow, run, args['task'])
            facts = snapshot.proof
            if facts['repository'] != record.repository:
                raise GuardViolation('PR repository is not provisioned')
            http = self._http(uow, identity, record, authority, call)
            if not await operator_observation_matches(http, record, timeout_s=spec.timeout_s):
                raise GuardViolation('PR provider facts differ from operator provisioning')
            prefix = '/repos/' + record.repository
            base = await http.send('GET', prefix+'/git/commits/'+facts['base_revision'], timeout_s=spec.timeout_s)
            if (base.kind is not OutcomeKind.SUCCESS or base.status != 200 or not isinstance(base.body, dict)
                    or base.body.get('sha') != facts['base_revision'] or not isinstance(base.body.get('tree'), dict)):
                raise GuardViolation('PR immutable base commit is unavailable')
            tree_sha = base.body['tree'].get('sha')
            if not isinstance(tree_sha, str) or len(tree_sha) != 40 or any(c not in '0123456789abcdef' for c in tree_sha):
                raise GuardViolation('PR base tree identity is invalid')
            base_tree = await http.send('GET', prefix+'/git/trees/'+tree_sha,
                timeout_s=spec.timeout_s, params={'recursive': '1'})
            if (base_tree.kind is not OutcomeKind.SUCCESS or base_tree.status != 200
                    or not isinstance(base_tree.body, dict) or base_tree.body.get('sha') != tree_sha):
                raise GuardViolation('PR immutable base tree is unavailable')
            tree = await asyncio.to_thread(plan_tree, base_tree.body, dict(snapshot.files), snapshot.deleted)
            if tree.tree == tree_sha:
                raise GuardViolation('PR verified snapshot has no changes')
            timestamp = int(self.service.clock().timestamp())
            commit = await asyncio.to_thread(plan_commit, tree.tree, parent=facts['base_revision'],
                name=record.author_name, email=record.author_email, timestamp=timestamp, message=args['title']+'\n')
            target = PrTarget(record.repository, 'brain/'+args['task']+'/'+op_id_for((identity.run_id, authority.key[1])),
                'main', facts['base_revision'], commit.sha, tree.tree)
            captured = {'snapshot': facts, 'target': asdict(target), 'base_tree': base_tree.body,
                'commit': commit.body, 'timestamp': timestamp, 'provision': record.binding,
                'requires_client_staff': True}
            self._live(preparation=True)
            await self._run(uow, identity)
        return _PrContext(context.deps, captured)

    async def _approval(self, uow, run, identity, action, operation, snapshot):
        """Recheck current human authority after every awaited secret resolution.

Run/policy/task locks are already held by _transaction. Token resolution cannot
leave an earlier reviewer or requester observation authorizing a later request.
"""
        tool = self.registry.resolve('open_pr')
        requester = await self._requester(run)
        revision = await current_revision(uow)
        if revision is None:
            raise GuardViolation('PR current policy is unavailable')
        decision = _evaluate(identity.model_copy(update={'principal': requester.principal,
            'policy_revision': revision.revision}), action.prepared, scope=run.scope, tool=tool,
            policy=PolicySpec.model_validate(revision.content), conditional_default=None)
        if not isinstance(decision, Ask):
            raise GuardViolation('PR requires current exact owner approval')
        approval = await ApprovalRepository(uow.session, uow.scope).get(action.approval_id)
        reviewer = await self.service.authority.current(run.client_id, run.tenant_id, approval.decided_by)
        if (action.prepared.preconditions.get('requires_client_staff') is not True
                or approval.status is not ApprovalStatus.CONSUMED or approval.op_id != operation.op_id
                or approval.digest != operation.digest or approval.tool_version != tool.version
                or approval.policy_revision != revision.revision or approval.expires_at <= self.service.clock()
                or approval.requested_by != run.principal.subject_id
                or approval.decided_by != snapshot.proof['owner_subject_id']
                or reviewer is None or reviewer.principal.kind is not PrincipalKind.USER or reviewer.client_staff is not True
                or (reviewer.principal.client_id, reviewer.principal.tenant_id, reviewer.principal.subject_id)
                    != (run.client_id, run.tenant_id, approval.decided_by)
                or approval.reviewers != decision.reviewers or approval.reviewers.count != 1
                or approval.reviewers.subject_id is not None or not reviewer.roles & approval.reviewers.roles
                or (approval.reviewers.not_requester and approval.decided_by == approval.requested_by)):
            raise GuardViolation('PR approval is not the current authorized task owner')

    @asynccontextmanager
    async def _transaction(self, action):
        authority, call = self._live(action)
        identity = authority.deps.identity
        async with self.service.units(scope_of(identity.principal)) as uow:
            # Recovery authority is a freshly minted current-generation action.
            # The old admission's generation remains immutable evidence.
            observed = await uow.runs.get(identity.run_id)
            recovery = observed.status is not RunStatus.RUNNING
            run = await self._run(uow, identity, recovery=recovery)
            await lock_exclusive(uow)
            tool = self.registry.resolve('open_pr')
            operation = await OperationRepository(uow.session, uow.scope).by_call(*action.prepared.call_key)
            # D178 retains partial effects as UNKNOWN while a fresh token admits
            # the same approved operation. The token is checked above, never
            # inferred from the journal or an old worker's generation.
            partial = False
            if operation is not None and operation.status is OperationStatus.UNKNOWN and operation.reason == 'partial_operation':
                stored = operation.model_dump(mode='json')
                receipt = stored['receipt']
                partial = (isinstance(receipt, dict) and receipt.get('version') == 1
                    and receipt.get('omitted') == {} and canonical_json(receipt.get('destination')) ==
                        canonical_json({**stored['preconditions']['target'], 'completed_phase': 'branch'}))
            if (tool is None or operation is None or (operation.status is not OperationStatus.ADMITTED and not partial)
                    or operation.idempotency_key != action.idempotency_key or operation.approval_id != action.approval_id
                    or operation.grant_id is not None or action.grant_id is not None or action.approval_id is None
                    or stored_action(operation, identity, tool, action.prepared.call_key[1],
                        action.prepared.model_dump(mode='json')['args']) != action.prepared):
                raise GuardViolation('PR differs from its committed exact approval admission')
            await check_frontier(uow, run.principal, action.prepared, tool)
            snapshot = await self._snapshot(uow, run, action.prepared.args['task'])
            await self._approval(uow, run, identity, action, operation, snapshot)
            facts = action.prepared.model_dump(mode='json')['preconditions']
            record = await self._record(identity)
            if (canonical_json(snapshot.proof) != canonical_json(facts['snapshot'])
                    or record.binding != facts['provision'] or record.repository != facts['target']['repository']):
                raise GuardViolation('PR approved snapshot or provisioning changed')
            self._live(action)
            await self._run(uow, identity, recovery=recovery)
            http = self._http(uow, identity, record, authority, call, recovery=recovery,
                publication=(action, operation, snapshot))
            async def still_current():
                self._live(action)
                await self._run(uow, identity, recovery=recovery)
            uow.before_commit(still_current)
            yield uow, snapshot, record, http

    async def _plan(self, action, snapshot, record):
        facts = action.prepared.model_dump(mode='json')['preconditions']
        target = PrTarget(**facts['target'])
        tree = await asyncio.to_thread(plan_tree, facts['base_tree'], dict(snapshot.files), snapshot.deleted)
        commit = await asyncio.to_thread(plan_commit, tree.tree, parent=target.base, name=record.author_name,
            email=record.author_email, timestamp=facts['timestamp'], message=action.prepared.args['title']+'\n')
        if commit.body != facts['commit'] or commit.sha != target.head or tree.tree != target.tree:
            raise GuardViolation('PR immutable publication plan changed')
        return target, publication_steps(target, tree, commit,
            title=action.prepared.args['title'], body=action.prepared.args['body'])

    async def _readback(self, http, target, step, timeout):
        if step.key == 'pr':
            found = await GitHubPrLookup(http, timeout_s=timeout).lookup(target)
            return found.model_dump(mode='json')['receipt'] if isinstance(found, LookupFound) else None
        suffix = ('blobs/'+step.expected if step.key.startswith('blob:') else
            'trees/'+step.expected if step.key == 'tree' else 'commits/'+target.head
            if step.key == 'commit' else 'ref/heads/'+target.branch)
        result = await http.send('GET', '/repos/'+target.repository+'/git/'+suffix, timeout_s=timeout)
        return self._receipt(result, target, step, expected_status=200)

    def _receipt(self, result, target, step, *, expected_status=201):
        if result.kind is not OutcomeKind.SUCCESS or result.status != expected_status or not isinstance(result.body, dict):
            return None
        body = result.body
        if step.key == 'branch':
            return ({'ref': 'refs/heads/'+target.branch, 'sha': target.head}
                if body.get('ref') == 'refs/heads/'+target.branch and isinstance(body.get('object'), dict)
                and body['object'].get('type') == 'commit' and body['object'].get('sha') == target.head else None)
        if body.get('sha') != step.expected:
            return None
        if step.key == 'commit' and (body.get('tree') != {'sha': target.tree}
                or body.get('parents') != [{'sha': target.base}]):
            # GitHub adds URL fields: compare only the required immutable IDs.
            if (not isinstance(body.get('tree'), dict) or body['tree'].get('sha') != target.tree
                    or not isinstance(body.get('parents'), list) or len(body['parents']) != 1
                    or not isinstance(body['parents'][0], dict) or body['parents'][0].get('sha') != target.base):
                return None
        return {'sha': step.expected}

    async def _nothing_claimed(self, action):
        """Whether no publication step of this operation was ever claimed. Each claim COMMITS before its request is sent
        (`publish`, `PrPhases.claim`), so no claim proves no request; a partial operation (D178) has its branch claim.
        Any failure to read is not proof (False)."""
        try:
            authority, _ = self._live(action)
            async with self.service.units(scope_of(authority.deps.identity.principal)) as uow:
                found = (await uow.session.execute(select(phases.c.step).where(*in_scope(phases, uow.scope),
                    phases.c.op_id == action.prepared.op_id).limit(1))).first()
        except Exception:
            return False
        return found is None

    async def publish(self, action):
        try:
            async with self._transaction(action) as (_, snapshot, record, _):
                target, steps = await self._plan(action, snapshot, record)
        except Exception as error:
            # reference run 9: a bounded lock wait that ran out in the first unit, before any step was claimed or
            # sent, is a retryable no-effect failure (design 7.6). A later unit's follows a claim, so it stays uncertain.
            if not busy(error) or not await self._nothing_claimed(action):
                raise
            return ToolOutcome.no_effect_failure(model_result=f'Nothing was sent ({error}). Retry shortly.')
        timeout = self.registry.resolve('open_pr').timeout_s
        final = None
        for step in steps:
            request = {'method': step.method, 'path': step.path, 'body': step.body, 'expected': step.expected}
            async with self._transaction(action) as (uow, _, _, _):
                fresh = await self.service.phases.claim(uow, action.prepared.op_id, action.prepared.digest, step.key, request)
            # A successful claim is COMMITTED before any POST. A duplicate may
            # observe, never send, including the claim/transport crash gap.
            async with self._transaction(action) as (uow, _, record, http):
                receipt = None
                if fresh:
                    if not await operator_observation_matches(http, record, timeout_s=timeout):
                        return ToolOutcome.uncertain(model_result='PR provisioning changed; publication outcome requires reconciliation')
                    if step.key == 'pr':
                        observed = await GitHubPrLookup(http, timeout_s=timeout).before_create(target)
                        if isinstance(observed, LookupFound):
                            receipt = observed.model_dump(mode='json')['receipt']
                        elif observed is not True:
                            return ToolOutcome.uncertain(model_result='PR target or existing PR is not confirmed')
                    if receipt is None:
                        result = await http.send(step.method, step.path, timeout_s=timeout, json_body=step.body)
                        if step.key != 'pr':
                            receipt = self._receipt(result, target, step)
                if receipt is None:
                    receipt = await self._readback(http, target, step, timeout)
                if receipt is None:
                    return ToolOutcome.uncertain(model_result='PR publication outcome is not confirmed')
                await self.service.phases.finish(uow, action.prepared.op_id, action.prepared.digest, step.key, receipt)
                final = receipt
        return ToolOutcome.success(receipt=final, model_result=final)

    async def lookup(self, key):
        # Existing dispatch F3 admits receipt observation after cancellation.
        # This mode retains the real runtime fence and permits fixed GETs only;
        # it cannot prepare, claim, finish or transmit a publication phase.
        authority, call = self._live(observation=True)
        identity = authority.deps.identity
        async with self.service.units(scope_of(identity.principal)) as uow:
            observed = await uow.runs.get(identity.run_id)
            recovery = observed.status is not RunStatus.RUNNING
            run = await self._run(uow, identity, recovery=recovery, observation=True)
            await self._requester(run)
            operation = await OperationRepository(uow.session, uow.scope).by_call(identity.run_id, authority.key[1])
            if operation is None or operation.tool != 'open_pr' or operation.idempotency_key != key:
                raise GuardViolation('PR lookup differs from the admitted operation')
            await self.service.verification.snapshot(uow, run, operation.args['task'], locked=True)
            facts = operation.model_dump(mode='json')['preconditions']
            record = await self._record(identity)
            if record.binding != facts['provision']:
                return LookupIndeterminate(reason='PR provisioning changed')
            http = self._http(uow, identity, record, authority, call, recovery=recovery, observation=True)
            # Partial object/ref publication is NOT whole-operation absence.
            # Read-only lookup never sends missing phases or grants authority.
            target = PrTarget(**facts['target'])
            adapter = GitHubPrLookup(http, timeout_s=self.registry.resolve('open_pr').timeout_s)
            found = await adapter.lookup(target)
            if isinstance(found, LookupFound):
                return found
            branch = await self.service.phases.read(uow, operation.op_id, operation.digest, 'branch')
            pr = await self.service.phases.read(uow, operation.op_id, operation.digest, 'pr')
            if (branch != ('finished', {'ref': 'refs/heads/' + target.branch, 'sha': target.head}) or pr is not None):
                return found
            observed = await adapter.before_create(target)
            if isinstance(observed, LookupFound):
                return observed
            if observed is True:
                return LookupResumable(op_id=operation.op_id, digest=operation.digest,
                    receipt={**asdict(target), 'completed_phase': 'branch'})
            return LookupIndeterminate(reason='PR partial publication is not confirmed')
