"""05.37 production binding of the designer flow to the open kernel (read side only).

`designer_flow_for` builds the host's `QualityEvaluation` for reads (the committed build, the stored report card and
the approval ledger need no fence, so the admission-only collaborators stay `None`), and `KernelLearnFacts` reads what
the Learn step produced from engine records: the purpose confirmation (hosts/purpose_confirmation, exact bytes) and the
knowledge ingest results (hosts/blueprint's validity rules, 05.26). Nothing here is claimed by the brain.

Mounting: `designer_cards_router(kernel, products, authenticator)` returns the one router (`/api/workspaces/{id}/designer/*`)
that `hosts/api.create_app` includes beside the purpose and blueprint routers.
"""
import asyncio
import logging
from dataclasses import replace
from types import SimpleNamespace

from agentogami.capabilities.knowledge.store import KnowledgeStore
from agentogami.contracts import TenantScope
from agentogami.hosts.blueprint import _knowledge, card_holds
from agentogami.hosts.brain_knowledge_cards import DEFAULT_INDEX, LEGACY_INDEX
from brain.designer_destination import read_draft
from brain.phases import DesignFact, SourceFact
from brain.ext.workspace import WorkspaceError
from agentogami.hosts.agent_copy_origins import knowledge_origins
from agentogami.hosts.brain_designer import DesignerFlow, EvidenceRow, LearnFacts, PhaseInputs, designer_router
from agentogami.hosts.buildspec_validation import read_buildspec_validation
from agentogami.hosts.committed_build import card_purpose, read_committed_build
from agentogami.hosts.product import principal_binding
from agentogami.hosts.purpose_confirmation import PurposeConfirmation
from agentogami.hosts.quality_evaluation import QualityEvaluation
from agentogami.kernel.runtime.workspace_reads import associated_workspace_runs
from agentogami.kernel.policy import scope_of

_log = logging.getLogger(__name__)
BRAIN_INDEX = DEFAULT_INDEX   # The packaged brain's knowledge index, one name (hosts/brain_knowledge_cards)


async def not_typed(kernel, store, principal, wid, entries) -> frozenset[str]:
    """The quotes of `entries` given as the client's words that the client never typed (`quality_client_requests.own_words`): the
    recorded needs and the brief of a "Start building" card are the Brain's text, so a quote from them is shown as not exact."""
    from agentogami.hosts.quality_client_requests import own_words, platform_marks
    from brain.designer_ops import said_by_client_themselves
    quotes = {entry.evidence for entry in entries if entry.kind == 'client_words' and not entry.not_exact}
    if not quotes:
        return frozenset()
    try:
        typed = await own_words(kernel.host.units, principal, wid, await asyncio.to_thread(platform_marks, store, wid))
    except Exception:   # a label: words that cannot be checked are not said to be the client's
        _log.warning("the client's own messages could not be read", exc_info=True)
        return frozenset(quotes)
    return frozenset(quote for quote in quotes if not said_by_client_themselves(quote, *typed))


class KernelLearnFacts:
    def __init__(self, kernel, products, authority, *, index=BRAIN_INDEX):
        self.kernel, self.products, self.authority, self.index = kernel, products, authority, index

    @property
    def indexes(self):
        """review: the index new documents go into, then the legacy one a workspace read into before the switch."""
        return (self.index,) if self.index == LEGACY_INDEX else (self.index, LEGACY_INDEX)

    async def learn(self, actor, wid) -> LearnFacts:
        purpose = await PurposeConfirmation(self.kernel, self.products, self.authority).read(actor, wid)
        pages, sources = await self._ingested(actor, wid)
        return LearnFacts(purpose=purpose.understanding, purpose_confirmed=purpose.confirmed,
            pages_read=pages, sources=sources)

    async def _ingested(self, actor, wid):
        """Pages really read: only when the knowledge tile's own validity rules say the ingest is complete. The current index is
        asked first, then the legacy one (review: a workspace that read its documents before the switch has them there); a
        source of the legacy index is named with its index so the brain and the client can tell where it is."""
        for index in self.indexes:
            tile = await _knowledge(self.kernel, actor, wid, SimpleNamespace(knowledge_indexes=(index,)))
            if tile.state != 'verified':
                continue
            async with self.kernel.host.units(scope_of(actor)) as uow:
                # A copied workspace's ingest jobs name the copy's job run (agent_copy_origins), found by the same exact rule.
                run_ids = await knowledge_origins(uow.session, actor.client_id, actor.tenant_id, actor.subject_id, wid,
                                                  tuple(run.run_id for run, _ in await associated_workspace_runs(uow, actor, wid)))
            rows = await KnowledgeStore(self.kernel.host.engine).blueprint_jobs(
                scope=TenantScope(client_id=actor.client_id, tenant_id=actor.tenant_id),
                owner_subject_id=actor.subject_id, run_ids=run_ids, index_names=(index,))
            newest = rows[0] if rows else None
            if newest is None:
                continue
            found = tuple((newest['selection'] or {}).get('sources') or ())
            return int(newest['pages_read']), (found if index == self.index else tuple(f'{index}: {item}' for item in found))
        return 0, ()

    async def evidence(self, actor, wid):
        """The evidence log: every setting the designer derived, with where it came from (the review card)."""
        draft = await asyncio.to_thread(self._draft, actor, wid)
        if draft is None:
            return []
        store = await asyncio.to_thread(self.products.owned, actor, wid)
        inexact = await not_typed(self.kernel, store, actor, wid, draft.evidence)
        return [EvidenceRow(setting=e.setting, value=e.value, kind=e.kind, evidence=e.evidence, not_exact=e.not_exact or e.evidence in inexact)
                for e in draft.evidence]

    async def lessons(self, actor, wid):
        """How many times the designer has written lessons-learned.md (receipts in the workspace ledger)."""
        def count():
            store = self.products.owned(actor, wid)
            with store.writer(wid):
                return sum(1 for e in store._events(wid) if e.get('type') == 'brain_note_written'
                           and (e.get('payload') or {}).get('path') == 'lessons-learned.md')
        return await asyncio.to_thread(count)

    async def test_due(self, actor, wid):
        """Whether the platform will start the self-test the committed build's card promised, and nothing has refused it so far."""
        from agentogami.hosts.promised_test import outlook
        reason, due = await outlook(self.kernel, actor, wid)
        return due and reason is None

    async def reaches(self, actor, wid):
        """What the committed build can reach (`build_checks.reached`)."""
        from agentogami.hosts.build_checks import reached

        def read():
            store, root = self.products.owned(actor, wid), self.kernel.client.root
            with store.writer(wid):
                self.products.owned(actor, wid)
                return reached(read_committed_build(store, wid, actor, store.status(wid), client_root=root)[2], root)
        return await asyncio.to_thread(read)

    def _draft(self, actor, wid):
        store = self.products.owned(actor, wid)
        with store.writer(wid):
            self.products.owned(actor, wid)
            return read_draft(store, wid)

    # the phase machine's records ---------------------------------------------------------------------------
    async def inputs(self, actor, wid, build) -> PhaseInputs:
        purpose = await PurposeConfirmation(self.kernel, self.products, self.authority).read(actor, wid)
        records = await asyncio.to_thread(self._records, actor, wid, build)
        # The client's approval of the build card confirms the purpose line it showed; it confirms
        # the CURRENT purpose only while that line is unchanged (a real change of S1 asks again, on the next build card).
        built_purpose = records.pop('build_purpose_ref', None)
        on_the_card = built_purpose is not None and built_purpose == purpose.subject_ref
        confirmed = purpose.confirmed or on_the_card
        if on_the_card and records['design'] is not None:
            # The card showed the approved design with this very purpose, so the design is made for it, and so is what is edited in it
            # since (Go live stays closed for that until it is built). The draft itself remembers only the purpose at its last
            # `set_purpose`: an edit left it with an earlier one for good, and no build could go live.
            records['design'] = replace(records['design'], purpose_at=purpose.subject_ref)
        return PhaseInputs(purpose_ref=purpose.subject_ref, purpose_confirmed=confirmed,
            named=await self._named(actor, wid), **records)

    def _records(self, actor, wid, build):
        """The design artifact with the purpose that was confirmed when it was made (event order), and the build's design."""
        store = self.products.owned(actor, wid)
        with store.writer(wid):
            self.products.owned(actor, wid)
            events = store._events(wid)
            history = confirmed_purposes(store, wid, actor, events)
            design, typed = None, read_draft(store, wid)
            if typed is not None:
                # The designer's validated draft is the design once the purpose has been set on it; it records the purpose
                # it was made for. A draft with no purpose yet is not a design (nothing to be current against).
                if typed.purpose_at is not None:
                    design = DesignFact('typed', 'sha256:' + typed.spec_hash, typed.purpose_at, None)
            else:
                try:
                    check = read_buildspec_validation(self.kernel, store, wid)
                except (WorkspaceError, OSError, ValueError):
                    check = None   # no proposal yet (or an unreadable one: never a design)
                if check is not None and check.report.ok:
                    at = _index_of(events, lambda e: e.get('type') == 'spec_proposed'
                        and (e.get('payload') or {}).get('hash') == check.source_hash)
                    design = DesignFact('proposal', check.source_hash, purpose_before(history, at), None)
            built = {'build_design_hash': None}
            if build is not None:
                try:
                    _, ref, manifest = read_committed_build(store, wid, actor, store.status(wid),
                        client_root=self.kernel.client.root)
                except (WorkspaceError, OSError, ValueError, KeyError, TypeError):
                    return {'design': design, **built}   # a stale pointer proves no build: the flow will not call it built
                # Both paths record what they were built from as the manifest's source hash: the BuildSpec text's hash, or
                # 'sha256:' + the typed draft's spec hash. Review MEDIUM-3: the build's purpose line counts as the
                # client's confirmation only when the client approved that exact spec (the owner's own build card or the
                # exact-spec card): never a session-grant build or another person's decision.
                from agentogami.hosts.spec_approval import version_approval
                approved = version_approval(store, wid, actor, ref).approved
                built = {'build_design_hash': manifest.get('source_hash'),
                         'build_purpose_ref': card_purpose(store, wid, store.status(wid), manifest) if approved else None}
            return {'design': design, **built}

    async def _named(self, actor, wid):
        """The sources the client named, with the engine's verdict: knowledge ingested, connections tested."""
        found = []
        verified = False
        for index in self.indexes:
            verified = verified or (await _knowledge(self.kernel, actor, wid, SimpleNamespace(knowledge_indexes=(index,)))).state == 'verified'
        pages, _ = await self._ingested(actor, wid)
        if pages or verified:
            found.append(SourceFact('Website and documents', 'knowledge', 'resolved' if verified else 'pending'))
        found.extend(await self._connections(actor, wid))
        return tuple(found)

    async def _connections(self, actor, wid):
        """One source per credential request the designer opened; resolved only by a current passed test (05.26)."""
        credentials = getattr(getattr(self.kernel, '_brain_services', None), 'credentials', None)
        if credentials is None:
            return []
        from agentogami.hosts.workspace_transcripts import connection_needs
        needs = await connection_needs(self.kernel, self.products, actor, wid)
        if not needs:
            return []
        # P66: the deployment's shop connector tests its key pair with ONE probe that pins and reads both credentials
        # (hosts/woocommerce.py:WooCommerceProbe), so the key card has the test and the secret card has none of its own.
        from agentogami.hosts.woocommerce_wiring import shop_credential_refs
        shop = shop_credential_refs(getattr(self.kernel, 'client', None), actor)
        asked = {*needs, *(() if shop is None or shop[1] not in needs else (shop[0],))}
        try:
            metadata = {row['ref']: row for row in await credentials.current_tests(actor, asked)}
        except Exception:
            metadata = {}

        def stored(ref, need):
            return card_holds(need, metadata.get(ref))   # A card with no address takes the one the client typed
        # A key card the draft no longer uses is withdrawn (hosts/withdrawn_cards.py): no phase counts it, whatever its key
        use = await needs_use(self.kernel, self.products, actor, wid, needs)
        found = []
        for ref, need in sorted(needs.items()):
            if ref in use.withdrawn:
                found.append(SourceFact(ref, 'connection', 'withdrawn', service=need.get('service')))
                continue
            current = metadata.get(ref)
            ok = stored(ref, need) and current['current_success']
            if not ok and shop is not None and ref == shop[1] and stored(ref, need):
                ok = shop[0] in metadata and metadata[shop[0]]['kind'] == 'http' and metadata[shop[0]]['current_success']
            # a stored key whose test answered probe_unsupported has no test to wait for: only the client's skip ends it
            untestable = (not ok and stored(ref, need) and current['last_test'] == 'probe_unsupported'
                          and current['kind'] != 'ssh'                       # an ssh route is tested through its database
                          and not (shop is not None and ref == shop[1]))   # the shop's secret waits for its key, not for a skip
            # P82: the shop's pair whose test ENDED badly (a refused or failed answer, whatever the cause: a changed card, a
            # wrong key, a shop that did not answer) is offered the client's skip like an untestable key, so the first failure
            # never leaves Learn open for good. The pair has one test, recorded on the key, so both refs follow it.
            if (not ok and not untestable and shop is not None and ref in shop and stored(ref, need)
                    and metadata.get(shop[0], {}).get('kind') == 'http'
                    and metadata[shop[0]].get('last_test') not in (None, 'ok', 'testing')):
                untestable = True
            # round 13: the stored test's own answer, so a test that ended badly is worded as one (phases.source_test_failed). The shop's pair
            # has one test, recorded on the key, so the secret reads the key's answer.
            record = (metadata.get(shop[0]) if shop is not None and ref == shop[1] and metadata.get(shop[0], {}).get('kind') == 'http'
                      else None) or current
            last_test = None if ok or not stored(ref, need) or record is None else record.get('last_test')
            # A card no part of the draft uses stays open for the client, and holds no phase back
            found.append(SourceFact(ref, 'connection', 'resolved' if ok else 'pending', untestable=bool(untestable),
                                    last_test=last_test, removable=not ok and ref in use.in_draft, service=need.get('service'),
                                    in_use=ref not in use.unused, stored=bool(not ok and stored(ref, need))))
        return found


def staged_connector_refs(store, workspace_id) -> dict[str, tuple[str, ...]]:
    """{module: refs} of the connectors this workspace staged (`design/connector-drafts.json`, W7a). Blocking; an unreadable
    file names none (so nothing is withdrawn)."""
    import json
    from brain.connector_drafts import CONNECTOR_PATH
    from brain.ext.workspace import _MAX_FILE
    try:
        path = store._proposal_path(workspace_id, CONNECTOR_PATH)
        if not path.is_file() or path.stat().st_size > _MAX_FILE:
            return {}
        drafts = json.loads(path.read_text(encoding='utf-8')).get('drafts') or {}
    except (OSError, ValueError, AttributeError):
        return {}
    found = {}
    for item in drafts.values() if isinstance(drafts, dict) else ():
        staged = item.get('staged') if isinstance(item, dict) else None
        module = staged.get('module') if isinstance(staged, dict) else None
        refs = staged.get('refs') if isinstance(staged, dict) else None
        if isinstance(module, str) and isinstance(refs, list) and all(isinstance(ref, str) for ref in refs):
            found[module] = tuple(refs)
    return found


def draft_module_refs(client_root, modules) -> dict[str, tuple[str, ...]]:
    """{module: the credential refs it can use} for each module of `modules` whose generated source under `client_root` this
    host reads with the module kind's own reader (a custom tool's declared `secret_refs`, a connector recipe's refs, a kept query's
    database login, an MCP server's key), as `golive_credentials.needs_of` reads them for Go live. A module it cannot read (another
    kind, a missing or changed file, a kept query over an SSH route) is left out, so it proves nothing. Blocking."""
    from agentogami import custom_tools
    from agentogami.adapters.http.recipe import hosts_of, read_declaration as read_recipe
    from agentogami.adapters.sql.kept import _source_read
    from agentogami.client_mcp import read_declaration as read_mcp, ref_of as mcp_ref
    from agentogami.hosts.golive_credentials import CONNECTOR_PREFIX, KEPT_PREFIX, MCP_PREFIX, TOOL_PREFIX
    from agentogami.kernel.compose.kept_queries import _module_text

    def kept(module, source):
        binding, _ = _source_read(module, source).fn._agentogami_kept_query
        if binding.ssh is not None:
            raise ValueError('an SSH route is not read here')
        return (binding.credential.secret,)
    readers = ((TOOL_PREFIX, lambda module, source: custom_tools.refs_of(custom_tools.read_declaration(module, source))),
               (CONNECTOR_PREFIX, lambda module, source: tuple(hosts_of(read_recipe(module, source)))),
               (KEPT_PREFIX, kept), (MCP_PREFIX, lambda module, source: tuple(
                   ref for ref in (mcp_ref(read_mcp(module, source)),) if ref is not None)))
    found = {}
    for module in modules:
        reader = next((read for prefix, read in readers if isinstance(module, str) and module.startswith(prefix)), None)
        if reader is None or client_root is None:
            continue
        try:
            found[module] = tuple(reader(module, _module_text(client_root, module)))
        except (ValueError, TypeError, KeyError, AttributeError, OSError, SyntaxError, RecursionError):
            continue
    return found


def read_card_use(store, workspace_id, needs, *, keep=(), client_root=None):
    """`withdrawn_cards.card_use` from the workspace's own files. Blocking. An unreadable draft withdraws nothing. with
    `client_root`, the refs each module of the draft can use (`draft_module_refs`), so a card no part of the draft uses is named."""
    from agentogami.hosts.withdrawn_cards import CardUse, card_use
    with store.writer(workspace_id):
        try:
            draft = read_draft(store, workspace_id)
        except (WorkspaceError, OSError, ValueError):
            return CardUse()
        modules = (((draft.spec if draft is not None and isinstance(draft.spec, dict) else {}).get('tools') or {}).get('modules')
                   or ())
        return card_use(draft, staged_connector_refs(store, workspace_id), needs, keep=keep,
                        module_refs=None if client_root is None else draft_module_refs(client_root, modules))


async def needs_use(kernel, products, actor, workspace_id, needs):
    """`read_card_use` for every reader of the key cards (the Review card's sources, the blueprint tile, the chat transcript),
    so all three agree; the deployment's shop keys are kept."""
    from agentogami.hosts.withdrawn_cards import CardUse
    from agentogami.hosts.woocommerce_wiring import shop_credential_refs
    if not needs or products is None:   # no workspace files to read: no draft, so nothing is withdrawn
        return CardUse()
    keep = shop_credential_refs(getattr(kernel, 'client', None), actor) or ()
    root = getattr(getattr(kernel, 'client', None), 'root', None)
    return await asyncio.to_thread(lambda: read_card_use(products.owned(actor, workspace_id), workspace_id, needs, keep=keep,
                                                         client_root=root))


def _index_of(events, match):
    """Position of the LAST event matching, or None. The workspace event log is append-only JSONL, so position is order."""
    found = None
    for position, event in enumerate(events):
        if match(event):
            found = position
    return found


def confirmed_purposes(store, wid, actor, events):
    """[(position, purpose ref)] of the current owner's completed purpose confirmations, in order.

    Read like hosts/purpose_confirmation._proof: the event, its finished request-ledger entry and the owner binding must
    agree, so a forged or unfinished record is not a confirmation.
    """
    history = []
    for position, event in enumerate(events):
        if event.get('subject') != 'needs' or event.get('type') != 'user_confirmed':
            continue
        payload = event.get('payload') or {}
        kept = store.recall_result(wid, payload.get('request_id', ''))
        ref = payload.get('subject_ref')
        if (kept and kept.get('_pending') is False and kept.get('subject') == 'needs' and kept.get('decision') == 'confirm'
                and kept.get('event_id') == event.get('event_id')
                and kept.get('_purpose') == {'owner': principal_binding(actor), 'subject_ref': ref}):
            history.append((position, ref))
    return history


def purpose_before(history, position):
    """The purpose the client had confirmed when the event at `position` happened (None: unknown, so never trusted)."""
    if position is None:
        return None
    earlier = [ref for at, ref in history if at < position]
    return earlier[-1] if earlier else None


def designer_flow_for(kernel, products, authenticator, golive=None) -> DesignerFlow:
    if golive is None:   # The designer's status line reads the same live fact as the review card (this server's spool)
        from agentogami.hosts.golive import golive_for
        golive = golive_for(kernel, products, authenticator)
    evaluation = QualityEvaluation(units=kernel.host.units, fence=None, recovered_fence=None, authority=authenticator,
        products=products, clock=kernel.clock, snapshot=kernel.composer._snapshot, client_root=kernel.client.root)
    return DesignerFlow(evaluation, units=kernel.host.units, facts=KernelLearnFacts(kernel, products, authenticator),
        golive=golive)


def export_gate_for(kernel, products, authenticator):
    """The designer's export gate on a deployment that self-tests its builds (the quality capability's evaluation host),
    else None: a deployment without self-tests has no gate for its export to follow."""
    if getattr(kernel, '_quality_evaluation', None) is None or getattr(kernel, 'composer', None) is None:
        return None
    return designer_flow_for(kernel, products, authenticator).export_gate


def designer_cards_router(kernel, products, authenticator):
    """The designer's owner-only routes: the spec review (05.37) and the page-choice card's reads (05.38, 05.59), one include."""
    from fastapi import APIRouter
    from agentogami.hosts.brain_knowledge_cards import knowledge_cards_router
    from agentogami.hosts.golive import golive_for, golive_router
    router = APIRouter()
    golive = golive_for(kernel, products, authenticator)     # None-spool when this server does not serve agents
    flow = designer_flow_for(kernel, products, authenticator, golive)
    router.include_router(designer_router(flow, authenticator))
    router.include_router(golive_router(golive, authenticator))
    from agentogami.hosts.agent_next import NextReads, agent_next_router   # One read of where the agent stands
    router.include_router(agent_next_router(NextReads(flow, golive=golive, kernel=kernel), authenticator))
    # Docker feature step 7: "Run it yourself" reads the same spool and the operator's downloads folder; without either
    # variable the routes answer `configured: false` and Studio shows nothing.
    from agentogami.hosts.appliance_download import downloads_for, downloads_router
    router.include_router(downloads_router(downloads_for(golive, gate=export_gate_for(kernel, products, authenticator)),
                                           authenticator))
    router.include_router(knowledge_cards_router(kernel, products, authenticator))
    from agentogami.hosts.autopilot import autopilot_router   # RF-21: Studio's read of the autopilot window
    router.include_router(autopilot_router(kernel, products, authenticator))
    from agentogami.hosts.brain_improvement import ImprovementHost, improvement_router
    held = []

    def host():   # built on first use: the routes cost nothing to a deployment that never improves an agent
        if not held:
            held.append(ImprovementHost(kernel, products, authenticator))
        return held[0]
    router.include_router(improvement_router(host, products, authenticator))
    from agentogami.hosts.brain_sample_world import sample_world_router
    router.include_router(sample_world_router(products, authenticator))
    return router


__all__ = ['KernelLearnFacts', 'designer_flow_for', 'designer_cards_router', 'export_gate_for', 'confirmed_purposes', 'needs_use', 'purpose_before', 'draft_module_refs']
