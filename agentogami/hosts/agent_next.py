"""Studio redesign slice 6: one read of where an agent stands, `GET /api/workspaces/{id}/next`.

Studio's status strip (`ui/src/components/nextStep.ts`, plan section 2.2) and, later, Home's agent cards need the same platform facts:
the review card's (the build, its approval, Go live, the test, a key the design still waits for, whether the designer improves it), the
live view's, the page choice's, how many sources were read and the designer's latest run. The strip used to make seven reads for them;
this is one projection of those same records. It equals what the review card says (the test pins it), it writes nothing, and it is a
read for the page only: nothing here is told to the designer (invariant 2: the brain never writes machine truth, and it reads none of
this either).

It returns facts, not words: the strip's display priority stays one pure function in Studio, whose words are in the UI message files.
`open_cards` is the cards that wait for the person's click now, in the strip's order (`openCards` in `nextStep.ts`), for a reader that
needs only "does this agent need me" (Home). Live numbers (people waiting for staff, unhappy answers) are the served agent's records,
read through the Go live spool; they stay their own reads (the conversations numbers, the live inbox).

Only the workspace's current human owner reads it: a service or trigger principal (what a model or a tool acting through the API is),
another person, or a token that is no longer current gets 404, as the review card does.
"""
import asyncio
import logging
import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from agentogami.contracts import ApprovalStatus, GuardViolation, LimitReason, NotFound, Principal, TERMINAL_RUN_STATUSES, RunStatus
from agentogami.hosts.approval_routes import BUILD_TOOL
from agentogami.hosts.brain_designer import FinalTestView, ReviewCard, SelfTestRun

_log = logging.getLogger(__name__)

Card = Literal['build', 'question', 'key', 'pages', 'trouble', 'golive', 'version']
# How a designer run ended when it did not finish (the strip's row 8); `interrupted` is not terminal but waits for the person.
TROUBLE = frozenset({RunStatus.FAILED.value, RunStatus.LIMIT_REACHED.value, RunStatus.NEEDS_RECONCILIATION.value,
                     RunStatus.INTERRUPTED.value})
_TERMINAL = frozenset(status.value for status in TERMINAL_RUN_STATUSES)
_WORKING = frozenset({RunStatus.ADMITTED.value, RunStatus.RUNNING.value})
_LIMITS = frozenset(reason.value for reason in LimitReason)


class _View(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class NextPages(_View):
    """The page list the designer offered, with nothing read from it yet: how many it ticked, of how many."""
    ticked: int
    total: int


class NextRun(_View):
    """The designer's latest run as the platform saved it: its status, whether it waits on the build approval, and whether it ended with
    a question (a completed run whose result is the question card). `build_card`: the approval it waits on is the build card's
    (`brain.build_agent`, matched by its exact name); any other approval is a request of another kind (proof round 1, bug 3).
    `limit`: which limit a `limit_reached` run stopped at (the run's own `limit_reason`, one of the fixed names); None for any other run.
    `expired`: the run ended because the approval card it waited on was not answered in time (the build card, or another); nothing of it ran."""
    run_id: str
    status: str
    approval: bool = False
    question: bool = False
    build_card: bool = False
    limit: LimitReason | None = None
    expired: Literal['build', 'other'] | None = None


class NextBuilt(_View):
    """The committed build, from the review card: its number, the person's approval, Go live, the test (a report) and whether the
    designer works on it now. `changed`: the design changed after this build and nothing is being prepared (the build card waits, expired
    or was declined, or the Brain finished its turn): the change is in no version yet."""
    version: int | None = None
    approved: bool = False
    approvable: bool = False
    can_go_live: bool = False
    clicked: bool = False
    test: FinalTestView = FinalTestView()
    self_test: SelfTestRun | None = None
    improving: bool = False
    changed: bool = False


class NextLive(_View):
    """The live view's facts: what the server does with the agent (a stand-in model gateway is a test, not live), whether it serves the
    committed build, the version it is about, whether the person can start it, and an earlier version it still serves."""
    status: str
    current: bool = False
    version: int | None = None
    can_start: bool = False
    still_serving: int | None = None
    # An earlier version answers, whether or not its number is known
    earlier_answers: bool = False
    # The version that answers is the one being started again (by a Refresh, or by Start again), or that start did not work
    again: Literal['refresh', 'start'] | None = None
    # Where the person talks to the live agent: its team chat (a team agent), its public chat page (`chat_url`, once the client
    # turned the public link on), a public link still off, or None (not live, or the server publishes neither)
    talk: Literal['team', 'public', 'public-off'] | None = None
    chat_url: str | None = None


class AgentNext(_View):
    workspace_id: str
    key: str | None = None
    pages: NextPages | None = None
    read: int | None = None
    run: NextRun | None = None
    built: NextBuilt | None = None
    live: NextLive | None = None
    live_off: bool = False
    open_cards: list[Card] = []


def _number(version) -> int | None:
    found = re.fullmatch(r'v?(\d{1,9})', version) if isinstance(version, str) else None
    return int(found.group(1)) if found else None


def _shown(version) -> int | None:
    """The number of a version of the live view: the one the person knows it by, else the one its text is."""
    if version is None:
        return None
    return version.number if version.number is not None else _number(version.version)


def _works(run: NextRun | None) -> bool:
    return run is not None and run.status in _WORKING and not run.approval


def built_of(card: ReviewCard, version: int | None, run: NextRun | None = None) -> NextBuilt | None:
    if card.spec is None:
        return None
    approved = card.approval.approved
    out_of_date = any(item.phase in ('design', 'build') and item.status == 'out_of_date' for item in card.phases)
    improving = card.improving or (out_of_date and _works(run))
    return NextBuilt(version=version, approved=approved, approvable=card.can_approve and not approved,
                     can_go_live=card.deliver.available, clicked=card.deliver.clicked, test=card.test, self_test=card.self_test,
                     improving=improving, changed=out_of_date and not improving)


def key_of(card: ReviewCard) -> str | None:
    """The name of the first connection the current design uses whose key is still missing: none saved, or its test ended badly."""
    pending = next((item for item in card.sources if item.kind == 'connection' and item.state == 'pending' and not item.saved), None)
    return None if pending is None else (pending.service or pending.key)


def live_of(view, built_version: int | None) -> NextLive | None:
    """The live view as the strip reads it; None when this server does not serve agents (`live_off`)."""
    if not view.configured:
        return None
    number = _shown(view.version)
    again = view.again and view.status != 'live'
    earlier = None if view.status == 'live' else view.version if again else view.still_serving
    serving = (view.status == 'live' and not view.local) or earlier is not None
    talk = None if not serving else 'team' if view.team_chat == 'ready' else (
        'public' if view.public_link == 'on' and view.chat_url else 'public-off' if view.public_link == 'off' else None)
    return NextLive(status='not_live' if view.local and view.status == 'live' else view.status, current=view.current,
                    version=number if number is not None else (built_version if view.status == 'live' and view.current else None),
                    can_start=view.can_start, still_serving=_shown(earlier), earlier_answers=earlier is not None,
                    again=None if not again else 'refresh' if view.refresh is not None else 'start',
                    talk=talk, chat_url=view.chat_url if talk == 'public' else None)


def pages_of(choice: dict | None) -> NextPages | None:
    """The page-choice card (`latest_page_choice`, the `/designer/page-choice` read) while the person has chosen nothing from it."""
    if choice is None or choice.get('selection') is not None:
        return None
    return NextPages(ticked=choice['brain_pick'], total=choice['total'])


def run_of(result: dict, run_id: str, tools: frozenset[str] = frozenset(), lapsed: str | None = None) -> NextRun:
    """The run's saved result (`workspace_run_result`, what `GET …/brain/runs/{id}` answers) as the strip reads it; `tools` are the
    tools of the approvals it waits on (an approval whose tool is not known is no build card). `lapsed`: the tool of the card a run that
    ran out of time was still waiting on."""
    status = str(result['status'])
    terminal = status in _TERMINAL
    output = result.get('output')
    approval = not terminal and bool(result.get('pending_approvals'))
    reason = result.get('limit_reason')
    limit = reason if status == RunStatus.LIMIT_REACHED.value and isinstance(reason, str) and reason in _LIMITS else None
    return NextRun(run_id=run_id, status=status, approval=approval, build_card=approval and BUILD_TOOL in tools, limit=limit,
                   expired=None if lapsed is None or limit != LimitReason.DEADLINE.value else 'build' if lapsed == BUILD_TOOL else 'other',
                   question=status == RunStatus.COMPLETED.value and isinstance(output, dict) and 'questions' in output)


def open_cards_of(found: AgentNext) -> list[Card]:
    """Every card that waits for the person now, in the strip's order (`openCards`, ui/src/components/nextStep.ts)."""
    out: list[Card] = []
    run, built, live = found.run, found.built, found.live
    # a stopped agent asks for nothing, whatever its last run ended with (an earlier version still serving: it is live, not stopped)
    stopped = built is not None and built.clicked and live is not None and live.status == 'stopped' and not live.earlier_answers
    if run is not None and run.approval:
        out.append('build')
    if run is not None and run.question:
        out.append('question')
    if found.key:
        out.append('key')
    if found.pages:
        out.append('pages')
    if run is not None and run.status in TROUBLE and run.expired is None and not stopped:   # an expired card waits for nobody
        out.append('trouble')
    if built is not None and not built.clicked and (built.can_go_live or built.approvable):
        out.append('version' if live is not None and (live.earlier_answers or (live.status == 'live' and not live.current)) else 'golive')
    elif built is not None and built.clicked and live is not None and live.status == 'failed':
        out.append('golive')
    return out


class NextReads:
    """The reads behind `AgentNext`. `flow` is the review card's (`DesignerFlow`); `golive` and `kernel` are optional so a deployment
    (or a test) without them still answers with what it has: a part that is not configured, or whose read fails, is left empty, as the
    strip left a failed read's part empty."""

    def __init__(self, flow, *, golive=None, kernel=None):
        self.flow, self.golive, self.kernel = flow, golive, kernel

    async def read(self, actor, wid) -> AgentNext:
        from agentogami.kernel.runtime.workspace_reads import one_page_read
        with one_page_read():
            return await self._read_parts(actor, wid)

    async def _read_parts(self, actor, wid) -> AgentNext:
        await self.flow.evaluation._human(actor, wid)   # the current human owner of THIS workspace, or GuardViolation
        card = await self.flow.review(actor, wid)
        version = await asyncio.to_thread(self._version, actor, wid) if card.spec is not None else None
        run = await self._part('run', self._run, actor, wid)
        built = built_of(card, version, run)
        view = await self._part('live', self._live, actor, wid) if built is not None else None
        read = await self._part('read', self._read, actor, wid)
        # A page list nothing was chosen from is stale once the agent is built with sources read (they were read another way): it
        # must not stay under "Needs you" above Go live.
        pages = None if built is not None and read else await self._part('pages', self._pages, actor, wid)
        found = AgentNext(workspace_id=wid, key=key_of(card), built=built, live=None if view is None else live_of(view, version),
                          live_off=view is not None and not view.configured, pages=pages, read=read, run=run)
        return found.model_copy(update={'open_cards': open_cards_of(found)})

    async def _part(self, name, read, actor, wid):
        try:
            return await read(actor, wid)
        except Exception:   # noqa: BLE001 - one part of a projection; the rest still answers
            _log.warning('next: the %s part is unavailable', name, exc_info=True)
            return None

    def _version(self, actor, wid):
        """The committed build's number, as `GET …/spec/current` gives it."""
        value = self.flow.evaluation.products.owned(actor, wid).status(wid).get('spec_current')
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    async def _live(self, actor, wid):
        if self.golive is None:
            return None
        from agentogami.kernel.runtime.workspace_reads import outside_page_read
        with outside_page_read():   # this view may package the agent, and looks twice for knowledge that changed meanwhile
            return await self.golive.view(actor, wid)

    async def _pages(self, actor, wid):
        if self.kernel is None or getattr(self.kernel, 'knowledge', None) is None:
            return None
        from agentogami.hosts.brain_knowledge_cards import knowledge_index
        from agentogami.hosts.brain_page_choice import latest_page_choice
        return pages_of(await latest_page_choice(self.kernel, actor, wid, knowledge_index(self.kernel)))

    async def _read(self, actor, wid):
        if self.kernel is None or getattr(self.kernel, 'knowledge', None) is None:
            return None
        from agentogami.capabilities.knowledge.store import KnowledgeStore
        from agentogami.contracts import TenantScope
        from agentogami.hosts.brain_knowledge_cards import knowledge_indexes
        store, scope = KnowledgeStore(self.kernel.host.engine), TenantScope(client_id=actor.client_id, tenant_id=actor.tenant_id)
        return sum([len(await store.own_sources(name, scope=scope, workspace_id=wid)) for name in knowledge_indexes(self.kernel)])

    async def _run(self, actor, wid):
        if self.kernel is None:
            return None
        from agentogami.hosts.work_result import workspace_run_result
        from agentogami.kernel.policy import scope_of
        from agentogami.kernel.runtime.workspace_reads import associated_workspace_runs
        async with self.kernel.host.units(scope_of(actor)) as uow:
            associated = await associated_workspace_runs(uow, actor, wid, source_session=f'brain:{wid}')
        if not associated:
            return None
        run_id = associated[-1][0].run_id
        result = await workspace_run_result(self.kernel, actor, wid, run_id)
        lapsed = await self._lapsed(actor, run_id) if result.get('limit_reason') == LimitReason.DEADLINE.value else None
        return run_of(result, run_id, await self._approval_tools(actor, run_id, result.get('pending_approvals') or ()), lapsed)

    async def _lapsed(self, actor, run_id) -> str | None:
        """The tool of this run's last approval card when nobody decided it before the run's time ran out, from its row: the card's own
        expiry (`expired`), or the run's end while it still waited (`superseded` with that reason, `reject_pending`); else None."""
        from sqlalchemy import select
        from agentogami.kernel.dispatch.pending_actions import RUN_ENDED
        from agentogami.kernel.policy import scope_of
        from agentogami.kernel.state import tables
        from agentogami.kernel.state.repositories import in_scope
        approvals = tables.approvals
        async with self.kernel.host.units(scope_of(actor)) as uow:
            row = (await uow.session.execute(select(approvals.c.tool, approvals.c.status, approvals.c.status_reason).where(
                *in_scope(approvals, uow.scope), approvals.c.run_id == run_id).order_by(approvals.c.created_at.desc()).limit(1))).first()
        ended = row is not None and (row.status == ApprovalStatus.EXPIRED.value
                                     or (row.status == ApprovalStatus.SUPERSEDED.value and row.status_reason == RUN_ENDED))
        return row.tool if ended else None

    async def _approval_tools(self, actor, run_id, approval_ids) -> frozenset[str]:
        """The tools of this run's pending approvals, from their rows (what `GET /api/approvals` lists)."""
        if not approval_ids:
            return frozenset()
        from sqlalchemy import select
        from agentogami.kernel.policy import scope_of
        from agentogami.kernel.state import tables
        from agentogami.kernel.state.repositories import in_scope
        approvals = tables.approvals
        async with self.kernel.host.units(scope_of(actor)) as uow:
            found = (await uow.session.execute(select(approvals.c.tool).where(*in_scope(approvals, uow.scope),
                approvals.c.approval_id.in_(list(approval_ids)), approvals.c.run_id == run_id))).scalars().all()
        return frozenset(found)


def agent_next_router(reads: NextReads, authenticator):
    from agentogami.hosts.api import bearer
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix='/api/workspaces/{ws_id}', tags=['designer'])

    @router.get('/next', response_model=AgentNext)
    async def next_read(ws_id: str, principal: actor):
        from agentogami.hosts.committed_build import WorkspaceError   # the recorded adapter re-exports it (05.49 ratchet)
        try:
            return await reads.read(principal, ws_id)
        except HTTPException:
            raise
        except (GuardViolation, NotFound, WorkspaceError):
            raise HTTPException(404, 'The agent is unavailable.') from None
        except (ValueError, KeyError, TypeError, OSError):
            raise HTTPException(409, 'Where things stand could not be read. Try again.') from None

    return router


__all__ = ['AgentNext', 'NextBuilt', 'NextLive', 'NextPages', 'NextReads', 'NextRun', 'agent_next_router', 'built_of', 'key_of',
           'live_of', 'open_cards_of', 'pages_of', 'run_of']
