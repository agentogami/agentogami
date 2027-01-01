"""The run lifecycle (design section 7.1; runtime-hosts.md section 4). 02.30 builds `Runtime.start`; claim, fence
and renew (02.31; the worker side, below `start`), execute (02.32), the stopping rule (02.33), cancel and inspect
(02.34), and recover and resume (02.35) extend the same class.

`start` is one unit of work in the principal's client and tenant (design section 7.1 L541-553, I10 L531):

1. dedupe: the `run_requests` row keyed by client, tenant, subject and request key, with the fingerprint of
   the start's body. The same key with the same body is the same run, with another body
   `Conflict(request_key_reused)`. A replay resolves before the session is looked at, so a client that lost
   the answer to its start gets its run back even while that run holds the session;
2. the session's nonterminal run (at most one, I10) is locked until COMMIT;
3. ownership, decided by the locked row: a session belongs to the subject that started its first
   run. If the locked run is another subject's, the session does not exist for the caller (`NotFound`,
   404), before the run, its status or `supersede` is looked at, so they are never named to the caller or
   acted on. Only when no run is locked is the owner read, unlocked, from the session's latest ended run.
   For the owner, the locked run is `Conflict(session_busy)` naming it and its status. With `supersede`,
   an `interrupted` (stage 2 has no operations, so it is always clean) or `waiting_approval` run is
   cancelled in this transaction, through `reject_pending`; a `running` or `admitted` run is
   `Conflict(cancel_first)` (a worker may hold it), a `needs_reconciliation` run `Conflict(resolve_first)`.
   Two starts on a session with no run both find nothing to lock; the partial unique index
   `uq_runs_nonterminal_session` refuses the second insert, and the unit of work names the winner
   (`Conflict(session_busy)`), which is `NotFound` again if the winner is another subject's;
4. the run, `admitted` at generation 0, with the spec hash and core release, the principal, policy's root
   scope, its absolute deadline and the policy revision, and the input; its root-run budget row
   (`open_root_scope`); `run.admitted`.

Any refusal raises before COMMIT, so the unit rolls back and nothing is written; without the store the start
is `StateUnavailable` (the unit translates it).

`execute` (02.32) drives a claimed run on the SDK's own loop (`Agent.iter` and `AgentRun.next`); see its
docstring for the two fenced units it commits around every model response, the frontier and the checkpoint,
and for how the segment ends (02.33, `_end`): completed, `limit_reached(reason)` or cancelled at a stop, failed
on an error, each with its persisted partial output and `reject_pending` in the same transaction. `result`
(02.33) reads what a run came to as a `RunResult`.

`recover` (02.35, the scanner's) takes back a `running` run whose lease ran out: generation + 1, so the old
worker's next fenced write is `StaleGeneration`, and `interrupted` (`cancelled` when a cancel was asked for).
`resume` (02.35) marks an `interrupted` run for the next `claim`, once the release can read what it wrote; the
claimed run then goes on from its own stored messages (design section 8.6): every dangling call goes through the
SDK's continuation and dispatch as a new call would (a READ runs again, a write is evaluated as a new call), a
stored final answer is handled as the SDK handles a response, and no tool result is ever invented.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from importlib.metadata import version
from typing import Any, cast
from contextvars import ContextVar
from uuid import uuid4

from pydantic_ai import Agent, AgentRun, CallToolsNode
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, RetryPromptPart, SystemPromptPart, ToolReturnPart, UserPromptPart
from pydantic_ai.tools import DeferredToolRequests, ToolDenied
from pydantic_ai.usage import UsageLimits
from pydantic_core import to_jsonable_python
from pydantic_graph import End
from sqlalchemy import ColumnElement, and_, case, exists, func, insert, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError

import agentogami.contracts as contracts
from agentogami.contracts import (
    TERMINAL_RUN_STATUSES,
    AgentAssembler,
    BudgetScopeKind,
    Cancelled,
    Conflict,
    ConflictKind,
    EventDraft,
    EventType,
    GovernanceBypass,
    GuardViolation,
    IncompatibleContract,
    KernelStop,
    LimitReached,
    LimitReason,
    NotFound,
    OutputSpec,
    PendingRejector,
    Principal,
    PrincipalKind,
    ReadAudit,
    Run,
    RunDeps,
    RunFence,
    RunIdentity,
    RunRequest,
    RunResult,
    RunStatus,
    RunTally,
    Scope,
    SpecRef,
    StaleGeneration,
    StateUnavailable,
    ToolDenial,
    VerificationStatus,
)
from agentogami.kernel.events.stated import merged_requests
from agentogami.kernel.budget import (
    CANCELLED,
    Budget,
    Emit,
    ProgressCall,
    ProgressResult,
    ProgressStop,
    Refused,
    log_run_cache_usage,
    open_root_scope,
    summary_due,
    summary_request,
)
from agentogami.kernel.events.answer_signal import split_signal, within_tags
from agentogami.kernel.events.result_insert import final_answer, strip_markers
from agentogami.kernel.events.deltas import DeltaChannel
from agentogami.kernel.events.outbox import prepare_payload
from agentogami.kernel.events.pasted_keys import mask_pasted_keys
from agentogami.kernel.events.redact import redact_result
from agentogami.kernel.events.registry import OUTPUT_INVALID, RUN_FAILURE_REASONS
from agentogami.kernel.events.answer_schema import OutputInvalid, check_answer, object_text
from agentogami.kernel.events.tool_progress import tool_progress_scope
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.conversation import (
    attachment_refs_checked, authorize_attachment_refs, check_conversation_owner,
)
from agentogami.kernel.runtime.execution import (
    StreamDeltas,
    decode_history,
    partial_output,
    progress_call,
    stored_payload,
    unanswered_calls,
    without_nul,
)
from agentogami.kernel.runtime.approval_resume import ApprovalBinding, answered_in_words, stored_decisions
from agentogami.kernel.runtime.compatibility import (
    _UnreadableSDKHistory, claimable_contract_origin, require_contract_origin,
)
from agentogami.kernel.runtime.inspection import OPERATOR_SCOPE, RunInspection, read_inspection, root_usage
from agentogami.kernel.runtime.lease import RunLease, SegmentEnded
from agentogami.kernel.runtime.ports import AgentCheck, ChildAuthorization, ExecuteTools, PollingTools, RootScope, RunEnd, RunSpecResolver, VerificationStatusRead
from agentogami.kernel.runtime.stop import RunStop
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.advisory import BUSY_RETRIES, LockBusy, bound_lock_waits, busy, lock_timed_out
from agentogami.kernel.state.erased import RunErased, erased_receipt, require_not_erased
from agentogami.kernel.state.repositories import ApprovalRepository, OperationRepository, run_from_row
from agentogami.kernel.state.request_keys import request_key_digest

_TERMINAL = sorted(status.value for status in TERMINAL_RUN_STATUSES)

# runtime-hosts.md section 4 "Defaults": a lease of 30 s (the host's `HostSettings.lease_s`, 02.40, which
# the host's `open_kernel` passes in; runtime cannot import the hosts).
LEASE_S = 30.0

# design section 7.1 step 2 (the manager's reading): what `supersede` does to the session's nonterminal run.
_SUPERSEDABLE = frozenset({RunStatus.INTERRUPTED, RunStatus.WAITING_APPROVAL})
_SUPERSEDE_REFUSED = {
    RunStatus.ADMITTED: ConflictKind.CANCEL_FIRST,
    RunStatus.RUNNING: ConflictKind.CANCEL_FIRST,
    RunStatus.NEEDS_RECONCILIATION: ConflictKind.RESOLVE_FIRST,
}

# runtime-hosts.md section 4 "Transitions": the runs no worker holds, which a cancel ends `cancelled` at once (02.34).
_NOT_HELD = frozenset({RunStatus.ADMITTED, RunStatus.INTERRUPTED, RunStatus.WAITING_APPROVAL,
                       RunStatus.NEEDS_RECONCILIATION})  # 03.13: unknown operations survive the run's cancel

# runtime-hosts.md section 5 row 02.32 and compose's engine docstring: runtime passes this at `iter()`, since a
# token count is a provider request outside the budget (`GovernedModel.count_tokens` refuses one anyway). Every limit
# is None, set here rather than left to the SDK's defaults (`request_limit` is 50 there, pydantic_ai 1.107.1
# `usage.py:UsageLimits` L272): a run's limits are the kernel's (design section 9; budget's admission and the
# frontier's count), so the SDK never stops a run before them (the 02.65 review's O1).
_USAGE_LIMITS = UsageLimits(
    request_limit=None,
    tool_calls_limit=None,
    input_tokens_limit=None,
    output_tokens_limit=None,
    total_tokens_limit=None,
    count_tokens_before_request=False,
)

# `run.failed`'s `error` for a run whose last response left a call unanswered (a deferred call: spec 03 makes it
# `waiting_approval`); every other failure names its error's class.
_PENDING_CALLS = "pending_calls"
# The `kind` of the `progress.notice` that holds the file names a Home turn said are in its message box (`_admit`)
CARRIED_FILES = "carried_files"

# The SDK this release drives, read once at import (as compose's `_SDK_VERSION`): a resumed run's stored messages
# must decode under it (design section 12.6 L1311: "a readable message format"; runtime-hosts.md L132), whichever
# version wrote them (`messages.sdk_version`, kept as evidence and named when they do not).
_SDK_VERSION = version("pydantic-ai-slim")

# What `resume` refuses a run that is not `interrupted` with (resume is explicit, and only an interrupted
# run resumes in stage 2): a run still going holds its session (`session_busy`, naming it and its status, as
# `start` does); a run that waits on a decision has it resolved first (`resolve_first`); an ended run never
# resumes (`not_resumable`, the manager's ruling D1 on the 02.35 review).
_RESUME_REFUSED = {
    RunStatus.ADMITTED: ConflictKind.SESSION_BUSY,
    RunStatus.RUNNING: ConflictKind.SESSION_BUSY,
    RunStatus.WAITING_APPROVAL: ConflictKind.RESOLVE_FIRST,
    RunStatus.NEEDS_RECONCILIATION: ConflictKind.RESOLVE_FIRST,
    **{status: ConflictKind.NOT_RESUMABLE for status in TERMINAL_RUN_STATUSES},
}

# The event of each status a segment's end gives the run (state-events.md: runtime emits `run.*`).
_RUN_ENDED = {
    RunStatus.COMPLETED: EventType.RUN_COMPLETED,
    RunStatus.LIMIT_REACHED: EventType.RUN_LIMIT_REACHED,
    RunStatus.FAILED: EventType.RUN_FAILED,
    RunStatus.CANCELLED: EventType.RUN_CANCELLED,
}

_log = logging.getLogger(__name__)

# The scope of the run whose agent is being assembled (`_drive`), for a trusted host's per-tenant model choice (the composer's
# `_model_choice_for` hook reads it; hosts/byok_runtime.py): one spec, such as the resident brain's, serves many tenants. None outside
# a run's assembly.
ASSEMBLY_SCOPE: ContextVar[contracts.Scope | None] = ContextVar("agentogami_assembly_scope", default=None)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _hidden(subject_id: str, actor: Principal) -> bool:
    """Whether the run of `subject_id` is hidden from `actor`, as a `NotFound` (a session belongs to the
    subject who started it, and other subjects get 404 on its runs unless they hold the operator scope). The run is
    already in the actor's client and tenant (`scope_of`): another tenant's run is not found at all."""
    return subject_id != actor.subject_id and OPERATOR_SCOPE not in actor.scopes


# Ported from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py (L643-649, the
# `idempotency_fingerprint` of a `POST /v1/runs` body), with changes: the fields are the start's arguments
# (session, input, supersede, mode; runtime-hosts.md section 4), not the HTTP body. sha256 over canonical
# JSON is the same in every process, which `hash()` is not.
def request_fingerprint(session_id: str, input: str, supersede: bool, mode: str = "work", *, attachment_refs=()) -> str:
    """The sha256 of a start's body: (session, input, supersede, mode) as canonical JSON (sorted keys, no
    spaces, UTF-8). Only this digest is stored, never the body (Hermes: "only fingerprints ... are
    stored")."""
    body = {"input": input, "mode": mode, "session_id": session_id, "supersede": supersede}
    refs = attachment_refs_checked(attachment_refs)
    if refs:  # preserve the old text-only fingerprint bytes exactly
        body["attachment_refs"] = list(refs)
    return hashlib.sha256(json.dumps(
        body,
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode()).hexdigest()


_SPEC_BOUND = ("claim", "_claim_for_worker", "_claim_child", "execute", "run_body", "resume", "start",
               "_start_authenticated", "_start_with_origin", "_continue_fresh")
"""The calls that need the run's own spec, refused on `Runtime.spec_free()`'s recovery-only view (review F5 of P113)."""


def _refused_on_recovery_view(name):
    async def refused(*args, **kwargs):
        raise GuardViolation(f"{name} is refused on a spec-free view: it is for recovery only")
    return refused


class Runtime:
    """The run lifecycle, over injected ports (runtime-hosts.md section 4 "Ports injected by bootstrap"):

    - `units`: state's unit-of-work factory;
    - `spec_ref` and `core_release`: the deployment's registered spec (compose's `register`, 02.90);
    - `root_scope`: policy's root `RunScope` and current policy revision (`RootScope`, 02.82);
    - `reject_pending`: dispatch's `PendingRejector` (`NoPendingApprovals`, a no-op until spec 03);
    - `currency`: the deployment's budget currency, for the root-run budget row;
    - `emit`: events' `emit` (budget's `Emit` port), and `clock`, which returns an aware UTC `datetime`;
    - `lease_s`: the length of a worker's lease in seconds (02.31; the host's `HostSettings.lease_s`).
      The host's `open_kernel` hands runtime and budget one clock, so the lease runtime's fence checks and the one
      budget's `admit` checks again are read on the same time;
    - for `execute` (02.32): `assembler`, compose's `AgentAssembler`; `agent_check`, compose's run-start kernel
      check (`AgentCheck`, `Composer.check`); `budget`, budget's `Budget` (the frontier's count and the
      no-progress guard); `deltas`, events' `DeltaChannel`;
    - for the segment's end (02.33): `polling_tools`, the names of an engine's polling tools (`PollingTools`,
      `Composer.polling_tools`); `run_end`, the kernel capability's end of a run the SDK leaves without
      it (`RunEnd`, `Composer.end_run`), so a refusal outranks a stop.
    - `scan_grace_s` (H1-12): how long after a lease ran out the scanner waits to take the run (`expired_leases`),
      so a scanner whose wall clock is ahead of a live worker's host does not recover its run; `release` writes the
      lease that much in the past so the graceful stop's final scan still takes the runs given back at once. Zero (the
      default) when every actor shares one clock, as in tests; `hosts/wiring.py` passes `RECOVER_GRACE_S` for a host on
      the wall clock;
    - `execute_tools` (H1-04, optional): the names of an engine's code-execution tools (`ExecuteTools`,
      `Composer.execute_tools`), so the no-progress guard cleans a sandbox call's result before it compares; without
      it no call is marked `execute`.

    The construction cycle (budget's `fence` is runtime's `fence`, runtime takes the budget, compose takes the
    budget too) is broken in the host's `hosts/wiring.py:open_kernel`, not here: budget's `fence` port is a
    callable that looks the runtime up when budget calls it, so budget is built first, then compose, then runtime
    (the order of `tests/kernel/runtime/execute_harness.py:Rig.wired`).
    """

    def __init__(
        self,
        *,
        units: SqlUnitOfWorkFactory,
        spec_ref: SpecRef,
        core_release: str,
        root_scope: RootScope,
        reject_pending: PendingRejector,
        currency: str,
        emit: Emit,
        assembler: AgentAssembler,
        agent_check: AgentCheck,
        budget: Budget,
        deltas: DeltaChannel,
        polling_tools: PollingTools,
        run_end: RunEnd,
        clock: Callable[[], datetime] = _utc_now,
        lease_s: float = LEASE_S,
        scan_grace_s: float = 0.0,
        execute_tools: ExecuteTools | None = None,
        approval_binding: ApprovalBinding | None = None,
        _close_refused: Callable[[SqlUnitOfWork, str, Mapping[str, str]], Awaitable[None]] | None = None,
        _render_attachments: Callable[[object, Run, Sequence[str]], Awaitable[str]] | None = None,
        _continuation_note: Callable[..., Awaitable[str]] | None = None,
        _child_authorize: ChildAuthorization | None = None,
        _run_spec_resolver: RunSpecResolver | None = None,
        _verification_status: VerificationStatusRead | None = None,
    ) -> None:
        self._units = units
        self._spec_ref = spec_ref
        self._spec_isolated = False  # Private host multispec binding; generic fence stays cross-spec.
        self._core_release = core_release
        self._root_scope = root_scope
        self._reject_pending = reject_pending
        self._currency = currency
        self._emit = emit
        self._assembler = assembler
        self._task_starts = None  # Private trusted host binding, never a capability dependency.
        self._trigger_starts = None  # 04.81: trusted occurrence admission, never model authority.
        self._run_ownership = None  # Private host routing; shared by claim, execution and recovery.
        # Tool names the host keeps out of the scope of every run admitted with a workspace (a design conversation). Private host
        # binding, set at wiring; it only takes tools away (`RunScope.narrow`, I4), and a run with no workspace is unchanged.
        self._workspace_hidden: frozenset[str] = frozenset()
        # The tool names the host keeps out of the scope of a run admitted for this principal: tools whose every call the
        # principal is not authorised for (a staff-only tool for a person who is not client staff), so the model is never offered
        # one only to have it refused. Private host binding, set at wiring; None hides nothing. It only takes tools away
        # (`RunScope.narrow`, I4), and dispatch still refuses a call to any tool outside the scope and records it.
        self._principal_hidden: Callable[[contracts.Principal], Awaitable[frozenset[str]]] | None = None
        self._agent_check = agent_check
        self._budget = budget
        self._deltas = deltas
        self._polling_tools = polling_tools
        self._execute_tools = execute_tools
        self._run_end = run_end
        self._clock = clock
        self._lease = timedelta(seconds=lease_s)
        self._scan_grace = timedelta(seconds=scan_grace_s)
        self._held: dict[str, _Held] = {}  # the runs this process executes, by run id (02.34's `_signal`)
        self._approval_binding = approval_binding
        self._close_refused = _close_refused
        self._render_attachments = _render_attachments
        self._continuation_note = _continuation_note
        self._child_authorize = _child_authorize
        self._run_spec_resolver = _run_spec_resolver
        self._verification_status = _verification_status

    @property
    def clock(self) -> Callable[[], datetime]:
        """The clock leases are measured on (the lease keeper reads the time a lease has left with it)."""
        return self._clock

    @property
    def scan_grace(self) -> timedelta:
        """How long after a lease ran out the scanner takes the run (H1-12): code that recovers a run by hand waits as
        long, so a run whose lease ran out less than this ago is still taken to be held by a live worker."""
        return self._scan_grace

    def _spec_clause(self, *, recovery=False):
        """The runs of this runtime's spec (when isolated) that its host's run ownership lets it act on. `recovery=True` for the
        recovery paths only (`recover`, `expired_leases`, the reconciliation and the deadline sweep): an ownership with a
        `recovery_clause` may let them see more runs than claiming does (an orphaned critic run), never fewer."""
        selected = tables.runs.c.spec_hash == self._spec_ref.spec_hash if self._spec_isolated else True
        if self._run_ownership is None:
            return selected
        owned = getattr(self._run_ownership, 'recovery_clause', None) if recovery else None
        return and_(selected, (owned or self._run_ownership.clause)())

    def _require_selected_spec(self, run):
        if self._spec_isolated and (run.client_id, run.spec_hash) != (
                self._spec_ref.client_id, self._spec_ref.spec_hash):
            raise GuardViolation("run belongs to another runtime spec")

    def spec_free(self) -> "Runtime":
        """A view of this runtime that is not isolated to its spec, sharing every other part with it (a shallow copy).

        For the spec-free paths only: `recover`, `prepare_reconciliation`, `finish_reconciliation` and `_fence_recovered`
        are pure SQL on the run's row and read no spec, so they can end the lease of a run whose pinned spec this build
        cannot assemble (the host's quarantine, root decision 2026-10-22, see ). Never used to execute or resume:
        the view is `_recovery_only`, and claiming, executing, resuming, starting or continuing on it is refused (review F5
        of P113) before anything is read or written."""
        import copy
        view = copy.copy(self)
        view._spec_isolated = False
        view._recovery_only = True
        for name in _SPEC_BOUND:
            setattr(view, name, _refused_on_recovery_view(name))
        return view

    async def start_child(self, parent, action, spec_ref, input, scope) -> str:
        """Trusted kernel-only child admission; never a host/model identity API (04.60)."""
        from agentogami.kernel.runtime.children import start_child
        return await start_child(self, parent, action, spec_ref, input, scope)

    async def _resolve_run_spec(self, uow, run) -> SpecRef:
        """Resolve full pinned identity, including after a child's worker restarts."""
        if self._run_spec_resolver is not None:
            ref = await self._run_spec_resolver(uow, run.client_id, run.spec_hash)
            if (ref.client_id, ref.spec_hash) != (run.client_id, run.spec_hash):
                raise GuardViolation("run spec resolver returned another snapshot")
            return ref
        if run.parent_run_id is not None:
            raise GuardViolation("child spec resolution is not wired")
        # Compatibility for trusted root-only runtimes constructed without compose.
        return SpecRef(client_id=run.client_id, name=self._spec_ref.name,
            version=self._spec_ref.version, spec_hash=run.spec_hash)

    async def _lookup_child(self, client_id, op_id, *, tool=None, spec_ref=None):
        """Trusted dispatch reconciliation port; no write or automatic respawn."""
        from agentogami.kernel.runtime.children import lookup_child
        return await lookup_child(self, client_id, op_id, tool=tool, spec_ref=spec_ref)

    async def _wait_child(self, deps, child_id):
        from agentogami.kernel.runtime.children import wait_child
        return await wait_child(self, deps, child_id)

    async def _claim_child(self, worker_id, deps, child_id):
        from agentogami.kernel.runtime.children import claim_child
        return await claim_child(self, worker_id, deps, child_id)

    async def _claim_for_worker(self, worker_id, n):
        return await self.claim(worker_id, n, _ordinary_only=True)

    async def start(
        self, principal: Principal, session_id: str, input: str, request_key: str, supersede: bool = False,
        *, mode: str = "work", attachment_refs: Sequence[str] = (),
    ) -> str:
        """Admit a run for `input` on `session_id` and return its `run_id`, or the `run_id` the same request
        key and body already admitted (the steps are the module docstring's). `mode` is Chat or Work,
        fixed at admission (03.23): its scope and value are stored together, and a duplicate
        key cannot change it. Claims and recovery use that stored scope, never a new caller's defaults.

        One unit of work in the principal's scope (`scope_of`: its client and tenant). It locks, in
        `lock_order.LOCK_ORDER`: the `run_requests` key (the insert; a concurrent start with the same key
        waits on it), then the session's nonterminal `runs` row (`SELECT ... FOR UPDATE`; the new run's
        insert takes the session's entry in `uq_runs_nonterminal_session`), then `budget_scopes` (the
        root-run row's insert), then `event_sequences` (the outbox flush at COMMIT). The locked row decides
        the session's owner; the unlocked read of the session's latest run (`session_holder`) is made only
        when no run is locked.

        Raises `Conflict` (`request_key_reused`, `session_busy` with the active run and its status,
        `cancel_first`, `resolve_first`), `NotFound` for another subject's session (for an operator too: a
        session is its subject's to continue, the operator scope acts on runs by id), `StateUnavailable`
        without the store, and pydantic's `ValidationError` for arguments `RunRequest` refuses (an empty
        input, a `supersede` that is not a bool).
        """
        return await self._start_with_origin(principal, session_id, input, request_key, supersede,
                                             mode=mode, origin="unclassified", attachment_refs=attachment_refs)

    async def _start_authenticated(self, principal, session_id, input, request_key, supersede=False, *, mode="work", attachment_refs=(), _workspace=None, _selected_mode=False, _hold=None, _narrow=None, _narrow_tools=None, _carried_files=()):
        """Private trusted host boundary; never expose origin in request/model data.

        HTTP authenticates the principal before calling this. Other start paths,
        including future schedules, retain unclassified provenance by default.

        `_hold=worker_id` (W1): the run is for ONE trusted host body (`run_body`), so it is leased to `worker_id` in the
        same unit that admits it and the result is `(run_id, lease)`; a replay of the same request is `(run_id, None)`. See
        `_start_with_origin`.

        `_narrow=Limits` (BF.1, brain-first-studio §3.2): the host narrows the new run's limits below the deployment's root
        scope before the run is stored (`_start_with_origin`'s `narrow`); `_narrow_tools` (BF.2) is the host's allow-list of
        tool names the run may keep (`narrow_tools`). `_carried_files`: the names a Home turn says are in its message box, kept in
        an event beside `run.admitted` (`CARRIED_FILES`).
        """
        origin = "authenticated_human" if principal.kind is PrincipalKind.USER else "unclassified"
        return await self._start_with_origin(principal, session_id, input, request_key, supersede,
                                             mode=mode, origin=origin, attachment_refs=attachment_refs, workspace=_workspace,
                                             _selected_mode=_selected_mode, hold=_hold, narrow=_narrow, narrow_tools=_narrow_tools,
                                             carried_files=_carried_files)

    async def _end_session(self, principal, session_id):
        """Private authenticated-host seam. Unknown/foreign sessions are NotFound.

        Ended IDs remain ended. The policy lock serializes the tombstone and all
        grants against issuance/admission without acquiring a run row lock.

        The policy lock's wait is bounded: a held lock is `StateUnavailable(commit_unknown=
        False)`, nothing written; the route answers 503 and the caller may end the session again.
        """
        try:
            await self._end_session_unit(principal, session_id)
        except LockBusy as error:
            raise StateUnavailable(commit_unknown=False) from error

    async def _end_session_unit(self, principal, session_id):
        from agentogami.kernel.policy.revisions import lock_exclusive
        from agentogami.kernel.policy.session_grants import end_session, session_ended
        from agentogami.kernel.policy.workspace_publication import stage_publication
        from agentogami.kernel.runtime.workspace_reads import session_workspace
        async with self._units(scope_of(principal)) as uow:
            await lock_exclusive(uow)
            holder = await uow.runs.session_holder(session_id)
            if (principal.kind is not PrincipalKind.USER or holder is None
                    or holder.principal.subject_id != principal.subject_id):
                raise NotFound("no owned session")
            if await session_ended(uow, session_id):
                return
            # The policy lock already excludes admission. Derive legacy NULL
            # origins from the actual immutable admission/fingerprint closure;
            # never acquire a run or conversation lock after this policy lock.
            workspace = await session_workspace(uow, principal, session_id)
            if workspace is not None:
                stage_publication(uow, [workspace])
            await end_session(uow, session_id, self._clock())
            self._emit(uow, EventDraft(type=EventType.SESSION_ENDED, run_id=holder.run_id,
                segment_id=None, op_id=None, attempt_id=None, payload={"session_id": session_id}))

    async def _continue_fresh(self, run_id: str, actor: Principal, input: str, request_key: str) -> str:
        """03.17: authenticated explicit continuation; never caller-supplied history."""
        from agentogami.kernel.runtime.fresh import continue_fresh
        return await continue_fresh(self, run_id, actor, input, request_key)

    async def _start_task(self, claim):
        """04.42: only a persisted host claim may enter task admission."""
        if self._task_starts is None:
            raise GuardViolation("task starter is unavailable")
        return await self._start_with_origin(claim.principal, claim.session_id, claim.input,
            claim.request_key, False, mode="work", origin="unclassified", task_claim=claim)

    async def _start_host_continuation(self, principal, session_id, input, request_key, *, workspace, narrow_tools=None):
        """RF-21 (review finding 9): a trusted host continues a conversation by itself (the autopilot window's wake, after a
        self-test of a build whose approval bound the window). Ordinary admission in Work mode, with the origin `unclassified`:
        never the `authenticated_human` label a person's message carries, so nothing that needs a person's own event (an
        approval, a task's source, a session grant) can come from it. The request key makes a replay the same run.
        `narrow_tools`: the host's allow-list for a turn that only reports (`_start_with_origin`)."""
        return await self._start_with_origin(principal, session_id, input, request_key, False, mode="work",
                                             origin="unclassified", workspace=workspace, narrow_tools=narrow_tools)

    async def _start_trigger(self, claim):
        """04.81: replay a durable occurrence through ordinary run admission."""
        if self._trigger_starts is None:
            raise GuardViolation("trigger starter is unavailable")
        return await self._start_with_origin(claim.principal, claim.session_id, claim.input,
            claim.request_key, False, mode="work", origin="unclassified", trigger_claim=claim)

    async def _start_with_origin(self, principal, session_id, input, request_key, supersede, *, mode, origin, attachment_refs=(), workspace=None, task_claim=None, trigger_claim=None, _selected_mode=False, hold=None, narrow=None, narrow_tools=None, carried_files=()):
        """Admit the run in one unit and return its id. With `hold=worker_id` (W1; a host that will drive the run itself with
        `run_body`) the same unit also takes the run's lease for `worker_id` (the pattern of `children.claim_child`:
        `_claimable(run_id=)` then `_claim_one`), so there is no moment at which the run is `admitted` and an ordinary worker could
        claim it and run the agent loop on it (a model request). The result is then `(run_id, lease)`, the lease being None for a
        replay: only a run this unit admitted is leased, never one an earlier start made (a replay never takes a lease, whatever
        state the run is in). The admission records `host_body` (the worker) in `run.admitted`: `recover` ends such a run
        `cancelled` and never `interrupted`, since an explicit resume would hand it to a worker's agent loop. The request's fingerprint is the ordinary one: a
        workspace-attributed run proves its provenance from it (`workspace_reads.admitted_workspace`).

        `narrow` (BF.1, brain-first-studio §3.2; design §5 I4, §9.1): a `Limits` the host derives (the Home turn's cap), applied
        with `RunScope.narrow(limits=narrow)` to the root scope in the admitting unit, before the run and its root-run budget
        row are written. A limit above the root scope's raises `AuthorityWidening` and the unit rolls back whole: no run, no
        request reservation, no budget row. A replay returns the run the key already admitted; its stored scope is never
        narrowed again. Not for task or trigger claims, whose allowance their own admission computes.

        `narrow_tools` (BF.2, brain-first-studio §3.2, §4 BF.2 T-BF2b): a frozenset of tool names, the host's allow-list. The
        run keeps `allowed_tools & narrow_tools` (`RunScope.narrow(tools=...)`): a name outside the root scope is simply not
        kept, so the list can only take tools away, never add one (I4)."""
        if narrow is not None and (type(narrow) is not contracts.Limits or task_claim is not None or trigger_claim is not None):
            raise GuardViolation("a narrowed start takes a Limits value and is no task or trigger claim")
        if narrow_tools is not None and (type(narrow_tools) is not frozenset or not all(type(name) is str for name in narrow_tools)
                                         or task_claim is not None or trigger_claim is not None):
            raise GuardViolation("a tool-narrowed start takes a frozenset of names and is no task or trigger claim")
        attachment_refs = attachment_refs_checked(attachment_refs)
        if task_claim is None and trigger_claim is None:
            # A key pasted into a message is never stored or sent in clear, whatever route admitted it (a visitor of a live
            # agent, a developer's API call): it is dropped with a note before the fingerprint, so a replay is the same request. A
            # person's own Studio routes have already moved theirs into their vault (hosts/pasted_keys.py). A task's or a trigger's
            # claim carries its own durable input and fingerprint, which admission does not rewrite.
            input = mask_pasted_keys(input)
        fingerprint = request_fingerprint(session_id, input, supersede, mode, attachment_refs=attachment_refs)
        if hold is not None and (not isinstance(hold, str) or not hold or task_claim is not None or trigger_claim is not None):
            raise GuardViolation("a held host run names its worker, and is no task or trigger claim")
        if task_claim is not None:
            # Domain separation prevents a public request with identical text/key
            # from acquiring (or being adopted as) a task's durable claim.
            fingerprint = hashlib.sha256(("task-claim:" + task_claim.fingerprint + ":" + fingerprint).encode()).hexdigest()
        if trigger_claim is not None:
            fingerprint = hashlib.sha256(("trigger-claim:" + trigger_claim.fingerprint + ":" + fingerprint).encode()).hexdigest()
        request = RunRequest(
            client_id=principal.client_id, principal=principal, request_key=request_key,
            fingerprint=fingerprint, session_id=session_id, input=input,
            supersede=supersede, mode=mode,
        )
        scope = scope_of(principal)
        lease = None
        gate = getattr(self._budget, "_start_gate", None)
        if gate is not None:
            # The host's gate may refuse a NEW run before anything is written
            # (budget/hooks.py), a task's or a trigger's claim included: a claim is a durable intent, not a prepaid run. A retry of a
            # claim that was already admitted still passes (the gate's own `_admitted` replay rule), and the scanners back off a refusal.
            await gate(principal, request_key)
        try:
            # Live uc08/uc01 (N1): another start's admission (the autopilot's woken turn reading a long history) held the
            # conversation lock past 's 2 s while the client's message waited. A busy unit rolled back and wrote nothing,
            # so admission runs again, each try waiting the bound once more (the pattern of `hosts/quality_starter.py`, at most
            # `BUSY_RETRIES` more, no sleep beyond the lock wait itself): once the holder commits, this start meets its run
            # (409 `session_busy`, which Studio queues) or admits. Past the tries, the typed `LockBusy` (503 "try again").
            for tries_left in range(BUSY_RETRIES, -1, -1):
                try:
                    async with self._units(scope) as uow:
                        run_id, admitted_here = await self._start(uow, request, origin=origin, attachment_refs=attachment_refs, workspace=workspace, task_claim=task_claim, trigger_claim=trigger_claim, _selected_mode=_selected_mode, host_body=hold, narrow=narrow, narrow_tools=narrow_tools, carried_files=carried_files)
                        if hold is not None and admitted_here:
                            # Only the run THIS unit admitted: a replay is never leased, whatever its state (an ordinary start of the same
                            # owner with the same key and text is `admitted` for a worker; an `interrupted` one waits for its explicit resume).
                            candidates = await self._claimable(uow, 1, run_id=run_id)
                            if candidates:
                                now = self._clock()
                                lease = await self._claim_one(uow, candidates[0], hold, now, now + self._lease)
                    break
                except (LockBusy, DBAPIError) as error:
                    if not busy(error):
                        raise
                    if not tries_left and isinstance(error, LockBusy):
                        raise
                    if not tries_left:
                        raise LockBusy() from error
        except Conflict as conflict:
            if conflict.kind is ConflictKind.SESSION_BUSY:
                await self._hide_another_subjects_session(scope, request, conflict)
            raise
        if hold is None:
            return run_id
        if lease is not None:
            self._deltas.begin(lease.run_id, (lease.generation, lease.segment_id))
        return run_id, lease

    async def _start(self, uow: SqlUnitOfWork, request: RunRequest, *, origin="unclassified", attachment_refs=(), workspace=None, task_claim=None, trigger_claim=None, _selected_mode=False, host_body=None, narrow=None, narrow_tools=None, carried_files=()) -> tuple[str, bool]:
        """Admit the run, or find the one this request key already admitted: `(run_id, True)` for a run this unit admitted,
        `(run_id, False)` for a replay."""
        from agentogami.kernel.runtime.workspace_reads import (
            verified_workspace, check_workspace_actor, check_workspace_history, session_workspace,
        )
        principal, session_id = request.principal, request.session_id
        check_workspace_actor(workspace, principal)
        run_id = f"run_{uuid4().hex}"  # Hermes api_server_runs.py L689
        if _selected_mode:
            replayed = await self._reserve(uow, request, run_id, _selected_mode=True, attachment_refs=attachment_refs)
        else:
            replayed = await self._reserve(uow, request, run_id)
        if replayed is not None:
            if task_claim is not None:
                await self._task_starts.replay(uow, task_claim, replayed)
            if trigger_claim is not None:
                await self._trigger_starts.replay(uow, trigger_claim, replayed)
            if await verified_workspace(uow, await uow.runs.get(replayed)) != workspace:
                raise Conflict(ConflictKind.REQUEST_KEY_REUSED, "request workspace attribution differs")
            return replayed, False
        await check_conversation_owner(uow, principal, session_id)
        await authorize_attachment_refs(uow, principal, session_id, attachment_refs)
        active = await self._lock_active_run(uow, session_id)
        if session_id.startswith("session_") and await session_workspace(uow, principal, session_id) != workspace:
            raise GuardViolation("workspace session attribution differs")
        
        # "404 unless the conversation exists and belongs to the caller"), with changes: the owner is the
        # subject of the session's runs, and the locked row decides: an unlocked read can run
        # before the owner's first run commits, and the lock that follows then finds that run. The unlocked
        # read of the latest run is only for a session whose runs all ended, which no lock can see.
        if active is not None:
            owner = active["principal"]["subject_id"]
        else:
            holder = await uow.runs.session_holder(session_id)
            owner = None if holder is None else holder.principal.subject_id
        if owner is not None and owner != principal.subject_id:
            raise NotFound(f"no session {session_id!r}") from None
        # Validate contributing origins and actual SDK readability in the same
        # transaction, before superseding anything or committing the request key.
        await check_workspace_history(uow, principal, session_id, run_id, workspace)
        await self._history(uow, session_id, run_id)
        if active is not None:
            await self._supersede(uow, active, run_id, request.supersede)
        await self._admit(uow, principal, session_id, request.input, run_id, mode=request.mode, origin=origin,
                          attachment_refs=attachment_refs, workspace=workspace, task_claim=task_claim, trigger_claim=trigger_claim,
                          host_body=host_body, narrow=narrow, narrow_tools=narrow_tools, carried_files=carried_files)
        return run_id, True

    # Ported from hermes-agent@0a374d167 gateway/platforms/api_server_run_idempotency.py:RunIdempotencyStore.reserve
    # (L133-155; `_outcome` L48-50), with changes: a Postgres row keyed by client, tenant, subject and request
    # key, reserved by `INSERT ... ON CONFLICT DO NOTHING` inside the start's own transaction instead of a
    # separate `BEGIN IMMEDIATE` store; no status, retention or pruning (the row lives as long as its run).
    async def _reserve(self, uow: SqlUnitOfWork, request: RunRequest, run_id: str, *, _selected_mode=False, attachment_refs=()) -> str | None:
        """Reserve the request key for `run_id` and return ``None``, or return the run the same key and body
        already admitted. Another body under the key is `Conflict(request_key_reused)`.

        A concurrent start with the same key waits on the uncommitted row; once that start commits, the
        insert does nothing and the read below finds the committed row (if it rolled back, the insert goes
        through).

        /0030: the stored key is `request_key_digest` of the caller's exact key, for both the INSERT
        and the read; the fingerprint comparison is unchanged."""
        principal = request.principal
        requests = tables.run_requests
        stored_key = request_key_digest(request.request_key)
        reserved = (await uow.session.execute(
            pg_insert(requests)
            .values(
                client_id=principal.client_id, tenant_id=principal.tenant_id, subject_id=principal.subject_id,
                request_key=stored_key, fingerprint=request.fingerprint, run_id=run_id,
            )
            .on_conflict_do_nothing(constraint=tables.REQUEST_KEY_CONSTRAINT)
            .returning(requests.c.run_id)
        )).first()
        if reserved is not None:
            return None
        stored = (await uow.session.execute(
            select(requests.c.fingerprint, requests.c.run_id).where(
                requests.c.client_id == principal.client_id,
                requests.c.tenant_id == principal.tenant_id,
                requests.c.subject_id == principal.subject_id,
                requests.c.request_key == stored_key,
            )
        )).one()
        expected = request.fingerprint
        # S5: an erased run's retained request is still this key's permanent reservation. Its receipt is
        # read before any `runs` decode and keeps the admitted mode, so the same fingerprint comparison runs
        # below and an exact replay is the typed `RunErased`, never a fresh admission.
        erased = await erased_receipt(uow, str(stored.run_id))
        if _selected_mode:
            # Only the trusted owned-brain host may default from mutable mode
            # selection. Wait on the unique reservation first, then bind retries
            # to its admitted mode while comparing every other start argument.
            admitted_mode = erased.mode if erased is not None else (await uow.runs.get(str(stored.run_id))).mode
            expected = request_fingerprint(request.session_id, request.input, request.supersede,
                admitted_mode, attachment_refs=attachment_refs)
        if not hmac.compare_digest(stored.fingerprint, expected):
            raise Conflict(ConflictKind.REQUEST_KEY_REUSED, "this request key was already used with another body")
        if erased is not None:
            raise RunErased(erased)
        return str(stored.run_id)

    
    # claim of the conversation; "No metadata or pointer is written for the losing run"), with changes: the
    # busy session is read from Postgres, the session's nonterminal run locked `FOR UPDATE`, instead of a
    # Redis WATCH and retry; `uq_runs_nonterminal_session` closes the race the lock cannot see.
    async def _lock_active_run(self, uow: SqlUnitOfWork, session_id: str) -> Mapping[str, Any] | None:
        """The session's nonterminal run (at most one, I10), locked until COMMIT, or ``None``. The row carries
        its principal, whose subject owns the session."""
        runs = tables.runs
        return (await uow.session.execute(
            select(runs.c.run_id, runs.c.status, runs.c.generation, runs.c.principal,
                   runs.c.client_id, runs.c.tenant_id, runs.c.workspace_id, runs.c.workspace_owner_subject_id)
            .where(
                runs.c.client_id == uow.scope.client_id,
                runs.c.tenant_id == uow.scope.tenant_id,
                runs.c.session_id == session_id,
                runs.c.status.not_in(_TERMINAL),
            )
            .with_for_update()
        )).mappings().first()

    async def _supersede(self, uow: SqlUnitOfWork, active: Mapping[str, Any], run_id: str, supersede: bool) -> None:
        """Cancel the session's locked nonterminal run for the new run `run_id`, or refuse."""
        old_id, status = str(active["run_id"]), RunStatus(active["status"])
        if not supersede:
            raise Conflict(
                ConflictKind.SESSION_BUSY, "the session has a run that is not finished",
                active_run_id=old_id, status=status,
            )
        if status not in _SUPERSEDABLE:
            raise Conflict(_SUPERSEDE_REFUSED[status], f"run {old_id!r} is {status.value}")
        from agentogami.kernel.policy.workspace_publication import stage_locked_run
        stage_locked_run(uow, active)
        # The conditional write on the generation (I9) fences the cancel, though the row lock already
        # holds the run: a run nobody holds changes only under its lock.
        runs = tables.runs
        cancelled = (await uow.session.execute(
            update(runs)
            .where(
                runs.c.run_id == old_id,
                runs.c.client_id == uow.scope.client_id,
                runs.c.tenant_id == uow.scope.tenant_id,
                runs.c.generation == active["generation"],
            )
            .values(status=RunStatus.CANCELLED.value, cancel_requested=True, revision=runs.c.revision + 1)
            .returning(runs.c.run_id)
        )).first()
        if cancelled is None:
            raise StaleGeneration(f"run {old_id!r} moved past generation {active['generation']}")
        await self._schedule_child_teardown(uow, old_id, Principal.model_validate(active["principal"]))
        
        # turn expires the conversation's pending continuation approvals in its own transaction). Spec 03's
        # `reject_pending` supersedes the approvals and rejects their operations; spec 03 also refuses to
        # supersede an `interrupted` run with an unresolved operation, which stage 2 cannot have.
        await self._reject_pending.reject_pending(uow, old_id)
        self._emit(uow, EventDraft(
            type=EventType.RUN_CANCELLED, run_id=old_id, segment_id=None, op_id=None, attempt_id=None,
            payload={"generation": int(active["generation"]), "segment_id": None, "superseded_by": run_id},
        ))

    async def _admit(
        self, uow: SqlUnitOfWork, principal: Principal, session_id: str, input: str, run_id: str, *, mode: str,
        origin="unclassified", attachment_refs=(), fresh_from: str | None = None, workspace=None, task_claim=None, trigger_claim=None,
        host_body: str | None = None, narrow: contracts.Limits | None = None, narrow_tools: frozenset[str] | None = None,
        carried_files: Sequence[str] = (),
    ) -> Run:
        """Insert the `admitted` run, open its root-run budget row and emit `run.admitted` (design section 7.1
        step 3). `narrow` (BF.1): the host's narrower limits, applied to the root scope by `RunScope.narrow` before anything
        is written, so the stored scope and the root-run budget row both carry them; a widening raises `AuthorityWidening`."""
        scope, policy_revision = await self._root_scope(uow, principal, self._clock(), mode=mode)
        if task_claim is not None:
            principal, scope, policy_revision = await self._task_starts.admission(uow, task_claim, scope)
        if trigger_claim is not None:
            principal, scope, policy_revision = await self._trigger_starts.admission(uow, trigger_claim, scope)
        if narrow is not None:
            scope = scope.narrow(limits=narrow)   # I4: never widens; raises AuthorityWidening before any write
        if narrow_tools is not None:
            scope = scope.narrow(tools=scope.allowed_tools & narrow_tools)   # BF.2: the host's allow-list only takes away
        if workspace is not None and self._workspace_hidden:
            scope = scope.narrow(tools=scope.allowed_tools - self._workspace_hidden)   # Only takes away (I4)
        if self._principal_hidden is not None:
            hidden = await self._principal_hidden(principal)
            if hidden:
                scope = scope.narrow(tools=scope.allowed_tools - hidden)   # Only takes away (I4)
        if workspace is not None:
            from agentogami.kernel.runtime.workspace_reads import check_workspace_actor
            from agentogami.kernel.runtime.workspace_lifecycle import stage_publication
            # Any trusted admission principal resolution must precede this check.
            # Collection takes no lifecycle lock before budget/task/trigger hooks.
            check_workspace_actor(workspace, principal)
            stage_publication(uow, [workspace])
        run_origin = workspace
        if workspace is None and (task_claim is not None or trigger_claim is not None):
            run_origin = await self._claimed_run_origin(uow, task_claim, trigger_claim)
        runs = tables.runs
        row = (await uow.session.execute(insert(runs).values(
            client_id=principal.client_id,
            tenant_id=principal.tenant_id,
            run_id=run_id,
            session_id=session_id,
            root_run_id=run_id,
            parent_run_id=None,
            status=RunStatus.ADMITTED.value,
            limit_reason=None,
            stop_reason=None,
            spec_hash=self._spec_ref.spec_hash,
            core_release=self._core_release,
            contracts_version=contracts.CONTRACTS_VERSION,
            workspace_id=None if run_origin is None else run_origin.workspace_id,
            workspace_owner_subject_id=None if run_origin is None else run_origin.subject_id,
            principal=principal.model_dump(mode="json"),
            scope=scope.model_dump(mode="json"),
            deadline=scope.deadline,
            policy_revision=policy_revision,
            input=input,
            mode=mode,
            result=None,
            active_time_s=0.0,
            active_since=None,
            cancel_requested=False,
            generation=0,
            lease_owner=None,
            lease_expires_at=None,
            revision=0,
            resume_requested=False,
            policy_denials=0,
        ).returning(*runs.c))).mappings().one()
        run = run_from_row(row)
        await open_root_scope(uow, run_id, scope.limits, self._currency)
        # The payload names the session, the spec and the policy, never the input or the principal's scopes:
        # an event reaches every viewer of the run's stream.
        admitted = EventDraft(
            type=EventType.RUN_ADMITTED, run_id=run_id, segment_id=None, op_id=None, attempt_id=None,
            payload={
                "session_id": session_id, "spec_hash": run.spec_hash, "core_release": run.core_release,
                "policy_revision": run.policy_revision, "origin": origin,
                **({"attachment_refs": list(attachment_refs)} if attachment_refs else {}),
                **({"fresh_from": fresh_from} if fresh_from is not None else {}),
                **({"workspace": workspace.model_dump(mode="json")} if workspace is not None else {}),
                **({"host_body": host_body} if host_body is not None else {}),
            },
        )
        # Redaction may never silently change either immutable source binding.
        prepared = prepare_payload(admitted)
        if prepared.get("attachment_refs", []) != list(attachment_refs):
            raise ValueError("attachment references cannot be retained exactly")
        if fresh_from is not None and prepared.get("fresh_from") != fresh_from:
            raise GuardViolation("fresh continuation source cannot survive event redaction")
        if workspace is not None and prepared.get("workspace") != workspace.model_dump(mode="json"):
            raise GuardViolation("workspace attribution cannot survive event redaction")
        if host_body is not None and prepared.get("host_body") != host_body:
            raise GuardViolation("host body marker cannot survive event redaction")
        self._emit(uow, admitted)
        if carried_files:
            # An event of its own, never a field of `run.admitted`: the release before this one reads every admission of a conversation
            # with a closed model, so after a rollback one unknown field stops the conversation. This type's payload is open there too,
            # and its one reader (`Budget.progress_notice`) takes the `message` of the newest, which a live streak always wrote later.
            self._emit(uow, EventDraft(
                type=EventType.PROGRESS_NOTICE, run_id=run_id, segment_id=None, op_id=None, attempt_id=None,
                payload={"kind": CARRIED_FILES, "names": list(carried_files), "message": "Files wait in the message box."}))
        if task_claim is not None:
            await self._task_starts.admitted(uow, task_claim, run)
        if trigger_claim is not None:
            await self._trigger_starts.admitted(uow, trigger_claim, run)
        return run

    async def _claimed_run_origin(self, uow, task_claim, trigger_claim):
        """item 10 (forward only): a task or trigger starter run takes the recorded workspace origin
        of the run that created its task (or, for a plain schedule, the schedule), as a child run takes its
        parent's: the columns only, never an admission payload (the run gains no workspace authority). NULL,
        never a guess, when the source run is gone, was never attributed or belongs to another owner than the
        task's or schedule's. The publication fence is staged like any attributed admission, so a retiring
        workspace refuses the start."""
        from agentogami.kernel.policy.erasure import inherited_origin
        from agentogami.kernel.policy.workspace_publication import stage_publication
        source = None
        for hook, claim in ((self._task_starts, task_claim or getattr(trigger_claim, "task_claim", None)),
                            (self._trigger_starts, trigger_claim)):
            found = getattr(hook, "origin_source", None)  # a foreign starter without it inherits nothing
            if claim is not None and found is not None and source is None:
                source = await found(uow, claim)
        origin = await inherited_origin(uow, source)
        if origin is not None:
            stage_publication(uow, [origin])
        return origin

    # Pattern from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:_load_owned_run (L1023-1047: a
    # run another owner holds is a 404, never a 409 that confirms it exists).
    async def _hide_another_subjects_session(self, scope: Scope, request: RunRequest, conflict: Conflict) -> None:
        """Raise `NotFound` if the run that holds the session is another subject's. A start that raced
        another subject's first start on a new session found nothing to lock, so it meets their run only here
        (the index refused its insert). A run it did lock is checked at the lock (`_start`)."""
        if conflict.active_run_id is None:  # a session_busy conflict always names its run
            return
        async with self._units(scope) as uow:
            holder = await uow.runs.get(conflict.active_run_id)
        if holder.principal.subject_id != request.principal.subject_id:
            raise NotFound(f"no session {request.session_id!r}") from None

    # --- the worker side (02.31): claim, fence, renew ---

    async def claim(self, worker_id: str, n: int, *, _ordinary_only=False, _waited_s: float = 0.0) -> list[RunLease]:
        """Claim up to `n` runs of the deployment's client for `worker_id`, and return their leases, oldest run
        first (runtime-hosts.md section 4 "Transitions", row 1; design section 7.1 "Claim" L555).

        One unit of work in `Scope.system(client_id)`: the worker serves every tenant of its client, as the
        scanner does. A run is claimable when it is `admitted`, or `interrupted`/`waiting_approval` with a
        resume requested (03.05 validates every stored decision again under this lock), and
        not flagged for cancel. Locks, in `lock_order.LOCK_ORDER`: the claimable `runs` rows, `SELECT ... FOR
        UPDATE SKIP LOCKED` in `(created_at, run_id)` order, so a row another transaction holds (a second
        worker's claim, a start superseding the run, a cancel) is skipped, never waited on; then, per run, the
        new `run_segments` row (its `(run_id, generation)` key is new, and the run's lock already serialises
        two claims of it); then `event_sequences` when the unit flushes its events at COMMIT.

        Each run moves `running` by a conditional write on the generation read under the lock (I9): generation
        + 1, the lease (`lease_owner`, `lease_expires_at` = now + the lease, on runtime's clock),
        `resume_requested` cleared, `active_since` = now, `revision` + 1. A write that matches nothing (the
        generation moved, which the row lock rules out) leaves the run to its new holder. Each claimed run gets
        a new segment at its new generation (the SDK run id is 02.32's, set when the SDK run starts), and
        `run.claimed` and `segment.started`, which name the generation, the segment and the worker, never the
        input or the principal. The unit is `StateUnavailable` without the store.

        `_waited_s` only narrows the choice: a run admitted less than that long ago is left for the host whose version it is.
        """
        now = self._clock()
        expires = now + self._lease
        leases: list[RunLease] = []
        async with self._units(Scope.system(self._spec_ref.client_id)) as uow:
            candidates = await self._claimable(uow, n, ordinary_only=_ordinary_only,
                                               **({"admitted_before": now - timedelta(seconds=_waited_s)} if _waited_s else {}))
            task_bindings = {} if self._task_starts is None else await self._task_starts.lock_claim_tasks(uow, candidates)
            for candidate in candidates:
                lease = await self._claim_one(uow, candidate, worker_id, now, expires,
                    task_binding=task_bindings.get(str(candidate.run_id)),
                    **({"ordinary_only": True} if _ordinary_only else {}))
                if lease is not None:
                    leases.append(lease)
        for lease in leases:
            self._deltas.begin(lease.run_id, (lease.generation, lease.segment_id))
        return leases

    @staticmethod
    def _ordinary_claim_filter():
        # Scheduling only: no distributed one-slot-per-family promise. A parent
        # already selected for explicit resume retains priority over its child.
        runs = tables.runs
        parent = runs.alias("joining_parent")
        return ~select(parent.c.run_id).where(parent.c.run_id == runs.c.parent_run_id,
            parent.c.client_id == runs.c.client_id, parent.c.tenant_id == runs.c.tenant_id,
            or_(parent.c.status == RunStatus.RUNNING.value,
                and_(parent.c.status.in_(("interrupted", "waiting_approval")),
                    parent.c.resume_requested.is_(True)))).exists()

    async def _claimable(self, uow: SqlUnitOfWork, n: int, *, run_id=None, ordinary_only=False, admitted_before=None) -> list[Any]:
        """Up to `n` claimable runs of the unit's client, oldest first, locked; rows another transaction
        holds are skipped (`SKIP LOCKED`). Only runs whose contract stamp is known and wrote this release's
        stored format (the rule `resume` applies; design section 12.6 L1311; RF-03, `compatibility.py`): a worker
        never claims a run it may not read (the 02.35 review's M-1), and the run waits for a worker of its own."""
        runs = tables.runs
        filters = []
        if run_id is not None:
            filters.append(runs.c.run_id == run_id)
        if ordinary_only:
            filters.append(self._ordinary_claim_filter())
        if admitted_before is not None:
            filters.append(runs.c.created_at <= admitted_before)
        return list((await uow.session.execute(
            select(runs.c.run_id, runs.c.tenant_id, runs.c.generation)
            .where(
                runs.c.client_id == uow.scope.client_id,
                or_(
                    runs.c.status == RunStatus.ADMITTED.value,
                    and_(runs.c.status.in_([RunStatus.INTERRUPTED.value, RunStatus.WAITING_APPROVAL.value]),
                         runs.c.resume_requested.is_(True)),
                ),
                runs.c.cancel_requested.is_(False),
                claimable_contract_origin(runs.c.contracts_version),
                self._spec_clause(),
                *filters,
            )
            .order_by(runs.c.created_at, runs.c.run_id)
            .limit(n)
            .with_for_update(skip_locked=True)
        )).all())

    # Ported from hermes-agent@0a374d167 hermes_cli/kanban_db.py:_claim_and_open_run (L2222-2266: a
    # compare-and-set from the source status to `running` with the claim lock and its expiry, then a new run
    # row and a `claimed` event, in the caller's transaction; `None` when the CAS lost), with changes: the
    # candidates are locked `FOR UPDATE SKIP LOCKED` on Postgres (Hermes holds SQLite's one write lock), the
    # compare is on the generation read under the lock (I9) and the claim moves it on by one, the run row is
    # a `run_segments` row at that generation, and the events are `run.claimed` and `segment.started`.
    async def _claim_one(
        self, uow: SqlUnitOfWork, candidate: Any, worker_id: str, now: datetime, expires: datetime,
        *, task_binding=None, ordinary_only=False,
    ) -> RunLease | None:
        runs = tables.runs
        run = await uow.runs.get(str(candidate.run_id))
        self._require_selected_spec(run)
        if self._run_ownership is not None:
            await self._run_ownership.check(uow, run.run_id)
        require_contract_origin(run.contracts_version)
        if task_binding is not None and not await self._task_starts.claimable(uow, run, task_binding):
            return None
        if run.status is RunStatus.WAITING_APPROVAL:
            own, _ = await self._own_messages(uow, run.run_id, tenant_id=run.principal.tenant_id)
            await stored_decisions(uow, run, own, now, self._approval_binding,
                                   spec_ref=await self._resolve_run_spec(uow, run), required=True)
        claimed = (await uow.session.execute(
            update(runs)
            .where(
                runs.c.run_id == candidate.run_id,
                runs.c.client_id == uow.scope.client_id,
                runs.c.generation == candidate.generation,
                self._spec_clause(),
                # Recheck in the actual CAS: a parent can become RUNNING after
                # candidate enumeration (including earlier in this claim batch).
                *( (self._ordinary_claim_filter(),) if ordinary_only else () ),
            )
            .values(
                status=RunStatus.RUNNING.value, generation=runs.c.generation + 1, lease_owner=worker_id,
                lease_expires_at=expires, resume_requested=False, active_since=now, revision=runs.c.revision + 1,
            )
            .returning(runs.c.generation, runs.c.client_id, runs.c.tenant_id,
                       runs.c.workspace_id, runs.c.workspace_owner_subject_id)
        )).first()
        if claimed is None:
            return None
        from agentogami.kernel.policy.workspace_publication import stage_locked_run
        stage_locked_run(uow, claimed._mapping)
        run_id, tenant_id, generation = str(candidate.run_id), str(candidate.tenant_id), int(claimed.generation)
        segment_id = f"seg_{uuid4().hex}"  # as `run_id` (Hermes api_server_runs.py L689)
        await uow.session.execute(insert(tables.run_segments).values(
            client_id=uow.scope.client_id, tenant_id=tenant_id, segment_id=segment_id, run_id=run_id,
            generation=generation, sdk_run_id=None, worker=worker_id, started_at=now, ended_at=None, end_reason=None,
        ))
        self._emit(uow, EventDraft(
            type=EventType.RUN_CLAIMED, run_id=run_id, segment_id=segment_id, op_id=None, attempt_id=None,
            payload={"generation": generation, "segment_id": segment_id, "worker_id": worker_id},
        ))
        self._emit(uow, EventDraft(
            type=EventType.SEGMENT_STARTED, run_id=run_id, segment_id=segment_id, op_id=None, attempt_id=None,
            payload={"segment_id": segment_id, "generation": generation},
        ))
        return RunLease(
            run_id=run_id, client_id=uow.scope.client_id, tenant_id=tenant_id, generation=generation,
            segment_id=segment_id, worker_id=worker_id, lease_expires_at=expires, cancel_requested=False,
        )

    
    # MCPApprovalRepository.claim_pending (122-149), with changes: the existing
    # approval CAS, progress reset and runtime stop participate in dispatch's UOW.
    async def _resume_progress(self, uow, deps, prepared, tool, operation):
        """03.07/consume + reset + seed + intent share dispatch's admission unit.

        reference's claim_pending CAS and record_tool_started commit boundary, adapted:
        only runtime writes the stop; only acknowledged COMMIT clears RunStop.
        Hermes reset_for_turn clears all counters; our existing budget reset clears
        only recent fingerprints, retaining spending, calls, denials and messages.
        """
        from agentogami.contracts import ApprovalStatus, PrincipalKind, ReviewerRule

        fence = RunFence(run_id=deps.identity.run_id, generation=deps.identity.generation)
        run = await self.fence(uow, fence)
        if (run.stop_reason is not LimitReason.NO_PROGRESS or operation is None
                or operation.reason != "no_progress" or operation.approval_id is None
                or run.parent_run_id is not None or run.principal.kind is not PrincipalKind.USER
                or run.principal != deps.identity.principal or operation.op_id != prepared.op_id
                or operation.digest != prepared.digest or operation.tool_version != tool.version
                or deps.stop.reason() != "no_progress" or not isinstance(deps.stop, RunStop)):
            raise LimitReached(run.stop_reason or LimitReason.NO_PROGRESS)
        approval = await ApprovalRepository(uow.session, uow.scope).get(operation.approval_id)
        if (approval.status is not ApprovalStatus.CONSUMED or approval.op_id != operation.op_id
                or approval.reviewers != ReviewerRule(roles=frozenset(), count=1,
                    subject_id=run.principal.subject_id)
                or approval.decided_by != run.principal.subject_id):
            raise GuardViolation("no-progress continuation lacks its consumed requester approval")
        await self._budget.reset_progress(uow, fence)
        await self._budget.check_progress(uow, fence, ProgressCall(
            tool=tool.name, args=prepared.model_dump(mode="json")["args"], polling=tool.polling,
        ), segment_id=deps.identity.segment_id)
        await uow.session.execute(update(tables.runs).where(
            tables.runs.c.run_id == run.run_id, tables.runs.c.client_id == run.client_id,
            tables.runs.c.tenant_id == run.tenant_id, tables.runs.c.generation == fence.generation,
        ).values(stop_reason=None))
        return deps.stop._acknowledge_progress

    # Pattern from hermes-agent@0a374d167 gateway/hosted_room_driver.py:StaleLeaseError ("a lease generation
    # can no longer mutate room state", the contract's `StaleGeneration`) and hermes_cli/kanban_db.py:
    # heartbeat_claim (L2389-2404: the claim counts only while the row is `running` under the caller's lock),
    # with changes: the check is the first lock of the caller's unit (`FOR UPDATE` on the `runs` row) and
    # compares the generation, the status and the lease on runtime's clock (I9).
    async def fence(self, uow: SqlUnitOfWork, fence: RunFence) -> Run:
        """The run `fence` names, its `runs` row locked until the unit ends, if the caller still holds it
        (runtime-hosts.md section 4: the predicate every fenced write takes, budget's admissions included).

        Budget's `RunFenceCheck`: every fenced unit (02.32's frontier and checkpoint, 02.33's transitions,
        budget's `admit`) calls it first, so the row is the first lock it takes (`lock_order.LOCK_ORDER`
        step 1). The row is read in the unit's scope: its client, and its tenant unless the scope is the
        system scope; a run the scope cannot see is `NotFound`. `StaleGeneration` when the row is at another
        generation than the fence's, when the run is not `running`, or when its lease is unset or has run out
        (`lease_expires_at <= now` on runtime's clock): a worker whose lease ran out has lost the run, even
        before the scanner recovers it (I9). A message names the run and the generations, never the input or
        the principal. Budget's own lease check after the fence (`Budget.admit`) is the same test on the same
        clock, which bootstrap hands both."""
        runs = tables.runs
        where = [runs.c.run_id == fence.run_id, runs.c.client_id == uow.scope.client_id]
        if uow.scope.tenant_id is not None:
            where.append(runs.c.tenant_id == uow.scope.tenant_id)
        row = (await uow.session.execute(select(runs).where(*where).with_for_update())).mappings().first()
        if row is None:
            raise NotFound(f"no run {fence.run_id!r}")
        generation = row["generation"]
        if generation != fence.generation:
            raise StaleGeneration(f"run {fence.run_id!r} is at generation {generation}, not {fence.generation}")
        if row["status"] != RunStatus.RUNNING.value:
            raise StaleGeneration(f"run {fence.run_id!r} at generation {generation} is {row['status']}, not running")
        expires = row["lease_expires_at"]
        if expires is None or expires <= self._clock():
            raise StaleGeneration(f"run {fence.run_id!r}: the lease of generation {generation} has run out")
        if self._run_ownership is not None:
            await self._run_ownership.check(uow, fence.run_id)
        from agentogami.kernel.policy.workspace_publication import stage_locked_run
        stage_locked_run(uow, row)
        return run_from_row(row)

    # Ported from hermes-agent@0a374d167 hermes_cli/kanban_db.py:heartbeat_claim (L2389-2404: "Extend a running
    # claim; True if we still own it": `UPDATE ... SET claim_expires = ? WHERE id = ? AND status = 'running' AND
    # claim_lock = ?`, a miss when the row count is not 1), with changes: the generation is in the predicate
    # (I9), a lease that already ran out is not extended, and a miss raises `StaleGeneration`.
    async def renew(self, lease: RunLease) -> RunLease:
        """Extend `lease` to now + the lease on runtime's clock, and return it with the run's current
        `cancel_requested` (02.34's worker sees a cancel at its next renewal).

        One unit in the lease's tenant scope: one conditional write that matches only while the run is
        `running` at the lease's generation, held by the lease's worker, with a lease that has not run out.
        No row matched is `StaleGeneration`: the worker has lost the run and must stop. When this lease's own segment
        ended the run (the same generation, its segment closed): `SegmentEnded`, which stops nothing. A renewal is not a
        state change: it writes no event and leaves `revision` as it is. Without the store it is
        `StateUnavailable` (the unit translates it)."""
        now = self._clock()
        runs = tables.runs
        async with self._units(lease.scope) as uow:
            renewed = (await uow.session.execute(
                update(runs)
                .where(
                    runs.c.run_id == lease.run_id,
                    runs.c.client_id == lease.client_id,
                    runs.c.tenant_id == lease.tenant_id,
                    runs.c.generation == lease.generation,
                    runs.c.status == RunStatus.RUNNING.value,
                    runs.c.lease_owner == lease.worker_id,
                    runs.c.lease_expires_at > now,
                )
                .values(lease_expires_at=now + self._lease)
                .returning(runs.c.lease_expires_at, runs.c.cancel_requested, runs.c.client_id,
                           runs.c.tenant_id, runs.c.workspace_id, runs.c.workspace_owner_subject_id)
            )).first()
            if renewed is not None:
                from agentogami.kernel.policy.workspace_publication import stage_locked_run
                stage_locked_run(uow, renewed._mapping)
            else:
                # The segment's own end closes its `run_segments` row in the unit that moves the run on, and leaves the
                # generation as it is; whoever takes a run from a worker raises the generation. Both are asked for, so a
                # run moved on in any other way is a lost lease and its task is stopped.
                ended = (await uow.session.execute(select(runs.c.run_id).where(
                    *_run_row(lease), runs.c.status != RunStatus.RUNNING.value,
                    exists().where(*_segment_row(lease), tables.run_segments.c.ended_at.is_not(None)),
                ))).first() is not None
        if renewed is None and ended:
            raise SegmentEnded(f"run {lease.run_id!r}: its segment at generation {lease.generation} has ended")
        if renewed is None:
            raise StaleGeneration(f"run {lease.run_id!r}: the lease of generation {lease.generation} is lost")
        if renewed.cancel_requested:
            self._signal(lease.run_id)  # 02.34: the worker sees a cancel asked for elsewhere at its next renewal
        return replace(lease, lease_expires_at=renewed.lease_expires_at, cancel_requested=bool(renewed.cancel_requested))

    # Pattern from hermes-agent@0a374d167 hermes_state_compression.py:release_session_turn_lease (L669-678: "Release a
    # turn lease iff holder still owns it; idempotent", a holder-qualified write) and `renew`'s predicate above, with
    # changes: the lease is not deleted but runs out now, so the scanner's `recover` takes the run as it takes a dead
    # worker's (02.41: a stop and a crash share one path); and the active time is folded in the same write,
    # as Hermes's reclaim closes its run's time (hermes_cli/kanban_db.py:_end_run, L1955-1985) and `_end` folds it
    # (`_active_time`), since `recover`'s estimate from the lease would count a released run's last stretch as 0.
    async def release(self, lease: RunLease) -> bool:
        """Let `lease` run out now, on runtime's clock: the worker host's graceful stop (02.41) gives back a run it
        could not finish within its drain, and the scanner's next `recover` interrupts it at once.

        One unit in the lease's tenant scope: one conditional write that matches only what `renew` would extend
        (the run `running` at the lease's generation, held by the lease's worker, its lease not run out), sets
        `lease_expires_at` to now (less the scan grace, H1-12, so the scanner takes the run at once) and folds the
        active time: `active_time_s` gains the time since `active_since`
        (never negative; `_active_time`'s rule) and `active_since` becomes NULL, so `recover` adds nothing more
        and the next claim starts a new stretch (02.41 review F2). From then on every fenced write of the lease is
        `StaleGeneration` (`fence` refuses `lease_expires_at <= now`), so the run's task writes nothing more. It is
        not a state change: no event, `revision` and the generation unchanged; the status, the lease's owner and
        the segment are `recover`'s to change. Returns whether the write matched; a lease already lost or run out
        is `False`, with nothing written. `StateUnavailable` without the store."""
        now = self._clock()
        runs = tables.runs
        # Postgres's GREATEST ignores a NULL, so a run with no `active_since` adds 0 (as in `recover`).
        since_checkpoint = func.greatest(
            0.0, func.extract("epoch", literal(now, runs.c.active_since.type) - runs.c.active_since)
        )
        async with self._units(lease.scope) as uow:
            released = (await uow.session.execute(
                update(runs)
                .where(
                    *_run_row(lease),
                    runs.c.status == RunStatus.RUNNING.value,
                    runs.c.lease_owner == lease.worker_id,
                    runs.c.lease_expires_at > now,
                )
                .values(
                    lease_expires_at=now - self._scan_grace, active_time_s=runs.c.active_time_s + since_checkpoint,
                    active_since=None,
                )
                .returning(runs.c.run_id, runs.c.client_id, runs.c.tenant_id,
                           runs.c.workspace_id, runs.c.workspace_owner_subject_id)
            )).first()
            if released is not None:
                from agentogami.kernel.policy.workspace_publication import stage_locked_run
                stage_locked_run(uow, released._mapping)
        if released is not None:
            # The committed release fences this producer, including a claim never executed (02.43 F3).
            self._deltas.end(lease.run_id, owner=(lease.generation, lease.segment_id), flush=False)
        return released is not None

    async def _fence_recovered(self, uow, fence):
        """03.16 internal port: recovered ownership, never ordinary worker authority."""
        runs = tables.runs
        row = (await uow.session.execute(select(runs).where(
            runs.c.run_id == fence.run_id, runs.c.client_id == uow.scope.client_id,
            runs.c.tenant_id == uow.scope.tenant_id,
        ).with_for_update())).mappings().first()
        if (row is None or row["generation"] != fence.generation
                or row["status"] not in {"interrupted", "cancelled", "needs_reconciliation"}
                or row["lease_owner"] is not None or row["lease_expires_at"] is not None):
            raise StaleGeneration("run is not owned by this recovered generation")
        require_contract_origin(row["contracts_version"])
        run = run_from_row(row)
        self._require_selected_spec(run)
        if self._run_ownership is not None:
            await self._run_ownership.check(uow, run.run_id)
        from agentogami.kernel.policy.workspace_publication import stage_locked_run
        stage_locked_run(uow, row)
        return run

    @staticmethod
    def _recovery_deps(run, segment_id):
        stop = RunStop()
        if run.cancel_requested or run.status is RunStatus.CANCELLED:
            stop.set("cancelled")
        return RunDeps(identity=RunIdentity(principal=run.principal, acting_as=None,
            session_id=run.session_id, run_id=run.run_id, segment_id=segment_id,
            root_run_id=run.root_run_id, parent_run_id=run.parent_run_id,
            policy_revision=run.policy_revision, generation=run.generation), scope=run.scope, stop=stop)

    # --- an interrupted run (02.35): recover, resume ---

    # Ported from hermes-agent@0a374d167 hermes_cli/kanban_db.py:release_stale_claims (L2415; the compare-and-set at
    # L2476-2488: `UPDATE tasks SET status = ?, claim_lock = NULL, claim_expires = NULL ... WHERE id = ? AND status =
    # 'running' ... AND claim_expires < ?`, skipped when `rowcount != 1`, then `_record_reclaim`'s event in the same
    # transaction), with changes: the claim is the generation (I9), which the write moves on by one so the old
    # worker's next fence, renewal or end is `StaleGeneration`; the status is `interrupted` (`cancelled` for a run
    # flagged for cancel, design section 8.5 L875); the open segment ends; no process is signalled (the worker is
    # another host's, and its fence stops it). The active time is closed as Hermes's reclaim closes its run
    # (`_end_run`, L1955-1985, `ended_at` set by the reclaim), with a change: only up to the worker's last renewal.
    async def recover(self, run_id: str) -> RunStatus | None:
        """Take back the run `run_id` from a worker whose lease ran out, and return the status it ends with, or
        ``None`` when there is nothing to recover (runtime-hosts.md section 4 "Transitions": the scanner's
        `recover`; design section 7.1 L580-582, section 8.6 L892-897).

        One unit of work in `Scope.system(client_id)`, as `claim`: the scanner serves every tenant of its client.
        One conditional write on the `runs` row matches only a `running` run whose lease ran out
        (`lease_expires_at <= now` on runtime's clock, the test `fence` refuses a worker by): generation + 1, the
        active time folded (below), the lease and `active_since` cleared, `resume_requested` cleared, `revision`
        + 1, and the status `interrupted`, or `cancelled` when `cancel_requested` is set (a cancel already asked for
        is not undone by a crash, design section 8.5 L875). In the same unit: the segment the old generation opened
        ends with that status as its end reason; a cancelled run's pending approvals are rejected
        (`reject_pending`, as at every terminal transition); and `segment.ended` (the old generation) and
        `run.interrupted` or `run.cancelled` (the new generation and the ended segment) are emitted.

        The active time from the last checkpoint (`active_since`) up to the worker's last proof of life is folded
        (the 02.35 review's M-4): its last renewal, `lease_expires_at` - the lease (the claim when it never
        renewed), never negative. When after that the worker died is unknown, so that time is never counted. The
        scanner's lease is the workers' (the host's one `HostSettings.lease_s`).

        Anything else is left alone, with no error and no event: a run that is not `running`, a lease still live,
        another client's run or no run. The write's own predicate makes two scanners safe: the second waits on the
        row lock, then finds the run no longer `running` and writes nothing (READ COMMITTED re-checks the
        predicate on the row the first committed). The run's result is left as it was. `StateUnavailable` without
        the store."""
        now = self._clock()
        runs, segments = tables.runs, tables.run_segments
        # Postgres's GREATEST ignores a NULL, so a run with no `active_since` adds 0.
        since_checkpoint = func.greatest(
            0.0, func.extract("epoch", runs.c.lease_expires_at - self._lease - runs.c.active_since)
        )
        # W1: a run admitted for a host body (`run_body`; its `run.admitted` names `host_body`) cannot continue after a crash, and an
        # `interrupted` one would be handed to a worker's agent loop on its synthetic input by the owner's explicit resume: it ends
        # `cancelled`, which also frees its session.
        events = tables.outbox_events
        host_body = exists().where(
            events.c.client_id == runs.c.client_id, events.c.tenant_id == runs.c.tenant_id, events.c.run_id == runs.c.run_id,
            events.c.type == EventType.RUN_ADMITTED.value, events.c.payload["host_body"].astext.is_not(None))
        async with self._units(Scope.system(self._spec_ref.client_id)) as uow:
            recovered = (await uow.session.execute(
                update(runs)
                .where(
                    runs.c.run_id == run_id,
                    runs.c.client_id == uow.scope.client_id,
                    runs.c.status == RunStatus.RUNNING.value,
                    runs.c.lease_expires_at <= now,
                    self._spec_clause(recovery=True),
                )
                .values(
                    status=case(
                        (runs.c.cancel_requested.is_(True), RunStatus.CANCELLED.value),
                        (host_body, RunStatus.CANCELLED.value),
                        else_=RunStatus.INTERRUPTED.value,
                    ),
                    generation=runs.c.generation + 1, active_time_s=runs.c.active_time_s + since_checkpoint,
                    lease_owner=None, lease_expires_at=None, active_since=None, resume_requested=False,
                    revision=runs.c.revision + 1,
                )
                .returning(runs.c.tenant_id, runs.c.generation, runs.c.status, runs.c.client_id,
                           runs.c.workspace_id, runs.c.workspace_owner_subject_id)
            )).first()
            if recovered is None:
                return None
            from agentogami.kernel.policy.workspace_publication import stage_locked_run
            stage_locked_run(uow, recovered._mapping)
            tenant_id, generation = str(recovered.tenant_id), int(recovered.generation)
            status = RunStatus(recovered.status)
            segment_id = str((await uow.session.execute(
                update(segments)
                .where(
                    segments.c.run_id == run_id, segments.c.client_id == uow.scope.client_id,
                    segments.c.tenant_id == tenant_id, segments.c.generation == generation - 1,
                    segments.c.ended_at.is_(None),
                )
                .values(ended_at=now, end_reason=status.value)
                .returning(segments.c.segment_id)
            )).scalar_one())
            if status is RunStatus.CANCELLED:
                await self._reject_pending.reject_pending(uow, run_id)
            self._emit(uow, EventDraft(
                type=EventType.SEGMENT_ENDED, run_id=run_id, segment_id=segment_id, op_id=None, attempt_id=None,
                payload={"segment_id": segment_id, "generation": generation - 1, "end_reason": status.value},
            ))
            payload: dict[str, Any] = {"generation": generation, "segment_id": segment_id}
            if status is RunStatus.CANCELLED:
                payload["superseded_by"] = None  # `run.cancelled`'s one payload (02.34)
            self._emit(uow, EventDraft(
                type=EventType.RUN_CANCELLED if status is RunStatus.CANCELLED else EventType.RUN_INTERRUPTED,
                run_id=run_id, segment_id=segment_id, op_id=None, attempt_id=None, payload=payload,
            ))
        # Only after COMMIT: discard the recovered segment's preview, never a successor's (02.43 F3).
        self._deltas.end(run_id, owner=(generation - 1, segment_id), flush=False)
        return status

    # Pattern from hermes-agent@0a374d167 hermes_cli/kanban_db.py:release_stale_claims (L2415: the stale claims are
    # found by `status = 'running' AND claim_expires < now`, then each one is released by its own compare-and-set),
    # with changes: the read is its own unit, and `recover` is the compare-and-set (02.35).
    async def expired_leases(self) -> list[str]:
        """The runs of this deployment's client whose lease ran out (`running`, `lease_expires_at <= now` on
        runtime's clock, the test `fence` and `recover` use, less the scan grace `scan_grace_s`: H1-12, so a scanner whose
        clock is ahead of a live worker's does not take its run), oldest lease first: what the scanner (02.41) hands
        `recover`, one run at a time. A read in `Scope.system(client_id)`, as `claim`; nothing is written. A run
        another scanner recovers in between is `recover`'s `None`. `StateUnavailable` without the store."""
        now = self._clock() - self._scan_grace  # H1-12: the scanner's clock may differ from the worker's by the grace
        runs = tables.runs
        async with self._units(Scope.system(self._spec_ref.client_id)) as uow:
            found = (await uow.session.execute(
                select(runs.c.run_id)
                .where(
                    runs.c.client_id == uow.scope.client_id,
                    runs.c.status == RunStatus.RUNNING.value,
                    runs.c.lease_expires_at <= now,
                    self._spec_clause(recovery=True),
                )
                .order_by(runs.c.lease_expires_at, runs.c.run_id)
            )).scalars().all()
        return [str(run_id) for run_id in found]

    async def reconciliation_candidates(self) -> list[str]:
        """03.17: rediscover committed recovery gaps without a process-only queue.

        _recover_stale_agent_work: persisted unfinished rows survive a dead pass.
        Our operation rows are authority; no event-buffer result reconstruction.
        """
        runs, ops = tables.runs, tables.operations
        async with self._units(Scope.system(self._spec_ref.client_id)) as uow:
            return list((await uow.session.execute(select(runs.c.run_id).where(
                runs.c.client_id == uow.scope.client_id,
                runs.c.status.in_(("interrupted", "cancelled", "needs_reconciliation")),
                self._spec_clause(recovery=True),
                runs.c.lease_owner.is_(None), runs.c.lease_expires_at.is_(None),
                runs.c.resume_requested.is_(False),
                select(ops.c.op_id).where(
                    ops.c.run_id == runs.c.run_id, ops.c.client_id == runs.c.client_id,
                    ops.c.tenant_id == runs.c.tenant_id, ops.c.status.in_(("admitted", "unknown")),
                ).exists(),
            ).order_by(runs.c.run_id))).scalars().all())

    async def prepare_reconciliation(self, run_id: str) -> RunFence | None:
        """03.17: snapshot only an unclaimed recovered generation under its run lock."""
        runs = tables.runs
        async with self._units(Scope.system(self._spec_ref.client_id)) as uow:
            row = (await uow.session.execute(select(runs).where(
                runs.c.run_id == run_id, runs.c.client_id == uow.scope.client_id,
                self._spec_clause(recovery=True),
            ).with_for_update())).mappings().first()
            if (row is None or row["status"] not in {"interrupted", "cancelled", "needs_reconciliation"}
                    or row["lease_owner"] is not None or row["lease_expires_at"] is not None
                    or row["resume_requested"]):
                return None
            from agentogami.kernel.policy.workspace_publication import stage_locked_run
            stage_locked_run(uow, row)
            generation = row["generation"]
            ops = tables.operations
            unfenced = (await uow.session.execute(select(ops.c.op_id).where(
                ops.c.run_id == run_id, ops.c.client_id == row["client_id"],
                ops.c.tenant_id == row["tenant_id"],
                ((ops.c.status == "admitted") |
                 ((ops.c.status == "unknown") & (ops.c.reason == "partial_operation"))),
                ops.c.generation == generation,
            ).limit(1))).first()
            if unfenced is not None:
                # A worker can release its lease in CANCELLED (or a failed
                # segment with unresolved work) without advancing generation.
                # Fence once, atomically. A crash after this commit is rediscovered.
                generation += 1
                await uow.session.execute(update(runs).where(
                    runs.c.run_id == run_id, runs.c.client_id == row["client_id"],
                    runs.c.tenant_id == row["tenant_id"], runs.c.generation == row["generation"],
                ).values(generation=generation, revision=runs.c.revision + 1))
            return RunFence(run_id=run_id, generation=generation)

    async def finish_reconciliation(self, fence: RunFence) -> RunStatus | None:
        """03.17 / design 8.5: finalize this generation from durable outcomes only.

        Re-read after reconciliation: a late receipt or operator resolution can
        have won. A resumed or claimed successor is never changed by this pass.
        Cancelled runs keep cancellation even when their operations are unknown.
        """
        runs = tables.runs
        async with self._units(Scope.system(self._spec_ref.client_id)) as uow:
            row = (await uow.session.execute(select(runs).where(
                runs.c.run_id == fence.run_id, runs.c.client_id == uow.scope.client_id,
                runs.c.generation == fence.generation,
                self._spec_clause(recovery=True),
            ).with_for_update())).mappings().first()
            if (row is None or row["status"] not in {"interrupted", "cancelled", "needs_reconciliation"}
                    or row["lease_owner"] is not None or row["lease_expires_at"] is not None
                    or row["resume_requested"]):
                return None
            from agentogami.kernel.policy.workspace_publication import stage_locked_run
            stage_locked_run(uow, row)
            scope = Scope(client_id=row["client_id"], tenant_id=row["tenant_id"])
            unresolved = await OperationRepository(uow.session, scope).has_unresolved_writes(fence.run_id)
            status = RunStatus(row["status"])
            if status is RunStatus.INTERRUPTED and unresolved:
                status = RunStatus.NEEDS_RECONCILIATION
                await uow.session.execute(update(runs).where(
                    runs.c.run_id == fence.run_id, runs.c.client_id == scope.client_id,
                    runs.c.tenant_id == scope.tenant_id, runs.c.generation == fence.generation,
                ).values(status=status.value, resume_requested=False, revision=runs.c.revision + 1))
            return status

    # Pattern from hermes-agent@0a374d167 hermes_cli/kanban_db_dispatch.py:enforce_max_runtime (L648: the dispatcher's
    # tick finds the tasks past their runtime limit and ends each one) and `recover` above (one compare-and-set per
    # run, events in the same unit), with changes: the limit is the run's absolute deadline, the runs are
    # `interrupted` ones (no worker holds them, so none is signalled), and the run ends `limit_reached`, terminal.
    async def sweep_approvals(self, *, tool_version: Callable[[str], str | None] | None = None) -> None:
        """03.08: expire pending rows and rediscover resolved waiting batches.

        Reads all waiting runs, even if a previous pass committed expiry and died
        before notification. The resume transaction revalidates under the run lock.
        A still-running ask's _end performs the same readiness check atomically.
        """
        from agentogami.kernel.policy.approval_lifecycle import expire_pending, supersede_versions

        runs, approvals = tables.runs, tables.approvals
        now = self._clock()
        # N3: a waiting run whose approvals are all still pending and unexpired has nothing to do this pass: its resume
        # would read its whole history only to find an approval pending (`stored_decisions` refuses with a Conflict), and
        # a pass paid that for every waiting card. Such a run is picked up when its last approval is decided, when one
        # lapses (the expiry clause), or when its tool version changed (the stale set), and not before.
        waiting = (runs.c.status == "waiting_approval") & ~exists(select(approvals.c.approval_id).where(
            approvals.c.run_id == runs.c.run_id, approvals.c.client_id == runs.c.client_id,
            approvals.c.status == "pending", approvals.c.expires_at > now).correlate(runs))
        async with self._units(Scope.system(self._spec_ref.client_id)) as uow:
            stale = set()
            if tool_version is not None:
                # One read of every pending row of this spec's runs, judged here by the same test `supersede_versions`
                # applies, so that only a run holding a pending row of another tool version is visited for it.
                stale = {run_id for run_id, tool, version in (await uow.session.execute(
                    select(approvals.c.run_id, approvals.c.tool, approvals.c.tool_version)
                    .join(runs, and_(runs.c.run_id == approvals.c.run_id, runs.c.client_id == approvals.c.client_id))
                    .where(approvals.c.client_id == uow.scope.client_id, approvals.c.status == "pending",
                           self._spec_clause())
                )).all() if tool_version(tool) != version}
            ids = (await uow.session.execute(select(runs.c.run_id).where(
                runs.c.client_id == uow.scope.client_id,
                self._spec_clause(),
                waiting | runs.c.run_id.in_(select(approvals.c.run_id).where(
                    approvals.c.client_id == uow.scope.client_id, approvals.c.status == "pending",
                    approvals.c.expires_at <= now,
                )) | runs.c.run_id.in_(sorted(stale)),
            ).order_by(runs.c.run_id))).scalars().all()
        for run_id in ids:
            committed = False
            try:
                async with self._units(Scope.system(self._spec_ref.client_id)) as uow:
                    locked_run = (await uow.session.execute(select(runs).where(
                        runs.c.run_id == run_id, runs.c.client_id == uow.scope.client_id,
                    ).with_for_update())).mappings().first()
                    if locked_run is None:
                        continue
                    run = await uow.runs.get(run_id)
                    self._require_selected_spec(run)
                    from agentogami.kernel.policy.workspace_publication import stage_locked_run
                    stage_locked_run(uow, locked_run)
                    if tool_version is not None:
                        await supersede_versions(uow, run_id, tool_version)
                    await expire_pending(uow, run_id, self._clock())
                committed = True
                if run.status is RunStatus.WAITING_APPROVAL:
                    await self.approvals_decided(run_id, scope_of(run.principal))
            except Conflict:
                if tool_version is not None and not committed:
                    raise  # boot cannot expose a registry whose invalidations did not commit
                pass  # another decision is pending, a claim won, or an effect is unresolved
            except Exception as error:
                if tool_version is not None and not committed:
                    raise
                _log.warning("approval sweep: run %s not resumed: %s", run_id, type(error).__name__)

    async def sweep_deadlines(self, *, only: set[str] | None = None) -> list[str]:
        """End interrupted and waiting-approval runs of this client past their deadline: `limit_reached` with
        `LimitReason.DEADLINE` (runtime-hosts.md section 4 "Transitions": `interrupted` -> `limit_reached
        (deadline)`, by the scanner, 02.41), or with the stop the frontier set first, when it set one: the reason
        is `COALESCE(runs.stop_reason, 'deadline')` (02.41 review F6), and the event names the same
        reason. Returns the runs it ended, in deadline order.

        The deadline is the run's `deadline` column: the absolute instant `start` took from the root scope
        (`RunScope.deadline`, design section 7.1 step 3), compared on runtime's clock as `deadline <= now`, the
        instant from which budget's admission refuses the run (`Budget.admit`). A running run's deadline is its
        worker's to enforce (budget refuses its next admission); this sweep takes the runs no worker holds.

        One read in `Scope.system(client_id)`, then one unit per run there: its `runs` row locked (`FOR UPDATE`,
        the unit's first lock), still interrupted/waiting and past its deadline, else left alone (a claim took it, or
        another scanner ended it); its result is the partial output of its stored messages (`partial_output`: the
        last response's text, NUL removed; `None` without one, and `None` when the messages cannot be decoded);
        one conditional write on the generation read under the lock: the status, the reason, the result, the
        resume request cleared, `revision` + 1 (the generation is unchanged: no worker holds the run);
        `reject_pending` (every terminal transition supersedes the run's pending approvals, design section 7.1);
        and `run.limit_reached`, naming the run's generation, its last segment (current generation for waiting,
        previous generation for interrupted) and the
        reason. Stage 2 has no operations, so nothing can be unresolved: spec 03 checks that first (03.17).

        One run's failure does not stop the sweep (as `recover`'s per-run loop in the scanner): its unit rolls
        back, one WARNING names the run and the error's class (never its text), the run stays `interrupted`, and
        the sweep goes on with the next; the next pass tries it again. `StateUnavailable` without the store, for
        the first read. `only` narrows it to these runs (the host's quarantined ones, on a `spec_free` view), and there a
        waiting run is overdue once its card's own time ran out too: no resume can take its expiry to the model."""
        now = self._clock()
        runs = tables.runs
        async with self._units(Scope.system(self._spec_ref.client_id)) as uow:
            overdue = (await uow.session.execute(
                select(runs.c.run_id)
                .where(
                    runs.c.client_id == uow.scope.client_id,
                    runs.c.status.in_((RunStatus.INTERRUPTED.value, RunStatus.WAITING_APPROVAL.value)),
                    self._overdue(now, cards=only is not None),
                    self._spec_clause(recovery=True),
                    *(() if only is None else (runs.c.run_id.in_(sorted(only)),)),
                )
                .order_by(runs.c.deadline, runs.c.run_id)
            )).scalars().all()
        ended: list[str] = []
        for run_id in overdue:
            try:
                if await self._end_overdue(str(run_id), now, cards=only is not None):
                    ended.append(str(run_id))
            except Exception as error:  # noqa: BLE001 - one run's failure does not stop the sweep
                # The unit rolled back: the run stays `interrupted` and the next pass tries it again. Only the
                # error's class is logged, never its text (it may quote a stored message).
                _log.warning("deadline sweep: run %s was not ended: %s", run_id, type(error).__name__)
        return ended

    @staticmethod
    def _overdue(now: datetime, *, cards: bool) -> ColumnElement[bool]:
        """Past its deadline or, with `cards`, waiting on cards that all ran out (a decided card is no such card)."""
        runs, approvals = tables.runs, tables.approvals
        if not cards:
            return runs.c.deadline <= now

        def having(*more: ColumnElement[bool]) -> ColumnElement[bool]:
            return exists(select(approvals.c.approval_id).where(
                approvals.c.run_id == runs.c.run_id, approvals.c.client_id == runs.c.client_id, *more).correlate(runs))
        lapsed = or_(approvals.c.status == "expired", and_(approvals.c.status == "pending", approvals.c.expires_at <= now))
        return or_(runs.c.deadline <= now, and_(runs.c.status == RunStatus.WAITING_APPROVAL.value, having(lapsed),
                                                ~having(approvals.c.status == "pending", approvals.c.expires_at > now)))

    async def _end_overdue(self, run_id: str, now: datetime, *, cards: bool = False) -> bool:
        """`sweep_deadlines`' unit for one run; whether it ended the run. A run whose stored messages cannot be
        decoded ends with no partial output (`result` is `None`) and one WARNING naming the error's class."""
        runs, segments, messages = tables.runs, tables.run_segments, tables.messages
        async with self._units(Scope.system(self._spec_ref.client_id)) as uow:
            row = (await uow.session.execute(
                select(runs.c.tenant_id, runs.c.generation, runs.c.status, runs.c.client_id,
                       runs.c.workspace_id, runs.c.workspace_owner_subject_id)
                .where(
                    runs.c.run_id == run_id, runs.c.client_id == uow.scope.client_id,
                    runs.c.status.in_((RunStatus.INTERRUPTED.value, RunStatus.WAITING_APPROVAL.value)),
                    self._overdue(now, cards=cards),
                    self._spec_clause(recovery=True),
                )
                .with_for_update()
            )).first()
            if row is None:
                return False
            from agentogami.kernel.policy.workspace_publication import stage_locked_run
            stage_locked_run(uow, row._mapping)
            tenant_id, generation = str(row.tenant_id), int(row.generation)
            ops = tables.operations
            unresolved = (await uow.session.execute(select(ops.c.op_id).where(
                ops.c.run_id == run_id, ops.c.client_id == uow.scope.client_id,
                ops.c.tenant_id == tenant_id, ops.c.status.in_(("admitted", "unknown")),
            ).limit(1))).first()
            if unresolved is not None:
                return False  # 03.17/03.28 own reconciliation; a deadline supplies no outcome
            payloads = (await uow.session.execute(
                select(messages.c.payload)
                .where(messages.c.run_id == run_id, messages.c.client_id == uow.scope.client_id,
                       messages.c.tenant_id == tenant_id)
                .order_by(messages.c.idx)
            )).scalars().all()
            partial: str | None = None
            if payloads:
                try:
                    partial = partial_output(decode_history(payloads))
                    if isinstance(partial, str):
                        # The marker leaves every stored answer, this one too; so does a reply marker, which a
                        # run that did not complete never places
                        partial = strip_markers(split_signal(partial)[0])
                except ValueError as error:  # pydantic's `ValidationError` is one
                    _log.warning(
                        "deadline sweep: run %s: its stored messages cannot be decoded (%s); it ends with no partial "
                        "output", run_id, type(error).__name__,
                    )
            ended = (await uow.session.execute(
                update(runs)
                .where(
                    runs.c.run_id == run_id, runs.c.client_id == uow.scope.client_id, runs.c.tenant_id == tenant_id,
                    runs.c.generation == generation, runs.c.status == row.status,
                )
                .values(
                    # A stop the frontier set before the worker died is the run's reason, not the deadline.
                    status=RunStatus.LIMIT_REACHED.value,
                    limit_reason=func.coalesce(runs.c.stop_reason, LimitReason.DEADLINE.value),
                    result=redact_result(partial), resume_requested=False, revision=runs.c.revision + 1,
                )
                .returning(runs.c.limit_reason)
            )).first()
            if ended is None:  # the row lock rules it out
                raise StaleGeneration(f"run {run_id!r} moved past generation {generation}")
            await self._schedule_child_teardown(uow, run_id, (await uow.runs.get(run_id)).principal)
            reason = LimitReason(ended.limit_reason)
            await self._reject_pending.reject_pending(uow, run_id)
            segment_id = str((await uow.session.execute(
                select(segments.c.segment_id)
                .where(
                    segments.c.run_id == run_id, segments.c.client_id == uow.scope.client_id,
                    segments.c.tenant_id == tenant_id,
                    segments.c.generation == (generation if row.status == "waiting_approval" else generation - 1),
                )
            )).scalar_one())
            self._emit(uow, EventDraft(
                type=EventType.RUN_LIMIT_REACHED, run_id=run_id, segment_id=segment_id, op_id=None, attempt_id=None,
                payload={"generation": generation, "segment_id": segment_id, "limit_reason": reason.value},
            ))
        return True

    # Pattern from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:_load_owned_run (L1036-1054: a run
    # another owner holds is a 404), as `result`, and hermes_cli/kanban_db.py:_claim_and_open_run (L2222-2266: a
    # compare-and-set on the row's state), with changes: resume only marks the run; the claim takes it.
    async def resume(self, run_id: str, actor: Principal) -> None:
        """Ask for an interrupted or fully decided waiting run to go on (03.05, design 7.4;
        Interrupted resume is explicit in v1; runtime-hosts.md
        section 4 "Transitions": the next `claim` takes an `interrupted` run with a resume requested, and loads
        its history from `messages` only, I11).

        One unit in the actor's client and tenant. The run's row is locked (`FOR UPDATE`, the unit's first lock,
        `lock_order.LOCK_ORDER`). A run that is not there, or is another subject's (unless the actor holds
        `OPERATOR_SCOPE`), is `NotFound`, as for `result`. A run that cannot resume is `Conflict`:
        `session_busy` naming it and its status while it is `admitted` or `running`, `resolve_first` while it waits on
        pending decisions or reconciliation, `not_resumable` once it has ended (`completed`, `failed`, `limit_reached`,
        `cancelled`; the manager's ruling D1 on the 02.35 review). A resume already requested returns with nothing
        written.

        03.15: a `needs_reconciliation` run can explicitly resume once every admitted/unknown
        operation is closed. This transaction then marks it `interrupted` for the next claim.

        The release must read what the run goes on from (design section 12.6 L1311: "same contract major, readable
        message format"; runtime-hosts.md L132): the run's persisted contract major wrote
        this release's stored format (RF-03, `compatibility.py`), and the messages the claim will load (the session's history, `_history`, and the run's
        own) decode under the SDK this release drives, whichever version wrote them (the 02.35 review's M-2: a pin
        bump does not strand a run); otherwise `IncompatibleContract`, naming the `sdk_version` that wrote them,
        and the run stays `interrupted` with no resume requested. Then one conditional write on the generation read
        under the lock (I9): `resume_requested` set, `revision` + 1; and `run.resume_requested` (the generation).
        `StateUnavailable` without the store."""
        await self._request_resume(run_id, scope_of(actor), actor)

    async def approvals_decided(self, run_id: str, scope: Scope) -> None:
        """Trusted policy callback after COMMIT; never bound to a public scope input (03.05)."""
        if scope.tenant_id is None or scope.client_id != self._spec_ref.client_id:
            raise NotFound(f"no run {run_id!r}")
        await self._request_resume(run_id, scope, None)

    async def _request_resume(self, run_id: str, scope: Scope, actor: Principal | None, *, task_wake=None) -> None:
        runs = tables.runs
        async with self._units(scope) as uow:
            row = (await uow.session.execute(
                select(
                    runs.c.status, runs.c.generation, runs.c.resume_requested, runs.c.contracts_version, runs.c.principal,
                    runs.c.session_id, runs.c.client_id, runs.c.tenant_id,
                    runs.c.workspace_id, runs.c.workspace_owner_subject_id,
                )
                .where(
                    runs.c.run_id == run_id, runs.c.client_id == uow.scope.client_id,
                    runs.c.tenant_id == uow.scope.tenant_id,
                )
                .with_for_update()
            )).mappings().first()
            if row is None or (actor is not None and _hidden(row["principal"]["subject_id"], actor)):
                raise NotFound(f"no run {run_id!r}")
            from agentogami.kernel.policy.workspace_publication import stage_locked_run
            stage_locked_run(uow, row)
            status = RunStatus(row["status"])
            if actor is None and status is not RunStatus.WAITING_APPROVAL:
                # A still-running ask is handled atomically by its waiting _end;
                # callbacks after a claim or terminal transition are duplicates.
                return
            if status not in {RunStatus.INTERRUPTED, RunStatus.WAITING_APPROVAL, RunStatus.NEEDS_RECONCILIATION}:
                kind = _RESUME_REFUSED[status]
                busy = kind is ConflictKind.SESSION_BUSY
                raise Conflict(
                    kind, f"run {run_id!r} is {status.value}, not interrupted",
                    active_run_id=run_id if busy else None, status=status if busy else None,
                )
            require_contract_origin(row["contracts_version"])
            if task_wake is not None:
                if self._task_starts is None:
                    raise GuardViolation("task starter is unavailable")
                await self._task_starts.resume_guard(uow, await uow.runs.get(run_id), task_wake)
            elif actor is not None and self._task_starts is not None:
                await self._task_starts.explicit_resume(uow, await uow.runs.get(run_id), actor)
            if row["resume_requested"]:
                return
            await self._history(uow, str(row["session_id"]), run_id)
            # 03.07 F1: an interrupted admission is still unresolved. Reuse the
            # execution-time validation before requesting a claim; do not pretend
            # that restarting can resolve or replay an admitted operation (I7).
            run = await uow.runs.get(run_id)
            await self._admitted_attachment_refs(uow, run)
            own, _ = await self._own_messages(uow, run_id)
            await stored_decisions(uow, run, own, self._clock(), self._approval_binding,
                                   spec_ref=await self._resolve_run_spec(uow, run), required=status is RunStatus.WAITING_APPROVAL)
            # 03.15: only this explicit request releases a reconciled run for claim.
            # stored_decisions refused every remaining ADMITTED/UNKNOWN under the
            # same run lock; the operator declaration never schedules execution.
            marked = (await uow.session.execute(
                update(runs)
                .where(
                    runs.c.run_id == run_id, runs.c.client_id == uow.scope.client_id,
                    runs.c.tenant_id == uow.scope.tenant_id, runs.c.generation == row["generation"],
                    runs.c.status == status.value,
                )
                .values(resume_requested=True, revision=runs.c.revision + 1,
                        status=RunStatus.INTERRUPTED.value if status is RunStatus.NEEDS_RECONCILIATION else status.value)
                .returning(runs.c.run_id)
            )).first()
            if marked is None:  # the row lock rules it out
                raise StaleGeneration(f"run {run_id!r} moved past generation {row['generation']}")
            self._emit(uow, EventDraft(
                type=EventType.RUN_RESUME_REQUESTED, run_id=run_id, segment_id=None, op_id=None, attempt_id=None,
                payload={"generation": int(row["generation"])},
            ))

    # --- cancel and inspect (02.34) ---

    # Pattern from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:_handle_stop_run (L1253-1274: a run
    # another owner holds is a 404 through `_load_owned_run`; a run that has ended answers with its status, unchanged,
    # L1260-1261; otherwise the stop is recorded first, `stopping`, L1266-1267, then the running agent is interrupted,
    # L1268-1270) and agent/interrupt_control.py:interrupt (L115-213: the flags are set, then the interrupt goes down to
    # every running child, L200-210), with changes: the flag is the durable `runs.cancel_requested`, set on the run and
    # on every nonterminal run under it in one transaction, the tree read from `parent_run_id` (not an in-memory list of
    # children); a run no worker holds ends `cancelled` in that transaction, through `reject_pending` (as
    # reference-app backend/app/services/chat_service.py L2116-2122 expires the pending approvals in the
    # transaction that supersedes them); a held run's task is cancelled after the commit when this process holds
    # it (`_signal`), and otherwise its worker sees the flag at its next admission or renewal.
    async def cancel(self, run_id: str, actor: Principal) -> None:
        """Cancel the run `run_id` and every nonterminal run under it, for `actor` (design section 7.7;
        runtime-hosts.md section 4 "Transitions": `admitted` or `interrupted` -> `cancelled`, no worker holds the run).

        One unit in the actor's client and tenant. A run that is not there, or is another subject's (unless the
        actor holds `OPERATOR_SCOPE`), is `NotFound`, as for `result`. Otherwise the tree: the run and its
        children, theirs, and so on (`parent_run_id`, within the run's `root_run_id`), never its parent or a sibling. A run that has ended is no exception: its own
        row is left as it is, with no error, and a run under it that has not ended is cancelled (the 02.34 review's
        M4). A run that has ended or is flagged already is left as it is, so a repeated cancel writes nothing and
        emits nothing. Each other run gets one conditional write on the generation read under the lock (I9):
        `cancel_requested` set, `revision` + 1, and `run.cancel_requested` (its generation). A run no worker holds
        (`admitted`, `interrupted`, `waiting_approval`, `needs_reconciliation`) also ends `cancelled`
        in that write, at its own generation, and emits `run.cancelled` (no segment is open;
        its result is left as it was, as `recover` leaves it). For every newly flagged run,
        `reject_pending` closes pending approvals and operations in this same transaction.
        A `running` run is ended by its worker, which sees the flag at its next admission (gateway and
        dispatch), at its next renewal, or through `_signal` after this commit when this process holds it:
        a unit that fails (`reject_pending` raises, or the commit does) writes nothing and signals nothing, and the
        run goes on. Unresolved writes survive cancellation (03.13). `StateUnavailable` without the store, and
        `StateUnavailable(commit_unknown=False)` when a lock of the unit is not granted within 's 2 s (a busy
        tree: nothing was written; reference run 9's stop otherwise waited for good behind a stuck unit).

        Lock order (`lock_order.LOCK_ORDER` step 1; the 02.34 review's M5): every `runs` row of the tree is locked
        first, in one `SELECT ... WHERE run_id IN (<the tree>) ORDER BY run_id FOR UPDATE`, before anything is
        written, emitted or rejected, so `reject_pending` (spec 03's locks approvals and operations) never runs
        between two `runs` locks. Two cancels of one tree lock its rows in the same order, and a `claim` never
        waits on a row (`SKIP LOCKED`)."""
        try:
            held, root_run_id = await self._cancel_unit(run_id, actor)
        except DBAPIError as error:
            if not lock_timed_out(error):
                raise
            # reference run 9: the stop waited for good behind a run's own end, itself behind a stuck unit. A lock not
            # granted within 's bound is a busy tree: nothing was written, and the caller may try again.
            raise StateUnavailable(commit_unknown=False) from error
        for member in held:
            self._signal(member)
        from agentogami.kernel.runtime.children import release_children
        await release_children(self, scope_of(actor), root_id=root_run_id)

    async def _cancel_unit(self, run_id: str, actor: Principal) -> tuple[list[str], str]:
        """`cancel`'s one unit: the running members it flagged or found flagged, and the tree's root id. Every lock
        wait of the unit is bounded (`state.advisory.bound_lock_waits`, 's 2 s)."""
        runs = tables.runs
        held: list[str] = []
        async with self._units(scope_of(actor)) as uow:
            await bound_lock_waits(uow.session)
            target = await uow.runs.get(run_id)
            if _hidden(target.principal.subject_id, actor):
                raise NotFound(f"no run {run_id!r}")
            from agentogami.kernel.runtime.children import lock_tree
            await lock_tree(uow, target.root_run_id)
            target = await uow.runs.get(run_id)
            if _hidden(target.principal.subject_id, actor):
                raise NotFound(f"no run {run_id!r}")
            tree = await self._tree(uow, target)
            locked = (await uow.session.execute(
                select(runs.c.run_id, runs.c.status, runs.c.generation, runs.c.cancel_requested,
                       runs.c.client_id, runs.c.tenant_id, runs.c.workspace_id, runs.c.workspace_owner_subject_id)
                .where(
                    runs.c.client_id == uow.scope.client_id, runs.c.tenant_id == uow.scope.tenant_id,
                    runs.c.run_id.in_(tree),
                )
                .order_by(runs.c.run_id)
                .with_for_update()
            )).all()
            for row in locked:
                from agentogami.kernel.policy.workspace_publication import stage_locked_run
                stage_locked_run(uow, row._mapping)
                member, status, generation = str(row.run_id), RunStatus(row.status), int(row.generation)
                if status is RunStatus.RUNNING:
                    held.append(member)  # flagged now or before: its worker ends it
                if status in TERMINAL_RUN_STATUSES or row.cancel_requested:
                    continue
                ends = status in _NOT_HELD
                values: dict[str, Any] = {"cancel_requested": True, "revision": runs.c.revision + 1}
                if ends:
                    values["status"] = RunStatus.CANCELLED.value
                written = (await uow.session.execute(
                    update(runs).where(*_scoped_run(uow, member), runs.c.generation == generation)
                    .values(**values).returning(runs.c.run_id)
                )).first()
                if written is None:  # the row lock rules it out
                    raise StaleGeneration(f"run {member!r} moved past generation {generation}")
                self._emit(uow, EventDraft(
                    type=EventType.RUN_CANCEL_REQUESTED, run_id=member, segment_id=None, op_id=None, attempt_id=None,
                    payload={"generation": generation},
                ))
                # 03.13/7.7: pending asks close in THIS cancel transaction, even
                # while a worker still owns the run. In-flight operations survive.
                
                # expire_active_for_conversation, via policy's scoped sole writer.
                await self._reject_pending.reject_pending(uow, member)
                if ends:
                    self._emit(uow, EventDraft(
                        type=EventType.RUN_CANCELLED, run_id=member, segment_id=None, op_id=None, attempt_id=None,
                        payload={"generation": generation, "segment_id": None, "superseded_by": None},
                    ))
        return held, target.root_run_id

    async def _sweep_child_allocations(self) -> tuple[str, ...]:
        from agentogami.kernel.runtime.children import release_children
        return await release_children(self, Scope.system(self._spec_ref.client_id))

    async def _schedule_child_teardown(self, uow, run_id, principal):
        """Terminal status is durable eventual teardown intent, not an effect fence.

        In particular supersede already owns request/run locks. Its callback
        opens a fresh scoped cancel AFTER commit, never taking a root mutex in
        reverse order. The scanner repairs a crash before that callback runs.
        """
        runs = tables.runs
        child = (await uow.session.execute(select(runs.c.run_id).where(
            runs.c.client_id == principal.client_id, runs.c.tenant_id == principal.tenant_id,
            runs.c.parent_run_id == run_id,
        ).limit(1))).first()
        if child is not None:
            uow.after_commit(lambda: self.cancel(run_id, principal))

    async def _sweep_child_trees(self):
        """Rediscover terminal ancestors independently of allocation receipts."""
        runs = tables.runs
        child = runs.alias("live_child")
        async with self._units(Scope.system(self._spec_ref.client_id)) as uow:
            rows = (await uow.session.execute(select(runs.c.run_id, runs.c.principal).where(
                runs.c.client_id == uow.scope.client_id, runs.c.status.in_(_TERMINAL),
                select(child.c.run_id).where(child.c.parent_run_id == runs.c.run_id,
                    child.c.client_id == runs.c.client_id, child.c.tenant_id == runs.c.tenant_id,
                    child.c.status.not_in(_TERMINAL)).exists(),
            ).order_by(runs.c.run_id))).all()
        for row in rows:
            try:
                # Derive the actual tenant from the durable owner, never use the
                # system scope's absent tenant as a root-lock namespace.
                await self.cancel(row.run_id, Principal.model_validate(row.principal))
            except Exception as error:  # noqa: BLE001 - durable intent survives for next pass
                _log.warning("child teardown for run %s failed: %s", row.run_id, type(error).__name__)

    async def _tree(self, uow: SqlUnitOfWork, run: Run) -> list[str]:
        """The run and every run under it (its children, theirs, ...), in `run_id` order: read, unlocked, from the
        children of its tree (`root_run_id`) in the unit's client and tenant, linked by `parent_run_id`."""
        runs = tables.runs
        rows = (await uow.session.execute(
            select(runs.c.run_id, runs.c.parent_run_id).where(
                runs.c.client_id == uow.scope.client_id, runs.c.tenant_id == uow.scope.tenant_id,
                runs.c.root_run_id == run.root_run_id, runs.c.parent_run_id.is_not(None),
            )
        )).all()
        children: dict[str, list[str]] = {}
        for row in rows:
            if row.parent_run_id is not None:
                children.setdefault(str(row.parent_run_id), []).append(str(row.run_id))
        tree, todo = {run.run_id}, [run.run_id]
        while todo:
            for child in children.get(todo.pop(), ()):
                if child not in tree:
                    tree.add(child)
                    todo.append(child)
        return sorted(tree)

    def _signal(self, run_id: str) -> None:
        """The in-process signal of a cancel ("a stop sets the durable stop flag, then cancels the task"): when
        this process executes the run, its stop is set (dispatch then refuses every new call) and its task is
        cancelled, once. `execute` then ends the segment `cancelled` (the flag is committed). Nothing for a run this
        process does not hold."""
        held = self._held.get(run_id)
        if held is None or held.signalled:
            return
        held.signalled = True
        if held.step.deps is not None:
            held.step.deps.stop.set(CANCELLED)
        held.task.cancel()

    async def inspect(self, run_id: str, actor: Principal) -> RunInspection:
        """The run `run_id`, its segments, usage and events, for an operator (design section 7.1 L585;
        runtime-hosts.md L71: `GET /api/runs/{run_id}/inspect`, operator scope).

        `actor` must hold `OPERATOR_SCOPE`; it then sees any subject's run in its client and tenant. An actor
        without the scope, a run of another client or tenant and a run that is not there are the same `NotFound`,
        never a hint that the run exists. One read-only unit in the actor's client and tenant. The read is
        `inspection.read_inspection`, which `agentogami inspect` (02.45) calls with the units alone: one query for
        the route and the CLI. `StateUnavailable` without the store."""
        return await read_inspection(self._units, actor, run_id)

    # --- the worker side (02.32): execute ---

    async def execute(self, lease: RunLease) -> None:
        """Drive the claimed run `lease` names on the SDK's own loop, and end its segment (runtime-hosts.md section
        5 rows 02.32 and 02.33; design section 7.1 "Execute" L557-561 and "Stopping rule" L563-578, section 4.6
        L365).

        The run's task: one event loop; a stop cancels the task, and owner-qualified `deltas.end`
        runs whatever ends it (`finally`), releasing only this execution's redactor state (02.43 F1).

        1. Load, fenced, in one unit of the lease's scope: the run row (`fence`), the session's history, the run's
           own stored messages (a resumed run's, 02.35), its next message index and the model requests it has left
           (`_load`; 02.65). Messages this SDK
           cannot decode are `IncompatibleContract`, before anything is written or sent: a run never goes on from
           part of its history, or from none.
        2. The agent: `assembler.assemble` of the run's spec, then `agent_check` on its engine (G12, by identity)
           before any model request: an agent compose did not build, or one whose kernel capability was
           swapped after assembly, is refused (`GovernanceBypass`: a run start that skips the governed path).
           Once `iter` has run the capabilities' `for_run`, the run's own capabilities must still hold the same
           kernel capability first and model guard last (`_check_run_capability`, `GovernanceBypass` too),
           before the first request too.
        3. `RunDeps`: the run's identity (the lease's segment and generation), its stored scope, a new
           `RunStop` (set with `runs.stop_reason` when a frontier stopped the run before its worker died, and
           with `model_requests` when the root-run row has no model request left: its summary was sent, 02.65),
           and a `RunTally` seeded with `runs.policy_denials` (the run's denials so far).
        3a. A resumed run (02.35) goes on from its own messages, with no prompt (design section 8.6). When they end in
           a response whose calls nobody answered, the SDK's continuation runs the calls through dispatch exactly as
           new calls (a READ runs again, a write is evaluated as a new call, a committed operation gets its stored
           result through `replay_check`), uncounted (the frontier counted them); no result is ever invented. When
           they end in a response with no call (the final answer, stored by the frontier before the end
           committed), the SDK handles that response as it did the first time (`CallToolsNode`), with no model
           request. A history that ends in a request sends it again (`is_resuming_without_prompt`), stored once.
        4. `agent.iter(input, message_history=history, deps=deps, usage_limits=_USAGE_LIMITS)` (no SDK limit and
           no token count: the run's limits are the kernel's), driven by runtime's own `AgentRun.next` loop, never
           in a node hook (G13). Before each `ModelRequestNode`: the checkpoint, then the stop check (a set stop
           sends no further request, and the step it was set in is stored first), then `node.stream` with its
           deltas published, then `next`. When that `next` returns a `CallToolsNode`, the frontier, before the `next`
           that runs its tools. A call is `polling` for the no-progress guard when its tool is one of the
           engine's polling tools (`polling_tools`).
        4a. The step-limit summary (02.65, `budget/summary.py`). The run's last allowed model request (the
           checkpoint reads one left on the root-run row) when its limit is above 1, a re-ask included, and
           the one request after a refused tool-call count (the stop `tool_calls`) are sent as the summary, once per
           segment: marked by the kernel's seam (`summary_request`), they offer no tool, carry the instruction last on
           their copy and are admitted as `main`. A retry of the model-request summary that no frontier answered (a
           client hook's `ModelRetry`) is marked again: it is the summary, or admission refuses it when the summary
           took the last request. Every other stop sends nothing, so money, time and the guard's stops end with no
           wrap-up. The frontier of the summary's answer sets the stop with its limit, so the run ends
           `limit_reached(<the limit>)` with the summary as its output, never `completed`; an admission that refuses
           the summary stops the run with its earlier partial output.
        5. The segment ends in one fenced unit (`_end`, the stopping rule of design section 7.1), after the SDK's
           run has closed (so the capabilities' `after_run` has had its say, and the end's own errors do not pass
           through their `wrap_run` and `on_run_error`):
           - a set stop (a refusal of budget, dispatch or the frontier, or a `LimitReached` or `Cancelled` the
             gateway raised at an admission, which sets it) ends it at that step boundary, with no further model
             request: `limit_reached(reason)` for a `LimitReason`, `cancelled` for a cancel (`_stop_status`,
             02.34's seam). Any other `KernelStop` is an error: the run fails with it. The kernel capability's end
             of the run (`run_end`) runs first: a refusal it kept outranks the stop, and the run fails instead;
           - the SDK's result: `completed` with the agent's output when no call is pending; `failed`
             (`pending_calls`) when a call is (a deferred call; spec 03 makes it `waiting_approval`);
           - an error: `failed` with the error's class (`_fail`), and the error is raised again. A lost run
             (`StaleGeneration`) or a lost store (`StateUnavailable`) writes nothing: the scanner recovers the run
             (`recover`). A process that dies runs no handler either.
           The unit stores the messages not yet stored (an end the SDK reached; a stopped segment's are stored by
           its last checkpoint), writes the status with the persisted partial output (the latest text the model
           wrote, `partial_output`) or the output, folds the active time, clears the lease, calls
           `reject_pending` (every terminal transition supersedes the run's pending approvals), ends the segment
           with its end reason, writes the read audits not yet written, and emits `segment.ended` and the run's
           `run.completed`, `run.limit_reached`, `run.failed` or `run.cancelled`.

        The two fenced units around a model response, each `fence` first and in `lock_order`, never gathered:

        - the frontier (`_frontier`): the response and anything before it not yet stored, one `messages` row
          each; one `message_tool_calls` row per tool call; the calls counted on the root-run row
          (`Budget.count_tool_calls`) and checked by the no-progress guard (`Budget.check_progress`), all in one
          commit BEFORE any of the response's tools runs. A failed frontier runs no tool: its error ends
          `execute`. A refused count or a no-progress stop sets the stop, writes it to `runs.stop_reason` and
          commits.
        - the checkpoint (`_checkpoint`): the next request (the tool returns ride in it) and anything before it
          not yet stored, so the stored history is `all_messages() + [next_node.request]`; the active time folded
          on runtime's clock; `runs.policy_denials` from the tally; the raw results of the calls the guard
          checked (`Budget.record_results`); one `tool.audited` per read audit the tally queued, and one
          `tool.denied` per denial it queued (02.73), so the count and its events commit together (the audits and
          the denials leave their queues once the unit has committed, so a failed unit leaves count and queues as
          they were, the 02.34 review's M1); and, the first time, the SDK run id on the segment. All in one commit
          BEFORE the model request.

        Raises what the units raise (`StaleGeneration` once the run moved on: a stale worker writes nothing),
        `IncompatibleContract` from the load (nothing written), `GovernanceBypass` from the agent check, a refusal
        the kernel kept, and the model's and the tools' errors, each after the run is marked `failed`. A stopped
        segment returns normally.
        """
        if self._spec_isolated:
            # Reject a misrouted lease before touching shared preview state.
            # The normal fenced load below remains the execution authority.
            async with self._units(lease.scope) as uow:
                self._require_selected_spec(await uow.runs.get(lease.run_id))
        try:
            await self._execute(lease)
        finally:
            self._deltas.end(lease.run_id, owner=(lease.generation, lease.segment_id))

    async def run_body(self, lease: RunLease, body: Callable[[RunDeps], Awaitable[str]]) -> None:
        """Drive the claimed run `lease` names with one trusted host body instead of the agent loop.

        The only caller is a trusted host composition (04.98's evaluation judge); a body is never spec, tool or
        model input. Load, claim and lease are `execute`'s, so every admission, fence and accounting rule is the
        same. The body gets the run's `RunDeps` (the lease's segment and generation) and makes its own governed
        requests through the gateway, which admits each against the run's budget rows, fenced on the run, its
        generation and its segment; nothing is assembled, no SDK agent runs and no message is stored. Its text
        ends the run `completed`; a `LimitReached` or `Cancelled` an admission raised ends it `limit_reached` or
        `cancelled`, as the agent loop's stop does; any other error fails it (`execute`'s handlers). A run that
        already stored messages (an agent-loop run) is refused before anything is sent."""
        if not callable(body):
            raise TypeError("a run body is a trusted host callable")
        if self._spec_isolated:
            async with self._units(lease.scope) as uow:
                self._require_selected_spec(await uow.runs.get(lease.run_id))
        try:
            await self._execute(lease, body=body)
        finally:
            self._deltas.end(lease.run_id, owner=(lease.generation, lease.segment_id))

    async def _drive_body(self, step: _Step, run: Run, body: Callable[[RunDeps], Awaitable[str]]) -> None:
        """'s one host body under the lease (see `run_body`)."""
        if step.prior:
            raise GovernanceBypass("a host run body never continues a run with stored messages")
        lease = step.lease
        deps = RunDeps(
            identity=RunIdentity(
                principal=run.principal, acting_as=None, session_id=run.session_id, run_id=run.run_id,
                segment_id=lease.segment_id, root_run_id=run.root_run_id, parent_run_id=run.parent_run_id,
                policy_revision=run.policy_revision, generation=lease.generation,
            ),
            scope=run.scope,
            stop=RunStop(),
            tally=RunTally(denials=run.policy_denials),
        )
        step.deps = deps
        try:
            output = await body(deps)
        except Cancelled:
            await self._end(step, RunStatus.CANCELLED, None)
            return
        except LimitReached as stop:
            await self._end(step, RunStatus.LIMIT_REACHED, None, limit_reason=stop.reason)
            return
        if type(output) is not str:
            raise TypeError("a run body returns its output text")
        await self._end(step, RunStatus.COMPLETED, output)

    async def _execute(self, lease: RunLease, body: Callable[[RunDeps], Awaitable[str]] | None = None) -> None:
        run, history, own, next_idx, requests_left = await self._load(lease)
        self._deltas.begin(lease.run_id, (lease.generation, lease.segment_id))
        step = _Step(lease=lease, session_id=run.session_id, sdk_version="", next_idx=next_idx, prior=own)
        held = self._held[lease.run_id] = _Held(step, cast("asyncio.Task[Any]", asyncio.current_task()))
        try:
            if body is None:
                await self._drive(step, run, history, requests_left)
            else:
                await self._drive_body(step, run, body)
        except (StaleGeneration, StateUnavailable):
            raise  # the run or the store is lost: nothing is written, and the scanner recovers the run (02.35)
        except asyncio.CancelledError:
            # Ported from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:_execute_run (L986-988: `except
            # asyncio.CancelledError: _finish("cancelled"); raise`) and _finish (L937-944: a run cut by a shutdown
            # ends `interrupted`, not `cancelled`), with changes: which cancel it was is the durable flag, read in
            # the end's fenced unit (the 02.41 review's F3), not an in-memory set of the runs a shutdown cut; and a
            # cancel nobody asked for writes nothing at all, so the scanner makes the run `interrupted` (`recover`).
            await self._cancelled(step)
            raise  # never swallowed: the task ends cancelled, a shutdown's or a lost lease's too
        except Exception as error:
            await self._fail(step, error)
            if step.ended_as is RunStatus.CANCELLED:
                return  # the person's Stop outranked the failure it provoked (`_end_once`): the run ended as they asked
            raise
        finally:
            if self._held.get(lease.run_id) is held:  # a later generation's claim in this process keeps its own
                del self._held[lease.run_id]

    async def _drive(self, step: _Step, run: Run, history: list[ModelMessage], requests_left: int | None) -> None:
        lease = step.lease
        async with self._units(lease.scope) as uow:
            spec_ref = await self._resolve_run_spec(uow, run)
        token = ASSEMBLY_SCOPE.set(lease.scope)
        try:
            assembled = await self._assembler.assemble(spec_ref)
        finally:
            ASSEMBLY_SCOPE.reset(token)
        self._agent_check(assembled.engine)
        engine = cast("Agent[RunDeps, Any]", assembled.engine)
        step.sdk_version = assembled.sdk_version
        step.answer_signals = assembled.answer_signals
        step.conversation_tags = assembled.conversation_tags
        step.reply_tools = frozenset(assembled.reply_tools)
        step.output = assembled.output
        step.polling = self._polling_tools(engine)
        step.executing = frozenset() if self._execute_tools is None else self._execute_tools(engine)
        own = step.prior
        # The run's stored history ends in a response whose calls nobody answered (its worker died between the
        # frontier and the checkpoint). History repair follows design section 8.6 L892-896 literally (the manager's
        # ruling D2 on the 02.35 review): from a history that ends in a response with calls and no prompt,
        # `UserPromptNode.run` returns `CallToolsNode(last response)` (pydantic_ai 1.107.1 `_agent_graph.py`
        # L333-337), so every call goes through dispatch exactly as a new call, before any model request, and its
        # result rides the next request (spec 01's tests/seams/test_seam_3_frontier.py, case `resume-from-store` of
        # `test_seam_frontier_persisted_before_tools_run`): a read without an operation row runs again, a write
        # never admitted is evaluated as a new call (stage 2's dispatch refuses every non-READ with a real result),
        # and a committed operation gets its stored result (`replay_check`, a stub until spec 03). No result is
        # ever invented. Pattern from hermes-agent@0a374d167 agent/replay_cleanup.py:strip_dangling_tool_call_tail
        # (L120-144), with changes: no call is dropped or answered with a notice (`_DANGLING_NOTICES`, L28-31);
        # dispatch answers each. The design's fresh continuation (L897) is only for a history the SDK cannot
        # accept: `resume` and `_load` refuse it (`IncompatibleContract`, the 02.35 review's M-2), and the system
        # note listing the completed operations waits for spec 03, which brings operations. The frontier counted
        # and checked these calls already, so they are not counted again; their checks are kept so their results
        # fill the guard's pending entries.
        dangling = own[-1].tool_calls if own and isinstance(own[-1], ModelResponse) else []
        for call in dangling:
            progress = progress_call(call, polling=call.tool_name in step.polling, execute=call.tool_name in step.executing)
            if progress is not None:
                step.checked[call.tool_call_id] = progress
        deps = RunDeps(
            identity=RunIdentity(
                principal=run.principal, acting_as=None, session_id=run.session_id, run_id=run.run_id,
                segment_id=lease.segment_id, root_run_id=run.root_run_id, parent_run_id=run.parent_run_id,
                policy_revision=run.policy_revision, generation=lease.generation,
            ),
            scope=run.scope,
            stop=RunStop(),
            tally=RunTally(denials=run.policy_denials),
        )
        step.deps = deps
        # A run claimed with a stop its frontier set (`runs.stop_reason`: the worker died before the run's end)
        # keeps it as its first stop, before anything runs. Its dangling calls then go through dispatch, which
        # refuses them with the stop's reason, and the loop's checkpoint and stop check end the run
        # `limit_reached(<stop_reason>)` with no model request, as the run that never crashed ends.
        if run.stop_reason is not None:
            deps.stop.set(run.stop_reason.value)
        # A run claimed with its denial count already at the limit (the worker died after the checkpoint that
        # stored the denial that reached it, before the run ended) stops before any model request: the stop is
        # set as dispatch's `_count_denial` sets it for the denial that reaches the limit, and the loop's
        # checkpoint and stop check below end the run `limit_reached(denials)`. A run with no denial yet is not
        # at the limit, whatever the limit says (a limit of 0 stops at the first denial, in `_count_denial`).
        if run.policy_denials > 0 and run.policy_denials >= run.scope.limits.policy_denials:
            deps.stop.set(LimitReason.DENIALS.value)
        # A run claimed with no model request left sent its last allowed one, the step-limit summary,
        # before its worker died (the frontier stored the answer; the end never committed). It keeps
        # `model_requests` as its stop, as the run that never crashed set it at that frontier: a stored answer then
        # ends the run `limit_reached(model_requests)` with that answer and no model request, and calls the model made
        # anyway get dispatch's refusal. `runs.stop_reason` cannot hold this stop (`ck_runs_stop_reason`: the
        # frontier's `tool_calls` and `no_progress` only), so the root-run row's count says it (`_load`).
        # The count is read conservatively: none left reads as "the summary was sent", which is not always so (a
        # gateway retry that took the last request, then a crash in the end unit). Such a run also ends
        # `limit_reached(model_requests)`, the outcome its resumed run reaches anyway, since the request it would
        # send again has no request left (the 02.65 review's F2).
        if requests_left == 0:
            deps.stop.set(LimitReason.MODEL_REQUESTS.value)
        # A resumed run goes on from its own stored messages with no prompt (its input is the first of them): the
        # SDK's continuation of design section 8.6.
        prompt = None if own else run.input
        from agentogami.kernel.runtime.failed_turns import carried_turns, insert_carried
        async with self._units(scope_of(run.principal)) as uow:
            refs = await self._admitted_attachment_refs(uow, run)
            # The person's words of the turns since the last completed one that did not finish, for the first request
            # only (a resumed run stored them with its first request already).
            carried = [] if own else await carried_turns(uow, run)
        if not own and refs:
            if self._render_attachments is None:
                raise GovernanceBypass("attachment rendering is not wired")
            prompt = run.input + "\n\n" + await self._render_attachments(engine, run, refs)
        continuation_note = None
        if not own:
            from agentogami.kernel.runtime.fresh import fresh_note
            continuation_note = await fresh_note(self, lease)
        # Requests in a row merged as the SDK merges them at the run's start, with their records
        history = merged_requests([*history, *own])
        async with self._units(lease.scope) as uow:
            current = await self.fence(uow, lease.fence)
            step.reconciliation = await OperationRepository(uow.session, uow.scope).has_unresolved_writes(lease.run_id)
            deferred = None if step.reconciliation else await stored_decisions(
                uow, current, own, self._clock(), self._approval_binding,
                spec_ref=await self._resolve_run_spec(uow, current), required=False,
                self_test=getattr(self._assembler, "_self_test_decisions", None))   # Only a self-test world vouches
            said = [] if deferred is None else await answered_in_words(uow, current, deferred)
        if step.reconciliation:
            deps.stop.set("needs_reconciliation")
            await self._end(step, RunStatus.NEEDS_RECONCILIATION, partial_output(own))
            return  # recovery owns admitted calls; normal dispatch cannot restart them
        if deferred is not None:
            # Only decisions validated against the complete durable frontier may
            # retire an operation. SDK-generated text alone is never authority.
            calls = {call.tool_call_id: call for msg in own if isinstance(msg, ModelResponse)
                     for call in msg.tool_calls}
            step.refused = {key: (calls[key].tool_name, decision.message)
                            for key, decision in deferred.approvals.items() if isinstance(decision, ToolDenied)}
        async with tool_progress_scope(self._deltas, lease.run_id, (lease.generation, lease.segment_id)), \
                engine.iter(prompt, message_history=history, deferred_tool_results=deferred,
                               deps=deps, usage_limits=_USAGE_LIMITS) as agent_run:
            step.agent_run = agent_run
            _check_run_capability(engine, agent_run)
            try:
                # Ported from pydantic_ai 1.107.1 agent/abstract.py:AbstractAgent.run (L438-446: `node =
                # agent_run.next_node; while not isinstance(node, End): if agent_run.result is not None: break; node
                # = await agent_run.next(node)`), with changes: a model request node is streamed here (`node.stream`,
                # whose `next` then returns the streamed result), with runtime's checkpoint and stop check before it
                # and the frontier after it (tests/seams/test_seam_3_frontier.py's map of where they sit).
                node = agent_run.next_node
                if own and isinstance(own[-1], ModelResponse) and not own[-1].tool_calls:
                    node = await _stored_answer(agent_run, node)
                while not isinstance(node, End):
                    if agent_run.result is not None:
                        break
                    if not Agent.is_model_request_node(node):
                        node = await agent_run.next(node)
                        continue
                    # The checkpoint first, then the stop check: a step the stop was set in has run or skipped each
                    # of its calls, and its results, audits, denials and active time are stored before the segment
                    # ends. The checkpoint sends nothing, so a set stop still sends no further request. Pattern from
                    # hermes-agent@0a374d167 agent/tool_executor.py:_append_skipped_tool_results (L320-347: one
                    # result per unstarted call, flushed to the session DB after each) and
                    # _flush_session_db_after_tool_progress (L195-215), which store the round's results before
                    # agent/turn_iteration_prep.py:begin_iteration (L363-369) reads the interrupt flag before the
                    # next model call and breaks out when it is set.
                    if continuation_note is not None:
                        # The SDK's actual request is persisted by the ordinary
                        # checkpoint, with this real segment, before any model I/O.
                        node.request.parts.insert(0, SystemPromptPart(continuation_note))
                        continuation_note = None
                    if carried:
                        # Stored with the request by the checkpoint below, before any model I/O, after the history,
                        # so the cached prefix of the earlier turns is unchanged (runtime/failed_turns.py).
                        insert_carried(node.request, carried)
                        carried = []
                    if said:
                        # After the refused calls' results, and stored with them by the checkpoint below
                        node.request.parts.extend(UserPromptPart(content=note) for note in said)
                        said = []
                    # What the request states (layers 7 and 8) is recorded with it here, so the checkpoint stores it
                    # and every later request sends it again as it was sent (a request stored already keeps its own)
                    try:
                        # A request after the step set the stop is not stated: the run stops at this boundary (or
                        # sends only the step-limit summary), and the client's own checks never run on a stopped run
                        if not deps.stop.is_set():
                            # the lease first, as the checkpoint checks it (the full run after review 3): a worker
                            # whose lease ran out during the step stops with `StaleGeneration` before the client is read
                            async with self._units(lease.scope) as uow:
                                await self.fence(uow, lease.fence)
                            await _state_request(agent_run, deps, node.request, resumed=node.is_resuming_without_prompt)
                        else:
                            # marked handled and stated as nothing (`resumed=True` states nothing), so the tail's
                            # `before_model_request` does not read the client for it either (review of 62cd07fe, I1)
                            await _state_request(agent_run, deps, node.request, resumed=True)
                    except Exception as error:
                        # its reads (the client's volatile state, the status block's budget, the protected records) can be
                        # refused or fail: the step's results are stored all the same (I13), with nothing stated, and the
                        # error goes on as before (a stop ends the run at this boundary, any other error fails it); when the
                        # store cannot be written either (a lease that ran out), the read's error is the one that goes on
                        try:
                            await self._checkpoint(step, agent_run, node.request, deps,
                                                   resumed=node.is_resuming_without_prompt)
                        except Exception:
                            raise error from None
                        raise
                    requests_left = await self._checkpoint(
                        step, agent_run, node.request, deps, resumed=node.is_resuming_without_prompt
                    )
                    # The step-limit summary (02.65, `budget/summary.py`): the run's last allowed model request
                    # (one left on the root-run row, read by the checkpoint), or the one request after the frontier
                    # refused a tool-call count (the stop `tool_calls`), is sent as the summary, once per segment; any
                    # other stop sends nothing. The kernel's seam marks that one request (`summary_request`): the tool
                    # exposure offers no tool, the request tail appends the instruction to its copy, and the gateway
                    # admits it as `main`. The frontier of its answer sets the stop, so the run ends
                    # `limit_reached(<the limit>)` at the next boundary, with the summary as its output. A request after
                    # the summary that no frontier answered (a client hook's `ModelRetry` makes a retry node with no
                    # `CallToolsNode`, so no stop is set) is marked again: it is still the summary, or admission
                    # refuses it when the summary took the last request; never a request with tools past the limit
                    # (the 02.65 review's F1). A limit of 1 sends no summary (`summary_due`).
                    # 03.12's minimal I7 boundary: unresolved writes outrank even an
                    # earlier limit stop that would otherwise permit a summary.
                    if step.reconciliation:
                        break
                    if step.summary is not None:
                        summary = None if deps.stop.is_set() else step.summary
                    else:
                        summary = summary_due(deps.stop.reason(), requests_left, deps.scope.limits.model_requests)
                    if deps.stop.is_set() and summary is None:
                        break
                    if summary is not None:
                        step.summary = summary
                    published = StreamDeltas(self._deltas, lease.run_id, owner=(lease.generation, lease.segment_id))
                    with summary_request(summary):
                        async with node.stream(agent_run.ctx) as stream:
                            async for event in stream:
                                published.on(event)
                    node = await agent_run.next(node)
                    if Agent.is_call_tools_node(node):
                        await self._frontier(step, agent_run, node.model_response, deps)
            except KernelStop as stop:
                # The gateway refused an admission (design section 7.2 step 2, section 7.6): the run stops at this
                # step boundary as if the stop had been set before the request, which was never sent. Only a limit
                # or a cancel is a stop; any other `KernelStop` is an error, and the run fails with it.
                if isinstance(stop, LimitReached):
                    step.context_exhausted = (self._task_starts is not None
                        and self._task_starts.is_context_exhaustion(stop))
                    if not deps.stop.is_set():
                        step.limit_scope = getattr(stop, 'scope', None)   # the row that refused, for `run.limit_reached` (when the brake named it)
                    deps.stop.set(stop.reason.value)
                elif isinstance(stop, Cancelled):
                    deps.stop.set(CANCELLED)
                else:
                    raise
        # The SDK ran the capabilities' `after_run` as the run's block closed (the kernel's refusal check included),
        # so a refused run never reaches an end below, and the end's own errors do not pass through the
        # capabilities' `wrap_run` and `on_run_error` (the 02.33 review's M-1).
        pending_progress = (deps.stop.reason() == LimitReason.NO_PROGRESS.value
                            and agent_run.result is not None
                            and isinstance(agent_run.result.output, DeferredToolRequests))
        if deps.stop.is_set() and not pending_progress:
            # The SDK ends a run with no result without the capabilities' `after_run` (pydantic_ai 1.107.1
            # agent/__init__.py L1651-1676), so runtime runs the kernel's: a refusal it kept (a client hook
            # swallowed a `GuardViolation`) raises here, and the run fails instead of ending stopped (the
            # 02.32 review's M8). A run the SDK did reach a result for has messages the end stores.
            await self._run_end(engine, agent_run)
            status, reason = _stop_status(deps.stop.reason())
            await self._end(
                step, status, partial_output(step.stored_messages()), store=agent_run.result is not None,
                limit_reason=reason,
            )
            return
        result = agent_run.result
        if result is None:  # the SDK's own loop asserts it (`abstract.py` L448)
            raise RuntimeError(f"run {lease.run_id!r}: the SDK run ended without a result")
        # The run's messages: those its earlier segments stored (a resumed run's) and this segment's.
        messages = [*step.prior, *agent_run.new_messages()]
        # Pattern from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:terminal_run_status (L181-200:
        # `completed` only when the turn finished, never next to a partial result; otherwise `failed`), with
        # changes: our statuses, and a run finishes when no call of it is pending (design section 7.1 L567).
        if isinstance(result.output, DeferredToolRequests) or unanswered_calls(messages):
            deferred = result.output
            calls = set(unanswered_calls(messages))
            approval_calls = ({call.tool_call_id for call in deferred.approvals}
                              if isinstance(deferred, DeferredToolRequests) and not deferred.calls else set())
            if calls and calls == approval_calls:
                await self._end(step, RunStatus.WAITING_APPROVAL, partial_output(messages),
                                store=True, waiting_calls=calls)
            else:
                await self._end(step, RunStatus.FAILED, partial_output(messages), store=True, error=_PENDING_CALLS)
            return
        await self._end(step, RunStatus.COMPLETED, without_nul(to_jsonable_python(result.output)), store=True)

    async def _admitted_attachment_refs(self, uow, run):
        events = tables.outbox_events
        payload = (await uow.session.execute(select(events.c.payload).where(
            events.c.client_id == run.client_id, events.c.tenant_id == run.tenant_id,
            events.c.run_id == run.run_id, events.c.type == EventType.RUN_ADMITTED.value,
        ))).scalar_one_or_none()
        refs = attachment_refs_checked(() if payload is None else payload.get("attachment_refs", ()))
        await authorize_attachment_refs(uow, run.principal, run.session_id, refs)
        return refs

    async def _load(self, lease: RunLease) -> tuple[Run, list[ModelMessage], list[ModelMessage], int, int | None]:
        """The run, fenced; the session's history (`_history`); the run's own stored messages in `idx` order (a
        resumed run's: its earlier segments stored them; none for a new run), the history it goes on from (design
        section 8.6); the run's next `messages.idx` (0 for a run that stored nothing yet); and, for a run with stored
        messages, the model requests it has left (`Budget.remaining`; None for no limit, or a run that stored
        nothing, so sent nothing: 0 means its last one, the step-limit summary, was sent, 02.65). One unit in the
        lease's scope, read only: everything comes from the records, never from the caller (I11). Messages this SDK
        cannot decode are `IncompatibleContract` (`_readable`), so the run never goes on from part of its history,
        or from none; nothing is written, and the scanner recovers the run once the lease runs out."""
        async with self._units(lease.scope) as uow:
            run = await self.fence(uow, lease.fence)
            self._require_selected_spec(run)
            require_contract_origin(run.contracts_version)
            history = await self._history(uow, run.session_id, run.run_id)
            own, next_idx = await self._own_messages(uow, lease.run_id)
            from agentogami.kernel.runtime.resolved_history import told_resolutions
            own = await told_resolutions(uow, own, [lease.run_id] * len(own))   # A resolved write's result is its resolution
            # A run's first request is stored by the checkpoint before it is admitted, so a run with none stored has
            # sent none: only a resumed run can be past its summary.
            requests_left = (await self._budget.remaining(uow, lease.run_id)).model_requests_left if own else None
        return run, history, own, next_idx, requests_left

    async def _own_messages(
        self, uow: SqlUnitOfWork, run_id: str, *, tenant_id: str | None = None,
    ) -> tuple[list[ModelMessage], int]:
        """The run's own stored messages in `idx` order, decoded (`_readable`), and its next `messages.idx` (0 for a
        run that stored nothing yet), read in the unit's client and tenant."""
        run = await uow.runs.get(run_id)
        require_contract_origin(run.contracts_version)
        messages = tables.messages
        rows = (await uow.session.execute(
            select(messages.c.idx, messages.c.payload, messages.c.sdk_version)
            .where(
                messages.c.run_id == run_id, messages.c.client_id == uow.scope.client_id,
                messages.c.tenant_id == (tenant_id or uow.scope.tenant_id),
            )
            .order_by(messages.c.idx)
        )).all()
        return (_readable(rows), int(rows[-1].idx) + 1) if rows else ([], 0)

    async def _history(self, uow: SqlUnitOfWork, session_id: str, run_id: str) -> list[ModelMessage]:
        """The session's earlier runs that `completed`, in `(created_at, run_id)` order, each run's messages in
        `idx` order, as the SDK's messages (the caller never supplies history, I11).

        Completed runs only (the manager's decision 2, 02.32): a run that ended otherwise (`limit_reached`,
        `failed`, `cancelled`) may end in a response whose tool calls were never answered, and the SDK refuses
        a new prompt after such a history ("Cannot provide a new user prompt when the message history contains
        unprocessed tool calls", `UserPromptNode.run`, pydantic_ai 1.107.1 `_agent_graph.py` L342-345). 02.33
        defines those ends and keeps them out. A resumed run's own messages are `_load`'s, not these (02.35):
        no result is ever invented to repair a history (design section 8.6). `IncompatibleContract` when this SDK
        cannot decode them (`_readable`)."""
        runs, messages = tables.runs, tables.messages
        current = (await uow.session.execute(select(runs.c.run_id).where(
            runs.c.run_id == run_id, runs.c.client_id == uow.scope.client_id,
            runs.c.tenant_id == uow.scope.tenant_id,
        ))).scalar_one_or_none()
        if current is not None:
            run = await uow.runs.get(current)
            require_contract_origin(run.contracts_version)
            if run.parent_run_id is None:
                from agentogami.kernel.runtime.workspace_reads import verified_workspace, check_workspace_history
                workspace = await verified_workspace(uow, run)
                await check_workspace_history(uow, run.principal, session_id, run_id, workspace)
        rows = (await uow.session.execute(
            select(messages.c.payload, messages.c.sdk_version, runs.c.contracts_version, messages.c.run_id)
            .select_from(messages.join(runs, and_(
                runs.c.run_id == messages.c.run_id,
                runs.c.client_id == messages.c.client_id,
                runs.c.tenant_id == messages.c.tenant_id,
            )))
            .where(
                runs.c.client_id == uow.scope.client_id,
                runs.c.tenant_id == uow.scope.tenant_id,
                runs.c.session_id == session_id,
                runs.c.run_id != run_id,
                runs.c.status == RunStatus.COMPLETED.value,
            )
            .order_by(runs.c.created_at, runs.c.run_id, messages.c.idx)
        )).all()
        for row in rows:
            require_contract_origin(row.contracts_version)
        from agentogami.kernel.runtime.resolved_history import told_resolutions
        return await told_resolutions(uow, _readable(rows), [row.run_id for row in rows])   

    # Pattern from hermes-agent@0a374d167 agent/turn_tool_round.py:run_tool_round (L124-147: the tool-call turn
    # is persisted before any tool side effect, and when the write fails no tool runs and the turn breaks;
    # Hermes tests it in tests/agent/test_tool_call_incremental_persistence.py:
    # test_run_conversation_flushes_assistant_tool_call_before_execution, L132-178), with changes: the write is
    # one fenced transaction at each `CallToolsNode`, which also indexes the calls, counts them on the root-run
    # row and runs the no-progress guard, so the calls that run are stored and counted first; a failed write
    # raises out of `execute` (Hermes returns a "break" verdict).
    async def _frontier(
        self, step: _Step, agent_run: AgentRun[Any, Any], response: ModelResponse, deps: RunDeps
    ) -> None:
        """The frontier unit (see `execute`): the response stored, its calls indexed, counted and checked, in one
        commit before any of them runs.

        A `Refused` count sets the stop (`tool_calls`) and checks no call; a `ProgressStop` sets it
        (`no_progress`), and no call is checked again for the rest of the run. Neither raises: the response and
        the counts commit, with the stop's reason in `runs.stop_reason`, so a run resumed after its worker
        died keeps the stop (`_drive` seeds it). A tool-call ID the run already stored breaks
        `pk_message_tool_calls` and fails the unit, so no tool runs (decision 4; 02.54 normalizes the IDs). The
        no-progress notice is not written into any result (decision 3: 02.99 adds it to the request copy). The
        call a `ProgressStop` stopped is given `ProgressStop.result_text` as its result, and dispatch answers it
        with that text (`RunTally.stop_result`).

        The answer to the step-limit summary (02.65) sets the stop with the summary's limit first, in memory: the run
        ends `limit_reached(<the limit>)` at the next boundary, with no further request. Its calls (the model was
        offered no tool) are stored and indexed, never counted or checked: none runs, as dispatch refuses
        each with the stop's reason. `runs.stop_reason` is not written: `tool_calls` is there already, and
        `model_requests` is read from the root-run row's count (`_load`)."""
        lease = step.lease
        pending = self._unstored(step, agent_run)
        if not pending or pending[-1] is not response:
            raise RuntimeError(f"run {lease.run_id!r}: the response to store is not the SDK run's last message")
        response_idx = step.next_idx + len(pending) - 1
        calls = response.tool_calls
        checked: dict[str, ProgressCall] = {}
        progress_stopped = step.progress_stopped
        if step.summary is not None:
            # Pattern from opencode@aec0b9a packages/core/src/session/runner/llm.ts (L254: a tool call on the last
            # step fails, "Tools are disabled after the maximum agent steps") and hermes-agent@0a374d167
            # agent/chat_completion_helpers.py:_summary_text (L2306-2309: the summary's tool calls are discarded).
            deps.stop.set(step.summary.value)
        async with self._units(lease.scope) as uow:
            await self.fence(uow, lease.fence)
            await self._store(uow, step, pending)
            if calls:
                await uow.session.execute(insert(tables.message_tool_calls), [
                    dict(
                        client_id=lease.client_id, tenant_id=lease.tenant_id, run_id=lease.run_id,
                        tool_call_id=without_nul(call.tool_call_id), message_idx=response_idx,
                        tool_name=without_nul(call.tool_name),
                    )
                    for call in calls
                ])
            if calls and step.summary is None:
                counted = await self._budget.count_tool_calls(uow, lease.run_id, len(calls))
                stop: str | None = None
                if isinstance(counted, Refused):
                    reason = counted.reason
                    stop = reason.value if isinstance(reason, LimitReason) else reason
                    deps.stop.set(stop)
                elif not progress_stopped:
                    for call in calls:
                        progress = progress_call(call, polling=call.tool_name in step.polling, execute=call.tool_name in step.executing)
                        if progress is None:
                            continue
                        decision = await self._budget.check_progress(
                            uow, lease.fence, progress, segment_id=lease.segment_id
                        )
                        if isinstance(decision, ProgressStop):
                            # The call the guard stopped is answered with the guard's synthetic result; every
                            # other call of the response keeps dispatch's skipped-call text. Dispatch writes
                            # both (I3): it reads this one from the tally in its first stop check. Pattern from
                            # hermes-agent@0a374d167 run_agent.py:_guardrail_block_result (L1326-1328, the
                            # blocked call's result is `toolguard_synthetic_result`, agent/tool_guardrails.py
                            # L564-566, used at agent/tool_executor.py L660) with the unstarted calls of the
                            # turn answered by `_append_skipped_tool_results` (agent/tool_executor.py L320-347).
                            deps.tally.set_stop_result(call.tool_call_id, decision.result_text)
                            stop = LimitReason.NO_PROGRESS.value
                            deps.stop.set(stop)
                            progress_stopped = True
                            break
                        checked[call.tool_call_id] = progress
                if stop is not None:
                    # The stop is written in this unit, under its fence, so a worker
                    # that dies before the run's end does not lose it; `_drive` seeds a resumed run's stop with it.
                    # `runs.limit_reason` cannot hold it, being set exactly when the run is `limit_reached`
                    # (ck_runs_limit_reason_status; design section 5 L474). The first stop is kept, as `RunStop`
                    # keeps it, and it stays after the end as evidence. Pattern
                    # backend/app/models/agent_run.py:AgentRun.stop_reason (L58) and
                    # backend/app/repositories/agent_run_repo.py:finalize (L876: a stop recorded before the end
                    # decides it), and hermes-agent@0a374d167 hermes_state_sessions.py:end_session (L483-488: "the
                    # first end_reason wins"), with changes: written while the run is `running`, in the frontier's
                    # transaction, conditional on the generation (I9).
                    await self._write_run(uow, lease, stop_reason=func.coalesce(tables.runs.c.stop_reason, stop))
        step.stored(len(pending))
        step.checked.update(checked)
        step.progress_stopped = progress_stopped

    async def _checkpoint(
        self, step: _Step, agent_run: AgentRun[Any, Any], request: ModelRequest, deps: RunDeps, *,
        resumed: bool = False,
    ) -> int | None:
        """The checkpoint unit (see `execute`), before the model request `request`: the stored history becomes
        `all_messages() + [request]`, and the step's time, denials, results and audits commit with it.

        The request is stored as the node holds it before it is sent: the SDK stamps its timestamp and
        instructions when it sends it (`_prepare_request`). The results recorded are the raw tool returns of the
        calls the guard checked (decision 3), a retry prompt's text for a call whose tool asked the model to retry.

        `resumed` (the node's `is_resuming_without_prompt`): `request` is the run's last stored request, which the
        SDK sends again (a resumed run whose history ends in a request; `UserPromptNode.run`, pydantic_ai 1.107.1
        `_agent_graph.py` L298-308). It is stored already, so it is not stored again, and the SDK leaves it out of
        `new_messages()` (L914-921).

        Returns the model requests the run has left (`Budget.remaining`, read in the unit; None for no limit), which
        tell whether `request` is the step-limit summary (02.65, `summary_due`). It is read only while it can: not
        once the stop is set (no request, or the `tool_calls` summary, follows) or the summary was sent."""
        lease = step.lease
        pending = self._unstored(step, agent_run)
        if not resumed and not any(message is request for message in pending):
            pending.append(request)
        # A tool that raised `ModelRetry` is answered by the SDK with a `RetryPromptPart`, not a `ToolReturnPart`:
        # its `model_response()` is what the model reads, so it is the call's result for the guard too.
        returns = [
            part for part in request.parts
            if isinstance(part, (ToolReturnPart, RetryPromptPart)) and part.tool_call_id in step.checked
        ]
        results = [
            ProgressResult(
                step.checked[part.tool_call_id],
                part.model_response_str() if isinstance(part, ToolReturnPart) else part.model_response(),
            )
            for part in returns
        ]
        now = self._clock()
        async with self._units(lease.scope) as uow:
            run = await self.fence(uow, lease.fence)
            await self._store(uow, step, pending)
            step.reconciliation = await OperationRepository(uow.session, uow.scope).has_unresolved_writes(lease.run_id)
            if step.reconciliation:
                deps.stop.set("needs_reconciliation")
            await self._write_run(
                uow, lease, active_time_s=_active_time(run, now), active_since=now,
                policy_denials=deps.tally.denials,
            )
            if not step.started:
                await uow.session.execute(
                    update(tables.run_segments).where(*_segment_row(lease)).values(sdk_run_id=agent_run.run_id)
                )
            if results:
                await self._budget.record_results(uow, lease.fence, results)
            # The audits and the denials are read inside the unit and cleared once it has committed: a unit that
            # fails (a `Conflict`, a lost store, a cancel at its flush or its COMMIT) leaves both queues as they
            # were, so the run's end writes the audits and the count it holds with the events it queued (the 02.34
            # review's M1; design section 7.7: "outcomes are still committed").
            audits = _queued_audits(deps.tally)
            self._emit_audits(uow, lease, audits)
            denied = deps.tally.queued_denials()
            self._emit_denials(uow, lease, denied)
            requests_left: int | None = None
            if not deps.stop.is_set() and step.summary is None:
                requests_left = (await self._budget.remaining(uow, lease.run_id)).model_requests_left
        _clear_audits(deps.tally, len(audits))
        deps.tally.clear_denials(len(denied))
        step.stored(len(pending))
        step.started = True
        for part in returns:
            step.checked.pop(part.tool_call_id, None)
        return requests_left

    # Pattern from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:terminal_run_status (L181-200: one
    # terminal status per run with the fields every terminal event carries, `partial` among them) and
    # reference-app backend/app/services/chat_service.py (L2116-2122, also L2033, L2048, L2062: pending
    # approvals expire in the transaction that STARTS the superseding turn), with changes: ours rejects them in
    # the transaction that ends the run (design section 7.1: every terminal transition supersedes them), and the
    # status, the partial output, the active time, the lease, the segment, `reject_pending` and the events commit
    # in that one fenced transaction (I9), conditional on the generation.
    async def _end(self, step, status, result, **kwargs):
        """Commit the end, joining live descendants outside every DB unit.

        The completion census and terminal write share the root transaction
        mutex, so a concurrent child admission cannot escape the gate.
        """
        while True:
            pending = await self._end_once(step, status, result, **kwargs)
            if not pending:
                # Cache audit gap 4, review L3: the run's own cache totals, one line, counts only; never fails the end.
                await log_run_cache_usage(self._units, step.lease.scope, step.lease.run_id)
                return
            if step.deps is None:
                raise GuardViolation("a parent cannot join children without execution identity")
            try:
                for child in pending:
                    await self._wait_child(step.deps, child)
            except (Cancelled, LimitReached) as stop:
                # This join runs after the SDK's KernelStop handler has closed.
                # Keep the same stop semantics, then let the fenced end retain
                # the answer, unresolved-write precedence and child teardown.
                step.deps.stop.set(stop.reason.value if isinstance(stop, LimitReached) else CANCELLED)
                status, kwargs["limit_reason"] = _stop_status(step.deps.stop.reason())

    async def _end_once(
        self,
        step: _Step,
        status: RunStatus,
        result: Any,
        *,
        store: bool = False,
        limit_reason: LimitReason | None = None,
        error: str | None = None,
        failure_reason: str | None = None,
        only_if_cancel_requested: bool = False,
        waiting_calls: set[str] | None = None,
    ) -> Sequence[str] | None:
        """The segment ends and the run takes the terminal `status`, in one fenced unit (see `execute`): with
        `store`, the SDK run's messages not yet stored (an end the SDK reached); the run `status` (conditional on
        the generation) with `limit_reason` and its result (the output, or the persisted partial output; JSON, NUL
        removed), its active time folded, `active_since` and the lease cleared, `revision` + 1 and its denial
        count; `reject_pending`, after the status is written; the segment ended with `status` as its end reason;
        the read audits and counted denials not yet written; `segment.ended` and the run's event, which name the
        segment, the generation and, for `limit_reached`, the reason, for `failed`, `error` (a class name or
        `pending_calls`), for `cancelled`, `superseded_by` (`None`: `run.cancelled`'s one payload, 02.34), never the
        output or an error's message. With `only_if_cancel_requested` (a cancelled task, `_cancelled`), the unit
        writes nothing unless the fenced row's `cancel_requested` is set (the 02.41 review's F3)."""
        lease = step.lease
        agent_run, deps = step.agent_run, step.deps
        pending = self._unstored(step, agent_run) if store and agent_run is not None else []
        audits: Sequence[ReadAudit] = ()
        denied: Sequence[ToolDenial] = ()
        now = self._clock()
        async with self._units(lease.scope) as uow:
            if only_if_cancel_requested:
                # reference run 9: a lost lease's task stayed in this unit for good, its fence waiting for a row a stuck unit
                # held. A cancelled task's end waits for no lock longer than 's bound; a refusal writes nothing
                # (`_cancelled` logs it) and the scanner ends the run (`recover`: cancelled when cancel was asked).
                await bound_lock_waits(uow.session)
            from agentogami.kernel.runtime.children import lock_tree
            observed = await uow.runs.get(lease.run_id)
            await lock_tree(uow, observed.root_run_id)
            run = await self.fence(uow, lease.fence)
            if only_if_cancel_requested and not run.cancel_requested:
                return  # no cancel was asked for: the run stays `running` until the scanner recovers it
            if run.cancel_requested and status is RunStatus.COMPLETED:
                status, limit_reason, error = RunStatus.CANCELLED, None, None
            if status is RunStatus.COMPLETED:
                tree = await self._tree(uow, run)
                pending_children = (await uow.session.execute(select(tables.runs.c.run_id).where(
                    tables.runs.c.run_id.in_(tree), tables.runs.c.run_id != run.run_id,
                    tables.runs.c.status.not_in(_TERMINAL),
                    tables.runs.c.client_id == run.client_id, tables.runs.c.tenant_id == run.tenant_id,
                ).order_by(tables.runs.c.run_id))).scalars().all()
                if pending_children:
                    return pending_children
            if status is not RunStatus.CANCELLED and await OperationRepository(
                    uow.session, uow.scope).has_unresolved_writes(lease.run_id):
                status, limit_reason, error = RunStatus.NEEDS_RECONCILIATION, None, None
            if run.cancel_requested and status is RunStatus.FAILED:
                # N2 (lane-B rerun): the cancel is durable before it reaches the worker's run, and a client's layer-7 context read
                # in that window refuses the flagged run (-> `VolatileStateFailed`). A run whose Stop was asked for ends
                # `cancelled`, as one that completes after the flag does; an unresolved write was ruled on just above.
                status, limit_reason, error = RunStatus.CANCELLED, None, None
            await self._store(uow, step, pending)
            resume_ready = False
            if status is RunStatus.WAITING_APPROVAL and run.cancel_requested:
                # 03.13/7.7: cancel already rejected the pending operations in its
                # transaction. End under this fence without requiring that now
                # closed frontier to remain resumable.
                status = RunStatus.CANCELLED
            if status is RunStatus.WAITING_APPROVAL:
                # The SDK's deferral is control flow, never proof of a durable request.
                # Decisions can commit after ASK and before ApprovalRequired. Validate
                # the complete request set, including resolved rows, under the run lock.
                own, _ = await self._own_messages(uow, lease.run_id)
                try:
                    if not waiting_calls or set(unanswered_calls(own)) != waiting_calls:
                        raise GuardViolation("approval requests do not cover the stored frontier")
                    decisions = await stored_decisions(
                        uow, run, own, now, self._approval_binding, spec_ref=await self._resolve_run_spec(uow, run),
                        required=True, allow_pending=True,
                    )
                except (Conflict, GuardViolation):
                    status, error = RunStatus.FAILED, _PENDING_CALLS
                else:
                    resume_ready = decisions is not None
            # The answer signal marker is the platform's syntax and leaves every stored answer; a well-formed final
            # line of a completed answer is kept as the agent's own estimate, only for a spec that asked for it.
            signal, placed, unplaced = None, (), ()
            if isinstance(result, str):
                # The signal line is split off first, then each reply marker gets the
                # text of its tool's result in this run's own stored messages; a marker of a run that did not complete is
                # removed. Redaction runs after, on the whole answer. The stored messages keep the marker.
                result, signal, placed, unplaced = final_answer(
                    result, [*step.stored_messages(), *pending] if status is RunStatus.COMPLETED else (), step.reply_tools)
                if status is not RunStatus.COMPLETED or not step.answer_signals:
                    signal = None
                elif signal is not None and signal.topic is not None and signal.topic not in step.conversation_tags:
                    # A tag outside the client's closed list is no tag (it could never be counted); the refusal is logged
                    _log.warning("run %s: the answer signal named a tag outside the agent's tag list; no tag kept", lease.run_id)
                    signal = within_tags(signal, step.conversation_tags)
                if unplaced:
                    _log.warning("run %s: %d reply marker(s) could not be placed and were removed (%s)", lease.run_id,
                                 len(unplaced), ",".join(sorted({item.reason for item in unplaced})))
            stored = redact_result(result)   # the stream and the transcript are redacted, so is the result (H1)
            if status is RunStatus.COMPLETED and step.output is not None and isinstance(result, str):
                # A typed answer is validated once more as it is stored: redaction may have changed a value. One that no
                # longer matches (or is no longer an object) fails the run as the output check would, with no answer stored
                if check_answer(step.output, stored, object_required=step.output.always
                                or object_text(result) is not None).problems:
                    _log.warning("run %s: the typed answer no longer matched its schema after redaction", lease.run_id)
                    status, stored = RunStatus.FAILED, None
                    error, failure_reason = OutputInvalid.__name__, OUTPUT_INVALID
            values: dict[str, Any] = {
                "status": status.value, "limit_reason": None if limit_reason is None else limit_reason.value,
                "result": stored,
                "active_time_s": _active_time(run, now), "active_since": None, "lease_owner": None,
                "lease_expires_at": None, "revision": tables.runs.c.revision + 1,
            }
            if deps is not None:
                values["policy_denials"] = deps.tally.denials
            if status in {RunStatus.WAITING_APPROVAL, RunStatus.CANCELLED}:
                values["resume_requested"] = resume_ready
            await self._write_run(uow, lease, **values)
            if status in {RunStatus.FAILED, RunStatus.LIMIT_REACHED}:
                await self._schedule_child_teardown(uow, run.run_id, run.principal)
            if (self._task_starts is not None and step.context_exhausted
                    and status is RunStatus.LIMIT_REACHED and limit_reason is LimitReason.CONTEXT):
                await self._task_starts.context_exhausted(uow, run)
            if resume_ready:
                # Same transaction as releasing this segment: a callback that saw
                # RUNNING cannot lose the continuation, and the worker alone claims it.
                self._emit(uow, EventDraft(
                    type=EventType.RUN_RESUME_REQUESTED, run_id=lease.run_id, segment_id=None,
                    op_id=None, attempt_id=None, payload={"generation": lease.generation},
                ))
            if status is not RunStatus.WAITING_APPROVAL:
                await self._reject_pending.reject_pending(uow, lease.run_id)
            ended: dict[str, Any] = {"ended_at": now, "end_reason": status.value}
            if not step.started and agent_run is not None:
                ended["sdk_run_id"] = agent_run.run_id
            await uow.session.execute(update(tables.run_segments).where(*_segment_row(lease)).values(**ended))
            if deps is not None:
                audits = _queued_audits(deps.tally)  # both cleared below, once this unit has committed (M1)
                self._emit_audits(uow, lease, audits)
                denied = deps.tally.queued_denials()
                self._emit_denials(uow, lease, denied)
            self._emit(uow, EventDraft(
                type=EventType.SEGMENT_ENDED, run_id=lease.run_id, segment_id=lease.segment_id, op_id=None,
                attempt_id=None,
                payload={"segment_id": lease.segment_id, "generation": lease.generation, "end_reason": status.value},
            ))
            payload: dict[str, Any] = {"generation": lease.generation, "segment_id": lease.segment_id}
            if limit_reason is not None:
                payload["limit_reason"] = limit_reason.value
                if limit_reason is LimitReason.BUDGET and step.limit_scope is not None:
                    payload["limit_scope"] = step.limit_scope.value   # production 2026-12-11: which budget row refused
            if error is not None:
                payload["error"] = error
                if failure_reason is not None and status is RunStatus.FAILED:
                    payload["reason"] = failure_reason  
            if status is RunStatus.CANCELLED:
                payload["superseded_by"] = None
            if signal is not None:
                payload["signal"] = signal.model_dump(mode="json")
            if status is RunStatus.COMPLETED and placed:
                payload["inserted"] = [item.model_dump(mode="json") for item in placed]
            if status is RunStatus.COMPLETED and unplaced:
                payload["unplaced"] = [item.model_dump(mode="json") for item in unplaced]
            if status not in (RunStatus.WAITING_APPROVAL, RunStatus.NEEDS_RECONCILIATION):
                self._emit(uow, EventDraft(
                    type=_RUN_ENDED[status], run_id=lease.run_id, segment_id=lease.segment_id, op_id=None,
                    attempt_id=None, payload=payload,
                ))
        if deps is not None:
            _clear_audits(deps.tally, len(audits))
            deps.tally.clear_denials(len(denied))
        step.stored(len(pending))
        step.ended_as = status

        from agentogami.kernel.runtime.children import release_children
        await release_children(self, lease.scope, root_id=run.root_run_id)

    async def _fail(self, step: _Step, error: Exception) -> None:
        """The run fails on `error` (`_end`, `failed`), with the partial output its segment stored. The caller
        raises `error` again; a failure to write the end is logged by its class (the run stays `running` until
        its lease runs out, and the scanner recovers it, 02.35), never raised over `error`."""
        # The reason code the error's typed class names (the gateway's `run_failure_reason`; runtime sits beside the
        # gateway and does not import it), copied only when it is one of the registry's fixed codes.
        reason = getattr(error, "run_failure_reason", None)
        try:
            await self._end(
                # A typed answer that never matched its schema keeps no text: the last attempt was not the answer
                step, RunStatus.FAILED, None if reason == OUTPUT_INVALID else partial_output(step.stored_messages()),
                error=type(error).__name__,
                failure_reason=reason if isinstance(reason, str) and reason in RUN_FAILURE_REASONS else None,
            )
        except Exception as failure:  # noqa: BLE001 - `error` is the one the caller raises
            _log.warning(
                "run %s: its failure (%s) was not written: %s", step.lease.run_id, type(error).__name__,
                type(failure).__name__,
            )

    async def _cancelled(self, step: _Step) -> None:
        """The run's task was cancelled: the segment ends `cancelled` with the partial output its segment
        stored (`_end`, its stop-path twin: the messages not yet stored are not stored, as a stopped segment's), but
        only when the run's durable `cancel_requested` is set, read in the end's fenced unit (the 02.41 review's F3).
        A task cancelled for any other reason (the worker shutting down, a lost renewal) writes nothing, and the
        scanner later makes the run `interrupted`. By then, a cut model stream's attempt keeps its hold (the gateway
        settles nothing for it) and a read in flight was signalled with the task (its audit is in the tally,
        and the end's unit commits it). The caller raises the `CancelledError` again; a failure to write the end is
        logged by its class (the scanner recovers the run, as for `_fail`), never raised over it: at INFO for
        `StaleGeneration`, which only says the run had already moved on (its end committed before a late `_signal`,
        or a worker's stop released it before it cancelled the task; the 02.34 review's M2), at WARNING otherwise."""
        try:
            await self._end(
                step, RunStatus.CANCELLED, partial_output(step.stored_messages()), only_if_cancel_requested=True
            )
        except StaleGeneration:
            _log.info("run %s: its cancel was not written: the run had already moved on", step.lease.run_id)
        except Exception as failure:  # noqa: BLE001 - the `CancelledError` is the one the caller raises
            _log.warning("run %s: its cancel was not written: %s", step.lease.run_id, type(failure).__name__)

    # --- what a run came to (02.33) ---

    # Pattern from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:_load_owned_run (L1036-1054: a run
    # another owner holds is a 404) and terminal_run_status (L181-200: the run's status and its `partial` flag),
    # with changes: the run is read in the caller's client and tenant, the output and the partial output are the
    # run's stored result, and the usage is the root-run budget row.
    async def result(self, run_id: str, actor: Principal) -> RunResult:
        """What the run `run_id` came to, for `actor` (the `GET /api/runs/{run_id}` body; design section 5
        L471-478). One read-only unit in the actor's client and tenant (`scope_of`); a run that is not there, or is
        another subject's, is `NotFound`, unless the actor holds `OPERATOR_SCOPE` (the operator of an
        account sees its subjects' runs; another account's run is not found for anyone).

        `output` is the run's stored result: its output once `completed`, the persisted partial output otherwise
        (design section 7.1: `limit_reached` returns its partial output; conformance A4 reads it as the output),
        and `partial` the same value for a run that did not complete, `None` for one that did. `usage` is the
        run tree's root-run budget row, settled and held. The trusted verifier reads current evidence;
        absent that binding, verification remains `not_requested` (04.90 / P04-8).
        Pending approval and unresolved write IDs are read from scoped committed
        state (03.03/03.13), including after reconstruction and late receipts.
        `StateUnavailable` without the store."""
        async with self._units(scope_of(actor)) as uow:
            await require_not_erased(uow, run_id)  # S5: the receipt wins before any `runs` decode
            run = await uow.runs.get(run_id)
            if _hidden(run.principal.subject_id, actor):
                raise NotFound(f"no run {run_id!r}")
            usage = await root_usage(uow, run)  # the one usage reader, `inspect`'s too (the 02.34 review's M6)
            approvals = await ApprovalRepository(uow.session, uow.scope).list_pending(run_id=run_id)
            unresolved = await OperationRepository(uow.session, uow.scope).unresolved_writes(run_id)
            verification = (VerificationStatus.NOT_REQUESTED if self._verification_status is None
                            else await self._verification_status(uow, run))
            if not isinstance(verification, VerificationStatus):
                raise GuardViolation("verification reader returned an invalid status")
        # Redacted on the way out as well as when the end stores it: a run that ended before the store redacted
        # (or one written by hand) still never returns a secret-shaped answer the stream hid (H1).
        output = redact_result(run.result)
        return RunResult(
            run_id=run.run_id, status=run.status, output=output,
            partial=None if run.status is RunStatus.COMPLETED else output, limit_reason=run.limit_reason,
            verification_status=verification,
            pending_approvals=tuple(approval.approval_id for approval in approvals), unresolved_operations=unresolved,
            usage=usage,
        )

    @staticmethod
    def _unstored(step: _Step, agent_run: AgentRun[Any, Any]) -> list[ModelMessage]:
        """The SDK run's new messages that are not stored yet (`AgentRun.new_messages`, which leaves out the
        history the run was given)."""
        new = agent_run.new_messages()
        if len(new) < step.sdk_stored:
            raise RuntimeError(f"run {step.lease.run_id!r}: the SDK run holds fewer messages than were stored")
        return list(new[step.sdk_stored:])

    async def _store(self, uow: SqlUnitOfWork, step: _Step, messages: Sequence[ModelMessage]) -> None:
        """One `messages` row per message, `idx` continuing the run's sequence (`stored_payload`)."""
        lease = step.lease
        rows = [
            dict(
                client_id=lease.client_id, tenant_id=lease.tenant_id, run_id=lease.run_id, idx=step.next_idx + offset,
                session_id=step.session_id, segment_id=lease.segment_id, payload=stored_payload(message),
                sdk_version=step.sdk_version,
            )
            for offset, message in enumerate(messages)
        ]
        if rows:
            await uow.session.execute(insert(tables.messages), rows)
        refused: dict[str, str] = {}
        for message in messages:
            if not isinstance(message, ModelRequest):
                continue
            for part in message.parts:
                expected = step.refused.get(getattr(part, "tool_call_id", None))
                if expected is None:
                    continue
                if (not isinstance(part, ToolReturnPart) or part.outcome != "denied"
                        or (part.tool_name, part.content) != expected or part.tool_call_id in refused):
                    raise GuardViolation("stored approval refusal does not match its validated decision")
                refused[part.tool_call_id] = expected[1]
        if refused:
            if self._close_refused is None:
                raise GuardViolation("dispatch approval refusal writer is not wired")
            # Design 7.4/7.7 (03.08): dispatch alone closes the operations, in
            # this same fenced UOW as the actual SDK refusal returns above.
            await self._close_refused(uow, lease.run_id, refused)

    async def _write_run(self, uow: SqlUnitOfWork, lease: RunLease, **values: Any) -> None:
        """The conditional write on the run's row at the lease's generation (I9); a miss is `StaleGeneration`."""
        runs = tables.runs
        written = (await uow.session.execute(
            update(runs).where(*_run_row(lease)).values(**values).returning(runs.c.run_id)
        )).first()
        if written is None:
            raise StaleGeneration(f"run {lease.run_id!r} moved past generation {lease.generation}")

    def _emit_audits(self, uow: SqlUnitOfWork, lease: RunLease, audits: Sequence[ReadAudit]) -> None:
        """One `tool.audited` per read audit, its payload the `ReadAudit` in JSON mode (02.71)."""
        for audit in audits:
            self._emit(uow, EventDraft(
                type=EventType.TOOL_AUDITED, run_id=lease.run_id, segment_id=lease.segment_id, op_id=None,
                attempt_id=None, payload=audit.model_dump(mode="json"),
            ))

    def _emit_denials(self, uow: SqlUnitOfWork, lease: RunLease, denials: Sequence[ToolDenial]) -> None:
        """One `tool.denied` per queued denial, counted or not, its payload the `ToolDenial` in JSON mode (02.73)."""
        for denial in denials:
            self._emit(uow, EventDraft(
                type=EventType.TOOL_DENIED, run_id=lease.run_id, segment_id=lease.segment_id, op_id=None,
                attempt_id=None, payload=denial.model_dump(mode="json"),
            ))


@dataclass
class _Step:
    """What `execute` keeps between its units for one segment: the lease, the run's session and the SDK version
    its rows record, the run's next `messages.idx`, the messages the run's earlier segments stored (a resumed
    run's, 02.35), how many of the SDK run's new messages are stored, whether the first checkpoint committed, the
    calls the guard checked whose results are not recorded yet (by tool call ID), whether the guard stopped
    the run (then no call is checked again), and the limit whose step-limit summary the segment sent (02.65: one
    per segment); once known, the run's deps, its SDK run and the engine's polling tools (02.33: the segment's end
    reads them) and its code-execution tools (H1-04)."""

    lease: RunLease
    session_id: str
    sdk_version: str
    next_idx: int
    prior: list[ModelMessage] = field(default_factory=list)
    sdk_stored: int = 0
    started: bool = False
    checked: dict[str, ProgressCall] = field(default_factory=dict)
    progress_stopped: bool = False
    summary: LimitReason | None = None
    reconciliation: bool = False
    context_exhausted: bool = False
    deps: RunDeps | None = None
    agent_run: AgentRun[Any, Any] | None = None
    polling: frozenset[str] = frozenset()
    executing: frozenset[str] = frozenset()
    refused: dict[str, tuple[str, str]] = field(default_factory=dict)
    limit_scope: BudgetScopeKind | None = None   # the budget row a model admission's refusal named (the brake's `Refused.stop()`)
    ended_as: RunStatus | None = None
    answer_signals: bool = False   # The assembled spec asks for the answer signal (`AssembledAgent.answer_signals`)
    conversation_tags: tuple[str, ...] = ()   # The ids of its client's tags (`AssembledAgent.conversation_tags`)
    reply_tools: frozenset[str] = frozenset()   # The assembled agent's reply tools (`AssembledAgent.reply_tools`)
    output: OutputSpec | None = None   # The assembled agent's typed answer (`AssembledAgent.output`)

    def stored(self, n: int) -> None:
        """`n` more messages committed."""
        self.next_idx += n
        self.sdk_stored += n

    def stored_messages(self) -> list[ModelMessage]:
        """The run's stored messages: its earlier segments' (`prior`), then the SDK run's new messages this segment
        stored, as far as the run holds them: a stop set at a step boundary leaves the request its checkpoint
        stored unsent, so the SDK run never took it."""
        if self.agent_run is None:
            return list(self.prior)
        return [*self.prior, *self.agent_run.new_messages()[: self.sdk_stored]]


@dataclass
class _Held:
    """A run this process executes (02.34): its step (whose deps hold the stop), the task `execute` runs in, and
    whether a cancel has signalled it (a task is cancelled once)."""

    step: _Step
    task: asyncio.Task[Any]
    signalled: bool = False


# Pattern from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:terminal_run_status (L181-200: "An
# interrupted turn is `cancelled`"), with changes: every other stop is a refused limit, `limit_reached(reason)`
# (design section 7.1, section 7.6).
def _stop_status(reason: str | None) -> tuple[RunStatus, LimitReason | None]:
    """The status a stop's `reason` ends the run with, and its limit reason: `cancelled` for budget's `CANCELLED`,
    `limit_reached(reason)` for a `LimitReason`. Any other reason raises `ValueError` (the run then fails).

    The kernel sets `CANCELLED` only from the durable flag (02.34): the gateway's model admission refused
    (`Cancelled`, from budget `admit`'s fence), dispatch's read admission refused (budget `remaining`), or `_signal`
    after a cancel committed. Such a stop ends the segment at a step boundary, where nothing is in flight; a cancel
    that cuts a stream or a read cancels the task instead, and `_cancelled` ends it (design section 7.7)."""
    if reason == CANCELLED:
        return RunStatus.CANCELLED, None
    if reason == "needs_reconciliation":
        return RunStatus.NEEDS_RECONCILIATION, None
    return RunStatus.LIMIT_REACHED, LimitReason(reason)


# Pattern from pydantic_ai 1.107.1 _agent_graph.py:UserPromptNode.run (L338-341: a history that ends in a response
# with no tool call, and no instructions to send, goes on with `CallToolsNode(last response)`: "nothing new to send to
# the model") and run.py:AgentRun.next (L330-337: drive the run "by passing in the node you want to run next ... or
# skip certain nodes"), with changes: the same node when the agent has instructions, where the SDK would send them
# in an empty request after the stored answer (L363: a prefill and a paid call; the 02.35 review's I-2).
async def _stored_answer(
    agent_run: AgentRun[Any, Any], node: Any
) -> Any:
    """The node a resumed run whose stored history ends in a response with no tool call (the final answer the frontier
    stored before the end committed) goes on with: the SDK's own reading of that history (`node`, its
    `UserPromptNode`, run here), unless that is a request with nothing in it after the answer; then the SDK's own
    handling of the stored response (`CallToolsNode`), which validates its output as the first time and ends the run
    with no model request."""
    node = await agent_run.next(node)
    if Agent.is_model_request_node(node) and not node.is_resuming_without_prompt and not node.request.parts:
        last = agent_run.ctx.state.message_history[-1]
        if isinstance(last, ModelResponse) and not last.tool_calls:
            return CallToolsNode(last)
    return node


def _readable(rows: Sequence[Any]) -> list[ModelMessage]:
    """`rows` (`payload`, `sdk_version`) as the SDK's messages, in order. `IncompatibleContract` when this SDK cannot
    decode them (design section 12.6 L1311: "a readable message format"; the 02.35 review's M-2), naming the versions
    that wrote them, other than this SDK's; never part of them, and never none (pattern from hermes-agent@0a374d167
    gateway/session_transcript.py:SessionTranscriptMixin.load_transcript, L539-560: "a failed canonical read ... must
    fail closed, not start from []"). The decoder's own error is dropped: it quotes the stored content."""
    try:
        return decode_history([row.payload for row in rows])
    except ValueError:  # pydantic's `ValidationError`
        versions = {str(row.sdk_version) for row in rows}
        written = ", ".join(sorted(versions - {_SDK_VERSION} or versions))
        raise _UnreadableSDKHistory(
            f"pydantic-ai-slim {written} messages", f"pydantic-ai-slim {_SDK_VERSION} messages"
        ) from None


async def _state_request(agent_run: AgentRun[Any, Any], deps: RunDeps, request: ModelRequest, *, resumed: bool) -> None:
    """The run's request tail (compose's `RequestTail`, a top-level capability of the run) adds to `request` what it
    states before the checkpoint stores it (`RequestTail.state_request`). Runtime does not import compose or context, so the
    capability is found by its method, as `_check_run_capability` reads the run's capabilities; a run with none adds nothing."""
    for capability in getattr(agent_run.ctx.deps.root_capability, "capabilities", ()):
        state = getattr(capability, "state_request", None)
        if state is not None:
            await state(deps, agent_run.all_messages(), request, resumed=resumed)


def _check_run_capability(engine: Agent[Any, Any], agent_run: AgentRun[Any, Any]) -> None:
    """G12 on the run's own capabilities (the 02.90 review's carry-forward): `iter` runs the agent's capabilities
    through their `for_run` (pydantic_ai 1.107.1 `agent/__init__.py` L1386) and the run uses what they return
    (`GraphAgentDeps.root_capability`), which `agent_check` never saw. The first and last top-level
    capabilities `agent_check` confirmed on `engine` (the kernel capability and the model guard) must still be
    the run's first and last, by identity; otherwise `GovernanceBypass` (a run start that skips the governed
    path), before any model request. 02.93's `check_composition` scans the rest of the run's tree."""
    built = list(getattr(engine.root_capability, "capabilities", ()))
    ran = list(getattr(agent_run.ctx.deps.root_capability, "capabilities", ()))
    if not built or not ran or ran[0] is not built[0] or ran[-1] is not built[-1]:
        raise GovernanceBypass(
            "capabilities: the run's capabilities (their for_run) do not keep the kernel capability first and"
            " the model guard last (G12)"
        )


# Pattern from hermes-agent@0a374d167 agent/session_persistence.py:_flush_messages_to_session_db_unlocked (L499-506:
# the flush cursor `_last_flushed_db_idx` moves only once the write succeeded, "only on full success", so a failed
# write leaves its messages to the next flush) and agentogami kernel/dispatch/capability.py:_name_the_artifact (02.75:
# `RunTally` has no peek, so its audit queue is drained and queued again in its order, with no await between: one
# event loop owns a run), with changes: the cursor is the queue itself, read in the unit that writes the
# audits and cleared by the count that unit wrote once it has committed, as `RunTally.clear_denials` does for the
# denials (02.73; the 02.34 review's M1). A COMMIT whose outcome is unknown (`SqlUnitOfWork.__aexit__`) leaves them
# queued, and the next unit may write them again: each emit is a new event (its own `event_id` and `seq`), so a
# repeated audit is a duplicate event, never a failed unit, and is preferred over a lost one.
def _queued_audits(tally: RunTally) -> tuple[ReadAudit, ...]:
    """The read audits queued in `tally`, in order; the queue is kept (`_clear_audits` drops them)."""
    audits = tally.drain_audits()
    for audit in audits:
        tally.queue_audit(audit)
    return audits


def _clear_audits(tally: RunTally, committed: int) -> None:
    """Drops the first `committed` queued audits: the ones `_queued_audits` returned, whose events the unit has
    now committed. An audit queued after that read stays queued."""
    for audit in tally.drain_audits()[committed:]:
        tally.queue_audit(audit)


def _run_row(lease: RunLease) -> list[ColumnElement[bool]]:
    runs = tables.runs
    return [
        runs.c.run_id == lease.run_id, runs.c.client_id == lease.client_id, runs.c.tenant_id == lease.tenant_id,
        runs.c.generation == lease.generation,
    ]


def _scoped_run(uow: SqlUnitOfWork, run_id: str) -> list[ColumnElement[bool]]:
    """The run `run_id`'s row in the unit's client and tenant."""
    runs = tables.runs
    return [runs.c.run_id == run_id, runs.c.client_id == uow.scope.client_id, runs.c.tenant_id == uow.scope.tenant_id]


def _segment_row(lease: RunLease) -> list[ColumnElement[bool]]:
    segments = tables.run_segments
    return [
        segments.c.segment_id == lease.segment_id, segments.c.run_id == lease.run_id,
        segments.c.client_id == lease.client_id, segments.c.tenant_id == lease.tenant_id,
    ]



# running segment, never negative), private to budget, so its three lines are repeated here: runtime folds the
# time budget reads.
def _active_time(run: Run, now: datetime) -> float:
    """The run's active time at `now`: the stored total plus the time since `active_since`, never negative."""
    if run.active_since is None:
        return run.active_time_s
    return run.active_time_s + max(0.0, (now - run.active_since).total_seconds())
