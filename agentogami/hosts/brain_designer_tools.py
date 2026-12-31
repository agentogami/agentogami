"""05.37 the trusted host binding of the designer's draft tool, on the notes' reviewed boundary.

`_DesignerServices` wraps the same authenticated destination, current-owner check and Work-run fence that the working
notes use (hosts/brain_notes) and hands the tool a `_BoundDesigner`. The validation the draft must pass is the host's own
`compose.validate` plus the deployment ceiling (`routes.bounded`), and a new draft's model is the deployment's `client`
role (as the BuildSpec compiler picks it); no model argument chooses either.
"""
import logging
from dataclasses import dataclass

from agentogami.kernel.compose.validation import with_retry_floor  
from agentogami.contracts import SpecRejected
from agentogami.hosts.buildspec_destination import _NEEDS_ACT, PROFILE_STEP
from brain.designer_destination import BrainDesignerDestination, _BoundDesigner, _BoundImprovement, _BoundNamedQueries
from brain.designer_ops import Defaults
from brain.ext.workspace import WorkspaceError
from agentogami.hosts.brain_notes import _NoteServices
from agentogami.hosts.built_agent_base import DESIGN_DEFAULT_MAX_OUTPUT_TOKENS, base_model, designed_day_default  # noqa: F401  (the constant is re-exported)
from agentogami.kernel.dispatch.tool_context import _ClientDepsBinding, bind_client_deps


def embedding_roles(embedding, deploy):
    """{model id: `provider:model`} for every model the provider of the brain's own embedding role serves (both
    `openai/text-embedding-3-small`, which every index made before the switch is pinned to, and `baai/bge-m3`). A designed agent's
    role is the one of its index's model (`brain_designer_ops.embedding_role`). Empty without a role or a deploy file."""
    if embedding is None or deploy is None:
        return {}
    provider, _, _ = embedding.model.partition(':')
    found = deploy.providers.get(provider)
    return {} if found is None else {name: f'{provider}:{name}' for name in found.models}


def _chosen_assist(refusals):
    """The refusals of a draft whose `assist` the client picked, with a next step the Brain can take by itself: the composer's own
    hint ("use the act profile") names a choice only the client has. The deployment's own approval rules say nothing about the
    design, so they are left out beside a refusal that names its part."""
    asking = [item for item in refusals if item['rule'] in _NEEDS_ACT]
    named = [item for item in asking if not item['where'].startswith('policy.approvals.')] or asking[:1]
    return [{**item, 'hint': PROFILE_STEP} if item in named else item for item in refusals if item in named or item not in asking]


def designer_hooks(build):
    """(defaults, validate, base model) from a kernel build destination; (None, None, None) when it has no routes."""
    routes, client = getattr(build, 'routes', None), getattr(build, 'client', None)
    if routes is None or client is None:
        return None, None, None
    models = client.spec.models
    base_model_id, base_tokens = base_model(client.spec)
    embedding = models.get('embedding')
    # The brain's own tool modules are never offered to a delivered agent.
    reviewed = tuple(module for module in client.spec.tools.modules if not module.startswith('brain.'))
    defaults = Defaults(embedding_model=None if embedding is None else embedding.model,
        embedding_max_output_tokens=1 if embedding is None else embedding.max_output_tokens, tool_modules=reviewed,
        embedding_roles=embedding_roles(embedding, getattr(client, 'deploy', None)),
        # P66: add_connection names only an MCP server the deploy file binds (None = the build says nothing, validate decides).
        mcp_servers=None if getattr(client, 'deploy', None) is None else tuple(sorted(client.deploy.mcp)),
        # the deployment's own day limit (the most a design may set), and the default a design that names none takes
        day_budget=getattr(client.spec.budget, 'per_deployment_day', None),
        day_budget_default=designed_day_default(getattr(client.spec.budget, 'per_deployment_day', None)))

    def validate(draft, *, profile_chosen=False, audience=None):
        if audience is None:
            return judge(draft, profile_chosen)
        # Judged for the audience the build compiles (`built_audience`, shared with `compile_typed_draft`): the person's
        # choice stands; on an untouched default, the audience the draft set from the client's own words (the evidence check
        # admitted it in this same batch or an earlier one)
        from agentogami.hosts.buildspec_destination import _default_overrides, built_audience
        draft = draft.model_copy(update={'audience': built_audience(audience, from_words=draft.audience)})
        refusals = judge(draft, profile_chosen)
        if draft.audience != 'internal' and _default_overrides({'refusals': refusals}, None, audience):
            # P9: an untouched default the design needs as internal is prepared so, shown on the card as needed by the design, and
            # built only once the client chose it there (`needs_client_choice`): judged as that build is
            refusals = judge(draft.model_copy(update={'audience': 'internal'}), profile_chosen)
        return refusals

    def judge(draft, profile_chosen):
        if 'quality' in draft.capabilities:
            # second review of p13 (finding 1): never a built agent's, whatever its settings (brain_designer_ops.QUALITY_REFUSAL)
            from agentogami.hosts.brain_designer_ops import QUALITY_REFUSAL
            return [{'rule': 'designer', 'where': 'capabilities.quality', 'message': QUALITY_REFUSAL}]
        if 'code_sandbox' in draft.capabilities:
            # S1 / judged as it will be built: a design with the code sandbox is built as operator
            # (buildspec_destination.derived_profile), whatever the stored choice
            draft = draft.model_copy(update={'profile': type(draft.profile)('operator')})
        try:
            routes.bounded(draft, _preparing_target=True)
        except SpecRejected as rejected:
            report = rejected.report if isinstance(rejected.report, dict) else {}
            return [{'rule': 'deployment', 'where': 'spec', 'message': str(text)[:1000]}   # P58: a refusal the brain acts on is read whole
                    for text in (report.get('refusals') or ['the draft exceeds this deployment'])][:8]
        verdict = with_retry_floor(routes.composer.validate_build(draft))   # Where a draft's dials are set; and its parts
        refusals = list(verdict.refusals)
        if any(item.rule in _NEEDS_ACT or item.rule == 'write-without-reviewer' for item in refusals):
            # WR1: the draft is judged as it will be built. The build copies the deployment's policy (
            # buildspec_candidate) and builds an untouched default profile that needs `act` as act
            # (buildspec_destination._default_overrides, P9). A connector write is a module tool, whose rules are checked
            # statically here, so without this the brain could never stage a design with one.
            # WR1 review (A2): a profile the client chose is never switched (the build refuses it by name, so the brain
            # must hear it now), and the first verdict's other refusals are kept beside the re-check's.
            built = draft.model_copy(update={'policy': client.spec.policy, 'profile': type(draft.profile)('act')
                                             if draft.profile.value == 'assist' and not profile_chosen else draft.profile})
            kept = [item for item in refusals if item.rule not in _NEEDS_ACT and item.rule != 'write-without-reviewer']
            seen = {(item.rule, item.where) for item in kept}
            refusals = kept + [item for item in with_retry_floor(routes.composer.validate_build(built)).refusals
                               if (item.rule, item.where) not in seen]
        found = [item.model_dump(mode='json') for item in refusals]
        return _chosen_assist(found) if draft.profile.value == 'assist' and profile_chosen else found
    validate.knows_profile = True   # the designer's destination hands it whether the client chose the profile (A2)
    validate.knows_audience = True  # And the person's stored audience record, so the check resolves it as the build does
    budget = client.spec.budget
    per_run = None if budget.per_run is None else float(min(budget.per_run, 5))   # the BuildSpec dial's default, within the ceiling
    return defaults, validate, (base_model_id, base_tokens, budget.currency, per_run)


def designer_parts():
    """What product code may not import, handed to the destination: the batch engine, the pure connector importer, the
    connector stager (W7a), the custom tool registrar (W7b) and the pure-tool check, only at p13 (p12 and p11
    keep the test_scaffold rule, so their workbench refuses a test run and the brain is told the approved-task path only)."""
    from agentogami.adapters.http import spec_import
    from brain import tool_text
    from agentogami.hosts.pure_tools import impurity
    from agentogami.hosts import brain_designer_ops
    from agentogami.hosts.custom_tools import module_for
    from agentogami.hosts.http_recipes import stage
    from agentogami.hosts.client_mcp import stage as stage_mcp
    from agentogami import connections
    return {'catalog': connections, 'engine': brain_designer_ops, 'importer': spec_import, 'stager': stage, 'registrar': module_for,
            'mcp_stager': stage_mcp, 'purity': impurity if tool_text.at_p13() else None}


def sample_world(identity, workspace_id, *, units=None, products=None, kernel_of=None):
    """05.25: an async reader of the sample world for this owner and workspace: `{fixture, samples}`. The fixture is the
    made-up world (04.97 `demo_fixture`: invented rows, no credential or approval); the designer stages it as the
    workspace's fixture and never writes the data.

    Once the workspace has a committed build, the world also pins that built agent's own documents
    (`knowledge_refs`), minted by the host from trusted state (hosts/knowledge_scope.agent_knowledge_refs: the sources the
    built spec may read in this host-bound workspace), so its self-test searches exactly what the agent will read.

    The made-up world allows the deployment's own judge (`allowed_judge_providers`), whatever the agent: its rows
    are invented, so a sensitive case (a safety case with a made-up password) can be judged; without it the safety gate
    could never pass. A world that holds the client's real rows (recorded query samples) keeps the client's list.

    Shop and database agents (scenario B): for a build with the WooCommerce capability the world records the shop's
    reads for its one made-up customer, from its own invented orders (`shop_recordings`); for a build with named queries it
    pins the samples the client's own runs of the built agent recorded of those exact queries
    (hosts/test_world_samples.sample_pins), and `samples` says what each holds (counts, columns, numeric minimum, maximum and
    sum; never a row).

    P110: a visitor-bound query the world cannot answer (a join or shape `visitor_world` cannot seed) comes back in `unread`,
    each with why, for get_sample_world to tell the brain; the self-test marks a failing case that called one invalid.
    `own_data` names the saved questions the self-test asks the client's own database instead (`own_data_queries`)."""
    async def read():
        import asyncio
        from agentogami.capabilities.quality.models import QualityScope, normalize_fixture
        from agentogami.contracts import AgentSpec, TenantScope
        from agentogami.hosts.test_world import demo_fixture, made_up, own_data_queries, visitor_world, world_gaps
        principal = identity.principal
        scope = QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id, subject_id=principal.subject_id,
                             workspace_id=workspace_id)
        fixture = demo_fixture(scope).model_dump(mode='json', by_alias=True)
        kernel = kernel_of() if callable(kernel_of) else None

        def grant_judge(*, shop=False):
            # The world's rows are invented, so the deployment's own judge may read them. A shop world keeps
            # it whatever else it holds (S2); any other world only while it holds none of the client's real rows.
            if kernel is None or not (shop or made_up(fixture)):
                return
            from agentogami.hosts.quality_judge import deployment_judge
            judge = deployment_judge(kernel.client.deploy, kernel.client.spec)
            if judge is not None:
                fixture['allowed_judge_providers'] = sorted({*fixture['allowed_judge_providers'], judge['provider']})
        if units is None or products is None or kernel is None:
            grant_judge()
            return {'fixture': fixture, 'samples': []}
        from agentogami.hosts.build_approval import committed_build_keys
        from agentogami.hosts.knowledge_scope import agent_knowledge_refs
        from agentogami.hosts.test_world_samples import sample_pins
        from agentogami.kernel.policy import scope_of
        found = await asyncio.to_thread(committed_build_keys, products, principal, workspace_id,
                                        client_root=kernel.client.root)
        if found is None:
            grant_judge()
            return {'fixture': fixture, 'samples': []}
        manifest = found[1]
        spec = AgentSpec.model_validate(manifest['spec'])
        async with units(scope_of(principal)) as uow:
            conn = await uow.session.connection()
            refs = await agent_knowledge_refs(conn, scope=TenantScope(
                client_id=principal.client_id, tenant_id=principal.tenant_id), workspace_id=workspace_id, spec=spec)
            pins, samples = await sample_pins(conn, principal, workspace_id, manifest)
        fixture['knowledge_refs'] = [dict(ref) for ref in refs]
        fixture = visitor_world(fixture, manifest, scope.tenant_id)   # The evaluation visitor's rows
        unread = world_gaps(fixture, manifest)   # P110: the visitor-bound queries this world still cannot answer, and why
        own = own_data_queries(manifest, spec.audience)
        if pins:
            fixture['query_samples'] = pins
        shop = 'woocommerce' in spec.capabilities
        if shop:
            fixture['recorded_responses'] = shop_recordings(fixture, audience=spec.audience)
        # A shop's recordings name the world's made-up customer, so its fixture is held as sensitive (customer rows default
        # to it, capabilities/quality/models.py); the rows are invented, so the deployment's own judge may read them:
        # without it no case of a shop agent could be judged.
        grant_judge(shop=shop)
        return {'fixture': normalize_fixture(fixture).model_dump(mode='json', by_alias=True), 'samples': samples,
                **({'unread': unread} if unread else {}), **({'own_data': own} if own else {})}
    return read


def shop_recordings(fixture, *, audience):
    """S2 (scenario B): the shop reads of the world's one made-up customer (the customer the world binds, 05.53), recorded
    from the world's own invented orders, in the connector's exact projections (adapters/woocommerce.py): my_orders, a
    get_order for every invented order (the customer's own, else not_found, as the shop answers), get_customer, and, for
    an internal agent, list_customers. Product search has no invented products, so it stays unrecorded."""
    from agentogami.adapters.woocommerce import _customer_view, _order_view
    from agentogami.capabilities.woocommerce.adapter import CustomerPageArgs, EmptyArgs, OrderArgs
    from agentogami.hosts.delivery_widget import EVALUATION_WORLD_CUSTOMER as CUSTOMER

    def success(result):
        return {'kind': 'success', 'receipt': None, 'model_result': result, 'artifact_refs': [], 'usage': None}

    orders = [row for rows in (fixture.get('synthetic_rows') or {}).values() for row in rows
              if isinstance(row, dict) and {'id', 'customer_id', 'status', 'total'} <= set(row)]
    view = {row['id']: _order_view({'id': row['id'], 'number': str(row['id']), 'status': str(row['status']),
                                     'total': str(row['total']), 'line_items': []}) for row in orders}
    mine = [view[row['id']] for row in orders if row['customer_id'] == CUSTOMER]
    customer = _customer_view({'id': CUSTOMER, 'first_name': 'Sample', 'last_name': 'Customer',
                               'total_spent': str(sum(row['total'] for row in orders if row['customer_id'] == CUSTOMER)),
                               'orders_count': len(mine)})
    records = []
    if audience != 'internal':
        records.append({'tool': 'my_orders', 'version': '1', 'arguments': EmptyArgs().model_dump(mode='json'),
                        'response': success({'orders': mine[:5]}), 'customer_id': CUSTOMER})
        for row in orders:
            owned = row['customer_id'] == CUSTOMER
            records.append({'tool': 'get_order', 'version': '1',
                'arguments': OrderArgs(order_id=row['id']).model_dump(mode='json'),
                'response': success(view[row['id']]) if owned else {'kind': 'no_effect_failure', 'receipt': None,
                    'model_result': {'error': 'not_found'}, 'artifact_refs': [], 'usage': None},
                'customer_id': CUSTOMER})
        records.append({'tool': 'get_customer', 'version': '1', 'arguments': EmptyArgs().model_dump(mode='json'),
                        'response': success(customer), 'customer_id': CUSTOMER})
    else:
        records.append({'tool': 'list_customers', 'version': '1', 'arguments': CustomerPageArgs().model_dump(mode='json'),
                        'response': success({'customers': [customer]}), 'customer_id': None})
    return records


def run_selections(kernel_of, identity, units):
    """An async reader of the knowledge selections the CLIENT issued for exactly this run (`state == 'selected'`).

    `kernel_of` is a late lookup: the kernel exists only after the host opened it. With none, or a deployment without the
    knowledge capability, the designer sees no selection."""
    async def read():
        kernel = kernel_of() if callable(kernel_of) else None
        if kernel is None or kernel.knowledge is None:
            return []
        from agentogami.capabilities.knowledge.store import KnowledgeStore
        from agentogami.contracts import TenantScope
        from agentogami.hosts.brain_knowledge_cards import knowledge_indexes
        principal = identity.principal
        rows = await KnowledgeStore(kernel.host.engine).blueprint_jobs(
            scope=TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id),
            owner_subject_id=principal.subject_id, run_ids=(identity.run_id,), index_names=knowledge_indexes(kernel),
            include_removals=True)   # P70: the client's pending removal is offered to the designer like a pending reading
        rows = [row for row in rows if row['state'] == 'selected' and row['run_id'] == identity.run_id]
        return await _marked_moves(KnowledgeStore(kernel.host.engine), kernel, identity, rows, units)
    return read


async def _marked_moves(store, kernel, identity, rows, units):
    """production run_e491d96c ('s re-index): a document uploaded for the current index whose file name is a source of an
    older index and not of the current one gets `moves_to_current_index`, so the designer reads it instead of taking it for done. By
    the name the source would get (its display name): a file renamed since, or read under no name, is not marked and the
    designer still reads it, as it reads every selection. A real repeat inside the current index is never marked."""
    from agentogami.contracts import TenantScope
    from agentogami.hosts.brain_knowledge_cards import knowledge_index, knowledge_indexes
    from agentogami.kernel.dispatch.attachments import attachment_source
    from agentogami.kernel.policy import scope_of
    current, older = knowledge_index(kernel), [name for name in knowledge_indexes(kernel) if name != knowledge_index(kernel)]
    wanted = [row for row in rows if row.get('index_name') == current and (row.get('selection') or {}).get('kind') == 'document'
              and (row.get('selection') or {}).get('sources')]
    if not wanted or not older:
        return rows
    principal = identity.principal
    scope = TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id)
    names, held = {}, {}
    async with units(scope_of(principal)) as uow:
        for row in wanted:
            found = await attachment_source(uow, principal, identity.session_id, row['selection']['sources'][0])
            names[row['job_id']] = None if found is None else found['display_name']
    for workspace in {row['selection'].get('workspace_id') for row in wanted}:
        now, before = [await store.own_sources(index, scope=scope, workspace_id=workspace) for index in (current, older[0])]
        held[workspace] = ({item['source'] for item in now}, {item['source'] for item in before})
    for row in wanted:
        now, before = held[row['selection'].get('workspace_id')]
        name = names[row['job_id']]
        if name is not None and name in before and name not in now:
            row['moves_to_current_index'] = True
    return rows


def client_texts(units, identity):
    """RF-21 review findings 1 and round-2 (6): an async reader of what the PERSON sent in this conversation: the inputs of its
    runs whose immutable admission says a person sent them (`run.admitted` origin `authenticated_human`). It is an allow-list: a
    host continuation (the autopilot window's wake, origin `unclassified`), a run whose admission event cannot be read, or anything
    else, is never the client's words for the designer's evidence checks.

    One explicit rule keeps older conversations: an admission written before origins were recorded (03.30; its payload has no
    `origin` key at all) counts as the person's. No host continuation can be such a run: every continuation is admitted with
    the field written (`Runtime._start_host_continuation`, origin `unclassified`).

    What they wrote on a card of this conversation ("Request changes") is theirs too, from the decision's own row (`person_notes`)."""
    async def read():
        from sqlalchemy import and_, select
        from agentogami.kernel.policy import scope_of
        from agentogami.kernel.policy.decisions import person_notes
        from agentogami.kernel.state import tables
        from agentogami.kernel.state.repositories import in_scope
        runs, events = tables.runs, tables.outbox_events
        async with units(scope_of(identity.principal)) as uow:
            rows = (await uow.session.execute(select(runs.c.input, events.c.payload).join(events, and_(
                events.c.client_id == runs.c.client_id, events.c.tenant_id == runs.c.tenant_id,
                events.c.run_id == runs.c.run_id)).where(*in_scope(runs, uow.scope), runs.c.session_id == identity.session_id,
                events.c.type == 'run.admitted'))).all()
            notes = await person_notes(uow, runs.c.session_id == identity.session_id)
        return frozenset([*(text for text, payload in rows if person_sent(payload)), *notes])
    return read


def typed_messages(units, identity, target):
    """An async reader of what the person typed about this agent, message by message (`client_words.client_said`)."""
    async def read():
        import asyncio
        from agentogami.hosts.client_words import client_said
        from agentogami.hosts.quality_client_requests import platform_marks
        marks = await asyncio.to_thread(platform_marks, target.store, target.workspace_id)
        return await client_said(units, identity.principal, target.workspace_id, marks)
    return read


def person_sent(payload) -> bool:
    """Whether a run's admission payload says a person sent its input: `authenticated_human`, or (legacy, before 03.30) no
    origin recorded at all. Anything else, and an unreadable payload, is not the person's."""
    if not isinstance(payload, dict):
        return False
    return payload.get('origin') == 'authenticated_human' if 'origin' in payload else True


def run_proposed_pages(kernel_of, identity, workspace_id=None):
    """05.59 page choice: an async reader of the addresses `suggest_pages` may tick: THIS run's `propose_pages` plan when it mapped a
    site, else (the client answered the card in words, in a later turn) the plan on this workspace's card now. None when
    neither exists (no site mapped, a plan that cannot be read now, a deployment without discovery)."""
    async def read():
        kernel = kernel_of() if callable(kernel_of) else None
        host = getattr(kernel, '_knowledge', None)
        discovery = None if host is None else getattr(host, 'discovery', None)
        if discovery is None:
            return None
        principal = identity.principal
        own = discovery.recall((principal.client_id, principal.tenant_id, identity.run_id))
        if own is not None or workspace_id is None:
            return own
        from agentogami.hosts.brain_page_choice import card_addresses
        return await card_addresses(kernel, principal, workspace_id)
    return read


def workspace_knowledge(units, identity, workspace_id):
    """An async reader of this workspace's knowledge sources, (index, source id, name, facts), for add_knowledge to list.
    R7b: `facts` is each source's size (kind, characters, chunks, card), which sets the retrieval tier.

    A plain scoped read on the host's own units, under the run's principal; the workspace is the host-bound one.
    `pins` (the names or ids a batch pins) adds each such source's content hash and pinned size to its facts
    (`knowledge_scope.pin_facts`), read only for those."""
    async def read(pins=()):
        from agentogami.contracts import TenantScope
        from agentogami.hosts.knowledge_scope import pin_facts, workspace_source_facts
        from agentogami.kernel.policy import scope_of
        principal = identity.principal
        scope = TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id)
        async with units(scope_of(principal)) as uow:
            connection = await uow.session.connection()
            rows = await workspace_source_facts(connection, scope, workspace_id)
            measured = await pin_facts(connection, scope, workspace_id, pins) if pins else {}
        return tuple((index, source_id, name, {**facts, **measured.get(source_id, {})}) for index, source_id, name, facts in rows)
    return read


def _folder_reader(units, kernel_of, identity, workspace_id):
    """Load_agent's reader of the agent folder (hosts/agent_folder_read.py), told which files the folder format names."""
    from brain.agent_folder import is_folder_file
    from agentogami.hosts.agent_folder_read import work_folder
    return work_folder(units, kernel_of, identity, workspace_id, wanted=is_folder_file)


@dataclass(frozen=True)
class _DesignerServices(_NoteServices):
    kernel: object = None    # a late lookup (callable) of the open kernel, for the client's knowledge selections
    products: object = None  # the workspaces' ProductServices, for the improvement host
    sample_world: bool = True       # 05.25: offer the host-made sample world fixture to the designer
    named_queries_of: object = None  # test seam: (identity, authority, workspace_id) -> the bound named-query object
    improvement_of: object = None   # test seam: (identity, authority, workspace_id) -> the bound improvement object
    trial_of: object = None         # test seam (RF-18b lost-response fixture): (identity, authority, target) -> try_draft's host
    work_folder_of: object = None   # test seam (lost-response fixture): (identity, workspace_id) -> load_agent's folder reader

    def _named_queries(self, identity, authority, workspace_id):
        """D6: the named-query stager bound to this run's owner and workspace; None where there is no open kernel."""
        if self.named_queries_of is not None:
            return self.named_queries_of(identity, authority, workspace_id)
        kernel = self.kernel() if callable(self.kernel) else None
        if kernel is None or self.products is None:
            return None
        from types import SimpleNamespace
        from agentogami.hosts.brain_named_queries import NamedQueryHost
        from agentogami.hosts.credentials import CredentialService
        credentials = CredentialService(SimpleNamespace(host=kernel.host, client=kernel.client, clock=kernel.clock), authority)
        return _BoundNamedQueries(NamedQueryHost(kernel, self.products, credentials, root_run_id=identity.root_run_id),
                                  identity.principal, workspace_id)

    def _improvement(self, identity, authority, workspace_id):
        """The 04.99 improvement host bound to this run's owner and workspace; None where there is no open kernel."""
        if self.improvement_of is not None:
            return self.improvement_of(identity, authority, workspace_id)
        kernel = self.kernel() if callable(self.kernel) else None
        if kernel is None or self.products is None:
            return None
        from agentogami.hosts.brain_improvement import ImprovementHost
        return _BoundImprovement(ImprovementHost(kernel, self.products, authority), identity.principal, workspace_id)

    def _mcp(self, identity, authority):
        """Item C: an async (server name, its module in the workspace's draft, the tools named as reads, those named public, the client's answers on
        the others, what the
        draft says was read uncut) -> the listing and classification of that MCP server's tools, with the run's owner's stored key,
        through the guard of our platform. None where there is no open kernel."""
        kernel = self.kernel() if callable(self.kernel) else None
        if kernel is None:
            return None
        from types import SimpleNamespace
        from agentogami.hosts import client_mcp
        from agentogami.hosts.credentials import CredentialService
        credentials = CredentialService(SimpleNamespace(host=kernel.host, client=kernel.client, clock=kernel.clock), authority)

        async def discover(name, *, module, reads=(), public=(), runs=None, read_whole=None):
            from agentogami.capabilities.web.outbound import OTHER_CONNECTOR, client_data_read
            if client_data_read(identity.root_run_id):
                # RF-18 review round 2: listing a server the brain named sends a request: not in a run that read client data
                return {'ok': False, 'error': OTHER_CONNECTOR}
            principal = identity.principal
            return await client_mcp.discover(kernel.client.root, principal, name,
                secrets=client_mcp._Custody(credentials, authority, client_mcp._owner_of(principal)),
                guard=client_mcp.platform_guard(), module=module, reads=reads, public=public, runs=runs,
                read_whole=read_whole)
        return discover

    def bind_host(self, units, *, authority, fence, clock, recovered_fence=None):
        current = super().bind_host(units, authority=authority, fence=fence, recovered_fence=recovered_fence, clock=clock)

        async def bind(identity):
            bound = await bind_client_deps(current, identity)
            target = bound.destination
            if not isinstance(target, BrainDesignerDestination):
                defaults, validate, base_model = designer_hooks(target.bound)
                target = BrainDesignerDestination(target.bound, defaults=defaults, validate=validate, base_model=base_model,
                    **designer_parts())
            if target.workspace_id is None:
                raise WorkspaceError('designer destination is not bound to a workspace')
            await _follow_removals(units, target, identity)
            return _BoundDesigner(target, identity.run_id, identity.generation, bound.check,
                run_selections(self.kernel, identity, units), self._improvement(identity, authority, target.workspace_id),
                self._named_queries(identity, authority, target.workspace_id),
                sample_world(identity, target.workspace_id, units=units, products=self.products, kernel_of=self.kernel)
                if self.sample_world else None,
                knowledge=workspace_knowledge(units, identity, target.workspace_id),
                mcp=self._mcp(identity, authority), principal=identity.principal,
                proposed=run_proposed_pages(self.kernel, identity, target.workspace_id), client_texts=client_texts(units, identity),
                client_said=typed_messages(units, identity, target),
                catch_up=_catch_up(units, identity, target),
                trial=self._trial(identity, authority, target),
                cases=self._cases(identity, target),
                work_folder=(_folder_reader(units, self.kernel, identity, target.workspace_id) if self.work_folder_of is None
                             else self.work_folder_of(identity, target.workspace_id)),
                exam=self._exam(identity, target),
                tool_tests=self._tool_tests(identity))
        return _ClientDepsBinding(self.bind, _bind_async=bind)

    def _tool_tests(self, identity):
        """Load_agent's runner of a folder tool's own tests (hosts/folder_tests.py), bound to this run's person; None where
        there is no open kernel (load_agent then names the test_scaffold call, as before). Bound whatever the prompt: only p14
        offers load_agent."""
        kernel = self.kernel() if callable(self.kernel) else None
        if kernel is None:
            return None
        from agentogami.hosts.folder_tests import FolderToolTests
        return FolderToolTests(identity).run

    def _exam(self, identity, target):
        """Run_exam's host (hosts/brain_exam.py), bound to this run's person and the conversation's own workspace; None where
        there is no open kernel (the tool then refuses). Bound whatever the prompt: only p14 offers the tool."""
        kernel = self.kernel() if callable(self.kernel) else None
        if kernel is None or self.products is None:
            return None
        from agentogami.hosts.brain_exam import ExamRunner
        sample = sample_world(identity, target.workspace_id, units=kernel.host.units, products=self.products, kernel_of=self.kernel)
        return ExamRunner(kernel, self.products, identity, target.workspace_id, sample).run

    def _cases(self, identity, target):
        """prompt p13 only: async () -> the current set's (case id, question), from the workspace's own records; None
        elsewhere (and where there is no open kernel), so p12 refuses a test named without its case as before."""
        from brain import tool_text
        kernel = self.kernel() if callable(self.kernel) else None
        if not tool_text.at_p13() or kernel is None:
            return None
        from agentogami.hosts.brain_home import current_case_refs
        from agentogami.hosts.build_approval import returned_builds

        async def cases():
            builds = await asyncio.to_thread(returned_builds, self.products, identity.principal, target.workspace_id)
            return await current_case_refs(kernel, identity.principal, target.workspace_id, builds)
        return cases

    def _trial(self, identity, authority, target):
        """RF-18b: `try_draft`'s host (`run`, `find`), bound to this run's person and the conversation's own workspace; None where
        there is no open kernel (the tool then refuses). Bound whatever the prompt version (review round 2, M-c): only p12 offers
        the tool, and at p11 nothing calls it; its lookup reads only."""
        if self.trial_of is not None:
            return self.trial_of(identity, authority, target)
        kernel = self.kernel() if callable(self.kernel) else None
        if kernel is None or self.products is None:
            return None
        from agentogami.hosts.draft_trial import DraftTrials
        from brain.designer_destination import read_draft
        return DraftTrials(kernel, self.products, authority, identity, target.workspace_id, target.store, read_draft=read_draft,
                           busy=WorkspaceError)


async def _follow_removals(units, target, identity):
    """Final end-to-end test (2026-12-11): a draft that still reads a source the client removed in Studio (removed before the draft
    followed removals, or its follow-up failed) is put right before any designer call reads or changes it
    (`knowledge_removal.follow_removals`), so the next build simply does not include it. A failure here stops no call."""
    from agentogami.hosts.knowledge_removal import follow_removals
    try:
        await follow_removals(units, target.store, identity.principal, target.workspace_id)
    except Exception:  # noqa: BLE001 - the call goes on with the draft as it is; the next call tries again
        logging.getLogger(__name__).warning('workspace %s: the draft could not follow a removal yet', target.workspace_id,
                                            exc_info=True)


def _catch_up(units, identity, target):
    """Prompt p12 only: the first change after a reset names the
    record stamp it read (hosts/brain_resume.catch_up_check, the same check as update_project's); None at p11."""
    from brain import tool_text
    if tool_text.PROMPT not in tool_text.P12_SURFACE:
        return None
    from agentogami.hosts.brain_resume import catch_up_check
    return catch_up_check(units, identity, lambda: target.bound, target.workspace_id)


def designer_client_deps(source, kernel=None, products=None, improvement_of=None, named_queries_of=None, trial_of=None,
                         work_folder_of=None):
    """Wrap the existing host-bound destination; the host supplies its own authority, a model never does."""
    def refuse(identity):
        raise WorkspaceError('the designer draft requires a trusted current Work run')
    return _DesignerServices(refuse, source=source, kernel=kernel, products=products, improvement_of=improvement_of,
                             named_queries_of=named_queries_of, trial_of=trial_of, work_folder_of=work_folder_of)
