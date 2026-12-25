"""03.04 decisions/listing (spec 03 sections 4.1-4.3; design section 7.4).

Run row first, approval CAS second, outbox last. Re-read after the run lock:
different approvals in one batch cannot both observe a last pending decision.
Only acknowledged COMMIT invokes the notification; durable rows survive callback
failure and lost acknowledgments without guessing whether resume happened.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from functools import partial
from types import MappingProxyType
from typing import Any

from sqlalchemy import select, tuple_

from agentogami.contracts import (Approval, ApprovalStatus, EffectClass, EventDraft, NotFound, Operation, PreparedAction, Principal,
                                PrincipalKind, Run, Scope, SecretUnavailable, SpecRejected, ToolSpec)
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.approval_rows import set_approval_status
from agentogami.kernel.policy.authority import DECLINED, CurrentAuthority, CurrentIdentity, narrow_requester
from agentogami.kernel.policy.consume import SELF_TEST_ACTOR_PREFIX, self_test_actor
from agentogami.kernel.policy.evaluation import single_use
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.policy.session_grants import can_issue, grant_facts, issue
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.repositories import APPROVAL_COLUMNS, ApprovalRepository, OperationRepository, in_scope, run_from_row

DecisionNotification = Callable[[str, Scope], Awaitable[None]]
MAX_NOTE_CHARS = 500  # reference mcp_approval_repo.py: failure_reason[:500].
MAX_APPROVAL_PAGE = 100  # NET-NEW: bound each database fetch and reviewer response to 100 rows.


class DecisionConflict(Exception):
    """A stale, nonpending, expired or unsupported decision; the host returns 409."""


class DecisionRefused(Exception):
    """The reviewer may read this approval but may not decide it (a named refusal); the host returns 403."""


class SessionAllowRefused(DecisionConflict):
    """A session allow asked for on a card that is approved only by itself (`evaluation.single_use`); the host returns 409
    with this text, nothing is written and the card stays pending for Allow once or Deny."""


class DecisionEnded(DecisionConflict):
    """A decision on a card nobody can answer any more: the spec its run is pinned to does not assemble on this release. The host
    returns 409 with this text; the card is not decided, its call never runs, and the run is ended (`_end_run`)."""

    def __init__(self) -> None:
        super().__init__(ENDED_BY_UPDATE)


class _CardEnded(Exception):
    def __init__(self, run: Run) -> None:
        self.run = run


PLATFORM_UPDATED = "platform_updated"   # the listing's `ended` of such a card
ENDED_BY_UPDATE = ("The platform was updated while this card waited, so it can no longer be answered. Nothing was done. "
                   "Ask again when you are ready.")
_log = logging.getLogger(__name__)


# The scope of a workspace/platform administrator, the same authority revisions.py (L200, L213) asks of
# whoever publishes a policy. Named here, not imported from the runtime, so policy keeps its layer.
ADMIN_SCOPE = "operator"


async def person_notes(uow: SqlUnitOfWork, *where) -> list[str]:
    """`dated_person_notes` without the times."""
    return [note for _, note in await dated_person_notes(uow, *where)]


async def dated_person_notes(uow: SqlUnitOfWork, *where) -> list[tuple[datetime, str]]:
    """(when, the note) of each note people wrote when they denied a card of their OWN run or asked for changes to it, oldest first: words
    of the person the run works for, as much as a message they typed. `where` narrows the runs or the approvals.

    Read from the decision rows alone, which only `decide` writes with these reasons, for a signed-in person: never from a tool's
    result or a model's text. Another reviewer's note is that reviewer's, and a self-test's decision (`decide_for_self_test`,
    reason `self_test`) is nobody's."""
    approvals, runs = tables.approvals, tables.runs
    notes = (await uow.session.execute(select(approvals.c.decided_at, approvals.c.note).join(runs, runs.c.run_id == approvals.c.run_id).where(
        *in_scope(approvals, uow.scope), *in_scope(runs, uow.scope), *where,
        approvals.c.status_reason.in_(("deny", "request_changes")), approvals.c.note.is_not(None),
        approvals.c.decided_by == runs.c.principal["subject_id"].astext,
    ).order_by(approvals.c.decided_at, approvals.c.approval_id))).all()
    return [(when, note) for when, note in notes if note.strip()]


def _is_final(unread: Exception | None) -> bool:
    """Whether an unreadable spec ends its card: this release no longer holds what the spec pins. A refusal that names something its owner
    can set right (its own key or model settings: a typed `run_failure_reason`; a missing secret) leaves the card waiting."""
    return isinstance(unread, SpecRejected) and getattr(unread, "run_failure_reason", None) is None


class ApprovalDecisions:
    def __init__(self, units: SqlUnitOfWorkFactory, authority: CurrentAuthority, *,
                 tools: Sequence[ToolSpec], clock: Callable[[], datetime],
                 approvals_decided: DecisionNotification, _surface_for_run=None, _own_trial=None, _end_run=None,
                 requester_decides: frozenset[str] = frozenset(), exact_tools: frozenset[str] = frozenset()) -> None:
        self.units, self.authority = units, authority
        # The tools approved only by their own exact card (a routed host reads each run's own from its surface)
        self.exact_tools = frozenset(exact_tools)
        # Tools whose card only the requester or an administrator may decide; others still list it.
        self.requester_decides = frozenset(requester_decides)
        self.tools = MappingProxyType({tool.name: tool for tool in tools})
        self.clock, self.approvals_decided = clock, approvals_decided
        # Host multispec routing: `async (uow, run) -> the run's assembled surface` (its registry and exact set), else `tools`
        self._surface_for_run = _surface_for_run
        # The Studio host's `async (run, operation) -> CurrentIdentity | None`: the run's requester as they are inside the run, when
        # the run is the workspace owner's own try-out of their agent and they may answer its card (`own_trial`)
        self._own_trial = _own_trial
        # The host's `async (run) -> None`: ends a waiting run whose card nobody can answer (`DecisionEnded`), spec-free
        self._end_run = _end_run
        self._named: set[str] = set()   # the spec hashes the log already named as unreadable

    async def _trial_requester(self, run: Run, operation: Operation, actor: Principal) -> CurrentIdentity | None:
        """The requester of `actor`'s own try-out (`_own_trial`), else None: a run of anyone else, or a host without the port."""
        if self._own_trial is None or (actor.tenant_id, actor.subject_id) != (run.tenant_id, run.principal.subject_id):
            return None
        found = await self._own_trial(run, operation)
        return found if found is not None and found.own_trial is True else None

    async def _waived(self, run: Run, operation: Operation, approval: Approval, actor: Principal) -> bool:
        """`actor` answers this card only because the run is their own try-out: its rule keeps the person who asked away. A session
        grant they gave themselves would end at the next call (`session_grants._validate_current`), so such a card offers and issues none."""
        return approval.reviewers.not_requester and await self._trial_requester(run, operation, actor) is not None

    async def _current(self, principal: Principal) -> CurrentIdentity:
        try:
            current = await self.authority.current(principal.client_id, principal.tenant_id, principal.subject_id)
            if current is not None and (
                current.principal.client_id, current.principal.tenant_id, current.principal.subject_id,
                current.principal.kind,
            ) == (principal.client_id, principal.tenant_id, principal.subject_id, principal.kind):
                return current
        except Exception:
            pass  # A failed identity check reveals no approval and authorizes nothing.
        raise NotFound("no eligible approval")

    async def _load(self, uow: SqlUnitOfWork, ids: Sequence[str]) -> dict[str, tuple[Approval, Operation, Run]]:
        """N3: the approvals `ids`, their operations and their runs, one scoped IN read each, validated by the same
        constructors as the repositories' `get`. A row any of the three lacks is left out (the caller skips it, as a
        `NotFound` from `_eligible` does)."""
        found, operations, runs = tables.approvals, tables.operations, tables.runs
        approvals = {row["approval_id"]: Approval.model_validate(dict(row)) for row in (await uow.session.execute(
            select(*APPROVAL_COLUMNS).where(found.c.approval_id.in_(ids), *in_scope(found, uow.scope)))).mappings()}
        ops = {row["op_id"]: Operation.model_validate(dict(row)) for row in (await uow.session.execute(
            select(operations).where(operations.c.op_id.in_([a.op_id for a in approvals.values()]),
                                     *in_scope(operations, uow.scope)))).mappings()}
        owners = {row["run_id"]: run_from_row(row) for row in (await uow.session.execute(
            select(runs).where(runs.c.run_id.in_({o.run_id for o in ops.values()}), *in_scope(runs, uow.scope)))).mappings()}
        return {approval_id: (approval, ops[approval.op_id], owners[ops[approval.op_id].run_id])
                for approval_id, approval in approvals.items()
                if approval.op_id in ops and ops[approval.op_id].run_id in owners}

    async def _eligible(self, uow: SqlUnitOfWork, approval: Approval, actor: Principal,
                        tools: dict | None = None, loaded: tuple[Operation, Run] | None = None) -> tuple[Operation, Run]:
        """`tools`, a listing's or one decision's cache, keeps each spec's assembled surface (`_surface`): the assembled-tool
        check (a JSON schema for every tool of the spec) runs once per listing and spec, not once per row (N3), and once per
        decision. `loaded` is the row's operation and run, which the listing read in bulk; `decide` passes none and reads and
        checks its own row every time."""
        if loaded is None:
            operation = await OperationRepository(uow.session, uow.scope).get(approval.op_id)
            run = await uow.runs.get(operation.run_id)
        else:
            operation, run = loaded
        # Host multispec routing resolves only this persisted run's declaration.
        # Current authority checks remain AFTER this awaited assembly/read.
        # A spec that does not assemble here leaves the stored facts alone to judge by: who may see the row is decided below as for
        # any other, no tool of another spec stands in for its own, and `decide` refuses the row (`_unreadable`).
        tools = {} if tools is None else tools
        unread = await self._unreadable(uow, run, tools)
        tool = None if unread is not None else await self._tool(uow, run, operation, tools)
        reviewer = await self._current(actor)
        if reviewer.principal.kind is not PrincipalKind.USER:
            raise NotFound("no eligible approval")
        if (operation.effect is EffectClass.EXECUTE or operation.preconditions.get("requires_client_staff") is True
                ) and reviewer.client_staff is not True:
            raise NotFound("no eligible approval")
        # 04.81: requester comes from the stored run. Reviewer authentication
        # above remains strict; derived triggers receive no reviewer roles.
        trial = None
        try:
            # The person who tries their own agent in Studio answers the card of their own call, there and nowhere else
            trial = await self._trial_requester(run, operation, actor)
            requester = narrow_requester(run.principal, trial or await self.authority.current(
                run.client_id, run.tenant_id, run.principal.subject_id))
        except Exception:
            requester = None
        if requester is None:
            raise NotFound("no eligible approval")
        if (approval.requested_by != run.principal.subject_id or (unread is None and (
                tool is None or tool.version != operation.tool_version or not tool.scopes <= requester.principal.scopes))):
            raise NotFound("no eligible approval")
        rule = approval.reviewers
        if rule.count != 1:
            raise NotFound("no eligible approval")  # No durable multi-vote store in v1.
        if rule.subject_id is not None:
            if (rule.subject_id != approval.requested_by or actor.subject_id != rule.subject_id or
                    operation.reason != "no_progress" or run.parent_run_id is not None or
                    run.principal.kind.value != "user"):
                raise NotFound("no eligible approval")
        elif not (rule.roles & reviewer.roles) or (rule.not_requester and actor.subject_id == approval.requested_by
                                                   and trial is None):
            raise NotFound("no eligible approval")
        return operation, run

    async def _unreadable(self, uow, run, tools) -> Exception | None:
        """Why the spec `run` is pinned to does not assemble on this host now (a release changed what it pins, a key is missing), or
        None. Read once per spec in a listing or a decision (`tools`, their cache). One such run never fails a listing of the others."""
        if self._surface_for_run is None:
            return None
        key = ("unreadable", run.client_id, run.spec_hash)
        if key not in tools:
            try:
                await self._surface(uow, run, tools)
                tools[key] = None
            except (SpecRejected, SecretUnavailable) as refused:
                tools[key] = refused
                if run.spec_hash not in self._named:
                    self._named.add(run.spec_hash)
                    _log.warning("the cards of run %s are listed from their stored rows alone: its spec does not assemble (%s): %s",
                                 run.run_id, run.spec_hash[:12], refused)
        return tools[key]

    async def _surface(self, uow, run, tools=None):
        """The run's assembled surface, through `_surface_for_run`, once per spec in a listing or a decision (`tools` is their
        cache): the tool lookup and the exact set share it, so a listing assembles each spec once (N3)."""
        if tools is None:
            return await self._surface_for_run(uow, run)
        key = (run.client_id, run.spec_hash)
        if key not in tools:
            tools[key] = await self._surface_for_run(uow, run)
        return tools[key]

    async def _tool(self, uow, run, operation, tools=None):
        if self._surface_for_run is None:
            return self.tools.get(operation.tool)
        return (await self._surface(uow, run, tools)).registry.resolve(operation.tool)

    async def _single_use(self, uow, run, operation, tools=None) -> bool:
        """Whether this approval's call is approved only by its own card (`evaluation.single_use`, the rule admission
        applies), read from the run's own assembly: such a card never offers or issues a session grant."""
        tool = await self._tool(uow, run, operation, tools)
        exact = self.exact_tools if self._surface_for_run is None else (await self._surface(uow, run, tools)).exact_approval
        data = operation.model_dump(mode="json")
        prepared = PreparedAction(call_key=(operation.run_id, operation.tool_call_id),
                                  **{name: data[name] for name in PreparedAction.model_fields if name != "call_key"})
        return tool is not None and single_use(tool, prepared, frozenset(exact))

    async def list_pending(self, actor: Principal, *, limit: int = MAX_APPROVAL_PAGE,
                           offset: int = 0) -> tuple[list[dict[str, Any]], int | None]:
        """Page eligible rows only; one eligible lookahead determines continuation.

        Scan candidates in bounded chunks without exposing their count or scan
        position. Hidden rows never consume the public offset, limit or next link.
        """
        if not 1 <= limit <= MAX_APPROVAL_PAGE or offset < 0:
            raise ValueError("invalid approval page")
        return await self._list_pending(actor, limit=limit, offset=offset)

    async def _list_pending(self, actor: Principal, *, limit: int | None,
                            offset: int = 0) -> tuple[list[dict[str, Any]], int | None]:
        """05.28's private full read keeps one keyset scan and unit of work.

        Public list_pending retains its bounded, eligible-offset contract.
        limit=None is internal aggregation only; every database fetch still
        uses MAX_APPROVAL_PAGE and precisely the same current eligibility.
        This is a live read, not a global snapshot of concurrent decisions.
        """
        async with self.units(scope_of(actor)) as uow:
            query = select(tables.approvals.c.approval_id, tables.approvals.c.expires_at).where(
                *in_scope(tables.approvals, uow.scope), tables.approvals.c.status == "pending",
                tables.approvals.c.expires_at > self.clock(),
            ).order_by(tables.approvals.c.expires_at, tables.approvals.c.approval_id).limit(MAX_APPROVAL_PAGE)
            result = []
            skipped = 0
            cursor = None
            tools: dict = {}      # N3: what this listing resolved already, per (spec, tool name)
            revision, revision_read = None, False
            while True:
                chunk = query
                if cursor is not None:
                    chunk = query.where(tuple_(tables.approvals.c.expires_at, tables.approvals.c.approval_id) > cursor)
                candidates = (await uow.session.execute(chunk)).all()
                loaded = await self._load(uow, [candidate.approval_id for candidate in candidates]) if candidates else {}
                if loaded and not revision_read:
                    # The shared policy lock is taken first and held to the end of this unit, so no publication can land
                    # between rows or between this read and the grant facts below: one read is the revision of every
                    # row, and one lock round trip serves the listing (N3).
                    revision, revision_read = await current_revision(uow), True
                # The per-row grant reads of can_issue, once for the page (its facts feed this advisory flag only),
                # read under that lock as the per-row reads were.
                facts = await grant_facts(uow, [run for _, _, run in loaded.values()]) if loaded else None
                for candidate in candidates:
                    if candidate.approval_id not in loaded:
                        continue   # decided or erased since the page was read
                    approval, operation, run = loaded[candidate.approval_id]
                    try:
                        operation, run = await self._eligible(uow, approval, actor, tools, (operation, run))
                    except NotFound:
                        continue
                    if skipped < offset:
                        skipped += 1
                        continue
                    if limit is not None and len(result) == limit:
                        return result, offset + limit
                    # Advisory snapshot only: no grant is written here. decide
                    # rechecks current authority and issue under its own locks.
                    # A run whose spec cannot be read is offered nothing that spec decides.
                    unread = await self._unreadable(uow, run, tools)
                    allow_for_session = (unread is None and revision is not None and not await self._single_use(uow, run, operation, tools)
                                         and not await self._waived(run, operation, approval, actor)
                                         and await can_issue(uow, run, operation, approval, actor, revision, facts))
                    result.append({**approval.model_dump(mode="json"), "run_id": operation.run_id,
                                   "tool": operation.tool, "description": operation.description,
                                   "args": operation.model_dump(mode="json")["args"], "resource_key": operation.resource_key,
                                   "allow_for_session": allow_for_session,
                                   "ended": PLATFORM_UPDATED if _is_final(unread) else None,
                                   "own_trial": unread is None and operation.effect is not EffectClass.READ
                                                and await self._trial_requester(run, operation, actor) is not None})
                if len(candidates) < MAX_APPROVAL_PAGE:
                    return result, None
                last = candidates[-1]
                cursor = (last.expires_at, last.approval_id)

    # The person who started the work, or an administrator, decides its card; a peer with the same role
    # still reads it (list_pending is unchanged). reference does the same: a pending approval is fetched by its owner's
    # user_id only (mcp_approval_repo.py:get_any L57, chat.py:resume_mcp_approval L728-729) and the admin flag is the
    # user's ADMIN role (chat.py L734, chat_service.py L2087), @feat/agentic-loop-improvement-2026-10-05.
    async def _check_decider(self, approval: Approval, operation: Operation, actor: Principal) -> None:
        if operation.tool not in self.requester_decides or actor.subject_id == approval.requested_by:
            return
        if ADMIN_SCOPE in (await self._current(actor)).principal.scopes:
            return
        raise DecisionRefused(
            f"only the person who started this ({operation.tool}) or a workspace administrator may decide its card; "
            f"{actor.subject_id} may read it but not approve or deny it")

    
    # MCPApprovalRepository.claim_pending (122-149), with changes: run serialization,
    # current authority, revision CAS through policy's sole writer, transactional event.
    async def decide(self, approval_id: str, actor: Principal, decision: str, revision: int,
                     note: str | None = None, digest: str | None = None) -> Approval:
        """RF-53: `digest`, when the reviewer's screen sends it, is the digest of the action it showed; another
        digest is a conflict and changes nothing, so a decision binds to the content shown as well as to its revision.

        A card whose run is pinned to a spec this release cannot assemble takes no decision, not even a Deny (the run could not go on
        with either): `DecisionEnded`, and the run ends with its card (`_end_run`). It never runs under another spec's tools."""
        try:
            return await self._decide(approval_id, actor, decision, revision, note, digest)
        except _CardEnded as stop:   # the unit is rolled back: nothing of the decision was written
            _log.warning("approval %s of run %s was not decided (%s by %s): the run's spec no longer assembles, and the run is ended",
                         approval_id, stop.run.run_id, decision, actor.subject_id)
            if self._end_run is not None:
                await self._end_run(stop.run)
            raise DecisionEnded() from None

    async def _decide(self, approval_id, actor, decision, revision, note, digest) -> Approval:
        if type(revision) is not int or revision < 0 or (note is not None and (
            not isinstance(note, str) or len(note) > MAX_NOTE_CHARS or "\x00" in note
        )):
            raise ValueError("invalid decision revision or note")
        if note is not None:
            note.encode("utf-8")
        if actor.subject_id.startswith(SELF_TEST_ACTOR_PREFIX):
            # WR1 review (A1): that actor is the self-test's own record; no person's decision may take its form, so the
            # row would be accepted here and refused when the call runs (consume), with no reason shown.
            raise DecisionRefused(f"the id {actor.subject_id} starts with `{SELF_TEST_ACTOR_PREFIX}`, which the platform "
                                  "keeps for the build's self-test, so it cannot decide a card")
        async with self.units(scope_of(actor)) as uow:
            repo = ApprovalRepository(uow.session, uow.scope)
            initial = await repo.get(approval_id)  # scope before existence or details
            operation = await OperationRepository(uow.session, uow.scope).get(initial.op_id)
            locked_run = (await uow.session.execute(select(tables.runs).where(
                tables.runs.c.run_id == operation.run_id, *in_scope(tables.runs, uow.scope),
            ).with_for_update())).mappings().first()
            if locked_run is None:
                raise NotFound('no eligible approval')
            approval = await repo.get(approval_id)  # READ COMMITTED after waiting
            assembled: dict = {}   # one assembled surface for this decision (the tool and, the exact set)
            operation, run = await self._eligible(uow, approval, actor, assembled)
            await self._check_decider(approval, operation, actor)
            from agentogami.kernel.policy.workspace_publication import stage_locked_run
            stage_locked_run(uow, locked_run)
            if approval.revision != revision or approval.status is not ApprovalStatus.PENDING:
                raise DecisionConflict("stale approval revision or nonpending approval")
            if digest is not None and digest != approval.digest:
                raise DecisionConflict("the action shown is not this approval's action")
            if approval.expires_at <= self.clock():
                raise DecisionConflict("approval expired")
            if (unread := await self._unreadable(uow, run, assembled)) is not None:
                raise _CardEnded(run) if _is_final(unread) else unread
            if decision == "approve_for_session" and (await self._single_use(uow, run, operation, assembled)
                                                      or await self._waived(run, operation, approval, actor)):
                # The refusal is recorded in the host log (a refused decision writes no row); the card stays pending
                _log.warning("session allow refused: approval %s of %s by %s is approved only by its own card",
                             approval_id, operation.tool, actor.subject_id)
                raise SessionAllowRefused(f"this card ({operation.tool}) is approved once, for exactly what it shows: "
                                          "Allow for this session is not offered for it; choose Allow once or Deny")
            if decision == "approve_for_session":
                revision_row = await current_revision(uow)
                # Publication can have held the lock while authority changed.
                operation, run = await self._eligible(uow, approval, actor, assembled)
                if (revision_row is None or approval.expires_at <= self.clock()
                        or await issue(uow, run, operation, approval, actor, revision_row) is None):
                    raise DecisionConflict("session grant is not permitted")
                if approval.expires_at <= self.clock():
                    raise DecisionConflict("approval expired during session grant issuance")
            statuses = {"approve": ApprovalStatus.APPROVED, "approve_for_session": ApprovalStatus.APPROVED,
                        "deny": ApprovalStatus.DENIED,
                        "request_changes": ApprovalStatus.SUPERSEDED}
            if decision not in statuses:
                # 03.30 owns atomic session grant issuance; never downgrade to once.
                raise DecisionConflict("unsupported approval decision")
            changed = await set_approval_status(uow, approval_id, expected_revision=revision,
                status=statuses[decision], decided_by=actor.subject_id, note=note,
                status_reason="request_changes" if decision == "request_changes" else decision,
                decided_at=self.clock())
            if changed is None:
                raise DecisionConflict("stale approval revision")
            emit(uow, EventDraft(type="approval.decided", run_id=run.run_id, op_id=approval.op_id,
                                segment_id=None, attempt_id=None,
                                payload={"approval_id": approval_id, "decision": decision,
                                         "revision": changed.revision, "decided_by": actor.subject_id}))
            if not await repo.list_pending(run_id=run.run_id):
                uow.after_commit(partial(self.approvals_decided, run.run_id, uow.scope))
        return changed


SELF_TEST_NOTE = ("Decided by the self-test under the client's build approval: this write goes to a stand-in of the "
                  "client's API built from its description, never to their system.")
# The note of a card the self-test declined for a case that declares "staff reject": the words the resumed run reads as the
# tool's result (approval_resume shows a declined card's note), the resume's own words for a declined card, so the agent meets a
# denial exactly as from a person; the actor, never the note, marks the row as the self-test's
SELF_TEST_REJECT_NOTE = DECLINED


async def decide_for_self_test(units: SqlUnitOfWorkFactory, scope: Scope, approval_id: str, *, build_approval_id: str,
                               eligible: Callable[[Approval, Operation, Run], Awaitable[bool]],
                               clock: Callable[[], datetime], approvals_decided: DecisionNotification,
                               answer: str = "approve") -> Approval | None:
    """WR1 (manager decision, round 2): the self-test approves one pending card of its own case run under
    the client's build approval, when the trusted self-test host's `eligible` says the call is a connector write that
    reaches only the fake of the client's API. The row records the actor `self-test:build-approval:<id>` and a note, so
    it is never mistaken for a person's decision; `consume` accepts it only inside that self-test. None when the card is
    not pending, expired or not eligible (it then waits, and the case is graded from the pause). The same run lock, CAS
    and event as `ApprovalDecisions.decide`.
    `answer` is the case's declared staff answer (part of its made-up world, never a person's): "reject" writes DENIED
    with the same actor and status_reason, and the run resumes with the denial as the tool's result, as a person's would
    (its note is the resume's own words for a declined card, `SELF_TEST_REJECT_NOTE`)."""
    if answer not in ("approve", "reject"):
        raise ValueError("a self-test answers a card approve or reject")
    async with units(scope) as uow:
        repo = ApprovalRepository(uow.session, uow.scope)
        initial = await repo.get(approval_id)
        operation = await OperationRepository(uow.session, uow.scope).get(initial.op_id)
        locked_run = (await uow.session.execute(select(tables.runs).where(
            tables.runs.c.run_id == operation.run_id, *in_scope(tables.runs, uow.scope),
        ).with_for_update())).mappings().first()
        if locked_run is None:
            return None
        run = run_from_row(locked_run)
        approval = await repo.get(approval_id)
        if (approval.status is not ApprovalStatus.PENDING or approval.expires_at <= clock()
                or await eligible(approval, operation, run) is not True):
            return None
        actor = self_test_actor(build_approval_id)
        reject = answer == "reject"
        changed = await set_approval_status(uow, approval_id, expected_revision=approval.revision,
            status=ApprovalStatus.DENIED if reject else ApprovalStatus.APPROVED, decided_by=actor,
            note=SELF_TEST_REJECT_NOTE if reject else SELF_TEST_NOTE, status_reason="self_test", decided_at=clock())
        if changed is None:
            return None
        emit(uow, EventDraft(type="approval.decided", run_id=run.run_id, op_id=approval.op_id, segment_id=None,
                             attempt_id=None, payload={"approval_id": approval_id, "decision": "deny" if reject else "approve",
                                                       "revision": changed.revision, "decided_by": actor}))
        if not await repo.list_pending(run_id=run.run_id):
            uow.after_commit(partial(approvals_decided, run.run_id, uow.scope))
    return changed
