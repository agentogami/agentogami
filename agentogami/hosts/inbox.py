"""05.28 / product-ux: one principal Inbox read (design 4.4, 7.4, 8.1).

Existing approval eligibility and question continuation proofs own authority.
This projection writes no queue, event, approval, run or workspace record.
"""
import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import exists, select
from starlette.exceptions import HTTPException

from agentogami.contracts import NotFound, Principal, PrincipalKind
from agentogami.hosts.agent_home import _display_name, in_thread
from agentogami.capabilities.quality import feedback_rows
from agentogami.capabilities.quality.tables import evaluation_attempts
from agentogami.hosts import quality_weekly
from agentogami.hosts.approval_routes import PendingApprovalView
from agentogami.hosts.home_conversation import RESERVED_SESSION_PREFIXES
from agentogami.hosts.question_context import QuestionContext, read_question_context
from agentogami.kernel.compose.questions import QuestionAnswer
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.workspace_reads import prime_reads, verified_workspace
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope, run_from_row


class InboxAgent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    agent_name: str
    workspace_id: str | None


class InboxApproval(InboxAgent):
    approval: PendingApprovalView


class InboxQuestion(InboxAgent):
    context: QuestionContext


class InboxWorkspace(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    agent_name: str
    workspace_id: str


class InboxWeeklyAlert(InboxWorkspace):
    """04.99: the questions the agent's weekly check still fails, by name (the critic's findings stay in the Quality tab)."""
    failed_questions: tuple[str, ...]


class InboxComments(InboxWorkspace):
    """05.55: how many rated answers wait in the agent's review set (staff only; the link is the agent's Quality tab)."""
    comments_to_review: int


class PrincipalInbox(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    approvals: tuple[InboxApproval, ...]
    questions: tuple[InboxQuestion, ...]
    count: int  # Approvals and questions only: the badge counts what must be answered, not what is informational.
    weekly_alerts: tuple[InboxWeeklyAlert, ...] = ()
    comments_to_review: tuple[InboxComments, ...] = ()


def _names(products, principal, workspace_ids, known, stop):
    """workspace id -> the name Home shows for it, or None where Home would refuse the workspace (404). `known` holds the
    names a caller (Home) has just read the same way; those are not read again."""
    names = {}
    for workspace_id in workspace_ids:
        if stop.is_set():
            raise InterruptedError("the request was cancelled")
        if workspace_id in known:
            names[workspace_id] = known[workspace_id]
            continue
        try:
            # Reuse Home's canonical precedence and ownership check under its
            # workspace writer, only after verified attribution to this principal.
            names[workspace_id] = _display_name(products, principal, workspace_id)
        except HTTPException as refused:
            if refused.status_code != 404:
                raise
            names[workspace_id] = None
    return names


async def _agents(kernel, products, principal, run_ids, known=None):
    """run id -> {agent_name, workspace_id} for every run of `run_ids` (N3: one unit for all of them, one read of each
    run's admission rows, one name per workspace; the verification and the ownership checks are the ones a single run gets)."""
    owned, reads = {}, {}
    async with kernel.host.units(scope_of(principal)) as uow:
        runs = tables.runs
        found = {row["run_id"]: run_from_row(row) for row in (await uow.session.execute(select(runs).where(
            *in_scope(runs, uow.scope), runs.c.run_id.in_(list(dict.fromkeys(run_ids)))))).mappings()}
        await prime_reads(uow, reads, {run.session_id for run in found.values()})
        for run_id in dict.fromkeys(run_ids):
            if run_id not in found:
                raise NotFound(f"no run {run_id!r}")
            binding = await verified_workspace(uow, found[run_id], reads=reads)
            if binding is not None and (binding.client_id, binding.tenant_id, binding.subject_id, binding.kind) == (
                    principal.client_id, principal.tenant_id, principal.subject_id, principal.kind.value):
                owned[run_id] = binding.workspace_id
    names = await in_thread(_names, products, principal, tuple(dict.fromkeys(owned.values())), known or {})
    unknown = {"agent_name": "Agent", "workspace_id": None}
    return {run_id: unknown if run_id not in owned or names[owned[run_id]] is None
            else {"agent_name": names[owned[run_id]], "workspace_id": owned[run_id]} for run_id in dict.fromkeys(run_ids)}


async def _agent(kernel, products, principal, run_id, known=None):
    return (await _agents(kernel, products, principal, [run_id], known))[run_id]


def _weekly_alert_of(products, principal, workspace_id):
    """The workspace's latest weekly alert narrowed to what the latest weekly check still fails, or None."""
    store = products.owned(principal, workspace_id)
    alerts = quality_weekly.alerts_of(store, workspace_id)
    if not alerts:
        return None
    still = quality_weekly.latest_failing(store, workspace_id)
    # A withheld platform safety check (by its id) is named by count words, never by its question: the brain's Inbox summary
    # (read_inbox_summary) carries these names into a model request
    from agentogami.hosts.quality_evaluation import shown_case_name
    names = tuple(shown_case_name({'id': item.id, 'name': item.name}) for item in alerts[-1].new_failures
                  if still is None or item.name in still)
    if not names:
        return None
    return InboxWeeklyAlert(agent_name=_display_name(products, principal, workspace_id), workspace_id=workspace_id,
                            failed_questions=names)


async def _checks(kernel, products, feedback, principal):
    """Weekly alerts and comments to review, for the principal's OWNED workspaces only (never a deployment-wide count)."""
    if principal.kind is not PrincipalKind.USER:
        return (), ()
    owned = [row["workspace_id"] for row in await in_thread(products.list, principal)]
    alerts = []
    for workspace_id in owned:
        try:
            alert = await asyncio.to_thread(_weekly_alert_of, products, principal, workspace_id)
        except HTTPException as refused:
            if refused.status_code != 404:
                raise
            continue
        if alert is not None:
            alerts.append(alert)
    comments = []
    # The comments of the person's own agents, staff or not (a customer is never staff)
    if owned and feedback is not None and await feedback.is_person(principal):
        async with kernel.host.engine.connect() as conn:
            counts = await feedback_rows.count_review_by_workspace(conn, principal.client_id, principal.tenant_id, owned)
        for workspace_id in owned:
            if counts.get(workspace_id):
                comments.append(InboxComments(agent_name=await asyncio.to_thread(_display_name, products, principal, workspace_id),
                                              workspace_id=workspace_id, comments_to_review=counts[workspace_id]))
    return tuple(alerts), tuple(comments)


def _of_a_self_test():
    """Whether a run is a turn of a self-test: an evaluation attempt owns its conversation (`evaluation_attempts.session_id`, written
    before the first turn). It speaks with an invented customer in the owner's name, so its question and its paused call are the
    self-test's to grade and end, never the owner's to answer."""
    attempts, runs = evaluation_attempts, tables.runs
    return exists().where(attempts.c.client_id == runs.c.client_id, attempts.c.tenant_id == runs.c.tenant_id,
                          attempts.c.session_id == runs.c.session_id)


async def _self_test_runs(kernel, principal, run_ids) -> frozenset[str]:
    runs = tables.runs
    async with kernel.host.units(scope_of(principal)) as uow:
        return frozenset((await uow.session.execute(select(runs.c.run_id).where(
            *in_scope(runs, uow.scope), runs.c.run_id.in_(run_ids), _of_a_self_test()))).scalars())


async def read_inbox(kernel, products, service, principal: Principal, *, checks=False, feedback=None, names=None) -> PrincipalInbox:
    # reference org_console.py:org_dashboard L112-127: context supplies
    # every scope. One existing keyset scan cannot shift an eligible offset
    # when another client decides an earlier row between bounded fetches.
    approvals = []
    pending, _ = await service._list_pending(principal, limit=None)
    if pending:
        tested = await _self_test_runs(kernel, principal, [row["run_id"] for row in pending])
        pending = [row for row in pending if row["run_id"] not in tested]
    agents = await _agents(kernel, products, principal, [row["run_id"] for row in pending], names) if pending else {}
    for row in pending:
        approvals.append(InboxApproval(**agents[row["run_id"]], approval=PendingApprovalView.model_validate(row)))

    runs = tables.runs
    async with kernel.host.units(scope_of(principal)) as uow:
        # Latest *ordinary* run per owned session, including nonterminal rows:
        # selecting completed rows first would resurrect an answered question.
        # Host-owned conversations are never Inbox questions (brain-first-studio §3.1; review fix 1): a `home:` turn's question
        # is answered in the Home composer, and no reserved session (`home:`, `report:` and, the public channels' `widget:`,
        # `oai-`, `mcp-`) can be continued by name (404), so a card
        # here would be unanswerable. Excluded before the per-session pick, so every count derived from this read agrees.
        latest = (await uow.session.execute(select(runs).where(
            *in_scope(runs, uow.scope), runs.c.parent_run_id.is_(None), runs.c.root_run_id == runs.c.run_id,
            *(~runs.c.session_id.startswith(prefix, autoescape=True) for prefix in RESERVED_SESSION_PREFIXES),
            ~_of_a_self_test(),
            runs.c.principal["client_id"].astext == principal.client_id,
            runs.c.principal["tenant_id"].astext == principal.tenant_id,
            runs.c.principal["subject_id"].astext == principal.subject_id,
            runs.c.principal["kind"].astext == principal.kind.value,
        ).distinct(runs.c.session_id).order_by(runs.c.session_id, runs.c.created_at.desc(), runs.c.run_id.desc()))).mappings().all()
    questions = []
    for row in latest:
        run = run_from_row(row)
        if run.status.value != "completed":
            continue
        try:
            QuestionAnswer.model_validate(run.result)
        except ValidationError:
            continue
        try:
            context = await read_question_context(kernel, run.run_id, principal)
        except NotFound:
            continue  # A source that changed while listing cannot become actionable.
        if context.answerable and context.continuation_run_id is None:
            questions.append(InboxQuestion(**await _agent(kernel, products, principal, run.run_id, names), context=context))
    alerts, comments = await _checks(kernel, products, feedback, principal) if checks else ((), ())
    return PrincipalInbox(approvals=tuple(approvals), questions=tuple(questions), count=len(approvals) + len(questions),
                          weekly_alerts=alerts, comments_to_review=comments)


def inbox_router(kernel, authenticator) -> APIRouter:
    from agentogami.hosts.api import bearer

    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix="/api", tags=["inbox"])

    @router.get("/inbox")
    async def inbox(request: Request, principal: actor, checks: Annotated[bool, Query()] = False) -> PrincipalInbox:
        # The shell badge polls without `checks`: weekly alerts and comment counts scan every owned workspace's
        # event log, so only the Inbox page asks for them.
        return await read_inbox(kernel, request.app.state.products, request.app.state.approval_service, principal,
                                checks=checks, feedback=request.app.state.feedback_service)

    return router
