"""04.95: quality publication uses exact native admission and human decisions.

Adapted from hosts.verification's publication fence and hosts.skills' consumed
approval checks. No model-visible owner, approval flag, or engine is accepted.
"""
import asyncio
import logging
from contextvars import ContextVar
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

from sqlalchemy import select

from agentogami.contracts import (Allow, Ask, ApprovalStatus, GuardViolation, NotFound,
    OperationStatus, PolicySpec, PrincipalKind, RunFence)
from agentogami.capabilities.quality.tables import workspaces
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.frontier import check_frontier
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.dispatch.replay import stored_action
from agentogami.kernel.policy.consume import current_requester
from agentogami.kernel.policy.evaluation import _evaluate
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.runtime.workspace_reads import verified_workspace
from agentogami.kernel.state.namespaces import NamespaceStore
from agentogami.kernel.state.repositories import ApprovalRepository, OperationRepository, in_scope
from agentogami.capabilities.quality.generation import same_generation_request
from agentogami.capabilities.quality.workspace_arg import OTHER_WORKSPACE, WorkspaceRefused, bound_args, bound_workspace

# Published under the client's one build approval, never a card of their own.
BUILD_AUTHORIZED = frozenset({'approve_quality_set', 'approve_quality_fixture'})
# amendment (root, option T): a later version of a build, published under the client's own exact card of it.
CHANGE_TOOL = 'publish_quality_change'


async def _named_payload(uow, principal, wid, kind, args):
    """P15: the content a publication names: its payload, or the stored draft whose sha256 it gave (None when no draft of
    that sha exists: the publication refuses it in its own transaction)."""
    if args.get('payload') is not None:
        return args['payload']
    from agentogami.capabilities.quality.models import plain
    from agentogami.capabilities.quality.service import draft_key
    from agentogami.capabilities.quality.tables import drafts
    row = (await uow.session.execute(select(drafts.c.payload, drafts.c.sha256).where(
        drafts.c.client_id == principal.client_id, drafts.c.tenant_id == principal.tenant_id,
        drafts.c.draft_key == draft_key(wid, kind, args['draft_id'])))).first()
    if row is None or row.sha256 != args.get('sha256'):
        return None
    return plain(row.payload)


def _kind(action):
    """The kind a quality publication publishes: from its name, or a change's `kind` argument."""
    tool = action.prepared.tool
    return action.prepared.args['kind'] if tool == CHANGE_TOOL else tool.rsplit('_', 1)[1]


@dataclass(frozen=True)
class _QualityFence:
    binding: object

    async def __call__(self, uow, run_fence):
        return await self.binding.check(uow, run_fence)


_PUBLICATION_TOOLS = frozenset({'stage_quality_set', 'approve_quality_set', 'stage_quality_fixture', 'approve_quality_fixture',
                                CHANGE_TOOL, 'propose_cases', 'approve_scaffold_tool', 'transition_quality_case', 'edit_candidate',
                                'review_feedback'})


# Second review of p13, finding 2: set only while a store built with the carry on has a transaction open, so the fence's own live
# check (and its in-transaction recheck) admits eval_run only there; every other quality publication is as before the branch.
_CARRY_OPEN: ContextVar[bool] = ContextVar('quality_carry_open', default=False)


def publication_tools(*, carry: bool) -> frozenset:
    """The tools whose action may reach a quality publication. (review 1 of p13, minor 1): eval_run only for a store built with
    the quality capability's `carry_unchanged_for_build` on (`_QualityStore.carry`); its only write there is the build's publication
    receipt (QualityService.carry_for_build)."""
    return _PUBLICATION_TOOLS | ({'eval_run'} if carry else frozenset())


@dataclass(frozen=True)
class _QualityStore:
    namespace: object
    binding: object
    carry: bool = False   # The spec switched the carry on (capabilities/quality/descriptor.py)

    def _check(self, action):
        fence = self.namespace._fence
        if (type(self.namespace) is not NamespaceStore or self.namespace._capability != 'quality'
                or type(fence) is not _QualityFence or fence.binding is not self.binding
                or not self.namespace._fence_reads or authorized_action() is not action
                or action.prepared.tool not in publication_tools(carry=self.carry)):
            raise GuardViolation('quality store requires its exact native publication fence')
        self.binding.live(action)

    @asynccontextmanager
    async def transaction(self, action):
        token = _CARRY_OPEN.set(True) if self.carry else None
        try:
            async with self._transaction(action) as tx:
                yield tx
        finally:
            if token is not None:
                _CARRY_OPEN.reset(token)

    @asynccontextmanager
    async def _transaction(self, action):
        self._check(action)
        async with self.namespace.transaction() as tx:
            self._check(action)
            yield tx
            self._check(action)

    async def propose(self,action,service):
        self._check(action)
        return await self.binding.propose(action,service)

    async def safety_not_applicable(self,action):
        """The pack classes that cannot apply to the workspace's built agent, from its composed tools."""
        self._check(action)
        return await self.binding.safety_not_applicable(action)

    async def publication_approval(self, action, tx):
        """The build approval a set or fixture version is published under, read in the publication's own unit."""
        self._check(action)
        return await self.binding.publication_approval(action, tx._unit)

    def default_judge(self, action):
        """The deployment's judge pin, for a set the designer stages without one (None on a host that has none)."""
        self._check(action)
        return self.binding.host.judge

    async def build_publication_approval(self, action, tx):
        """option T: the committed build's approval, for a change's first-version check, in the same unit."""
        self._check(action)
        return await self.binding.build_publication_approval(action, tx._unit)

    async def carried_build_approval(self, action, tx):
        """The committed build's approval, for eval_run's carry of an unchanged set and test world, in the same unit."""
        self._check(action)
        return await self.binding.carried_build_approval(action, tx._unit)

    async def fixture_refusal(self, action, tx, payload):
        """Live round 3: why a fixture staged now would never give a self-test result (it pins no document the committed build
        reads), or None."""
        self._check(action)
        return await self.binding.fixture_refusal(action, tx._unit, payload)

    async def earlier_cases(self, action, tx):
        """P97f: the still-approved cases of the current set, for a set staged as the committed build's first one; row 9: and,
        as a `ChangeCarry`, for a change of it (its staging and its publication)."""
        self._check(action)
        return await self.binding.earlier_cases(action, tx._unit)

    async def client_request_cases(self, action, tx):
        """The platform's recorded cases from the client's own words that the client has not retired, and the writer's note
        in words, for a staged set; None on a host with no case writer (the staging is then as before)."""
        self._check(action)
        return await self.binding.client_request_cases(action, tx._unit)

    async def off_purpose_case(self, action, tx):
        """The platform's question off the client's business for this build's first set, or None (`_BoundQuality.off_purpose_case`)."""
        self._check(action)
        return await self.binding.off_purpose_case(action, tx._unit)

    async def raised_cases(self, action, tx):
        """The host's cases for the workspace's answers the client raised with the right answer, for a staged set."""
        self._check(action)
        return await self.binding.raised_cases(action, tx._unit)

    async def raised_drafted(self, action, tx, draft_id, feedback_ids):
        """Those items are drafted in the staged draft, in the staging's own unit."""
        self._check(action)
        return await self.binding.raised_drafted(action, tx._unit, draft_id, feedback_ids)

    async def never_judged_refusal(self, action, tx, cases, provider):
        """Why a staged set holds cases no test world here lets the judge see (by id and question, with the ways out), or None."""
        self._check(action)
        return await self.binding.never_judged_refusal(action, tx._unit, cases, provider)

    async def relabel_refusal(self, action, tx, cases):
        """Why a staged case is a relabelled copy of data the platform recorded as real, or None."""
        self._check(action)
        return await self.binding.relabel_refusal(action, tx._unit, cases)

    async def current_set_pin(self, action, tx):
        """fix 2: the workspace's current set pin, read in the case transition's own unit."""
        self._check(action)
        from agentogami.hosts.build_task import current_set_pin
        scope = self.binding._scope(action)
        builds = await self.binding.returned_builds(self.binding.live(action).deps.identity.principal, scope.workspace_id)
        return await current_set_pin(tx._unit.session, scope, builds)


def digest_of(case):
    from agentogami.capabilities.quality.models import digest
    return digest(case)


async def _current_world(session, scope, builds=()):
    """The workspace's current published test world (`build_task.current_fixture_pin`) as a FixturePayload, or None."""
    from agentogami.capabilities.quality.store import read_approved_fixture
    from agentogami.hosts.build_task import current_fixture_pin
    pin = await current_fixture_pin(session, scope, builds)
    if pin is None:
        return None
    try:
        return (await read_approved_fixture(session, scope, pin.version_id, pin.sha256)).payload
    except Exception:   # noqa: BLE001 - an unreadable world judges nothing here; the made-up one still counts
        return None


async def _never_judged_card(session, scope, payload, builds=()):
    """The change card's refusal of a draft (`payload`, a normalized set) holding a case no test world here lets its judge
    see (a draft staged before the staging's own check), or None. Feedback cases are the staging's exception too."""
    from agentogami.capabilities.quality.models import normalize_case
    from agentogami.hosts.test_world import never_judged_here, never_judged_text
    provider = (payload['settings'].get('judge') or {}).get('provider')
    cases = [case for case in map(normalize_case, payload['cases']) if case.source != 'feedback']
    if not provider or not cases:
        return None
    found = never_judged_here(cases, await _current_world(session, scope, builds), provider)
    return never_judged_text(found, provider, head='quality set change refused, nothing was asked or published') if found else None


def _source_refusal(error):
    """The named reason of a source the generation refused: the fixed `invalid quality ...` sentences of the source adapters
    (they never hold the data), else a fixed sentence."""
    text = ' '.join(str(error).split())
    named = text.startswith(('invalid quality', 'quality '))
    return 'propose_cases was refused, nothing was saved: ' + (text[:300] if named else 'a source could not be turned into test cases') \
        + '. Fix or drop that source and call it again.'


def _with_left_out(outcome, payload):
    """P64/P67: the stage's answer, with the sentences about what the sources could not give (`left_out`) when there are any."""
    from agentogami.contracts import OutcomeKind, ToolOutcome
    notes = tuple(getattr(payload, 'left_out', ()))
    if not notes or outcome.kind is not OutcomeKind.SUCCESS or not isinstance(outcome.model_result, dict):
        return outcome
    return ToolOutcome.success(receipt=outcome.receipt, model_result={**outcome.model_result, 'left_out': list(notes)},
                               artifact_refs=outcome.artifact_refs, usage=outcome.usage)


# Review 2 of fix/live-round1b: how long a change card's read may wait on the host's loop: the same 10 s bound the build
# destination's own reads on its loop use (`buildspec_destination`, `.result(timeout=10)`), reused, not a new value.
_CARD_READ_S = 10.0


# The case states a transition may go to from each state (`QualityService.transition_case`'s own `allowed`).
_NEXT_STATES = {'approved': ('quarantined', 'retired'), 'quarantined': ('retired',)}


# How many runs' workspaces a host remembers (`_BoundQuality.run_workspace`); a bound on a cache, reused from the
# layer-7 project block's (hosts/project_record `_CACHE`), not a new limit.
_RUN_WORKSPACES = 256


# The admission's refusal of a quality write from a run with no workspace (`_BoundQuality.admitted`): nothing started or saved.
NO_WORKSPACE = ("this run has no workspace: the quality tools work only in an agent's own design conversation; nothing was "
                "started or saved")


class QualityHost:
    def __init__(self, products, *, fence, authority, clock, units=None, generation=None, evaluation=None, scaffold_registration=None, candidates=None,
                 client_root=None):
        self.products, self.fence, self.authority, self.clock = products, fence, authority, clock
        # Where the committed build's kept queries are verified when its approval is read (hosts/build_approval).
        self.client_root = client_root if client_root is not None else getattr(evaluation, 'client_root', None)
        self.units, self.generation = units, generation
        self.evaluation=evaluation
        self.scaffold_registration = scaffold_registration
        self.candidates = candidates
        # `async (SpecRef) -> composed ToolSpecs`, set by `open_kernel` once the composer exists.
        self.tools_of = None
        # The deployment's judge pin ({provider, model, configuration_sha256}), set by `open_kernel`.
        self.judge = None
        # Review 2 of fix/live-round1b: the loop this host serves on, set by `open_kernel`; None on a host built only to
        # assemble tools (a conformance composition), which shows no change card facts.
        self.loop = None
        # Each run's verified workspace, read once when its first quality call is prepared (a run's attribution is its
        # immutable admission rows); bounded, oldest first out.
        self._run_workspaces = {}
        # The platform's independent case writer (hosts/quality_client_requests.ClientRequestWriter), set by `open_kernel` on
        # the brain's own source kernel; None elsewhere (a staging then adds no case from the client's own words)
        self.client_requests = None
        # `async (principal, workspace_id) -> str`, the test's gates as the review card computes them now (a report)
        # (hosts/brain_designer.DesignerFlow.gate_now), set by `open_kernel` beside `client_requests`; None elsewhere
        self.gate_now = None
        # `(identity, workspace_id) -> async () -> {fixture, ...}`, the made-up world get_sample_world reads
        # (hosts/brain_designer_tools.sample_world), set by `open_kernel` beside `client_requests`; None elsewhere
        self.sample_world_of = None

    def bind(self, registry, spec_ref, *, sql_tools=None, kept_reads=None, woo=None):
        generation=None if self.generation is None else self.generation.bind(sql_tools=sql_tools,kept_reads=kept_reads,woo=woo)
        return _BoundQuality(self, registry, spec_ref,generation)


@dataclass(frozen=True)
class _BoundQuality:
    host: object
    registry: object
    spec_ref: object
    generation: object = None

    def evaluation(self):
        return None if self.host.evaluation is None else self.host.evaluation.bind(self.registry,self.spec_ref)

    def knowledge_refs(self):
        """96-R: the authentic knowledge SourceRef minter, only where the generation host has a reader."""
        knowledge = None if self.generation is None else self.generation.knowledge
        if knowledge is None or self.host.units is None:
            return None
        from agentogami.hosts.quality_knowledge_sources import QualityKnowledgeRefs
        return QualityKnowledgeRefs(knowledge, self.host.units)

    def candidates_available(self):
        return self.host.candidates is not None

    async def gate_after_transition(self, action):
        """The test's gate line after a committed case transition, for the tool's result (None on a host with no reader).
        Read in its own units after the transition's transaction committed; a failed read says so and never fails the call."""
        reader = self.host.gate_now
        if reader is None:
            return None
        try:   # after the commit: an error here must never turn the committed transition into an uncertain write
            authority = self.live(action)
            return await reader(authority.deps.identity.principal, action.prepared.preconditions['workspace_id'])
        except Exception:
            logging.getLogger(__name__).warning('test gate line unavailable after a case transition', exc_info=True)
            return 'Test gates now: they could not be read just now; the next status line states them.'

    async def sample_world(self, action):
        """stage_quality_fixture's `sample_world: true`: the made-up world get_sample_world returns, read now by the same reader
        for this run's person and its own bound workspace (the preparation verified it), so its content never comes from the
        model. None on a host with no reader (the tool refuses by name)."""
        reader = self.host.sample_world_of
        if reader is None:
            return None
        authority = self.live(action)
        world = await reader(authority.deps.identity, bound_workspace(action.prepared))()
        return world['fixture']

    async def edit_candidate(self, action):
        if self.host.candidates is None:
            raise GuardViolation('candidate publication is unavailable')
        return await self.host.candidates.publish(self,action)

    async def admitted(self, uow, run):
        """Dispatch admission's host check for a quality write (ratchet: BF.2's T-BF2b finding, brain-first-studio root
        2026-10-24). A run with no workspace is refused HERE, in the admission's own unit (it rolls back: no operation row,
        nothing to reconcile), with a reason the model reads. Before, it was admitted and `check` refused it in the body with a
        `GuardViolation`, an uncertain outcome that left the run `needs_reconciliation`. The body's checks are unchanged.

        Review fix 4: a cheap check, inside the admission unit under the run row's lock: the run's OWN admission payload names
        no workspace (one scoped read of its `run.admitted` row), never the session-wide `verified_workspace` walk. A run whose
        payload names one is admitted here and verified fully in the body (`check`), as before."""
        from agentogami.kernel.policy.authority import PolicyRefusal
        from agentogami.kernel.runtime.workspace_reads import admission_payload
        payload = await admission_payload(uow, run)
        if payload is None or payload.workspace is None:
            raise PolicyRefusal(NO_WORKSPACE)

    def mutation_fence(self):
        return _QualityFence(self)

    def store(self, namespace, *, carry=False):
        return _QualityStore(namespace, self, carry)

    async def verify(self, action, request, identity):
        """An observation through the same native fence; never a publication grant."""
        from agentogami.capabilities.quality.models import canonical, plain
        authority = self.live(action)
        if (identity != authority.deps.identity or self.host.units is None
                or not same_generation_request(request, bound_args(action.prepared))):
            raise GuardViolation('quality generation observation differs from its invocation')
        from agentogami.kernel.policy import scope_of
        async with self.host.units(scope_of(identity.principal)) as uow:
            return await self.check(uow, RunFence(run_id=identity.run_id,generation=identity.generation),
                _generation_observation=True)

    async def safety_not_applicable(self, action):
        """Derived from the tools the workspace's built agent was composed with. Anything that cannot be read
        (no build yet, a registry that will not assemble, no tool lister on this host) relaxes nothing: the whole pack applies."""
        from agentogami.capabilities.quality.safety import not_applicable_for
        from agentogami.contracts import SpecRef
        tools_of = self.host.tools_of
        if tools_of is None or action.prepared.tool not in {'approve_quality_set', CHANGE_TOOL} or _kind(action) != 'set':
            return ()
        authority = self.live(action)
        wid = bound_workspace(action.prepared)
        principal = authority.deps.identity.principal
        try:
            status = await asyncio.to_thread(lambda: self.host.products.owned(principal, wid).status(wid))
            return not_applicable_for(await tools_of(SpecRef.model_validate(status['spec_ref'])))
        except Exception:
            return ()

    async def build_approval(self, uow, principal, wid):
        """The consumed approval of the workspace's committed build (hosts/build_approval.py), read on `uow`."""
        from agentogami.hosts.build_approval import NO_BUILD, build_approval, committed_build_keys
        found = await asyncio.to_thread(committed_build_keys, self.host.products, principal, wid,
                                        client_root=self.host.client_root)
        if found is None:
            from agentogami.capabilities.quality.service import QualityRefused
            raise QualityRefused('quality publication ' + NO_BUILD)
        return await build_approval(uow, principal, wid, found[2], authority=self.host.authority)

    async def returned_builds(self, principal, wid):
        """`build_approval.returned_builds`: which test questions and test data are the current ones of a version the person returned to."""
        from agentogami.hosts.build_approval import returned_builds
        return await asyncio.to_thread(returned_builds, self.host.products, principal, wid)

    async def pinned_documents(self, uow, principal, wid, action):
        """review M1: a published test world pins only documents the committed build reads in this host-bound
        workspace (hosts/knowledge_scope.agent_knowledge_refs), never another workspace's or an unlisted source."""
        from agentogami.capabilities.quality.models import normalize_fixture, plain
        from agentogami.capabilities.quality.service import QualityRefused
        from agentogami.hosts import knowledge_scope
        from agentogami.hosts.build_approval import committed_build_keys
        try:
            payload = await _named_payload(uow, principal, wid, 'fixture', plain(action.prepared.args))
            if payload is None:
                return   # the publication itself refuses a draft its sha does not name
            dumped = normalize_fixture(payload).model_dump(mode='json')
            pins, samples = dumped['knowledge_refs'], dumped.get('query_samples') or []
        except ValueError:
            return   # the publication itself refuses an invalid fixture
        found = await asyncio.to_thread(committed_build_keys, self.host.products, principal, wid,
                                        client_root=self.host.client_root)
        if samples:
            # A pinned query sample is a real recorded read of one of the committed build's named
            # queries in this workspace, never a row a draft wrote
            from agentogami.hosts.test_world_samples import require_samples
            reason = await require_samples(await uow.session.connection(), principal, wid,
                                           None if found is None else found[1], samples)
            if reason is not None:
                raise QualityRefused(reason)
        # Live round 3: a world that pins no document for a build that reads documents can never answer a case that needs one
        allowed = () if found is None else await knowledge_scope.required_world_refs(
            await uow.session.connection(), principal, wid, found[1])
        if not pins:
            if allowed:
                change = action.prepared.tool == CHANGE_TOOL
                raise QualityRefused(knowledge_scope.unpinned_world_text(allowed, head='quality fixture', then=(
                    'Then stage it again and call publish_quality_change again (kind fixture).' if change else
                    'Then approve it again (approve_quality_fixture); if a test world was already published for this build, publish '
                    'the corrected one with publish_quality_change (kind fixture) instead, which the client approves on its card.')))
            return
        if any(dict(pin) not in [dict(ref) for ref in allowed] for pin in pins):
            raise QualityRefused('quality fixture pins a document the built agent does not read')

    async def fixture_refusal(self, action, uow, payload):
        """Live round 3: the reason a fixture staged now pins no document though the workspace's COMMITTED build reads some, or None.
        Before a build nothing is known (the approval, which always has a build, decides then); a payload that pins something, or a
        build that reads nothing, is not refused here (`pinned_documents` checks what is pinned, at the approval)."""
        from agentogami.hosts import knowledge_scope
        from agentogami.hosts.build_approval import committed_build_keys
        if payload.get('knowledge_refs'):
            return None
        authority = self.live(action)
        principal = authority.deps.identity.principal
        wid = bound_workspace(action.prepared)
        from agentogami.capabilities.quality.service import QualityRefused
        try:
            found = await asyncio.to_thread(committed_build_keys, self.host.products, principal, wid, client_root=self.host.client_root)
        except QualityRefused:
            return None   # a build record that cannot be read is the approval's named refusal, never a new reason to refuse a stage
        if found is None:
            return None
        allowed = await knowledge_scope.required_world_refs(await uow.session.connection(), principal, wid, found[1])
        return knowledge_scope.unpinned_world_text(
            allowed, head='quality fixture', then='Then stage it again (stage_quality_fixture).') if allowed else None

    async def publication_approval(self, action, uow):
        """The approval a published set or fixture version names, for QualityService.publish: the build approval
        for a first version; option T, a change's own consumed card (`check` verified it is exactly this call's)."""
        authority = self.live(action)
        if action.prepared.tool == CHANGE_TOOL:
            return action.approval_id
        if action.prepared.tool not in BUILD_AUTHORIZED:
            raise GuardViolation('quality publication approval is the build approval only for a set or fixture')
        build = await self.build_approval(uow, authority.deps.identity.principal, bound_workspace(action.prepared))
        return build.approval_id

    async def carried_build_approval(self, action, uow):
        """The committed build's approval, for eval_run to carry the unchanged set and test world it names (the client's
        build approval covers a build's first versions); None for any other tool, or with no committed build (then the
        admission refuses by its own rule)."""
        from agentogami.capabilities.quality.service import QualityRefused
        authority = self.live(action)
        if action.prepared.tool != 'eval_run':
            return None
        try:
            build = await self.build_approval(uow, authority.deps.identity.principal, bound_workspace(action.prepared))
        except QualityRefused:
            return None
        return build.approval_id

    async def build_publication_approval(self, action, uow):
        """Option T: the committed build's approval, against which a change's first version is found."""
        authority = self.live(action)
        if action.prepared.tool != CHANGE_TOOL:
            raise GuardViolation('quality build approval read is for a change only')
        build = await self.build_approval(uow, authority.deps.identity.principal, bound_workspace(action.prepared))
        return build.approval_id

    async def earlier_cases(self, action, uow):
        """P97f (round 14): the cases a new set keeps from the last one, as dicts: EVERY still-approved case of the workspace's
        CURRENT set (`current_set_case_versions`: never a case a later set dropped, and not one the client retired or
        quarantined), most important first (`quality_carry.carried_cases`: failed in the newest self-test, cited by a fix, the
        client's and safety ones, the rest; C2). The build's first set is the brain's to write (the build approval authorizes
        it, no card), and the brain wrote it from nothing at every rebuild.

        Live round 1, row 9 (p11 turns 18 to 21): once the build held its first set, a change of it kept nothing, so the brain's
        one-case change (staged as stage_quality_set's description and the test-an-agent playbook say: "stage only cases for
        what changed"; "leaving it out of a draft does not drop it") published 1 case where 11 had been, and nobody was told.
        Now a change is offered the same cases, as a `ChangeCarry`. Also called by publish_quality_change. No committed build,
        or no current set, keeps nothing."""
        # The rule (review 1 of fix/live-round1b, decided by the root; "only the client edits them, which makes a new set
        # version", 04.95 "edit or drop any", 05.54, amendment): a change of the build's published set keeps every
        # still-approved case of the current set unless the change itself names it in the payload's `removes` (a replaced case:
        # its id there, its new version in cases). The names are part of the draft's hashed content; the staging refuses an id
        # that is not a current case; the client's change card (publish_quality_change) shows what it keeps, adds and removes,
        # and its publication allows exactly the named ids to leave. A build's first set (the build approval, no card) never
        # removes, so the brain cannot swap in an easier exam on the build approval alone.
        from agentogami.capabilities.quality.models import QualityScope
        from agentogami.capabilities.quality.service import ChangeCarry, QualityRefused, publication_key
        from agentogami.capabilities.quality.store import _scope
        from agentogami.capabilities.quality.tables import drafts
        from agentogami.hosts.quality_carry import carried_cases
        authority = self.live(action)
        principal = authority.deps.identity.principal
        wid = bound_workspace(action.prepared)
        try:
            build = await self.build_approval(uow, principal, wid)
        except QualityRefused:
            return ()
        scope = QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id, workspace_id=wid,
                             subject_id=principal.subject_id)
        held = (await uow.session.execute(select(drafts.c.draft_key).where(*_scope(drafts, scope),
            drafts.c.draft_key == publication_key(wid, 'set', build.approval_id)))).first()
        # C2: every case of the set, so a set never shrinks across rebuilds (round-14 review (3) kept only the cited and failed ones,
        # because the card's cap was sized from the set before; the cap now counts the whole carry). The cited and failed ones rank
        # first, for the 100 a set holds.
        cited = await asyncio.to_thread(self._cited_by_fixes, principal, wid)
        cases = tuple(await carried_cases(uow.session, scope, cited, await self.returned_builds(principal, wid)))
        if held is not None:
            return ChangeCarry(cases)
        if await self._audience(action) == 'internal':   # an agent now for the client's own team: the customers' question leaves its set
            from agentogami.capabilities.quality.models import digest
            from agentogami.capabilities.quality.off_purpose import CASE_ID
            cases = tuple(case for case in cases if digest(case) != CASE_ID)
        return cases

    async def write_client_requests(self, action):
        """Before a set is staged, the platform's independent case writer for the committed build (once per build:
        hosts/quality_client_requests). It never blocks the staging: a writer that cannot run is recorded in words there; a
        failure to reach the record at all is logged and the set is staged without new cases."""
        writer = getattr(self.host, 'client_requests', None)
        if writer is None:
            return
        from agentogami.contracts import GovernanceBypass
        identity = self.live(action).deps.identity
        try:
            await writer.ensure(identity.principal, bound_workspace(action.prepared), identity.run_id)
        except GovernanceBypass:
            raise
        except Exception as error:   # noqa: BLE001 - advice to the exam; the staging goes on without it
            logging.getLogger(__name__).warning('client-request writer not run (%s)', type(error).__name__)

    async def tried_values(self, action):
        """The values a refused test question may hold instead of its blank, in words ('' when no try answered)."""
        writer = getattr(self.host, 'client_requests', None)
        if writer is None:
            return ''
        from agentogami.hosts.tried_values import in_words
        return in_words(await writer.example_values(self.live(action).deps.identity.principal, bound_workspace(action.prepared)))

    async def client_request_cases(self, action, uow):
        """(the writer's recorded cases the client has not retired or quarantined, its note in words), or None without a
        writer. A retired case never comes back: retiring is the client's own card (transition_quality_case)."""
        writer = getattr(self.host, 'client_requests', None)
        if writer is None:
            return None
        principal = self.live(action).deps.identity.principal
        return await writer.recorded(principal, bound_workspace(action.prepared))

    async def off_purpose_case(self, action, uow):
        """The platform's question off the client's business (`capabilities/quality/off_purpose.CASE`) for the committed build of an
        agent that serves customers; None for the client's own team, before a build, and once this workspace holds the case as a version:
        from then on the current set carries it, and a client who took it out does not get it back."""
        from agentogami.capabilities.quality.off_purpose import CASE, CASE_ID
        from agentogami.capabilities.quality.store import _scope
        from agentogami.capabilities.quality.tables import versions
        if self.host.client_requests is None:   # only the brain's own kernel adds the platform's cases (`open_kernel`)
            return None
        audience = await self._audience(action)
        if audience != 'customer':
            return None
        known = (await uow.session.execute(select(versions.c.version_id).where(*_scope(versions, self._scope(action)),
            versions.c.kind == 'case', versions.c.version_id == CASE_ID).limit(1))).first()
        return CASE if known is None else None

    async def _audience(self, action):
        """Whom the committed build serves ('customer' or 'internal'), or None before any build."""
        from agentogami.capabilities.quality.service import QualityRefused
        from agentogami.hosts.build_approval import committed_build_keys
        principal = self.live(action).deps.identity.principal
        try:
            found = await asyncio.to_thread(committed_build_keys, self.host.products, principal, bound_workspace(action.prepared),
                                            client_root=self.host.client_root)
        except QualityRefused:
            return None
        return None if found is None else (found[1].get('spec') or {}).get('audience', 'customer')

    async def raised_cases(self, action, uow):
        """[(feedback id, case)] the host made of the run's workspace's raised items (`feedback_rows.raised_cases`)."""
        from agentogami.capabilities.quality.feedback_rows import raised_cases
        principal = self.live(action).deps.identity.principal
        return await raised_cases(uow.session, principal.client_id, principal.tenant_id, bound_workspace(action.prepared))

    async def raised_drafted(self, action, uow, draft_id, feedback_ids):
        from agentogami.capabilities.quality.feedback_rows import draft_raised
        principal = self.live(action).deps.identity.principal
        return await draft_raised(uow.session, principal.client_id, principal.tenant_id, draft_id, feedback_ids)

    def _scope(self, action):
        from agentogami.capabilities.quality.models import QualityScope
        principal = self.live(action).deps.identity.principal
        return QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id,
                            workspace_id=bound_workspace(action.prepared), subject_id=principal.subject_id)

    async def never_judged_refusal(self, action, uow, cases, provider):
        """The staging's refusal of the cases among `cases` (dicts) that no test world this
        workspace can use lets the set's judge see (`test_world.never_judged_here`: its current world, or the made-up one
        get_sample_world gives), or None. A case from a customer's feedback is not refused here: the client confirmed it (05.55).
        (owner, 2026-11-20; answers the DECISION-NEEDED that stood here, "should promoting a feedback case require a world of
        the client's real rows, or should the self-test leave it out and say so?"): no case the platform recorded as real is refused
        here (`never_judged_here` leaves them out); the self-test leaves it unjudged and says so until the client approves the test
        world on its card (`test_world.waits_for_world_approval`)."""
        from agentogami.capabilities.quality.models import normalize_case
        from agentogami.hosts.test_world import never_judged_here, never_judged_text
        # DECISION-NEEDED: the host cannot verify that the words of a case the brain wrote come from get_sample_world (they are
        # model text), so it marks no case made-up itself; the brain corrects its own label and only data the platform recorded
        # as real is held to its marks (`relabel_refusal`). Should the host mint cases from the sample world's records instead?
        if not provider:
            return None
        drafts = [normalize_case(case) for case in cases]
        drafts = [case for case in drafts if case.source != 'feedback']
        if not drafts:
            return None
        found = never_judged_here(drafts, await _current_world(uow.session, self._scope(action), await self.returned_builds(
            self.live(action).deps.identity.principal, bound_workspace(action.prepared))), provider)
        return never_judged_text(found, provider, head='quality set refused, nothing was saved') if found else None

    async def relabel_refusal(self, action, uow, cases):
        """the relabel attack: `cases` (the dicts this staging sent) checked against every case the workspace holds (its
        approved case versions and its drafts' cases): a copy of a case the platform recorded as real (`test_world.recorded_real`)
        with weaker marks is refused, so the brain cannot mark recorded real data as made-up to get it to the judge. Logged."""
        # DECISION-NEEDED: the copy is found by its exact question (whitespace collapsed); a reworded copy of recorded real data is
        # not caught. Should the host also compare the expected answer and criteria, or mint every real-data case itself?
        import logging
        from agentogami.capabilities.quality.models import normalize_case, plain
        from agentogami.capabilities.quality.store import _scope
        from agentogami.capabilities.quality.tables import drafts, versions
        from agentogami.hosts.test_world import relabel_text, relabelled
        scope = self._scope(action)
        held = []
        for row in (await uow.session.execute(select(versions.c.payload).where(
                *_scope(versions, scope), versions.c.kind == 'case'))).all():
            held.append(plain(row.payload))
        for row in (await uow.session.execute(select(drafts.c.payload).where(*_scope(drafts, scope)))).all():
            payload = plain(row.payload)
            if isinstance(payload, dict) and isinstance(payload.get('cases'), list):
                held.extend(case for case in payload['cases'] if isinstance(case, dict))
        references = []
        for case in held:
            try:
                references.append(normalize_case(case))
            except ValueError:
                continue
        found = relabelled([normalize_case(case) for case in cases], references)
        if not found:
            return None
        logging.getLogger(__name__).warning('quality staging refused a relabelled copy of recorded real data: workspace %s, '
                                            'recorded case %s', scope.workspace_id, digest_of(found[0][1]))
        return relabel_text(found)

    def run_workspace(self):
        """The run's own workspace id, as its admission names it, for a quality call's preparation
        (`workspace_arg.prepared_workspace`): its resource and its preconditions bind it, so the model never names it; `check`
        verifies it against the run's whole provenance (`verified_workspace`) before anything is written. Called in dispatch's preparation thread under the run's
        READ namespace authority; the read runs on the host's loop, as `change_card`'s does. None on a host that cannot read it
        (no loop: a composition made only to assemble tools). A run with no workspace is refused by name."""
        import concurrent.futures
        authority, _ = namespace_context()
        if authority is None or not getattr(authority, 'active', True) or authority.capability != 'quality':
            raise GuardViolation('quality workspace read lacks its preparation authority')
        identity = authority.deps.identity
        slot = (identity.principal.client_id, identity.principal.tenant_id, identity.run_id)
        known = self.host._run_workspaces.get(slot)
        if known is not None:
            return known
        loop = self.host.loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is None or loop.is_closed() or running is loop or self.host.units is None:
            return None
        future = asyncio.run_coroutine_threadsafe(self._run_workspace(identity), loop)
        try:
            wid = future.result(timeout=_CARD_READ_S)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise GuardViolation('quality workspace read timed out') from None
        if wid is None:
            from agentogami.capabilities.quality.workspace_arg import NO_RUN_WORKSPACE
            raise WorkspaceRefused(NO_RUN_WORKSPACE)
        cache = self.host._run_workspaces
        cache[slot] = wid
        while len(cache) > _RUN_WORKSPACES:
            cache.pop(next(iter(cache)))
        return wid

    def case_transition_facts(self, args, wid):
        """fix 2: the case version a transition_quality_case card binds, read when the call is prepared (in dispatch's
        preparation thread, on the host's loop, as `change_card`): {sha256, expected_revision} of the case's current version and
        {set_version, set_sha256}, the current set it is a case of. The brain names the case by the id read_agent_quality lists; a
        case of no current set, a version that changed since, or a state that cannot go there is refused by name, before any card."""
        import concurrent.futures
        authority, _ = namespace_context()
        if authority is None or not getattr(authority, 'active', True) or authority.capability != 'quality':
            raise GuardViolation('quality case transition read lacks its preparation authority')
        loop = self.host.loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is None or loop.is_closed() or running is loop or self.host.units is None:
            raise GuardViolation('quality case transition read is unavailable')
        future = asyncio.run_coroutine_threadsafe(self._case_facts(authority.deps.identity, args, wid), loop)
        try:
            return future.result(timeout=_CARD_READ_S)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise GuardViolation('quality case transition read timed out') from None

    async def _case_facts(self, identity, args, wid):
        from agentogami.capabilities.quality.models import QualityScope
        from agentogami.capabilities.quality.store import _scope
        from agentogami.capabilities.quality.tables import versions
        from agentogami.capabilities.quality.tools import PayloadRefused
        from agentogami.hosts.build_retire import TEST_FIRST, WITH_THE_BUILD, built_untested
        from agentogami.hosts.current_set_cases import current_set
        from agentogami.kernel.policy import scope_of
        principal = identity.principal
        scope = QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id, workspace_id=wid,
                             subject_id=principal.subject_id)
        builds = await self.returned_builds(principal, wid)
        async with self.host.units(scope_of(principal)) as uow:
            root = (await uow.session.execute(select(workspaces.c.owner_subject_id, workspaces.c.state).where(
                *_scope(workspaces, scope)))).first()
            if root is not None and (root.owner_subject_id != principal.subject_id or root.state != 'active'):
                raise GuardViolation('quality workspace is unavailable')
            found = await current_set(uow.session, scope, builds)
            row = (await uow.session.execute(select(versions.c.sha256, versions.c.revision, versions.c.state, versions.c.payload).where(
                *_scope(versions, scope), versions.c.kind == 'case', versions.c.version_id == args.version_id))).first()
            untested = await built_untested(uow, identity, wid)
        head = f'quality case transition refused, nothing was asked: case {args.version_id}'
        if (root is None or found is None or row is None
                or args.version_id not in {pin.get('version_id') for pin in found[1].get('cases', ())}):
            raise PayloadRefused(f'{head} is not a case of the current test set (read_agent_quality lists its cases by id)')
        if args.sha256 not in (None, row.sha256) or args.expected_revision not in (None, row.revision):
            raise PayloadRefused(f'{head} changed since that version: leave sha256 and expected_revision out, the platform '
                                 "fills them from the case's current version")
        if args.state not in _NEXT_STATES.get(row.state, ()):
            raise PayloadRefused(f'{head} is {row.state}: an approved case can be quarantined or retired, a quarantined one '
                                 'retired')
        from agentogami.capabilities.quality.transition_card import card_facts
        if untested:
            raise PayloadRefused(head + TEST_FIRST)
        if row.state == 'approved' and not args.apart_from_build:
            # a change of mind is one approval: a design change that waits for its build carries the questions it retires on its card
            from agentogami.hosts.committed_build import design_changed
            store = await asyncio.to_thread(self.host.products.owned, principal, wid)
            if await asyncio.to_thread(design_changed, store, wid):
                raise PayloadRefused(head + WITH_THE_BUILD)
        # review 1 (I1): what the client's card shows, in the preconditions the approval digest binds
        return {'sha256': row.sha256, 'expected_revision': row.revision, 'set_version': found[0].version_id,
                'set_sha256': found[0].sha256, 'card': card_facts(row.payload, row.state, args.state)}

    async def _run_workspace(self, identity):
        """The workspace the run's own admission names (one scoped read of its `run.admitted` row, as `admitted` reads it), never
        the session-wide `verified_workspace` walk: `check` verifies the whole chain in the body and refuses a binding it differs
        from, so the preparation only names the candidate."""
        from agentogami.kernel.policy import scope_of
        from agentogami.kernel.runtime.workspace_reads import admission_payload, check_workspace_actor
        async with self.host.units(scope_of(identity.principal)) as uow:
            run = await self.host.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
            if run.principal != identity.principal or run.spec_hash != self.spec_ref.spec_hash:
                raise GuardViolation('quality workspace read run identity changed')
            payload = await admission_payload(uow, run)
        if payload is None or payload.workspace is None:
            return None
        check_workspace_actor(payload.workspace, run.principal)
        return payload.workspace.workspace_id

    def change_card_available(self):
        """Whether this host reads a change card's facts: one `open_kernel` serves (it set `loop`). A host built only to
        assemble tools has none, so its preparation captures no card (and the publication compares nothing)."""
        return self.host.loop is not None

    def change_card(self, args, wid=None):
        """Review 1 of fix/live-round1b (amendment): what a change of the published set keeps, adds and removes,
        read when its card would open. Called by publish_quality_change's preconditions in dispatch's preparation thread,
        under the run's READ namespace authority (no action exists yet); the read runs on the host's loop (as memory's bound
        reads and the build destination's do), never blocking it: a call on that loop itself is refused, and a read
        that outlasts its bound is cancelled. A draft that would drop a current case it does not name in removes, and (review
        2) a draft that does not exist yet or names another sha256, are refused here, so no card opens for them. None only
        when the draft is already published (a replayed call; the publication replays its receipt)."""
        import concurrent.futures
        from agentogami.kernel.dispatch.namespaces import namespace_context
        authority, _ = namespace_context()
        if authority is None or not getattr(authority, 'active', True) or authority.capability != 'quality':
            raise GuardViolation('quality change card lacks its preparation authority')
        loop = self.host.loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is None or loop.is_closed() or running is loop or self.host.units is None:
            raise GuardViolation('quality change card is unavailable')
        principal = authority.deps.identity.principal
        future = asyncio.run_coroutine_threadsafe(self._change_card(principal, args, wid or args.workspace_id), loop)
        try:
            return future.result(timeout=_CARD_READ_S)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise GuardViolation('quality change card read timed out') from None

    async def _change_card(self, principal, args, wid):
        from agentogami.capabilities.quality.models import QualityScope, plain
        from agentogami.capabilities.quality.service import change_drop_refusal, change_facts, draft_key, normalize_set
        from agentogami.capabilities.quality.store import _scope
        from agentogami.capabilities.quality.tables import drafts
        from agentogami.capabilities.quality.tools import PayloadRefused
        from agentogami.hosts.current_set_cases import current_set_case_versions
        from agentogami.kernel.policy import scope_of
        scope = QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id, workspace_id=wid,
                             subject_id=principal.subject_id)
        builds = await self.returned_builds(principal, wid)
        async with self.host.units(scope_of(principal)) as uow:
            # the workspace's quality root: this person's and active (as `approved_case_versions` checks), or no draft at all
            root = (await uow.session.execute(select(workspaces.c.owner_subject_id, workspaces.c.state).where(
                *_scope(workspaces, scope)))).first()
            if root is None:
                raise PayloadRefused(f"no draft {args.draft_id!r} at revision {args.expected_revision} to show on the card: "
                                     "stage it first, then publish it by the sha256 the staging returns")
            if root.owner_subject_id != principal.subject_id or root.state != 'active':
                raise GuardViolation('quality workspace is unavailable')
            row = (await uow.session.execute(select(drafts.c.payload, drafts.c.sha256, drafts.c.state).where(
                *_scope(drafts, scope), drafts.c.draft_key == draft_key(wid, 'set', args.draft_id)))).first()
            if row is not None and row.state == 'approved':
                return None   # already published: a replayed call, whose publication replays its receipt
            if row is None or row.state != 'draft' or (args.payload is None and row.sha256 != args.sha256):
                # review 2: a card that could not show what it publishes never opens (a publish sent before its staging)
                raise PayloadRefused(f"no draft {args.draft_id!r} at revision {args.expected_revision} to show on the card: "
                                     "stage it first, then publish it by the sha256 the staging returns")
            try:
                payload = normalize_set(plain(row.payload))
            except ValueError:
                return None
            current = [item['case'] for item in await current_set_case_versions(uow.session, scope, builds)]
            blocked = await _never_judged_card(uow.session, scope, payload, builds)
        facts, unnamed = change_facts(current, payload)
        if unnamed:
            raise PayloadRefused(change_drop_refusal(unnamed, before_card=True))
        if blocked:
            # A draft that holds a case no test world here lets the judge see never reaches the client's card
            raise PayloadRefused(blocked)
        return facts

    def _cited_by_fixes(self, principal, wid):
        """The ids of the cases the workspace's designer draft cites (its history and evidence log): read under the writer."""
        from agentogami.hosts.improvement_history import draft_cited_case_ids   # the recorded adapter that reads the draft
        store = self.host.products.owned(principal, wid)
        with store.writer(wid):
            return draft_cited_case_ids(store, wid)

    async def propose(self, action, service):
        from agentogami.capabilities.quality.generation import GenerationRequest
        from agentogami.capabilities.quality.models import canonical, plain
        authority = self.live(action)
        request = GenerationRequest.model_validate_json(canonical(bound_args(action.prepared)))
        if self.generation is None:
            raise GuardViolation('quality source publication custody is unavailable')
        async with AsyncExitStack() as stack:
            try:
                payload = await stack.enter_async_context(self.generation.proposal(action,request,
                    identity=authority.deps.identity,verify=self.verify))
            except ValueError as refused:
                # P64: a source that cannot be turned into cases is refused while the payload is made, before anything is
                # written. Left to escape, a WRITE tool's exception is an uncertain outcome the brain sees only as
                # "Tool outcome unavailable"; here it is a named refusal with no effect (the tool answers QualityRefused so).
                from agentogami.capabilities.quality.service import QualityRefused
                raise QualityRefused(_source_refusal(refused)) from None
            return _with_left_out(await service.stage(action,kind='set',payload=payload), payload)

    def live(self, action, *, monitor=False, observation=False):
        authority, call = namespace_context()
        if (authority is None or not authority.active or authority.capability != 'quality'
                or not observation and (authority.cancelled() or authority.deps.stop.is_set())
                or call is None or not call.active or call.authority is not authority
                or not monitor and call.task is not asyncio.current_task() or call.task.done()
                or action is None or authorized_action() is not action
                or action.prepared.tool not in publication_tools(carry=_CARRY_OPEN.get())
                or action.prepared.call_key != (authority.deps.identity.run_id, authority.key[1])
                or action.generation != authority.deps.identity.generation):
            raise GuardViolation('quality publication lacks its live guarded native action')
        return authority

    async def check(self, uow, run_fence, *, _generation_observation=False, _registration_monitor=False):
        action = authorized_action()
        if _registration_monitor and (action is None or action.prepared.tool != 'approve_scaffold_tool'):
            raise GuardViolation('scaffold monitor cannot authorize another quality action')
        authority = self.live(action,monitor=_registration_monitor)
        run = await self.host.fence(uow, run_fence)
        if (run.principal != authority.deps.identity.principal or run.spec_hash != self.spec_ref.spec_hash
                or run.principal.kind is not PrincipalKind.USER):
            raise GuardViolation('quality publication run identity changed')
        tool = self.registry.resolve(action.prepared.tool)
        op = await OperationRepository(uow.session, uow.scope).by_call(*action.prepared.call_key)
        if (tool is None or op is None or op.status is not OperationStatus.ADMITTED
                or op.generation != run.generation or op.idempotency_key != action.idempotency_key
                or op.approval_id != action.approval_id or op.grant_id is not None or action.grant_id is not None
                or stored_action(op, authority.deps.identity, tool, action.prepared.call_key[1],
                    action.prepared.model_dump(mode='json')['args']) != action.prepared):
            raise GuardViolation('quality publication differs from committed native admission')
        # Retain the runtime row lock and current-policy shared transaction lock
        # through COMMIT; publication never upgrades a policy lock after a run lock.
        revision = await current_revision(uow)
        if revision is None:
            raise GuardViolation('quality publication policy unavailable')
        requester = await current_requester(self.host.authority, run.principal, tool)
        if tool.name == 'approve_scaffold_tool' and not requester.client_staff:
            raise GuardViolation('scaffold registration requires current authenticated client staff')
        decision = _evaluate(authority.deps.identity.model_copy(update={'principal':requester.principal,
            'policy_revision':revision.revision}), action.prepared, scope=run.scope, tool=tool,
            policy=PolicySpec.model_validate(revision.content), conditional_default=None)
        # The set and the fixture are published under the client's one build approval (no card of their own);
        # a scaffold registration and a case transition keep their exact human card.
        under_build = tool.name in BUILD_AUTHORIZED
        publishing = under_build or tool.name in {'approve_scaffold_tool', 'transition_quality_case', CHANGE_TOOL}
        if (not isinstance(decision, (Allow, Ask)) or publishing and not under_build and not isinstance(decision, Ask)
                or under_build and (not isinstance(decision, Allow) or action.approval_id is not None)):
            raise GuardViolation('quality publication policy refused')
        if action.approval_id is not None:
            try:
                approval = await ApprovalRepository(uow.session, uow.scope).get(action.approval_id)
            except (NotFound, ValueError):
                raise GuardViolation('quality human approval unavailable') from None
            reviewer = await self.host.authority.current(run.client_id, run.tenant_id, approval.decided_by)
            if (approval.status is not ApprovalStatus.CONSUMED or approval.op_id != op.op_id
                    or approval.digest != op.digest or approval.tool_version != tool.version
                    or approval.policy_revision != revision.revision or approval.expires_at <= self.host.clock()
                    or approval.requested_by != run.principal.subject_id
                    or approval.decided_by != run.principal.subject_id
                    or reviewer is None or reviewer.principal.kind is not PrincipalKind.USER
                    or tool.name == 'approve_scaffold_tool' and not reviewer.client_staff
                    or (reviewer.principal.client_id, reviewer.principal.tenant_id, reviewer.principal.subject_id)
                        != (run.client_id, run.tenant_id, approval.decided_by)
                    or not isinstance(decision, Ask) or approval.reviewers != decision.reviewers
                    or approval.reviewers.count != 1 or approval.reviewers.subject_id is not None
                    or not reviewer.roles & approval.reviewers.roles
                    or approval.reviewers.not_requester):
                raise GuardViolation('quality requires its exact current authenticated owner approval')
        elif publishing and not under_build or isinstance(decision, Ask):
            raise GuardViolation('quality publication requires human approval')
        await check_frontier(uow, run.principal, action.prepared, tool)
        workspace = await verified_workspace(uow, run)
        wid = bound_workspace(action.prepared)
        if workspace is None or workspace.workspace_id != wid:
            raise GuardViolation('quality publication workspace attribution changed')
        await asyncio.to_thread(self.host.products.owned, run.principal, wid)
        build = None if not under_build else await self.build_approval(uow, run.principal, wid)
        if tool.name in {'approve_quality_fixture', CHANGE_TOOL} and _kind(action) == 'fixture':
            await self.pinned_documents(uow, run.principal, wid, action)
        if action.prepared.tool=='edit_candidate':
            if self.host.candidates is None:
                raise GuardViolation('candidate publication is unavailable')
            await self.host.candidates.guard_before_root(self,uow,run,action)
        if action.prepared.tool=='propose_cases':
            if self.generation is None:
                raise GuardViolation('quality source publication custody is unavailable')
            # Observations retain95's authority checks; source preparation has
            # its own read. Full custody/reconstruction belongs to the final UOW.
            if not _generation_observation:
                await self.generation.guard_before_root(uow,run,action)
        root = (await uow.session.execute(select(workspaces).where(*in_scope(workspaces, uow.scope),
            workspaces.c.workspace_id == wid).with_for_update())).mappings().first()
        if root is not None and (root['state'] != 'active' or root['owner_subject_id'] != run.principal.subject_id):
            raise GuardViolation('quality workspace is unavailable')
        async def still_current():
            self.live(action,monitor=_registration_monitor)
            await self.host.fence(uow, run_fence)
            await current_requester(self.host.authority, run.principal, tool)
            await asyncio.to_thread(self.host.products.owned, run.principal, wid)
            if action.approval_id is not None:
                current = await self.host.authority.current(run.client_id, run.tenant_id, approval.decided_by)
                if current != reviewer:
                    raise GuardViolation('quality reviewer changed before publication')
            if build is not None and (await self.build_approval(uow, run.principal, wid)).approval_id != build.approval_id:
                from agentogami.capabilities.quality.service import QualityRefused
                raise QualityRefused('quality publication build approval changed')
            if action.prepared.tool=='propose_cases' and not _generation_observation:
                await self.generation.guard_current_sources(uow,run,action)
            # Awaited authority reads can outlive the lease or invocation. The
            # retained row lock alone does not keep either publication grant.
            current_run = await self.host.fence(uow, run_fence)
            self.live(action,monitor=_registration_monitor)
            now = self.host.clock()
            if current_run.deadline <= now or (action.approval_id is not None and approval.expires_at <= now):
                raise GuardViolation('quality publication authority expired before publication')
        if tool.name == 'approve_scaffold_tool':
            await still_current()
        uow.before_commit(still_current)
        if tool.name in {'stage_quality_set', 'approve_quality_set', CHANGE_TOOL} and _kind(action) == 'set':
            # 05.55: promotion of feedback items is decided in THIS transaction, after the draft or the versions were
            # written and before COMMIT: a case that cites an item outside the tenant's review set, one already
            # promoted or dropped, or an expected result that repeats its comment rolls the whole staging or approval
            # back (`feedback_rows.settle_draft`).
            from agentogami.capabilities.quality.feedback_rows import settle_draft
            from agentogami.capabilities.quality.models import plain
            staged = plain(action.prepared.args)
            async def settle_feedback():
                payload = staged.get('payload')
                if payload is None:   # P15: a publication by the draft's sha settles the cases that draft holds
                    payload = await _named_payload(uow, run.principal, wid, 'set', staged)
                if payload is None:
                    return   # the publication itself refuses a draft its sha does not name
                await settle_draft(uow.session, run.client_id, run.tenant_id, wid, draft_id=staged['draft_id'],
                                   payload=payload, publishing=tool.name in {'approve_quality_set', CHANGE_TOOL})
            uow.before_commit(settle_feedback)
        return run

    def feedback_available(self):
        return self.host.units is not None

    async def review_feedback(self, action):
        """05.55: the workspace's review set for the brain. A READ has no operation or approval to check (`check` is for
        writes), so the fence is its identity's own: the live guarded action, the run's fence, its principal and spec,
        the current requester, and the workspace the run is attributed to and its owner (the same last four checks
        `check` makes)."""
        from agentogami.capabilities.quality.feedback_rows import review_items
        from agentogami.capabilities.quality.models import plain
        authority = self.live(action, observation=True)
        identity = authority.deps.identity
        from agentogami.capabilities.quality.feedback_tools import ReviewRequest
        request = ReviewRequest.model_validate(plain(action.prepared.args))
        if self.host.units is None:
            raise GuardViolation('feedback review is unavailable')
        from agentogami.kernel.policy import scope_of
        async with self.host.units(scope_of(identity.principal)) as uow:
            run = await self.host.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
            if (run.principal != identity.principal or run.spec_hash != self.spec_ref.spec_hash
                    or run.principal.kind is not PrincipalKind.USER):
                raise GuardViolation('feedback review run identity changed')
            tool = self.registry.resolve(action.prepared.tool)
            if tool is None:
                raise GuardViolation('feedback review tool is unavailable')
            await current_requester(self.host.authority, run.principal, tool)
            workspace = await verified_workspace(uow, run)
            if workspace is None:
                raise GuardViolation('feedback review workspace attribution changed')
            wid = workspace.workspace_id   # The run's own; a model-given id must be it
            if request.workspace_id is not None and request.workspace_id != wid:
                import logging
                logging.getLogger(__name__).warning('quality tool named another workspace, refused: tool review_feedback, '
                                                    'run workspace %s', wid)
                raise WorkspaceRefused(OTHER_WORKSPACE)
            await asyncio.to_thread(self.host.products.owned, run.principal, wid)
            return await review_items(uow.session, run.client_id, run.tenant_id, wid, limit=request.limit, hold_out=True)

    async def register_scaffold(self, action):
        if self.host.scaffold_registration is None:
            raise GuardViolation('scaffold registration is not configured')
        return await self.host.scaffold_registration.publish(self,action)

    def scaffold_registration_available(self):
        return self.host.scaffold_registration is not None
