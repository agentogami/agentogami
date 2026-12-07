"""04.96 / genuine WooCommerce READ samples, mirroring the authentic SQL capture.

A governed Woo READ of a quality-enabled spec retains one private sample at its
trusted successful completion, inside the credential custody that already ran
the read. The sample is completion evidence only: it never approves a case, a
fixture or delivery, and it never issues another shop request. A credential
probe, a direct host call, a failed, denied or partial read and any spec without
the quality capability retain nothing, because only the dispatch-bound READ below
reaches the writer.

Lock order, as SQL: run row -> policy -> sorted credential pair -> quality root
(QualitySourceCaptures.record locks the root last). Generation reads captures with
the same order (hosts/quality_generation.py: SQL task and credential locks first,
then this pair, then the root).
"""
import json

from sqlalchemy import select

from agentogami.capabilities.quality.models import canonical, digest, plain
from agentogami.contracts import (AgentSpec, Allow, EffectClass, GuardViolation, NotFound, PolicySpec,
    PreparedAction, RunFence, SpecRef)
from agentogami.hosts.credential_http import locked_http_rows, pin_current
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.dispatch.prepare import prepare
from agentogami.kernel.policy.consume import current_requester
from agentogami.kernel.policy.evaluation import _evaluate
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.policy.scopes import scopes_for
from agentogami.kernel.runtime.workspace_reads import verified_workspace
from agentogami.kernel.state import tables

# The only READs that may be sampled and the field that holds their rows. Customer-bound
# reads (my_orders, get_order, get_customer) exist for a verified end customer (05.53); a
# customer's own records are never a design-time sample, so they are not listed.
CAPTURE_ROWS = {'search_products': 'products', 'list_customers': 'customers'}
PRODUCT_CARDS = 5  # adapters/woocommerce.py:search_products returns at most five cards


def row_cap(tool, args):
    """The reviewed projection ceiling of one call, never a claim by the caller."""
    return PRODUCT_CARDS if tool == 'search_products' else args.get('per_page', 100)


class WooCaptures:
    """Per-kernel retention: the one private source writer and the run fence."""
    def __init__(self, captures, *, fence):
        self.captures, self.fence = captures, fence

    def bind(self, host, ref, registry):
        return _BoundWooCaptures(self, host, ref, registry)


class _Completion:
    """One dispatch-bound READ: entered before the credential rows, completed after the send."""
    def __init__(self, bound, action, identity, task):
        self.bound, self.action, self.identity, self.task = bound, action, identity, task
        self.pinned = None   # P82: the probe of this read, bound to the pair's revisions when the read began (set by the host)

    async def enter(self, uow):
        """Run row first (as every fenced unit), then policy, before any credential row."""
        bound = self.bound
        self.live()
        run = await bound.source.fence(uow, RunFence(run_id=self.identity.run_id,
            generation=self.identity.generation))
        await bound.current_run(uow, run, self.identity, self.action.prepared)
        self.live()
        return run

    def live(self):
        if self.bound.host._identity(self.action, _dispatch_task=self.task) != self.identity:
            raise GuardViolation('quality capture lacks its actual live source READ')

    async def completed(self, uow, run, result, secrets):
        """Retain the committed-with-the-read sample; returns the SourceRef the model may cite."""
        bound, action = self.bound, self.action
        prepared = action.prepared
        self.live()
        await bound.current_run(uow, run, self.identity, prepared)
        workspace = await verified_workspace(uow, run)
        if workspace is None:
            return None  # An ordinary Woo READ acquires no workspace/capture authority.
        cap = row_cap(prepared.tool, prepared.args)
        value = result.model_result
        rows = value.get(CAPTURE_ROWS[prepared.tool]) if type(value) is dict else None
        if type(rows) is not list or len(rows) > cap or any(type(row) is not dict for row in rows):
            raise GuardViolation('quality source exceeds its effective sample bounds')
        probe, owner = bound.host._probe, bound.host._owner
        facts = {'producer': 'woocommerce', 'tool': prepared.tool, 'spec_ref': bound.ref.model_dump(mode='json'),
            'run_id': run.run_id, 'generation': run.generation, 'session_id': run.session_id,
            'root_run_id': run.root_run_id, 'parent_run_id': run.parent_run_id,
            'principal': run.principal.model_dump(mode='json'), 'source_scope': run.scope.model_dump(mode='json'),
            'prepared': prepared.model_dump(mode='json'), 'parent_op_id': prepared.op_id,
            'shop': probe.shop, 'credential': bound.credential_pins(self.pinned),
            'row_cap': cap, 'workspace_id': workspace.workspace_id, 'client_id': run.client_id,
            'tenant_id': run.tenant_id, 'subject_id': run.principal.subject_id}
        payload = {'ok': True, 'error': None, 'rows': rows, 'capped': len(rows) >= cap,
            'columns': list(dict.fromkeys(key for row in rows for key in row))}
        # The kit sanitized decoded strings and the host refused numeric echoes. Host-made
        # metadata and the model's own arguments are not run through that sanitizer (it would
        # redact the 64-hex SpecRef.version), so refuse any credential value outright.
        text = canonical({'metadata': facts, 'payload': payload}).decode()
        if any(secret and (secret in text or json.dumps(secret)[1:-1] in text) for secret in secrets):
            raise GuardViolation('quality source metadata cannot be retained exactly')
        return await bound.source.captures.record(uow, run, action, kind='woocommerce', metadata=facts,
            payload=payload, row_cap=cap)


class _BoundWooCaptures:
    def __init__(self, source, host, ref, registry):
        self.source, self.host, self.ref, self.registry = source, host, ref, registry

    def completion(self, action, identity, task):
        if action.prepared.tool not in CAPTURE_ROWS or action.prepared.effect is not EffectClass.READ:
            return None
        return _Completion(self, action, identity, task)

    def credential_pins(self, probe):
        """The pair a sample was made from: `probe` is bound to its revisions (`pin_current`)."""
        return {'owner': self.host._owner.subject_id,
                'refs': [ref.secret for ref, _ in sorted(probe.credential_versions, key=lambda pair: pair[0].secret)],
                'revisions': [version for _, version in sorted(probe.credential_versions,
                    key=lambda pair: pair[0].secret)]}

    async def current_run(self, uow, run, identity, prepared):
        """Run and requester facts that must hold at completion and at every later use."""
        owner = self.host._owner
        if (run.principal != identity.principal or run.session_id != identity.session_id or run.cancel_requested
                or run.spec_hash != self.ref.spec_hash or (run.client_id, run.tenant_id) != (
                    owner.client_id, owner.tenant_id)):
            raise GuardViolation('quality source run or shop owner changed')
        await self.requester(uow, run, identity, prepared)

    async def requester(self, uow, run, identity, prepared):
        """The same current READ permission for completion and later sample use (as kept queries)."""
        spec = self.registry.resolve(prepared.tool)
        if (spec is None or prepared.tool not in CAPTURE_ROWS or spec.version != prepared.tool_version
                or spec.effect is not EffectClass.READ or prepared.effect is not EffectClass.READ):
            raise GuardViolation('quality source declaration changed')
        revision = await current_revision(uow)
        # The requester is the last awaited policy input, as in the reviewed SQL and kept-query scopes.
        current = await current_requester(self.host._service._authority, run.principal, spec)
        if revision is None:
            raise GuardViolation('current WooCommerce policy unavailable')
        policy = PolicySpec.model_validate(revision.content)
        requester = current.principal.model_copy(update={'scopes': scopes_for(
            run.principal.scopes & current.principal.scopes, current.roles, policy)})
        if not isinstance(_evaluate(identity.model_copy(update={'principal': requester}), prepared,
                scope=run.scope, tool=spec, policy=policy), Allow):
            raise GuardViolation('current WooCommerce policy refused')
        if self.host._service._kernel.clock() >= min(run.deadline, run.lease_expires_at, run.scope.deadline):
            raise GuardViolation('quality source run expired')

    async def read_capture(self, uow, run, workspace_id, source):
        return (await self.read_captures(uow, run, workspace_id, (source,)))[source.source_id]

    async def read_captures(self, uow, run, workspace_id, sources):
        """Re-verify the stored sample against its exact origin, then the current custody.

        No capture lock precedes the quality root (purge takes the root first); immutability
        plus this exact repeated hash/origin check retains deletion safety.
        """
        authority, call = namespace_context()
        action = authorized_action()
        if (authority is None or call is None or action is None or not authority.active or not call.active
                or call.authority is not authority or call.task.done() or authority.cancelled()
                or authority.deps.stop.is_set()):
            raise GuardViolation('quality captured source lacks its live generation call')
        run = await self.source.fence(uow, RunFence(run_id=run.run_id, generation=run.generation))
        identity = authority.deps.identity
        owner = self.host._owner
        if (run.principal != identity.principal or run.cancel_requested
                or (run.client_id, run.tenant_id) != (owner.client_id, owner.tenant_id)
                or any(source.kind != 'woocommerce' for source in sources)):
            raise GuardViolation('quality captured source requester changed')
        selected = []
        # P82: the pair as stored now; a sample made from an earlier pair is refused below, and a change after this read ends
        # the use at the locked check.
        pinned = await pin_current(uow, owner, self.host._probe)
        for source in sorted(sources, key=lambda item: item.source_id):
            selected.append((source, *await self._origin(uow, run, identity, workspace_id, source, pinned)))
        # Task locks (SQL) were all taken by the caller. This pair is locked sorted, as one group,
        # policy first and owner authority after every row wait; the quality root is still ahead.
        service = self.host._service
        _, matches = await locked_http_rows(service, uow, owner, pinned)
        if not matches:
            raise GuardViolation('quality captured source credential changed')
        result = {}
        for source, row, prepared in selected:
            await self.requester(uow, run, identity, prepared)
            result[source.source_id] = row
        return result

    async def _origin(self, uow, run, identity, workspace_id, source, probe):
        captures, host = self.source.captures, self.host
        row = await captures.load(uow, run, workspace_id, source)
        facts = row['metadata']
        try:
            prepared = PreparedAction.model_validate_json(canonical(facts['prepared']))
            ref = SpecRef.model_validate(facts['spec_ref'])
            spec = self.registry.resolve(prepared.tool)
            origin = await uow.runs.get(facts['run_id'])
            snapshot = (await uow.session.execute(select(tables.spec_snapshots.c.spec).where(
                tables.spec_snapshots.c.client_id == run.client_id,
                tables.spec_snapshots.c.spec_hash == ref.spec_hash))).scalar_one_or_none()
            original = None if snapshot is None else AgentSpec.model_validate(snapshot)
            origin_workspace = await verified_workspace(uow, origin)
            cap = row_cap(prepared.tool, prepared.args)
            original_identity = identity.model_copy(update={'principal': origin.principal, 'run_id': origin.run_id})
            arguments = spec.input_model.model_validate_json(canonical(plain(prepared.args)))
            exact = prepare(original_identity, spec, tool_call_id=prepared.call_key[1],
                args=arguments.model_dump(mode='python'))
        except (NotFound, KeyError, TypeError, ValueError, AttributeError):
            raise GuardViolation('quality captured source origin changed') from None
        if facts.get('credential') != self.credential_pins(probe):
            raise GuardViolation('quality captured source credential changed')   # P82: the pair stored NOW is not the sample's
        if (facts.get('producer') != 'woocommerce' or prepared.tool not in CAPTURE_ROWS or exact != prepared
                or facts.get('tool') != prepared.tool or original is None or spec_hash(original) != ref.spec_hash
                or (ref.client_id, ref.name, ref.version) != (run.client_id, original.name, original.version)
                or 'woocommerce' not in original.capabilities or 'quality' not in original.capabilities
                or origin.spec_hash != ref.spec_hash or origin_workspace is None
                or origin_workspace.workspace_id != workspace_id
                or origin.principal.subject_id != run.principal.subject_id
                or origin.principal.kind != run.principal.kind
                or origin.principal.model_dump(mode='json') != facts['principal']
                or origin.scope.model_dump(mode='json') != facts['source_scope']
                or (origin.session_id, origin.root_run_id, origin.parent_run_id) != (
                    facts['session_id'], facts['root_run_id'], facts['parent_run_id'])
                or origin.generation < facts['generation'] or prepared.call_key[0] != origin.run_id
                or facts['parent_op_id'] != prepared.op_id or facts['run_id'] != origin.run_id
                or facts['row_cap'] != cap or not 1 <= cap <= 200
                or facts['shop'] != host._probe.shop
                or facts['workspace_id'] != workspace_id or facts['client_id'] != run.client_id
                or facts['tenant_id'] != run.tenant_id or facts['subject_id'] != run.principal.subject_id
                or source.source_id != 'qs_' + digest(['woocommerce', origin.run_id, facts['generation'],
                    prepared.op_id, prepared.call_key[1]])):
            raise GuardViolation('quality captured source origin or declaration changed')
        return row, prepared
