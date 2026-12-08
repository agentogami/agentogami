"""05.58 / (b) and (d): the Studio's read-through to an agent's conversations, and "Make this a test case".

| Route | Who | What |
|---|---|---|
| `GET /api/workspaces/{ws}/conversations` | the workspace's owner, a person, staff or not | the list of both sources, newest first, with the served list's filters |
| `GET /api/workspaces/{ws}/conversations/{source}/{session_id}` | the same | one conversation, redacted |
| `POST /api/workspaces/{ws}/conversations/{source}/{session_id}/import` | the same | put one answer of it into the review set |
| `GET /api/workspaces/{ws}/conversations/{source}/{session_id}/turns/{run_id}/calls` | the same | what the agent did for one answer |
| `GET /api/workspaces/{ws}/conversations/numbers?period=` | the same | the live agent's numbers for this week, last week or the last 30 days |
| `POST /api/workspaces/{ws}/conversations/raised-file` | the same | a raised-answers file (from the client's own container) into the review set |

- **Two sources.** `test` is the workspace's own target-agent chats (Try & runs): the Studio's kernel reads, through
  `associated_workspace_runs` with the source `agent:<ws>` (the same verified association `read_workspace_transcript`
  uses for the designer's chat), so a session of another workspace, of the designer, or of another person is not found.
  `live` is the served agent's (`hosts/conversations.py`), read through the deployer.
- **The live path.** The Studio's app container holds no staff token and cannot dial the served API (it is on the host's
  `127.0.0.1`), so a live read is a request in the Go live spool that the deployer, which holds the token, answers
  (`golive_reads.LiveReader`, `Deployer.serve_reads`). The request holds ids and filters. The answer is the served route's
  own redacted JSON. Nothing is waited on for long (`READ_WAIT_S`): a deployer that is not running is `deployer_down`, one
  that does not answer is `timeout`, a workspace that is not live is `not_live`, an agent served before this route existed (its
  list answers 404) is `not_supported`, and each of them is a clear `unavailable` state, never a 500. The token, its path and its file are never read here.
- **Nothing is mirrored.** A conversation is read where it is kept. The one thing the Studio stores is the review-set item of
  an answer the client chose to turn into a test case: for a test chat a staff `flag` of 05.55 ("staff" is the giver of the
  client's own act, the agent owner's) (its run is the Studio's own);
  for a live answer the rating it had (a customer's thumbs down or a flag, with the comment, quoted) or a staff `flag`, with
  its provenance and that one exchange (redacted, cut to 600 characters) in `feedback.origin` (migration 0039).
- **Promotion is unchanged.** The import only adds the item to the review set; the designer stages the case with source
  `feedback` and privacy `sensitive`, the client confirms the expected answer on the existing card, and
  `feedback_rows.settle_draft` marks the item promoted. The comment never reaches `expected`.
"""
import asyncio
import logging
import statistics
import time
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError
from sqlalchemy import select
from starlette.exceptions import HTTPException

from agentogami.capabilities.quality import feedback_rows as rows
from agentogami.capabilities.quality import raised_file
from agentogami.capabilities.quality.tables import feedback
from agentogami.contracts import GuardViolation, NotFound, Principal
from agentogami.hosts.feedback import ProperAnswer
from agentogami.hosts.conversations import (MAX_TURNS, ConversationDetail, ConversationFilters, ConversationList, ConversationRow, LiveNumbers,
                                          Summary, TurnOut, TurnRow, _Out, citations_by_run, conversation_filters, deployment_currency,
                                          detail_of, encode_cursor, estimates_by_run, spec_currency_of, spend_and_time_by_run, matches, ratings_by_run, rewash, row_of, shown_texts)
from agentogami.hosts.golive_reads import LiveAnswer, LiveReader
from agentogami.hosts.golive_spool import ReadQuery, ReadRequest, read_reply, read_request_id, utc_now
from agentogami.hosts.admin_projection import admin_redact
from agentogami.hosts.turn_calls import TurnCalls, read_turn_calls
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.workspace_reads import associated_workspace_runs
from agentogami.kernel.state.repositories import in_scope

__all__ = ["Period", "StudioNumbers", "period_days", "LiveItems", "ConversationImportBody", "ConversationImported", "ConversationSourceState", "StudioCalls", "StudioConversation",
           "StudioConversations", "StudioDetail", "StudioRow", "read_period_numbers", "credits_in", "StudioTurn", "RaisedFileBody", "RaisedFileImported",
           "studio_conversations_router"]

logger = logging.getLogger(__name__)
_WORKSPACE = r"^ws_[0-9a-f]{12}$"
Source = Literal["live", "test"]
REVIEW_STATES = ("new", "drafted", "promoted", "dropped")


class ConversationSourceState(_Out):
    """Whether a source answered. `unavailable` carries a reason code (the UI says it in the person's language) and the
    same in English."""
    state: Literal["ok", "unavailable"]
    reason: Literal["not_live", "deployer_down", "timeout", "permission", "too_large", "unavailable", "unreadable",
                    "not_supported"] | None = None
    message: str | None = None


OK = ConversationSourceState(state="ok")
_WORDS = {
    "not_live": "This agent is not live, so it has no live conversations.",
    "deployer_down": "The server that runs live agents is not running, so this agent's live conversations cannot be read right now.",
    "timeout": "The server did not answer in time. Try again.",
    "permission": "This Studio is not set up to read live conversations yet: its app must be in the deployer's group. Ask the operator.",
    "too_large": "That was too large to read at once. Narrow the filters.",
    "not_supported": "This agent was served before conversations were available. Serve it again to see its live conversations.",
    "unavailable": "This agent's live conversations could not be read. Try again.",
    "unreadable": "The test conversations of this agent could not be read. Try again.",
}
UNAVAILABLE = {reason: ConversationSourceState(state="unavailable", reason=reason, message=text) for reason, text in _WORDS.items()}
# What the deployer may refuse with, as the person is told it: another client's workspace or a malformed read is just "could not be read".
_REASON = {"not_live": "not_live", "deployer_down": "deployer_down", "timeout": "timeout", "permission": "permission",
           "too_large": "too_large", "not_supported": "not_supported"}


class StudioRow(ConversationRow):
    source: Source
    # What the conversation cost the client, in the credits this platform bills (`Billing.credits_of_cost` of `cost_micro`);
    # None where the Studio bills nothing (`pays_in` is then `currency`: the client pays its own provider) or the cost is unknown.
    credits: int | None = None


PaysIn = Literal["credits", "currency"]   # What the client pays in: this platform's credits, or the provider's currency


class StudioConversations(_Out):
    items: list[StudioRow]
    next_cursor: str | None = None
    live: ConversationSourceState
    test: ConversationSourceState
    # Whether the live agent asks for the answer signal; None when it is not live or served before this, so a list
    # of answers it was unsure about is never shown as an empty success where nothing was estimated.
    signals: bool | None = None
    currency: str | None = None    # The live rows' `cost_micro` currency (the test rows' is the Studio's own)
    pays_in: PaysIn = "currency"
    # Per tag, the conversations of exactly the list that tag opens (these filters plus the tag), counted from records by the
    # served SQL and the test chats' own; None when a source cannot count exactly (a search, an agent served before tags)
    tag_counts: dict[str, int] | None = None
    live_tags: bool | None = None   # Whether the live agent reports tags (None when it was not asked)


Period = Literal["this_week", "last_week", "last_30_days"]


def period_days(period: Period, today: date) -> tuple[date, date]:
    """The first and last UTC day of a period: this week is Monday to today, last week the Monday to Sunday before it,
    the last 30 days end today."""
    if period == "last_30_days":
        return today - timedelta(days=29), today
    monday = today - timedelta(days=today.weekday())
    return (monday, today) if period == "this_week" else (monday - timedelta(days=7), monday - timedelta(days=1))


class StudioNumbers(_Out):
    """The numbers page of a live agent. `numbers` is the served agent's own count (None when it could not be read:
    `live` says why); `raised_waiting` is the Studio's own count of this agent's answers raised for review whose case is in no
    draft yet (`feedback_rows.count_raised`), a count of now, not of the period."""
    period: Period
    first_day: str
    last_day: str
    live: ConversationSourceState
    numbers: LiveNumbers | None = None
    raised_waiting: int
    credits: int | None = None     # `numbers.cost_micro` in credits, as the rows' (None without billing or a cost)
    pays_in: PaysIn = "currency"


class StudioTurn(TurnOut):
    # The state of this answer's item in the review set (the client's own flag or an import), or None.
    review_state: Literal["new", "drafted", "promoted", "dropped"] | None = None


class StudioConversation(ConversationDetail):
    source: Source
    turns: list[StudioTurn]


class StudioDetail(_Out):
    source: Source
    state: ConversationSourceState
    conversation: StudioConversation | None = None


class StudioCalls(_Out):
    """What the agent did for one answer (hosts/turn_calls.py), or why it could not be read."""
    source: Source
    state: ConversationSourceState
    calls: TurnCalls | None = None


def rewash_calls(found: TurnCalls) -> TurnCalls:
    """Calls this host did not read itself (a live agent's, through the deployer) through the Activity tab's redaction once
    more, every text field: the Studio shows nothing it has not redacted itself."""
    def washed(call):
        request = call.request
        if request is not None:
            request = request.model_copy(update={
                "method": admin_redact(request.method), "host": admin_redact(request.host), "path": admin_redact(request.path),
                "query": [[admin_redact(name), admin_redact(value)] for name, value in request.query],
                "headers": [admin_redact(name) for name in request.headers],
                "body": None if request.body is None else admin_redact(request.body)})
        return call.model_copy(update={"arguments": admin_redact(call.arguments), "request": request,
            "untrusted_response": admin_redact(call.untrusted_response),
            "reason": None if call.reason is None else admin_redact(call.reason)})
    return found.model_copy(update={"calls": [washed(call) for call in found.calls]})


class ConversationImportBody(BaseModel):
    """Which answer. Without `run_id` the host picks: the first answer with a thumbs down, else the first flagged, else the last.
    ("Raise for review"): `proper_answer` is the client's right answer; the host then makes the test case from it."""
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    run_id: Annotated[str, StringConstraints(pattern=r"\S", max_length=128)] | None = None
    proper_answer: ProperAnswer | None = None


class ConversationImported(_Out):
    status: Literal["imported"]
    feedback_id: str
    run_id: str
    rating: Literal["down", "flag"]


class RaisedFileBody(BaseModel):
    """A raised-answers file the client uploads, its text as read in the browser (`capabilities/quality/raised_file.py`)."""
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    content: Annotated[str, StringConstraints(max_length=raised_file.MAX_FILE_BYTES)]


class RaisedFileImported(_Out):
    """How many lines became review items (`raised` of them with the client's right answer) and how many this person had
    imported before."""
    status: Literal["imported"]
    imported: int
    raised: int
    already: int


def _pick(run_ids: list[str], ratings: dict[str, list[dict]]) -> str:
    """The answer an import without a run id takes: the first with a thumbs down, else the first flagged, else the last."""
    for wanted in ("down", "flag"):
        for run_id in run_ids:
            if any(rated["rating"] == wanted for rated in ratings.get(run_id, ())):
                return run_id
    return run_ids[-1]


def _read_query(filters: ConversationFilters) -> ReadQuery:
    """The Studio's filters as the served list takes them (dates back from the instants `conversation_filters` made)."""
    return ReadQuery.model_validate({
        "feedback": filters.feedback, "language": filters.language, "visitor": filters.visitor, "q": filters.q,
        "channel": filters.channel, "limit": filters.limit, "run": filters.run, "signal": filters.signal, "outcome": filters.outcome,
        "tag": filters.tag,
        "from": None if filters.since is None else filters.since.date().isoformat(),
        "to": None if filters.until is None else (filters.until - timedelta(days=1)).date().isoformat(),
        "cursor": None if filters.after is None else encode_cursor(*filters.after)})


RECONCILE_BUDGET_S = 8      # NET-NEW: a review read spends at most this long asking the live agents whether an imported answer still exists
RECONCILE_SESSIONS = 3      # NET-NEW: and asks about at most this many conversations


class LiveItems:
    """The Studio's one door to a live agent's conversations (reading them through the deployer) and the settling of what it
    kept from them. An imported live item keeps one exchange (`feedback.origin`); the served deployment owns retention and
    per-end-user erasure, so on the next read the Studio asks it whether the answer is still there, and when it is not (the
    conversation is not found, or its transcript no longer holds that run) the excerpt and the customer's comment are purged and
    the item is dropped. The served run id stays in `origin`, as the record that something was here."""

    def __init__(self, kernel, products, authenticator, service, *, golive=None, reader=None):
        if golive is None:
            from agentogami.hosts.golive import golive_for
            golive = golive_for(kernel, products, authenticator)
        self.kernel, self.service, self.golive = kernel, service, golive
        self.reader = reader or LiveReader(golive.root)

    async def read(self, principal: Principal, workspace_id: str, op: str, *, session_id: str | None = None,
                   query: ReadQuery | None = None, run_id: str | None = None):
        """(the workspace's live state, a state to tell the person, the deployer's answer): the second is None when there is an
        answer. Only a workspace whose Go live state is `live` is asked about at all."""
        state = await asyncio.to_thread(self.golive.state_of, workspace_id)
        if state is None or state.kind != "serve" or state.status != "live":
            return None, UNAVAILABLE["not_live"], None
        try:
            request = ReadRequest(request_id=read_request_id(), client_id=principal.client_id, workspace_id=workspace_id, op=op,
                                  session_id=session_id, query=query or ReadQuery(), requested_at=utc_now(), run_id=run_id)
        except ValidationError:
            raise NotFound("no conversation") from None      # a name that is no conversation's handle
        answer: LiveAnswer = await self.reader.read(request)
        if answer.reason is not None:
            return state, UNAVAILABLE[_REASON.get(answer.reason, "unavailable")], None
        return state, None, answer

    async def settle(self, principal: Principal, session_id: str, held: list[tuple[str, str]], answer: LiveAnswer) -> int:
        """Purge the items of one conversation (`held`: their feedback ids and served run ids) that the served agent no longer
        has, from its answer to a detail read. Returns how many were purged. A truncated transcript cannot say that an older run
        is gone, so it purges none of those."""
        if answer.status == 404:
            gone = [fid for fid, _ in held]
        elif answer.status == 200:
            try:
                served = read_reply(ConversationDetail, answer.body)
            except ValidationError:
                return 0
            present = {turn.run_id for turn in served.turns}
            gone = [fid for fid, run in held if run not in present and not served.truncated]
        else:
            return 0
        if not gone:
            return 0
        async with self.kernel.host.engine.begin() as conn:
            return await rows.purge_origin(conn, principal.client_id, principal.tenant_id, gone)

    async def held(self, principal: Principal, workspace_id: str, session_id: str | None = None) -> dict[str, list[tuple[str, str]]]:
        """The workspace's imported live items still in review, by served conversation: [(feedback id, served run id)]."""
        async with self.kernel.host.engine.connect() as conn:
            items = await rows.live_items(conn, principal.client_id, principal.tenant_id, workspace_id)
        grouped: dict[str, list[tuple[str, str]]] = {}
        for fid, session, run in items:
            if session_id is None or session == session_id:
                grouped.setdefault(session, []).append((fid, run))
        return grouped

    async def reconcile(self, principal: Principal, workspace_id: str | None) -> None:
        """On a read of the review set: ask about each conversation an imported live item came from (a few, within a time
        budget) and purge what the served agent no longer holds. Never raises for what it cannot find out; the items stay."""
        if workspace_id is None:
            return
        deadline = time.monotonic() + RECONCILE_BUDGET_S
        for session, held in list((await self.held(principal, workspace_id)).items())[:RECONCILE_SESSIONS]:
            if time.monotonic() > deadline:
                break
            try:
                _state, refusal, answer = await self.read(principal, workspace_id, "detail", session_id=session)
            except NotFound:
                continue
            if refusal is None:
                await self.settle(principal, session, held, answer)


async def read_period_numbers(read, principal: Principal, workspace_id: str, first: date, last: date) -> tuple[ConversationSourceState, LiveNumbers | None]:
    """The one read of a live agent's numbers for the UTC days `first` to `last`: the Conversations strip's `numbers` route and
    Home's digest (`hosts/home_digest.py`) both call it, so they never disagree. `read` is `LiveItems.read`. Returns the source's
    state and the served agent's own counts, or None when they could not be read (the state says why); counts for other days than
    asked are never taken as these days'."""
    query = ReadQuery.model_validate({"from": first.isoformat(), "to": last.isoformat()})
    _state, state, answer = await read(principal, workspace_id, "numbers", query=query)
    if answer is None:
        return state, None
    try:
        found = read_reply(LiveNumbers, answer.body) if answer.status == 200 else None
    except ValidationError:
        found = None
    if found is None or (found.first_day, found.last_day) != (first.isoformat(), last.isoformat()):
        return UNAVAILABLE["unavailable"], None
    return OK, found


def credits_in(billing, cost: int | None, currency: str | None) -> int | None:
    """A recorded cost as the credits the client pays (None without billing, a cost or a currency it converts)."""
    return None if billing is None or cost is None else billing.credits_of_cost(cost, currency)


def studio_conversations_router(kernel, products, authenticator, service, *, live=None, golive=None, reader=None,
                                billing=None) -> APIRouter:
    """The three routes (the module docstring). `service` is the feedback service (`is_person`, `import_live`, `record`);
    `reader` is the live path (`LiveReader` over the Go live spool; a test's fake deployer answers through the same files)."""
    from agentogami.hosts.api import bearer
    live = live or LiveItems(kernel, products, authenticator, service, golive=golive, reader=reader)
    router = APIRouter(prefix="/api/workspaces/{workspace_id}/conversations", tags=["conversations"])
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    workspace = Annotated[str, Path(pattern=_WORKSPACE)]
    session_path = Annotated[str, Path(min_length=1, max_length=255)]

    async def staff(principal: Principal, workspace_id: str, source: str | None = None) -> None:
        # The workspace first, as every route under /api/workspaces/{id} does (the tenancy sweep): a workspace that is another
        # owner's and one that does not exist are the same 404 for anyone, staff or not. its owner, a person the
        # deployment knows now, reads and acts on its conversations whether or not they are client staff (a customer never is,
        # ); a service principal is refused even on a workspace it owns.
        await asyncio.to_thread(products.owned, principal, workspace_id)
        if not await service.is_person(principal):
            raise HTTPException(403, "conversations are the agent owner's")
        if source is not None and source not in ("live", "test"):
            raise HTTPException(422, "a conversation is live or test")      # checked here, after the owner is known, not by the route

    live_read = live.read
    pays_in: Literal["credits", "currency"] = "currency" if billing is None else "credits"

    def credits_of(cost: int | None, currency: str | None) -> int | None:
        return credits_in(billing, cost, currency)

    async def test_chats(principal: Principal, workspace_id: str, session_id: str | None = None):
        """(summaries, texts per session) of the workspace's Try & runs chats; or the one session's runs, ratings, sources."""
        async with kernel.host.units(scope_of(principal)) as uow:
            associated = await associated_workspace_runs(uow, principal, workspace_id, source_session=f"agent:{workspace_id}")
            by_session: dict[str, list] = {}
            for run, _binding in sorted(associated, key=lambda pair: (pair[0].created_at, pair[0].run_id)):
                by_session.setdefault(run.session_id, []).append(run)
            if session_id is not None:
                by_session = {session_id: by_session[session_id]} if session_id in by_session else {}
            run_ids = [run.run_id for runs in by_session.values() for run in runs]
            ratings = await ratings_by_run(uow.session, uow.scope, run_ids)
            sources = await citations_by_run(uow.session, uow.scope, run_ids) if session_id is not None else {}
            estimates = await estimates_by_run(uow.session, uow.scope, run_ids)   # The agent's own estimates
        return by_session, ratings, sources, estimates

    async def test_measures(principal: Principal, run_ids: list[str]) -> tuple[dict[str, int], dict[str, int], str | None]:
        """The test chats' cost by run, reply time by run and the currency, from the Studio's own records."""
        async with kernel.host.units(scope_of(principal)) as uow:
            currency = await deployment_currency(uow.session, uow.scope, spec_currency_of(kernel))
            spent, timed = await spend_and_time_by_run(uow.session, uow.scope, run_ids, currency)
        return spent, timed, currency

    def summary_of(session_id: str, runs: list, ratings: dict[str, list[dict]], estimates=None,
                   measured: tuple[dict[str, int], dict[str, int], str | None] | None = None) -> Summary:
        given = [rated["rating"] for run in runs for rated in ratings.get(run.run_id, ())]
        marked = [(estimates or {}).get(run.run_id) for run in runs]
        spent, timed = (measured[0], measured[1]) if measured is not None else ({}, {})
        times = [timed[run.run_id] for run in runs if run.run_id in timed]
        tags = tuple(sorted({one.topic for one in marked if one is not None and one.topic is not None}))   
        return Summary(session_id=session_id, started=runs[0].created_at, last_active=runs[-1].created_at, turns=len(runs), tags=tags,
                       first_question=runs[0].input, subject="", up=given.count("up"), down=given.count("down"),
                       flag=given.count("flag"), channel="test",
                       unsure=sum(1 for one in marked if one is not None and (one.confidence == "low" or one.resolved == "no")),
                       reply_ms=round(statistics.median(times)) if times else None,
                       cost_micro=None if measured is None else sum(spent.get(run.run_id, 0) for run in runs))

    def texts_of(runs: list) -> list[str]:
        """What a person would read of these runs (the question, and the answer of a run that completed), redacted."""
        return shown_texts([TurnRow(run.run_id, run.created_at, run.status, run.input, run.result) for run in runs][-MAX_TURNS:])

    async def live_states(principal: Principal, run_ids: list[str]) -> dict[str, str]:
        """The review state of each imported live answer (an item named `live:<run>` of this person)."""
        if not run_ids:
            return {}
        async with kernel.host.units(scope_of(principal)) as uow:
            found = (await uow.session.execute(select(feedback.c.run_id, feedback.c.state).where(
                *in_scope(feedback, uow.scope), feedback.c.run_id.in_([f"live:{run_id}" for run_id in run_ids]),
                feedback.c.rating.in_(("down", "flag"))))).all()
        return {run_id[len("live:"):]: state for run_id, state in found}

    @router.get("", summary="The agent's conversations, live and test")
    async def listing(workspace_id: workspace, principal: actor, filters: Annotated[ConversationFilters, Depends(conversation_filters)],
                      source: Annotated[Literal["all", "live", "test"], Query()] = "all") -> JSONResponse:
        await staff(principal, workspace_id)
        test, live = OK, OK
        signals: bool | None = None
        test_rows: list[StudioRow] = []
        live_rows: list[StudioRow] = []
        more_test = more_live = False
        live_currency: str | None = None
        live_tags: bool | None = None
        counts: list[dict[str, int] | None] = []   # Each source's tag counts for these filters (without the tag)
        if source in ("all", "test"):
            try:
                by_session, ratings, _, estimates = await test_chats(principal, workspace_id)
            except (GuardViolation, NotFound) as refused:
                logger.warning("the test conversations of a workspace could not be read: %s", type(refused).__name__)
                test = UNAVAILABLE["unreadable"]
            else:
                measured = await test_measures(principal, [run.run_id for runs in by_session.values() for run in runs])
                found = [(summary_of(sid, runs, ratings, estimates, measured), runs) for sid, runs in by_session.items()]
                untagged = replace(filters, tag=None, after=None)
                counted: dict[str, int] = {}
                for summary, runs in found:
                    if summary.tags and matches(summary, texts_of(runs), untagged):
                        for tag in summary.tags:
                            counted[tag] = counted.get(tag, 0) + 1
                counts.append(counted)
                found = [(summary, runs) for summary, runs in found if matches(summary, texts_of(runs), filters)]
                found.sort(key=lambda pair: (pair[0].last_active, pair[0].session_id), reverse=True)
                more_test = len(found) > filters.limit
                test_rows = [StudioRow(source="test", credits=credits_of(summary.cost_micro, measured[2]), **row_of(summary, None).model_dump())
                             for summary, _ in found[:filters.limit]]
        if source in ("all", "live") and filters.channel != "test":
            _state, live, answer = await live_read(principal, workspace_id, "list", query=_read_query(filters))
            if answer is not None:
                try:
                    served = read_reply(ConversationList, answer.body) if answer.status == 200 else None
                except ValidationError:
                    served = None
                if served is None:
                    live = UNAVAILABLE["unavailable"]
                else:
                    live = OK
                    signals, live_currency = served.signals, served.currency
                    more_live = served.next_cursor is not None
                    live_rows = [StudioRow(source="live", credits=credits_of(row.cost_micro, served.currency),
                                           **{**row.model_dump(), "preview": admin_redact(row.preview)}) for row in served.items]
                    if filters.signal is not None and signals is not True:
                        # An agent served before the filter ignores it and lists everything; one without signals has none
                        live_rows, more_live = [], False
                    live_tags = served.tag_list is not None
                    counts.append(served.tag_counts if live_tags else None)
                    if filters.tag is not None and not live_tags:
                        # An agent served before tags ignores the filter and lists everything: none of it is that tag's
                        live_rows, more_live = [], False
        elif source in ("all", "live"):
            live = OK     # a Studio test chat filter asks the live source nothing
        merged = sorted(test_rows + live_rows, key=lambda row: (datetime.fromisoformat(row.last_active), row.session_id), reverse=True)
        page = merged[:filters.limit]
        cursor = None
        if page and (len(merged) > filters.limit or more_test or more_live):
            cursor = encode_cursor(datetime.fromisoformat(page[-1].last_active), page[-1].session_id)
        tag_counts = None
        if counts and all(each is not None for each in counts):
            tag_counts = {}
            for each in counts:
                for tag, n in each.items():
                    tag_counts[tag] = tag_counts.get(tag, 0) + n
        return JSONResponse(StudioConversations(items=page, next_cursor=cursor, live=live, test=test, signals=signals,
                                                currency=live_currency, pays_in=pays_in, tag_counts=tag_counts,
                                                live_tags=live_tags).model_dump(mode="json"))

    @router.get("/numbers", summary="The live agent's numbers for a period")
    async def numbers(workspace_id: workspace, principal: actor, period: Annotated[Period, Query()] = "this_week") -> JSONResponse:
        """Read-only. The counts come from the served agent's own SQL (`conversations.served_numbers`) through the deployer; the
        Studio adds only its own count of raised answers waiting. Nothing is mirrored or stored."""
        await staff(principal, workspace_id)
        first, last = period_days(period, kernel.clock().astimezone(timezone.utc).date())
        state, found = await read_period_numbers(live_read, principal, workspace_id, first, last)
        async with kernel.host.engine.connect() as conn:
            raised = await rows.count_raised(conn, principal.client_id, principal.tenant_id, workspace_id)
        return JSONResponse(StudioNumbers(period=period, first_day=first.isoformat(), last_day=last.isoformat(), live=state,
                                          numbers=found, raised_waiting=raised, pays_in=pays_in,
                                          credits=None if found is None else credits_of(found.cost_micro, found.currency)).model_dump(mode="json"))

    @router.get("/{source}/{session_id}", summary="One conversation, redacted")
    async def one(workspace_id: workspace, source: str, session_id: session_path, principal: actor) -> JSONResponse:
        await staff(principal, workspace_id, source)
        if source == "live":
            _state, refusal, answer = await live_read(principal, workspace_id, "detail", session_id=session_id)
            if refusal is not None:
                return JSONResponse(StudioDetail(source="live", state=refusal).model_dump(mode="json"))
            await live.settle(principal, session_id, (await live.held(principal, workspace_id, session_id)).get(session_id, []), answer)
            if answer.status == 404:
                raise NotFound("no conversation")
            try:
                served = read_reply(ConversationDetail, answer.body) if answer.status == 200 else None
            except ValidationError:
                served = None
            if served is None or served.session_id != session_id:
                return JSONResponse(StudioDetail(source="live", state=UNAVAILABLE["unavailable"]).model_dump(mode="json"))
            washed = rewash(served.turns)
            held = await live_states(principal, [turn.run_id for turn in washed])
            conversation = StudioConversation(**served.model_dump(exclude={"turns"}), source="live", turns=[
                StudioTurn(**turn.model_dump(), review_state=held.get(turn.run_id)) for turn in washed])
            return JSONResponse(StudioDetail(source="live", state=OK, conversation=conversation).model_dump(mode="json"))
        by_session, ratings, sources, estimates = await test_chats(principal, workspace_id, session_id)
        runs = by_session.get(session_id)
        if not runs:
            raise NotFound("no conversation")
        shown = runs[-MAX_TURNS:]
        turns = [TurnRow(run.run_id, run.created_at, run.status, run.input, run.result) for run in shown]
        base = detail_of(session_id, "test", "", None, turns, len(runs), ratings, sources, estimates=estimates)
        studio = [StudioTurn(**turn.model_dump(), review_state=next((rated["state"] for rated in ratings.get(turn.run_id, ())
                                                                      if rated["rating"] in ("down", "flag")), None))
                  for turn in base.turns]
        conversation = StudioConversation(**base.model_dump(exclude={"turns"}), source="test", turns=studio)
        return JSONResponse(StudioDetail(source="test", state=OK, conversation=conversation).model_dump(mode="json"))

    @router.get("/{source}/{session_id}/turns/{run_id}/calls", summary="What the agent did for one answer")
    async def calls(workspace_id: workspace, source: str, session_id: session_path,
                    run_id: Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,128}$")], principal: actor) -> JSONResponse:
        await staff(principal, workspace_id, source)
        if source == "live":
            _state, refusal, answer = await live_read(principal, workspace_id, "calls", session_id=session_id, run_id=run_id)
            if refusal is not None:
                return JSONResponse(StudioCalls(source="live", state=refusal).model_dump(mode="json"))
            if answer.status == 404:
                raise NotFound("no such answer in this conversation")
            try:
                served = read_reply(TurnCalls, answer.body) if answer.status == 200 else None
            except ValidationError:
                served = None
            if served is None or served.run_id != run_id:
                return JSONResponse(StudioCalls(source="live", state=UNAVAILABLE["unavailable"]).model_dump(mode="json"))
            return JSONResponse(StudioCalls(source="live", state=OK, calls=rewash_calls(served)).model_dump(mode="json"))
        by_session, _ratings, _sources, _estimates = await test_chats(principal, workspace_id, session_id)
        if run_id not in {run.run_id for run in by_session.get(session_id, ())}:
            raise NotFound("no such answer in this conversation")
        async with kernel.host.units(scope_of(principal)) as uow:
            found = await read_turn_calls(uow.session, uow.scope, run_id)
        return JSONResponse(StudioCalls(source="test", state=OK, calls=found).model_dump(mode="json"))

    async def import_body(request: Request, _principal: actor) -> ConversationImportBody:
        from agentogami.hosts.feedback import _parsed
        return await _parsed(request, ConversationImportBody)

    async def import_live(principal: Principal, workspace_id: str, session_id: str, body: ConversationImportBody) -> JSONResponse:
        """The answer chosen, as it was rated: a customer's thumbs down or a flag keeps its rating and its quoted comment; an
        answer nobody marked (or only liked) becomes the client's own flag. The text comes from the deployer's answer, never
        from the browser, so the item is what the served agent holds."""
        state, refusal, answer = await live_read(principal, workspace_id, "detail", session_id=session_id)
        if refusal is not None:
            return JSONResponse(refusal.model_dump(mode="json"), status_code=503)
        await live.settle(principal, session_id, (await live.held(principal, workspace_id, session_id)).get(session_id, []), answer)
        if answer.status == 404:
            raise NotFound("no conversation")
        try:
            served = read_reply(ConversationDetail, answer.body) if answer.status == 200 else None
        except ValidationError:
            served = None
        if served is None or served.session_id != session_id:
            return JSONResponse(UNAVAILABLE["unavailable"].model_dump(mode="json"), status_code=503)
        washed = rewash(served.turns)           # what is kept is redacted here too, whatever the served agent sent
        by_id = {turn.run_id: turn for turn in washed}
        marks = {turn.run_id: [rated.model_dump() for rated in turn.ratings] for turn in washed}
        run_id = body.run_id or _pick(list(by_id), marks)
        if run_id not in by_id:
            raise NotFound("no such answer in this conversation")
        turn = by_id[run_id]
        if turn.state != "done":
            raise HTTPException(409, "the answer is not finished")
        chosen = next((rated for wanted in ("down", "flag") for rated in turn.ratings if rated.rating == wanted), None)
        row = await service.import_live(
            principal, workspace_id=workspace_id, spec_hash=(state.serving or state.spec_ref).spec_hash, session_id=session_id,
            run_id=run_id, rating="flag" if chosen is None else chosen.rating,
            giver_kind="staff" if chosen is None else chosen.giver, comment=None if chosen is None else chosen.untrusted_comment,
            question=turn.question, answer=turn.answer, proper_answer=body.proper_answer)
        return JSONResponse(ConversationImported(status="imported", feedback_id=row["feedback_id"], run_id=run_id,
                                                 rating=row["rating"]).model_dump(mode="json"), status_code=201)

    @router.post("/raised-file", status_code=201, summary="Import a raised-answers file",
                 openapi_extra={"requestBody": {"required": True, "content": {"application/json": {
                     "schema": RaisedFileBody.model_json_schema()}}}})
    async def import_raised_file(workspace_id: workspace, principal: actor, request: Request) -> JSONResponse:
        """The client's upload of the file their container's console exported (or any file in its shape): each line becomes a
        review item of this agent, a raised answer when it has a right answer. The whole file or nothing; a wrong line is 422
        with its number. The workspace is checked before the body is read, so another person's workspace and one that does not
        exist answer the same, whatever the body (the tenancy sweep)."""
        from agentogami.hosts.feedback import _parsed
        await staff(principal, workspace_id)
        body: RaisedFileBody = await _parsed(request, RaisedFileBody)
        try:
            lines = raised_file.read_file(body.content)
        except raised_file.FileRefused as refused:
            return JSONResponse({"detail": refused.reason, "line": refused.line}, status_code=422)
        counts = await service.import_file(principal, workspace_id=workspace_id, lines=lines)
        return JSONResponse(RaisedFileImported(status="imported", **counts).model_dump(mode="json"), status_code=201)

    @router.post("/{source}/{session_id}/import", status_code=201, summary="Make this a test case")
    async def import_item(workspace_id: workspace, source: str, session_id: session_path, principal: actor,
                          body: Annotated[ConversationImportBody, Depends(import_body)]) -> JSONResponse:
        from agentogami.hosts.feedback import FeedbackBody
        await staff(principal, workspace_id, source)
        if source == "live":
            return await import_live(principal, workspace_id, session_id, body)
        by_session, ratings, _, _ = await test_chats(principal, workspace_id, session_id)
        runs = by_session.get(session_id)
        if not runs:
            raise NotFound("no conversation")
        run_ids = [run.run_id for run in runs]
        run_id = body.run_id or _pick(run_ids, ratings)
        if run_id not in run_ids:
            raise NotFound("no such answer in this conversation")
        row = await service.record(principal, giver_kind="staff", body=FeedbackBody(message_id=run_id, rating="flag"),
                                   once=True, switch=False, proper_answer=body.proper_answer)
        return JSONResponse(ConversationImported(status="imported", feedback_id=row["feedback_id"], run_id=run_id,
                                                 rating="flag").model_dump(mode="json"), status_code=201)

    return router
