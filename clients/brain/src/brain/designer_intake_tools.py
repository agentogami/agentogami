"""05.38 the designer's intake and connector tools (): get_page_selection, suggest_pages (05.59), propose_connector,
propose_domain_tool.

* `get_page_selection` (READ): the selection the CLIENT issued for this run (their ticked pages or uploaded document). The
  designer learns the selection id and the exact sources only here; ingest_pages / ingest_document accept nothing else.
* `suggest_pages` (READ, 05.59): the pages of this run's plan the brain would read. The client's page-choice card pre-ticks them;
  it records nothing, reads nothing and never makes a selection.
* `propose_connector` (WRITE_IDEMPOTENT): a connector for the client's web API from an OpenAPI document or a curl line (04.09;
  W7a, (1), (2)): the host stages its reads as a connector module, switched on with `set_tool`.
* `propose_domain_tool` (WRITE_IDEMPOTENT): a custom tool's code, tests and manifest scaffolded into the workspace after the
  platform's static checks (05.20). When `test_scaffold` passes, the engine registers it with no client card, `set_tool`
  switches it on, and the delivered agent runs it in its own process (W7b).
"""
from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict
from functools import partial

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from agentogami.api import NEVER, EffectClass, NativeToolLostResponseFixture, ToolOutcome, ToolSpec, tool
from brain import tool_text
from brain.connector_drafts import CatalogConnectorArgs, ConnectorArgs
from brain.facts import CONNECTIONS_CLOSED, CUSTOM_TOOLS_CLOSED, connections_closed, custom_tools_closed
from brain.proposal import PROPOSAL_REPLAY_WINDOW_S
from brain.tool_text import UPLOAD_PLACE
from brain.ext.workspace import WorkspaceError


class _NoArgs(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)


def _facet(ctx, name):
    from brain.bound_services import _BoundBrain
    from brain.designer_destination import _BoundDesigner
    bound = ctx.deps.designer if isinstance(ctx.deps, _BoundBrain) else ctx.deps
    if not isinstance(bound, _BoundDesigner):
        raise WorkspaceError(f'{name} requires the authenticated host binding')
    return bound


# get_page_selection ----------------------------------------------------------------------------------------------
# Owner bug 2026-11-02: a question-card answer ("Documents I'll upload") was read as the card's hand-off, the empty result said
# "call this once more", and the turn ended failed after two reads. Empty is a calm success (Hermes returns "no matches" as a
# result with advice, never as an error: hermes-agent@0a374d16 tools/session_search_tool.py "No matching sessions found",
# tools/terminal_tool_result.py "No matches found (not an error)"). One more call stays allowed only after the hand-off: Studio
# starts that run before it posts the selection (ui/src/components/KnowledgeCard.tsx addDocument), so it may still be arriving.
NOTHING_CHOSEN = ('Nothing is chosen for this run: no pages ticked and no document uploaded. This is not an error. If the '
                  "client's message was a hand-off (they chose a page or pages on the card, uploaded documents or confirmed "
                  'removing a source), their choice may still be arriving: call this once more. Otherwise do not call it again. '
                  'Tell the client in plain words how to choose: the page-choice card comes when you map their site; for '
                  f'documents, {UPLOAD_PLACE}. Then end your turn.')
# Review of bfb7a484: the note above always allowed one more call. The second empty read of the same run is final, and fits
# both doors (the card's hand-off and a client who never used a card).
NOTHING_ARRIVED = ('Nothing arrived for this run. Do not call this again this turn. Tell the client their files or pages did not '
                   "come through, and how to add them: pages with the button on the page-choice card; for documents, "
                   f'{UPLOAD_PLACE}. Then end your turn.')
# Review of 7e638c71: once this run's selection came back, the ingest claims it and a later read is empty; that is not "nothing".
# Review round 3: a selection that arrives after the first answer is returned on the next read, never refused; this note is
# only for a read that finds nothing new.
ALREADY_RETURNED = 'The selection was already returned above in this run; use it, do not ask the client to upload again.'


class _Reads:
    """One run's reads of its selection: each call's answer by call id (a replay gets it back unchanged), the selection ids
    already returned, the empty reads so far, and the lock that makes two calls of one response read one after the other
    (review round 4: two parallel first reads both waited and both returned the same selections)."""
    __slots__ = ('answers', 'returned', 'empty', 'lock')

    def __init__(self):
        self.answers: dict[str, tuple[list, str]] = {}
        self.returned: set[str] = set()
        self.empty = 0
        self.lock = asyncio.Lock()


_RUNS: OrderedDict[str, _Reads] = OrderedDict()   # run id -> its reads; in this process only, like guards._TURNS
# NET-NEW (docs/REFERENCE-PARAMETERS.md), with the same reason as brain/guards.py _KEEP_TURNS: the per-run memory lives in this
# process and keeps the most recent 256 runs, so it stays bounded; a run it forgets only gets one more read, never a write.
_KEEP_RUNS = 256


def _reads(run_id: str) -> _Reads:
    """This run's reads, most recent last. A lost process starts again with nothing remembered, which only allows one more
    read, never a write."""
    reads = _RUNS.pop(run_id, None) or _Reads()
    _RUNS[run_id] = reads
    while len(_RUNS) > _KEEP_RUNS:
        _RUNS.popitem(last=False)
    return reads


def _call_id(action) -> str | None:
    """The dispatched call's id (`prepared.call_key[1]`): a replay of the same call (a resume, a lost response) has the same
    id, so it is never counted twice. None outside dispatch."""
    try:
        call_id = action.prepared.call_key[1]
    except Exception:
        return None
    return call_id if isinstance(call_id, str) else None


# Review round 3 (the race): Studio starts the run, then posts the selections (up to 8 files, one each), so a first read can see
# only some. The read waits for them to settle: a fresh read every SETTLE_POLL_S until no new selection has come for
# SETTLE_QUIET_S, at most SETTLE_CAP_S in all; the run's first read also waits that long for the first one. All three NET-NEW:
# Studio posts the selections just after the run starts (KnowledgeCard.addDocument: the hand-off, then one POST per file).
SETTLE_POLL_S = 0.25    # NET-NEW: Studio posts the selections just after the run starts; a fresh read four times a second
SETTLE_QUIET_S = 1.5    # NET-NEW: Studio posts the selections just after the run starts; 1.5 s with none new means all are in
SETTLE_CAP_S = 6.0      # NET-NEW: Studio posts the selections just after the run starts; the longest one read waits in all
_clock = time.monotonic     # the tests give a fake clock and sleep; the wait never blocks the loop (asyncio.sleep)
_sleep = asyncio.sleep


async def _settled(read, rows, *, wait_for_first: bool):
    """`rows`, read again until no new selection has come for SETTLE_QUIET_S (at most SETTLE_CAP_S); with none yet, it waits only
    when `wait_for_first`. Returns the last read: every selection that arrived and is still offered."""
    start = changed = _clock()
    seen = {row.get('job_id') for row in rows}
    while True:
        now = _clock()
        if now - start >= SETTLE_CAP_S or (not seen and not wait_for_first) or (seen and now - changed >= SETTLE_QUIET_S):
            return rows
        await _sleep(SETTLE_POLL_S)
        rows = await read()
        ids = {row.get('job_id') for row in rows}
        if ids - seen:
            changed = _clock()
        seen |= ids


def _offered(rows) -> list[dict]:
    """The selections of `rows` the designer can act on, each as get_page_selection returns it."""
    found = []
    for row in rows:
        choice = row.get('selection') or {}
        sources = choice.get('sources') if isinstance(choice.get('sources'), list) else []
        if choice.get('kind') == 'pages':
            found.append({'selection': row['job_id'], 'index': row['index_name'], 'kind': 'pages', 'urls': sources[:200]})
        elif choice.get('kind') == 'document' and sources:
            found.append({'selection': row['job_id'], 'index': row['index_name'], 'kind': 'document', 'artifact_id': sources[0],
                          # P69: the CSV columns the client marked internal; the ingest cuts exactly these, you cannot change them.
                          **({'internal_columns': choice['internal_columns']} if choice.get('internal_columns') else {}),
                          # The host saw this file only in an older index: it still has to be read into this one.
                          **({'moves_to_current_index': True} if row.get('moves_to_current_index') else {}),
                          # P70: the source this upload replaces (the old chunks go, the new ones come, in one step).
                          **({'replaces': {'source': choice.get('replaces_name'), 'source_id': choice['replaces']}}
                             if choice.get('replaces') else {})})
        elif choice.get('kind') == 'remove' and sources:
            # P70: the client chose to delete this source of the agent's knowledge; remove_source takes exactly these two.
            found.append({'selection': row['job_id'], 'index': row['index_name'], 'kind': 'remove', 'source_id': sources[0],
                          'source': choice.get('source_name')})
    return found


# production run_e491d96c: "reading costs money" read as a reason to leave a same-content file alone; a selection is never
# skipped, and an unchanged file costs nothing to read (hosts/knowledge.py `_publish` compares its hash first).
FOUND = ('Use exactly these. Read every selection returned here once. A selection marked moves_to_current_index holds a document '
         'that is in an older index: it is not yet in the current one, so it must be read now even if it is the same file. If the '
         'client\'s message named more documents than were returned here, read once more after ingesting these.')


@tool(ToolSpec(name='get_page_selection', version='1', input_model=_NoArgs, scopes=('tools.read',),
    effect=EffectClass.READ, approval=NEVER, untrusted=True))
async def get_page_selection(action, ctx):
    """The selection the client issued for THIS run: the pages they ticked or the documents they uploaded, one selection per
    file. Call it before ingest_pages / ingest_document (once per selection); use exactly the returned selection ids and
    sources. An answer to your own question card
    is not a choice made here: do not call it for one. Empty is not an error: after the card's hand-off the choice may still
    be arriving (call again once); otherwise there is none, so tell the client how to choose and end your turn."""
    bound = _facet(ctx, 'get_page_selection')
    if bound.selections is None:
        raise WorkspaceError('knowledge selections are unavailable on this host')
    reads = _reads(bound.run_id)
    call = _call_id(action)
    async with reads.lock:      # one read at a time per run: a parallel call gets only what is new
        if call is not None and call in reads.answers:     # a replay (a resume, a lost response) gets its first answer back
            found, note = reads.answers[call]
        else:
            first = not reads.answers and not reads.returned and not reads.empty
            rows = await bound.selections()
            if first or any(item['selection'] not in reads.returned for item in _offered(rows)):
                rows = await _settled(bound.selections, rows, wait_for_first=first)
            found = [item for item in _offered(rows) if item['selection'] not in reads.returned]
            if found:
                reads.returned |= {item['selection'] for item in found}
                note = FOUND
            elif reads.returned:
                note = ALREADY_RETURNED
            else:
                reads.empty += 1
                note = NOTHING_CHOSEN if reads.empty == 1 else NOTHING_ARRIVED
            if call is not None:
                reads.answers[call] = (found, note)
    return ToolOutcome.success(model_result=json.dumps({'selections': found, 'untrusted': True, 'note': note}, ensure_ascii=False))


# suggest_pages ----------------------------------------------------------------------------------------------------
MAX_SUGGESTED = 200   # the most the client's own selection can hold (hosts/knowledge_routes.PageSelection, ingest_pages)


class _SuggestArgs(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    urls: list[Annotated[str, StringConstraints(min_length=1, max_length=2048)]] = Field(min_length=1, max_length=MAX_SUGGESTED)


@tool(ToolSpec(name='suggest_pages', version='1', input_model=_SuggestArgs, scopes=('tools.read',),
    effect=EffectClass.READ, approval=NEVER))
async def suggest_pages(action, ctx):
    """After propose_pages, name the pages of THAT plan you would read (at most 200, addresses exactly as propose_pages gave
    them). The client sees them pre-ticked on their page-choice card and chooses for themselves: this reads nothing, costs
    nothing and makes no selection. An address that is not in this run's plan refuses the whole call: nothing is recorded, and
    you send the list again without it. Then explain the suggestion in a line or two and end your turn."""
    # In a later turn (the client answered the card in words) `proposed` is the plan on the card now, read from the saved
    # conversation; the card re-ticks under this turn's reply, and the client still presses its button. Nothing here selects.
    bound = _facet(ctx, 'suggest_pages')
    plan = None if bound.proposed is None else await bound.proposed()
    if plan is None:
        return ToolOutcome.no_effect_failure(model_result=json.dumps({'ok': False,
            'error': 'The site map is not available here (no site was mapped in this conversation, or its card cannot be read now): '
                     'call propose_pages again, then suggest_pages.'}))
    urls = list(dict.fromkeys(action.prepared.args['urls']))
    outside = [url for url in urls if url not in plan]
    if outside:
        return ToolOutcome.no_effect_failure(model_result=json.dumps({'ok': False,
            'error': f'{len(outside)} of these addresses are not in the plan propose_pages returned. Nothing was recorded.',
            'not_in_the_plan': outside[:5]}, ensure_ascii=False))
    # DECISION-NEEDED: this note tells the brain the client sees the card, but neither this tool nor _KNOWLEDGE_P10 knows whether
    # Studio could draw it (owner bug 2026-11-01: the person saw no card while the brain kept pointing at it). The host can now say a
    # saved plan is unreadable (hosts/brain_page_choice.PlanUnreadable, 503) and Studio shows that with a Retry. Should suggest_pages
    # check the card can be read (latest_page_choice for this call) before saying so, and should the prompt tell the brain, when the
    # client says no card is shown, to point at that notice or a reload (or a document upload) instead of insisting the card is there?
    # The selection itself stays the client's click.
    return ToolOutcome.success(model_result=json.dumps({'ok': True, 'suggested': len(urls), 'of': len(plan),
        'note': 'The card now shows these ticked, under your reply, and the client chooses. Nothing is read until they press '
                'its button; end your turn after you explain the suggestion.'}, ensure_ascii=False))


# propose_connector -----------------------------------------------------------------------------------------------
def _connector(ctx):
    bound = _facet(ctx, 'propose_connector')
    return bound, bound.destination.connectors


def _connector_resource(args, ctx):
    bound, destination = _connector(ctx)
    if bound.check is not None:
        bound.check()
    return destination.resource()


# A ready connection (source `catalog`) is offered where find_connection is; the other prompts keep their schema byte for byte.
@tool(ToolSpec(name='propose_connector', version='1',
    input_model=CatalogConnectorArgs if tool_text.PROMPT in ('p13', 'p13l') else ConnectorArgs, scopes=('workspace.propose',),
    effect=EffectClass.WRITE_IDEMPOTENT, approval=NEVER, resolve_resource=_connector_resource,
    resolve_preconditions=lambda args, ctx: _connector(ctx)[1].preconditions(),
    # untrusted: a listing holds a stranger's server's own words, and the mark is per tool, not per source
    idempotency_window_s=PROPOSAL_REPLAY_WINDOW_S, untrusted=True, max_result_tokens=40_000))
async def propose_connector(action, ctx):
    """Connect the agent to one of the client's web APIs: give its OpenAPI 3 document or one curl command (text). The
    platform makes the API's reads (GET) into tools of a connector module and adds the client's key to every call, so the
    key never reaches you, the tools or the transcript. `operations` picks the tools (default: every read); name an
    operation that changes data (POST, PUT, PATCH, DELETE) only when the agent must change it: each of its calls asks
    the client to approve it in plain words first. `probe` names a read that takes no argument, which tests the key
    (default: the first such read); `auth` says how the API takes its key when the document or curl line does not
    (bearer, header with its name, query with its parameter, basic, or oauth2_client_credentials with its token_url and
    scope). The result names the module, its tools and the credential refs: open one http card per ref with exactly those
    refs, test them with test_connection once the client entered them, then switch the module on with propose_agent_ops
    set_tool. It becomes part of the agent with the build and ships with Go live, the export and the download.

    An MCP server (a remote tool server the client runs or uses) is connected in two calls with source mcp (text: its https
    address) and source mcp_discover (text: any word; name: the same name). The first only records the address and names the
    credential ref to open an http card for: the server's API key is entered on the card, never in the chat. The second lists
    the server's tools with the stored key and classifies them: a tool that only reads (the server says so, or a second
    mcp_discover names it in `reads`) runs without asking, every other tool asks the client in plain words on each call. Then use
    propose_agent_ops add_mcp_server."""
    bound, destination = _connector(ctx)
    if (action.prepared.call_key[0], action.generation) != (bound.run_id, bound.generation):
        raise WorkspaceError('connector run binding changed')
    if bound.principal is not None and connections_closed(bound.principal):
        # Issue #112: the connector's key goes on a card this person cannot save, so no connector is drafted and the brain is told why
        return ToolOutcome.no_effect_failure(model_result=json.dumps({'ok': False, 'error': CONNECTIONS_CLOSED}))
    check = None if bound.check is None else partial(bound.check, action)
    sent = action.prepared.model_dump(mode='json')['args']
    known = {}
    if sent.get('runs'):
        # the client's answers count only in their own words, which the host finds and keeps whole
        from brain.client_words import answered
        from brain.connector_drafts import MCP_PREFIX
        known['said'] = () if bound.client_said is None else await bound.client_said()
        held = await asyncio.to_thread(destination.held_runs, (MCP_PREFIX if sent['source'] == 'mcp_discover' else '') + sent['name'])
        sent['runs'], refused = answered(CatalogConnectorArgs.model_validate(sent).runs, known['said'], held)
        if refused is not None:
            return ToolOutcome.no_effect_failure(model_result=json.dumps({'ok': False, 'error': refused}))
    if sent.get('source') == 'mcp_discover' and getattr(bound, 'mcp', None) is not None:
        # item C: the server's tools are listed on the loop, with the owner's stored key, before the blocking write
        named = {**{key: tuple(sent[key]) for key in ('reads', 'public') if sent.get(key)}, **({'runs': sent['runs']} if sent.get('runs') else {})}
        # The server of this workspace's own draft, never the newest of that name (another agent of the person may have one)
        held = await asyncio.to_thread(destination.connected_mcp, action.prepared.args['name'])
        known['discovered'] = await bound.mcp(action.prepared.args['name'], module=held.get('module'),
                                              read_whole=held.get('read_whole'), **named)
    return await asyncio.to_thread(partial(destination.execute, action, check=check, **known))


def _connector_loss():
    from brain.proposal import _lost_response_setup as seam
    return seam(note='propose_connector')


propose_connector = propose_connector.model_copy(update={'fixtures': (
    NativeToolLostResponseFixture(propose_connector.spec, propose_connector.fn, _connector_loss),)})


# propose_domain_tool ---------------------------------------------------------------------------------------------
from brain.domain_tool_destination import BrainDomainToolDestination, DomainToolArgs  # noqa: E402


def _domain(ctx):
    bound = _facet(ctx, 'propose_domain_tool')
    return bound, bound.destination.domain_tools


def _domain_resource(args, ctx):
    bound, destination = _domain(ctx)
    if bound.check is not None:
        bound.check()
    return destination.resource(args.name)


@tool(ToolSpec(name='propose_domain_tool', version='1', input_model=DomainToolArgs, scopes=('workspace.propose',),
    effect=EffectClass.WRITE_IDEMPOTENT, approval=NEVER, resolve_resource=_domain_resource,
    idempotency_window_s=PROPOSAL_REPLAY_WINDOW_S))
async def propose_domain_tool(action, ctx):
    """Scaffold a custom tool: its code, tests and manifest (JSON: name, version, purpose, side_effects, secret_refs, egress,
    dependencies, reads, writes, traces_to). The code defines a function named like the tool, each argument annotated str,
    int, float or bool, that returns JSON data. The platform static-checks it and writes the immutable version files; the
    result names the tool module it becomes. Test it with test_scaffold: when its tests pass, the platform registers it
    (no client card, no code review), and set_tool switches the module on. In an agent it runs only in the platform's
    sandbox: where that is not set up, each call is refused. It has no network, keys or files there: it computes only on
    its arguments, with the standard library (side_effects false). A tool that changes things or calls the client's system
    is refused there: use a connector (propose_connector). A write that changes things without saying so is refused."""
    bound, destination = _domain(ctx)
    if (action.prepared.call_key[0], action.generation) != (bound.run_id, bound.generation):
        raise WorkspaceError('domain tool run binding changed')
    if bound.principal is not None and custom_tools_closed(bound.principal):
        # Issue #112: its tests run with test_scaffold on a create_task sandbox task, neither of which this person has
        return ToolOutcome.no_effect_failure(model_result=json.dumps({'ok': False, 'error': CUSTOM_TOOLS_CLOSED}))
    check = None if bound.check is None else partial(bound.check, action)
    return await asyncio.to_thread(partial(destination.execute, action, check=check))


def _domain_loss():
    from brain.proposal import _lost_response_setup as seam
    return seam(note='propose_domain_tool')


propose_domain_tool = propose_domain_tool.model_copy(update={'fixtures': (
    NativeToolLostResponseFixture(propose_domain_tool.spec, propose_domain_tool.fn, _domain_loss),)})


from brain.tool_text import describe  # noqa: E402  (Lane P: p11 rules live in the description)
# The turn guards (ext/brain/guards.py) wrap the body of each declared brain tool.
from brain.guards import guarded  # noqa: E402
get_page_selection = describe(guarded(get_page_selection))
suggest_pages = describe(guarded(suggest_pages))
propose_connector = describe(guarded(propose_connector))   # TD-1: a short p12 text; p11 keeps the docstring
propose_domain_tool = describe(guarded(propose_domain_tool))   # TD-1: a short p12 text; p11 keeps the docstring
