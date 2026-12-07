"""05.59 page choice (design §8.1 owner-only reads, §10.2 spilled results): the plan of the brain's own `propose_pages` call,
as the card the client ticks on.

When the Designer maps a client's site it calls `propose_pages`; the client then chooses what is read, on a card under the
brain's message. The card shows what the brain was told: the latest successful `propose_pages` result of the conversation (read
from the saved messages, or from its spilled artifact when the result was too large to keep inline), grouped by the same rule as
the overview the brain read (`outline.site_sections`), with the pages the brain suggested with `suggest_pages` pre-ticked. A
suggestion is only that: it never creates a selection. The selection stays the client's own HTTP click (`knowledge_routes`).

`propose_pages(suggested=)` stays as the plan's own flags: they are the card's pre-tick when the brain made no `suggest_pages` call (and
the host's `pages/propose` route sends none). `suggest_pages` is the brain's deliberate pick, after it has read the overview, and wins.

The client may answer the card in words ("everything except the blog"). A `suggest_pages` call in any
later turn of the conversation re-ticks the same card (the same plan), and `pick` names the turn that made it, so Studio draws the card
under that reply and starts it from the new ticks. A pick newer than the client's last selection means the card asks again: words may
prepare the card, only the client's click chooses (the selection is still exactly the addresses of that click).

Nothing here writes. Page addresses and titles come from a website, so they are untrusted: only http(s) addresses are kept, titles
are plain text, and nothing returned is ever markup.
"""
import json
import re
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict
from pydantic_ai.messages import RetryPromptPart, ToolCallPart, ToolReturnPart

from agentogami.capabilities.knowledge.outline import site_sections
from agentogami.contracts import BlobRef, NotFound
from agentogami.kernel.dispatch.spill import PERSISTED_OUTPUT_TAG

PLAN_TOOL = 'propose_pages'
SUGGEST_TOOL = 'suggest_pages'
# The artifact reference and hash a `<persisted-output>` block names (spill.persisted_block's two lines).
_REFERENCE = re.compile(r'^Full output saved to: artifact ([0-9a-f]{32})\nsha256: ([0-9a-f]{64})\n', re.M)
REDACTION_MARKER = '[REDACTED]'   # dispatch's redaction of a secret-shaped token: an address carrying it is not the site's page
MAX_PLAN_BYTES = 8 * 1024 * 1024   # NET-NEW: 3,000 pages (MAX_DISCOVERED) with their tree are well under 1 MB; this only bounds a hostile row


class _View(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class ChoiceEstimate(_View):
    tokens: int
    amount: int
    currency: str
    estimated: bool


class ChoicePage(_View):
    url: str
    title: str
    path: str
    noise: list[str]
    suggested: bool


class ChoiceSection(_View):
    route: str
    total: int
    suggested: int
    pages: list[ChoicePage]


class ChoiceSelection(_View):
    """The client's latest page selection for this plan (the host-issued row): which run reads it, the pages, how far it is."""
    job_id: str
    run_id: str
    state: Literal['selected', 'running', 'complete', 'partial', 'failed', 'unresolved']
    urls: list[str]


class ChoicePick(_View):
    """The brain's `suggest_pages` call the card's ticks come from: its turn (the card stands under that turn's reply) and call."""
    run_id: str
    call_id: str


class PageChoice(_View):
    """The card: one plan, grouped. Never page text; the brain's pick is a pre-tick, and `selection` is the client's own."""
    run_id: str
    call_id: str
    site: str
    host: str
    total: int
    brain_pick: int
    source: Literal['sitemap', 'links']
    note: str
    truncated: bool
    per_page: ChoiceEstimate
    sections: list[ChoiceSection]
    selection: ChoiceSelection | None
    pick: ChoicePick | None = None   # None while the ticks are the plan's own flags


class PlanUnreadable(Exception):
    """The conversation holds a site map (a `propose_pages` plan, inline or spilled) but none of them can be turned into the card
    now: its artifact cannot be read, or fails its guard, or no page of it is an http(s) address. Not "nothing mapped": the brain
    has told the client about a card, so the read is an error the client sees (owner bug 2026-11-01), never a quiet 404."""


@dataclass(frozen=True)
class PlanCall:
    run_id: str
    call_id: str
    content: str
    order: int   # the position of the call in the conversation (rows are in conversation order)


def _flat(rows):
    """`(order, run_id, part)` for every part of the conversation, in order."""
    order = 0
    for run_id, _idx, message in rows:
        for part in message.parts:
            yield order, run_id, part
            order += 1


def _plausible(content: str) -> bool:
    """Whether a `propose_pages` return is a plan or the spill block that stands for one. A failed read comes back as
    `{"error": ...}` (dispatch's failed_read) and is neither: it must never hide an earlier plan."""
    if persisted_reference(content) is not None:
        return True
    if len(content) > MAX_PLAN_BYTES:
        return False
    try:
        return _valid_plan(json.loads(content))
    except ValueError:
        return False


def plan_calls(rows) -> list[PlanCall]:
    """The `propose_pages` calls of the conversation that returned a plan (or a spill block for one), newest first. A call sent back for a
    retry, one that never returned, and one whose read failed are not plans. `rows` are the saved `(run_id, idx, message)` rows."""
    calls, found = {}, []
    for order, run_id, part in _flat(rows):
        if isinstance(part, ToolCallPart) and part.tool_name == PLAN_TOOL:
            calls[(run_id, part.tool_call_id)] = order
        elif isinstance(part, ToolReturnPart) and part.tool_name == PLAN_TOOL and (run_id, part.tool_call_id) in calls:
            content = part.content if isinstance(part.content, str) else json.dumps(part.content, ensure_ascii=False, default=str)
            if _plausible(content):
                found.append(PlanCall(run_id, part.tool_call_id, content, calls[(run_id, part.tool_call_id)]))
    return found[::-1]


def latest_plan_call(rows) -> PlanCall | None:
    """The newest `propose_pages` call that returned a plan, or None."""
    found = plan_calls(rows)
    return found[0] if found else None


def persisted_reference(content: str) -> tuple[str, str] | None:
    """`(artifact id, sha256)` when `content` is the `<persisted-output>` block that stands for a spilled result. A result that is
    JSON (the plan itself) is never a reference, whatever its page addresses say."""
    if not content.startswith(PERSISTED_OUTPUT_TAG):
        return None
    found = _REFERENCE.search(content)
    return None if found is None else (found.group(1), found.group(2))


def _args(part) -> dict:
    args = part.args
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return {}
    return args if isinstance(args, dict) else {}


def _recorded(content) -> bool:
    """Whether the tool's answer says it took the suggestion (`{"ok": true, ...}`): a refused call recorded nothing."""
    try:
        answer = json.loads(content) if isinstance(content, str) else content
    except ValueError:
        return False
    return isinstance(answer, dict) and answer.get('ok') is True


@dataclass(frozen=True)
class Pick:
    urls: list[str]
    run_id: str
    call_id: str


def brain_pick(rows, plan: PlanCall) -> Pick | None:
    """The last `suggest_pages` call that returned after the plan, in any later turn of the conversation (the client may answer
    the card in words), with its addresses; None when the brain made none (the card then uses the plan's own `suggested` flags).
    Which of the addresses are in the plan is decided by the view."""
    calls, found = {}, None
    for order, run_id, part in _flat(rows):
        if order <= plan.order:
            continue
        key = (run_id, getattr(part, 'tool_call_id', None))
        if isinstance(part, ToolCallPart) and part.tool_name == SUGGEST_TOOL:
            calls[key] = _args(part).get('urls')
        elif isinstance(part, ToolReturnPart) and part.tool_name == SUGGEST_TOOL and key in calls:
            chosen = calls[key]
            if isinstance(chosen, list) and _recorded(part.content):
                found = Pick([url for url in chosen if isinstance(url, str)], run_id, part.tool_call_id)
        elif isinstance(part, RetryPromptPart) and part.tool_name == SUGGEST_TOOL:
            calls.pop(key, None)
    return found


def brain_suggestion(rows, plan: PlanCall) -> list[str] | None:
    """The addresses of `brain_pick`, or None when the brain made no pick."""
    pick = brain_pick(rows, plan)
    return None if pick is None else pick.urls


def _is_web_address(url) -> bool:
    if not isinstance(url, str) or len(url) > 2048:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ('http', 'https') and bool(parts.netloc)


def _valid_plan(plan) -> bool:
    return isinstance(plan, dict) and isinstance(plan.get('pages'), list) and bool(plan['pages']) and all(
        isinstance(page, dict) and isinstance(page.get('url'), str) for page in plan['pages'])


def page_choice_view(plan: dict, run_id: str, call_id: str, *, brain_urls: list[str] | None) -> dict:
    """The card for one plan (`PageChoice` without `selection`). `brain_urls` is the brain's `suggest_pages` choice or None; only
    its addresses that are in the plan count, and a plan page whose address is not http(s) is left out."""
    entries = [page for page in plan['pages'] if _is_web_address(page.get('url')) and REDACTION_MARKER not in page['url']]
    seen, unique = set(), []
    for page in entries:
        if page['url'] not in seen:
            seen.add(page['url'])
            unique.append(page)
    chosen = None if brain_urls is None else frozenset(brain_urls)
    rows = [{'url': page['url'], 'noise': page.get('noise') if isinstance(page.get('noise'), list) else [],
             'suggested': page['url'] in chosen if chosen is not None else bool(page.get('suggested'))} for page in unique]
    sections = site_sections(rows)
    first = urlsplit(unique[0]['url']) if unique else None
    per_page = unique[0].get('estimate') if unique and isinstance(unique[0].get('estimate'), dict) else {}
    source = plan.get('source') if plan.get('source') in ('sitemap', 'links') else 'links'
    return {'run_id': run_id, 'call_id': call_id, 'site': f'{first.scheme}://{first.netloc}' if first else '',
            'host': first.hostname or '' if first else '', 'total': len(rows), 'brain_pick': sum(row['suggested'] for row in rows),
            'source': source, 'note': plan.get('note') if isinstance(plan.get('note'), str) else '',
            'truncated': bool(plan.get('truncated')),
            'per_page': {'tokens': int(per_page.get('tokens', 0)), 'amount': int(per_page.get('amount', 0)),
                         'currency': str(per_page.get('currency', 'USD')), 'estimated': True},
            'sections': sections, 'selection': None, 'pick': None}


def page_choice_view_from_text(content: str, run_id: str, call_id: str, *, brain_urls: list[str] | None) -> dict | None:
    """The card for a plan given as the tool's JSON text, or None when the text is not a plan."""
    if len(content) > MAX_PLAN_BYTES:
        return None
    try:
        plan = json.loads(content)
    except ValueError:
        return None
    if not _valid_plan(plan):
        return None
    view = page_choice_view(plan, run_id, call_id, brain_urls=brain_urls)
    return view if view['total'] else None


async def plan_text(kernel, principal, call: PlanCall) -> str | None:
    """The plan's JSON text: the saved result itself, or (a result too large to keep inline) the artifact its persisted block names.

    The artifact is read only in the caller's own client and tenant, only when it is the very result of this call of this tool, and
    only when its bytes match the hash the block names. Anything else is no plan."""
    reference = persisted_reference(call.content)
    if reference is None:
        return call.content
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state.repositories import ArtifactRepository, ToolCallIndexRepository
    ref, sha256 = reference
    async with kernel.host.units(scope_of(principal)) as uow:
        try:
            row = await ArtifactRepository(uow.session, uow.scope).get(ref)
        except NotFound:
            return None
        tool = await ToolCallIndexRepository(uow.session, uow.scope).tool_of(call.run_id, call.call_id)
    if (row.owner != principal.subject_id or (row.run_id, row.tool_call_id) != (call.run_id, call.call_id) or tool != PLAN_TOOL
            or row.sha256 != sha256 or row.size > MAX_PLAN_BYTES):
        return None
    try:
        data = await kernel.host.artifacts.open(BlobRef(name=row.name, sha256=row.sha256, size=row.size))
    except Exception:   # a store that cannot be read gives no card; the brain's text still describes the choice
        return None
    return data.decode('utf-8', errors='replace')


async def chosen_selection(kernel, principal, runs_after, index, urls_in_plan) -> dict | None:
    """The client's latest pages selection made for a run after the plan (`runs_after`, oldest first), as `ChoiceSelection`: only
    its addresses that are in the plan. None when the client has chosen nothing since."""
    if not runs_after:
        return None
    from agentogami.capabilities.knowledge.store import KnowledgeStore
    from agentogami.contracts import TenantScope
    rows = await KnowledgeStore(kernel.host.engine).blueprint_jobs(
        scope=TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id),
        owner_subject_id=principal.subject_id, run_ids=tuple(runs_after), index_names=(index,))
    for row in rows:   # newest first
        choice = row.get('selection') if isinstance(row.get('selection'), dict) else {}
        sources = choice.get('sources') if isinstance(choice.get('sources'), list) else []
        if choice.get('kind') != 'pages':
            continue
        urls = [url for url in sources if isinstance(url, str) and url in urls_in_plan]
        if urls:
            return {'job_id': row['job_id'], 'run_id': row['run_id'], 'state': row['state'], 'urls': urls}
    return None


async def _latest_plan(kernel, principal, workspace_id):
    """`(rows, call, view, pick)` for the newest plan of this workspace's conversation that can be read now, the view with the brain's
    pick; `(rows, None, None, None)` when the brain has mapped no site; `PlanUnreadable` when it has but no plan can be read now."""
    from agentogami.kernel.runtime.workspace_reads import read_workspace_transcript
    _session, _latest, rows = await read_workspace_transcript(kernel.host.units, principal, workspace_id)
    # Newest first: a later call whose artifact cannot be read must not hide an earlier plan the client may already be choosing from.
    calls = plan_calls(rows)
    for call in calls:
        text = await plan_text(kernel, principal, call)
        pick = brain_pick(rows, call)
        view = None if text is None else page_choice_view_from_text(text, call.run_id, call.call_id,
                                                                    brain_urls=None if pick is None else pick.urls)
        if view is not None:
            return rows, call, view, pick
    if calls:
        raise PlanUnreadable(workspace_id)
    return rows, None, None, None


def newest_card_call(messages) -> str | None:
    """The tool call id of the newest call in `messages` (a model history, saved or not) that changed the card: a
    `propose_pages` that returned a plan, or a `suggest_pages` the tool took. None when there is none."""
    calls, newest = set(), None
    for _order, _run_id, part in _flat(('', 0, message) for message in messages or ()):
        if isinstance(part, ToolCallPart) and part.tool_name in (PLAN_TOOL, SUGGEST_TOOL):
            calls.add(part.tool_call_id)
        elif isinstance(part, ToolReturnPart) and part.tool_call_id in calls:
            content = part.content if isinstance(part.content, str) else json.dumps(part.content, ensure_ascii=False, default=str)
            if _plausible(content) if part.tool_name == PLAN_TOOL else _recorded(part.content):
                newest = part.tool_call_id
    return newest


async def card_addresses(kernel, principal, workspace_id) -> frozenset[str] | None:
    """The addresses on this workspace's card now (its newest readable plan), for a later turn's `suggest_pages` to refuse any
    other; None when there is no card to re-tick."""
    try:
        _rows, _call, view, _pick = await _latest_plan(kernel, principal, workspace_id)
    except PlanUnreadable:
        return None
    return None if view is None else frozenset(page['url'] for section in view['sections'] for page in section['pages'])


async def latest_page_choice(kernel, principal, workspace_id, index, *, current_run: str | None = None) -> dict | None:
    """The card for this workspace's conversation: the latest plan-bearing turn, with the brain's pick and the client's own
    selection since. None when the brain has not mapped a site; `PlanUnreadable` when it has but no plan can be read now.
    `current_run` is the turn reading it from inside (the designer's facts block): a selection the client issued for it
    counts before the turn has saved a message of its own."""
    rows, call, view, pick = await _latest_plan(kernel, principal, workspace_id)
    if view is None or call is None:
        return None
    runs = list(dict.fromkeys(run_id for run_id, _idx, _message in rows))
    if current_run is not None and current_run not in runs:
        runs.append(current_run)
    later = runs[runs.index(call.run_id) + 1:] if call.run_id in runs else []
    if pick is not None and pick.run_id != call.run_id:
        # A pick from a later turn (the client's words) is newer than any selection made before that turn: the card asks again.
        later = runs[runs.index(pick.run_id):] if pick.run_id in runs else []
    in_plan = {page['url'] for section in view['sections'] for page in section['pages']}
    view['selection'] = await chosen_selection(kernel, principal, later, index, in_plan)
    view['pick'] = None if pick is None else {'run_id': pick.run_id, 'call_id': pick.call_id}
    return view
