"""The kernel tool capability, dispatch's decision point (work items 02.70, 02.71, 02.74; spec 02
dispatch-policy §4, "Kernel capability"; design §4.1 rule 9, §4.6 L361, §7.1, §7.3, §7.6, I3).

03.03 extends step 5 below: a configured Ask is committed through the injected
ApprovalWriter before ApprovalRequired; it mints no token. Pending replay may only
defer the exact still-pending request. A human no-progress stop uses this same path
with an exclusive initiating-subject reviewer; automatic and child runs still stop.
03.06 admits approved calls; 03.11 governs uncertain follow-ups. 03.12 replays
recorded outcomes and stops uncertain calls before releasing the run lock.

Compose (02.90) lists it first in `capabilities=[...]`, and it orders itself outermost by an edge to
every other capability, so its async `wrap_tool_execute` sees every tool call before any other
capability does. For each call it:
1. raises the run's refusal again, if it had one, before anything else: a refused run starts no
   further call (in a sequential batch, the calls after one whose refusal a capability turned into
   a retry prompt). Then, once the run's stop signal is set (02.74; §7.1 L574–577), it refuses every
   new call with Hermes's skipped-call text and the stop's reason, `{"error": "Tool execution
   cancelled — <tool> was skipped: the run stopped (<reason>)"}`: no token, no policy call, no denial
   count, no audit. The one call the no-progress guard stopped gets the guard's synthetic result instead
   (02.73; runtime records it in the tally, `RunTally.stop_result`). A call already running finishes;
2. resolves the tool in the registry (§7.3 step 1). A tool with no `ToolSpec` is denied: no token,
   nothing runs, and the model gets Hermes's unknown-tool error as the call's result;
3. validates the args against `ToolSpec.input_model`. The SDK has validated them against the tool's
   own schema before any hook (`tool_manager.py:validate_tool_call`), which may differ, so a failure
   here raises `ModelRetry`: the SDK's counted retry (§7.6 L732), with no token and nothing run;
4. reads the run's identity, scope and tally from its deps (`RunDeps`), looks up the logical call
   in authenticated tenancy (`replay.replay_check`, 03.02), and replays an existing operation
   under §7.5, retaining its stored binding. Preparation (§7.3 step 2) snapshots canonical immutable args,
   the digest and server `op_id`; writes additionally resolve the resource, declared preconditions
   and reviewer description off the event loop, using only the client's SDK-free context;
5. asks policy (§7.3 step 3). A Deny is the call's result, its reason and nothing else (§7.6); it
   counts in the run's tally unless it is `APPROVAL_NOT_ADMITTED`, stage 2's answer to an approval
   (spec 02 §10). A counted Deny is queued for runtime's checkpoint as `tool.denied`, and the one that
   reaches the run's `RunScope.limits.policy_denials` sets the stop signal, `denials` (02.73; §7.6
   L727–729). A call of an EXECUTE tool this installation has no execution backend for is answered
   before step 4 and queued as `tool.denied` too, uncounted (I14). For an allowed READ it then reads the
   run's time left and admits a paid read (02.74; §7.3 step 5, `_admit`): the read's bound is
   min(`ToolSpec.timeout_s`, budget `remaining`'s `time_left_s`), read in a unit of work of its own (a
   free read writes nothing); a paid read (`ToolSpec.cost`) is admitted in that unit, purpose `tool`,
   at its `per_call` in the budget's currency, and the unit commits before the handler runs. A
   refusal, or no time left (`deadline` or `active_time`), sets the stop signal with its reason and
   the read does not start. Without a budget (compose passes one) the bound is `timeout_s` and a paid
   read is denied. Then the stop signal is checked again: a parallel call may have set it while this
   one was admitted, and every new admission is refused once it is (§7.1 L574–577). The call does not
   run and gets the skipped-call result, and a paid read's fresh hold, admitted and never invoked,
   settles at 0;
6. executes only an allowed READ (§7.3 step 6): it mints a single-use dispatch token bound to
   `(run_id, tool_call_id)` and the prepared action's digest (`ledger.py`), builds the
   `AuthorizedAction` the tool reads through `authorized_action()` (its `prepared.args` are the
   canonical args; a paid read's `reservation_id` is its budget attempt), and calls the handler with
   the args the SDK validated, which the guards (`guard.py`) digest in JSON mode like prepare and
   refuse unless they are the ones prepared. The handler runs in a task of its own within step 5's
   bound (02.74, `bounds.run_bounded`, Hermes's `run_bounded_async`): past it the task is cancelled
   and abandoned, never awaited, and the call is a failed read (`TimeoutError`); the run's cancel
   cancels it too and propagates unchanged. The token is revoked when the handler returns,
   used or not. A read whose body raises is a failed read (§7.3 step 6, READ column: "a timeout is
   simply a failed read"): its error is the call's result, `{"error": "<Type>: <message>"}`
   (sanitized, redacted and logged: `failed_read`), as a `NO_EFFECT_FAILURE`, and the run goes on.
   The SDK's control flow and the kernel's own errors are not a failed read: they go on as raised
   (`_PASS_THROUGH`); a `KernelStop` the body raises is a failed read (the 02.34 review's M3). Any
   other effect class is denied until spec 03 admits it;
7. queues the read's audit in the run's tally, for runtime's checkpoint (§7.3 step 7, §7.1 L560): a
   failed read's, a timed-out one's included, and one that raised an error that goes on, are queued
   as `NO_EFFECT_FAILURE`. Then it settles a paid read at its price (02.74; §9.4 L958, "for every
   invocation", a failed read too) whenever the tool's body ran (`_execute` says which errors that
   covers), in a unit of work of its own, shielded from the run's cancel. A settle that fails keeps
   the hold and is logged with its error class; a read the run's cancel ended has an unknown outcome
   and keeps its hold;
8. presents the result (§7.3 step 8; 02.75, `spill.py`): a `ToolOutcome`'s `model_result` (a failed
   read's, a timed-out one's included, is its error text), any other value as it is. A result over the
   tool's `max_result_tokens` is spilled, after step 7: its bytes are stored, then its `artifacts` row
   commits in a fenced unit of work of its own (`spill`, I9), then the model gets the
   `<persisted-output>` block that names the row and carries the content's sha256, and the queued audit
   names it too (`ReadAudit.artifact_ref`). The row's unit also emits `artifact.stored`. When storing fails
   the model gets the result's start and end, with no reference; a stale worker's fence
   (`StaleGeneration`) and a run the fence cannot find (`NotFound`) go on as raised. A page `read_artifact`
   reads back is never spilled again (`spill.result_limit`, Hermes's `read_file=inf`; 04.37).
Every denial goes to the model as `{"error": reason}` (Hermes `tool_error`). A read declared
`audit: before_call` (02.73) commits its audit in a fenced unit of its own after step 5's admission
and stop check and before step 6 (`_audit_first`), and step 7 queues none for it; without the audit's
unit (compose builds it from the host's run fence) such a read cannot run.

`after_node_run` keeps one step's results within the step's budget (02.75): when the
step's calls have all run, the largest of the next request's tool results are spilled until they fit
`spill.step_budget(window)`. It rewrites the request before the SDK sends it and before runtime's
checkpoint (02.32) stores it, so the history stored is what the model was sent. A `read_artifact` page counts
toward the step's total and is never spilled (`spill.PINNED_RESULT_LIMITS`, 04.37): its 10K-token cap per call
bounds it per call; bounded continuation pages keep the aggregate within the step allowance, labels included.

Both paths fail closed, as the probes proved (spec 01 App. A.2). Its `after_*` hooks run last of all
capabilities' (they run in reverse, `combined.py:236–245, 366, 495`), so they see what the model, or
the caller, will see:
- G10: a refusal, a guard's or this capability's, is kept for its run in the ledger.
  `after_tool_execute`, `after_model_request` and `after_run` raise it again, so an inner
  `wrap_*` hook or error hook that swallows it still fails the run; `after_run` does so on every
  path that ends in a result, a recovery by `wrap_run` or `on_run_error` included
  (`agent/__init__.py:1622–1627, 1650–1690`). The refusal stays for the capability's life, since
  `after_run` can run more than once for a run; 02.90 settles that life.
- G11: `after_tool_execute` refuses a result other than the one `wrap_tool_execute` returned
  (`GuardViolation`), and `after_model_request` a response other than the one the run's model
  returned (`GovernanceBypass`, as the model guard's: spec 01 keeps `GuardViolation` for a tool call
  without a dispatch token). Each is kept with its JSON then (`ledger.Kept`), so the same object
  changed in place is refused too; a value with no JSON form cannot be kept, so it is refused.
  The response compared is the one the model guard (02.50) kept in the shared ledger
  (`model_guarded`); until compose places that guard, the one this capability's own
  `wrap_model_request` returned, which an inner `wrap_model_request` may already have rewritten.
- `before_model_request`, first of all, drops a response kept for an earlier request of the run (a
  retry leaves one: `_agent_graph.py:823–835`), so no request can be answered with it. That
  response is in the history the request carries (the SDK stores it on a retry,
  `_agent_graph.py:829–834`, `:747–753`), so if it changed since the model returned it, the request
  is refused before it reaches a model. `after_run` checks one still kept the same way:
  `run_stream` ends at its first output and sends no retry request.

G1 (a swapped model) and asking the model nothing more after a refusal are the model guard's
(02.50), the innermost capability, which compose (02.90) places with this one: it calls
`check(run_id)` before each model request (`agentogami/testing/seams/model.py:ModelGuardProbe`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
import weakref
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import KW_ONLY, dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, NoReturn, Protocol
from uuid import uuid4

from pydantic import ValidationError
from pydantic_core import to_json
from pydantic_ai import AgentRunResult, CallToolsNode, ImageUrl, ModelRequestNode, ModelRetry, RunContext
from pydantic_ai.capabilities import (
    AbstractCapability,
    AgentNode,
    CapabilityOrdering,
    NodeResult,
    ValidatedToolArgs,
    WrapModelRequestHandler,
    WrapToolExecuteHandler,
)
from pydantic_ai.exceptions import ApprovalRequired, CallDeferred, ToolRetryError, UnexpectedModelBehavior
from pydantic_ai.messages import ModelRequest, ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset

from agentogami.contracts import (
    Allow,
    Ask,
    Cancelled,
    AuditMode,
    AuthorityWidening,
    AuthorizedAction,
    Cost,
    Deny,
    EffectClass,
    GovernanceBypass,
    GuardViolation,
    KernelStop,
    LimitReached,
    LimitReason,
    NotFound,
    OutcomeKind,
    OperationStatus,
    PolicySpec,
    PreparedAction,
    PrincipalKind,
    ReadAudit,
    ReservationPurpose,
    RunDeps,
    RunFence,
    ReviewerRule,
    Scope,
    StaleGeneration,
    StateUnavailable,
    ToolDenial,
    ToolOutcome,
    ToolSpec,
    UnitOfWorkFactory,
)
from agentogami.kernel.dispatch.bounds import BudgetPort, refusal, run_bounded
from agentogami.kernel.dispatch.live import live_tool_call
from agentogami.kernel.events.tool_progress import publish_tool_frame
from agentogami.kernel.dispatch.ask import ApprovalWriter
from agentogami.kernel.dispatch.citations import CitationWriter, citation_authority
from agentogami.kernel.dispatch.namespaces import namespace_authority, namespace_call
from agentogami.kernel.dispatch.artifact_page import fit_artifact_page
from agentogami.kernel.events.untrusted import label_tool_result
from agentogami.kernel.events.estimate import IMAGE_TOKENS
from agentogami.kernel.events.compression import context_pruned_argument_paths
from agentogami.kernel.dispatch.guard import GuardToolset
from agentogami.kernel.dispatch.history import accepted_result, history_scope
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.kernel.dispatch.ledger import (
    CallKey,
    Kept,
    TokenBinding,
    TokenLedger,
    call_key,
    response_json,
    result_json,
)
from agentogami.kernel.dispatch.observer import DispatchObserver
from agentogami.kernel.dispatch.prepare import canonical_args, prepare, prepare_write
from agentogami.kernel.dispatch.replay import ReplayLookup, replay_check, stored_action
from agentogami.kernel.dispatch.tool_context import ClientToolContext, bind_client_deps
from agentogami.kernel.policy.evaluation import NOT_IN_RUN, NOT_PERMITTED, _evaluate, missing_scopes
from agentogami.kernel.dispatch.registry import ToolRegistry
from agentogami.kernel.dispatch.spill import (
    PERSISTED_OUTPUT_TAG,
    PINNED_RESULT_LIMITS,
    Presented,
    SpillWriter,
    bounded_excerpt,
    fit_persisted_output,
    estimate_tokens_rough,
    normalize_result,
    persisted_block,
    presented,
    result_limit,
    result_tokens,
    step_budget,
    truncated,
)
from agentogami.kernel.dispatch.arg_repair import repair_applies, repaired_arguments
from agentogami.kernel.dispatch.redaction import _INVISIBLE_UNICODE, redacted as _redacted, sanitize_untrusted_text  # noqa: F401
from agentogami.kernel.events.redact import redact_text
from agentogami.kernel.policy import APPROVAL_NOT_ADMITTED, evaluate, scope_of

log = logging.getLogger(__name__)

# OBSERVED (hermes-agent@0a374d16 agent/tool_executor.py `_MAX_TOOL_WORKERS` = 8, L129, and `_max_workers_for_tool_batch`
# L239-246; docs/REFERENCE-PARAMETERS.md "in-turn tool fan-out cap"): the most calls of one model response that run at
# once. The SDK starts one task per call and a read takes no run lock, so without a cap a response of 40 reads put 40
# units of work on the process's one connection pool (H1-06).
MAX_PARALLEL_TOOL_CALLS = 8


# Ported from hermes-agent@0a374d167 tools/registry.py:ToolRegistry.dispatch (L897–899) and
# tool_error (L1022): an unknown tool's result is `{"error": "Unknown tool: <name>"}`.
# `_bound_error_text` is left out: the text is a fixed sentence and the tool's name.
def denial(tool_name: str) -> str:
    """The result the model gets for a tool dispatch does not know: no policy internals (§7.6)."""
    return json.dumps({"error": f"Unknown tool: {tool_name}"}, ensure_ascii=False)


# Ported from hermes-agent@0a374d167 tools/registry.py:tool_error (L1022) and
# agent/tool_executor.py:_blocked_tool_result (L653): a blocked call's result is
# `json.dumps({"error": message}, ensure_ascii=False)`. `_bound_error_text` is left out: each reason
# is one fixed sentence.
def _error(reason: str) -> str:
    return json.dumps({"error": reason}, ensure_ascii=False)


# What a failed-read catch (`KernelToolCapability._execute`) lets go on as raised, not as an error
# result. `CancelledError` is not listed: it is a `BaseException`, so `except Exception` never takes it.
# - the SDK's own control flow (`tool_manager.py:_run_execute_hooks`, L330–333, which lets the same go
#   on): `ModelRetry` reaches the handler as `ToolRetryError` (`_raw_execute` wraps it and counts the
#   retry, L760–766), `CallDeferred` and `ApprovalRequired` defer the call, and
#   `UnexpectedModelBehavior` ends the run when the tool's retries are spent (`_check_max_retries`),
#   which an error result would let the model answer with the same call again;
# - the kernel's errors, which decide the run: `GuardViolation`, `GovernanceBypass` (a refusal is kept
#   in the ledger and raised again, G10), `StaleGeneration`, `StateUnavailable` and `AuthorityWidening`.
#   Another error of contracts (`NotFound`, `SecretUnavailable`, ...) from a read's body is a failed read
#   like any other.
# `KernelStop` (`LimitReached`, `Cancelled`) is not listed (the 02.34 review's M3): the kernel raises none
# into a tool's path. Its stops there come before the handler (the run's stop signal and `_admit`'s reason
# give the skipped-call result) or cancel the task (the bound's own cancel is a `TimeoutError`), so
# a `KernelStop` the handler raises is client code's, and it is a failed read, as Hermes returns every
# handler exception as an error result (hermes-agent@0a374d167 tools/registry.py:ToolRegistry.dispatch,
# L893-915). Let through, it would end the run `cancelled` with no durable flag (the 02.41 review's F3);
# the run's real stop is still seen at its next admission, through the durable flag and its limits.
# `SkipToolExecution` is not listed on purpose: it belongs to tool-execute hooks, and a body raising it
# would make the SDK return its value past `after_tool_execute` (G9, G11).
_PASS_THROUGH: tuple[type[Exception], ...] = (
    ModelRetry,
    ToolRetryError,
    CallDeferred,
    ApprovalRequired,
    UnexpectedModelBehavior,
    GuardViolation,
    GovernanceBypass,
    StaleGeneration,
    StateUnavailable,
    AuthorityWidening,
)

# What the spill's catch (`KernelToolCapability._spill`) lets go on as raised: `_PASS_THROUGH`, `KernelStop` (as
# before the 02.34 review's M3, which made a body's a failed read), and `NotFound`, which the spill's fence raises
# when the run has no `runs` row (as 02.74's `_admit` lets it go on). A store that fails (`OSError`) is not here:
# the model gets the inline truncation then. `NotFound` is not in `_PASS_THROUGH` itself, since a read's body
# raising it is a failed read like any other.
_SPILL_PASS_THROUGH: tuple[type[Exception], ...] = (*_PASS_THROUGH, KernelStop, NotFound)

# The part of `_PASS_THROUGH` only the tool's body can raise, so the body ran and a paid read is settled
# (`_execute`'s docstring): the SDK makes `ToolRetryError` of a body's `ModelRetry`, and
# `UnexpectedModelBehavior` of it once the tool's retries are spent, in `_raw_execute` alone
# (`tool_manager.py:_raw_execute`, which `handler` ends in).
_BODY_RAISED: tuple[type[Exception], ...] = (ToolRetryError, UnexpectedModelBehavior)



# Ported from hermes-agent@0a374d167 tools/registry.py:ToolRegistry.dispatch (L911–915: a handler's
# exception is logged and returned as `tool_error(...)`) and model_tools.py:handle_function_call
# (L965–969), with agentogami tools.py:dispatch_one (L678–686): the traceback is logged redacted, and the
# text the model sees is sanitized, then redacted (G2-sbx-C4). `_bound_error_text` is left out here
# (the result's size is 02.75's).
def failed_read(name: str, error: Exception) -> ToolOutcome:
    """The result of a read whose body raised `error`: `{"error": "<Type>: <message>"}`, sanitized and
    redacted, as a `NO_EFFECT_FAILURE` with no receipt. The traceback is logged at WARNING, redacted."""
    log.warning(
        "tool %r raised: %s\n%s",
        name,
        _clean(str(error)),
        _clean("".join(traceback.format_exception(type(error), error, error.__traceback__))),
    )
    return ToolOutcome(
        kind=OutcomeKind.NO_EFFECT_FAILURE,
        receipt=None,
        model_result=_error(_clean(f"{type(error).__name__}: {error}")),
        artifact_refs=(),
        usage=None,
    )


def _clean(text: str) -> str:
    """Sanitized first, so a secret split by an invisible character is whole again when redacted."""
    return redact_text(sanitize_untrusted_text(text))


def _retry_text(error: ValidationError) -> str:
    """The validation error as the JSON the SDK would send the model, with the refused input and the messages redacted
    BEFORE they are serialized: JSON escapes a quote, a backslash or a non-ASCII character, so a registered secret holding
    one no longer matches its literal in the serialized text. Input nested too deep to walk is left out."""
    errors = error.errors(include_url=False, include_context=False)
    try:
        errors = _redacted(errors)
    except (LimitReached, RecursionError):
        errors = [{key: item for key, item in entry.items() if key != "input"} | {"msg": _clean(entry["msg"])}
                  for entry in errors]
    return to_json(errors, fallback=str).decode("utf-8")


def _describe(error: Exception) -> str:
    """The class always; the message only when it is the host's own words (an error that declares `host_text`, as the
    workspace's do: fixed sentences; or a refusal with a `model_reason`). Any other error's text may hold callback or connector data."""
    if getattr(error, "host_text", False) is True or isinstance(getattr(error, "model_reason", None), str):
        return f"{type(error).__name__}: {_clean(str(error))[:300]}"
    return type(error).__name__


def _named_reason(error: Exception) -> str | None:
    """The reason a refused preparation may tell the model, or None for the fixed sentence.

    Only an error that carries a `model_reason` (a refusal its host wrote for the model: which field, which rule, what
    to do next) is shown, sanitized and redacted. Any other error stays opaque: its text may hold what the model must
    not see. Hermes returns the handler's error text to the model (tools/registry.py:ToolRegistry.dispatch L911-915);
    here only a refusal built for the model does."""
    reason = getattr(error, "model_reason", None)
    return _clean(reason)[:1800] if isinstance(reason, str) and reason.strip() else None


# Dispatch's own reasons, fixed sentences like policy's: nothing from the call goes into them.
# A call with no `RunDeps`, args with no canonical JSON form, or a prior operation stage 2 has no
# replay rule for, cannot be authorized: the sentence is policy's `_NOT_AUTHORIZED`.
_NOT_AUTHORIZED = "This call could not be authorized."
# Stage 2 executes reads only: spec 03 admits writes, `EXECUTE` and `Ask`. A paid read with no budget to
# admit it (a capability built without one) cannot run either.
_CANNOT_RUN = "This tool cannot run in this assistant."
# An EXECUTE tool this installation has no execution backend for: a fact of the installation, not a refusal of the call, so it
# is never counted as a policy denial (three of those used to end a run at its denial limit with nothing refused). It is still
# recorded: one `tool.denied` per call, `counted: false`.
BACKEND_NOT_AVAILABLE = ("Not available here: this installation has no execution backend for this tool, so nothing ran. "
                         "This is the installation's setup, not a refusal of the call.")
# The stop reason of a cancelled run: budget's `CANCELLED` (dispatch does not import budget), which runtime's
# `_stop_status` ends the segment `cancelled` for (02.34).
_CANCELLED = "cancelled"


# Ported from hermes-agent@0a374d167 agent/tool_executor.py:_append_skipped_tool_results (L320–345: one
# result per unstarted call, so the model's tool-call turn never lacks one) and the text it is given
# (L1564: "[Tool execution cancelled — {name} was skipped due to user interrupt]"), with changes: the
# reason is the run's stop reason (design §7.1 L575: "returns the reason as the call's result"), and the
# result is `{"error": ...}` like every denial's.
def _stopped(tool_name: str, reason: str | None) -> str:
    """The result of a call the run's stop refused: it never started."""
    return _error(f"Tool execution cancelled — {tool_name} was skipped: the run stopped ({reason})")



# gateway, its sibling (design §4.5).
def _scope(deps: RunDeps) -> Scope:
    """The unit of work's tenancy: the run's principal's (`policy.scope_of`, C7)."""
    return scope_of(deps.identity.principal)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# Ported from hermes-agent@0a374d167 tools/approval.py:_record_denial (L77-85: count the denial and return the
# count) and _denial_breaker_addendum (L94-113: tripped at `count >= threshold`, 3 by default, and logged at
# WARNING for the operator), with changes: the count is the run's (`RunTally`, seeded at claim), every policy
# denial of the run counts and an approval resets nothing (design §7.6 L729), the threshold is the run's
# `Limits.policy_denials` (finite, I8: no "0 disables"), and reaching it stops the run (§7.6: `limit_reached
# (denials)`) where Hermes only adds a hard-stop sentence to the deny text, which the model may ignore.
def _count_denial(deps: RunDeps, tool_call_id: str, tool: str, reason: str, *,
                  missing: tuple[str, ...] = ()) -> None:
    """Counts a policy denial in the run's tally, queued as a `ToolDenial` for runtime's checkpoint, which emits
    it as `tool.denied` with the count (02.73). At the run's limit (`RunScope.limits.policy_denials`) the run's
    stop is set with `denials`: this call still gets its denial, every later one the skipped-call result, and
    runtime ends the run `limit_reached(denials)` at the step boundary (02.33)."""
    identity = deps.identity
    count = deps.tally.count_denial(
        ToolDenial(run_id=identity.run_id, tool_call_id=tool_call_id, tool=tool, reason=reason,
                   kind="missing_scope" if missing else None, missing_scopes=missing)
    )
    limit = deps.scope.limits.policy_denials
    if count >= limit:
        log.warning("run %s stops: %d policy denials (limit %d)", identity.run_id, count, limit)
        deps.stop.set(LimitReason.DENIALS.value)


def _name_the_artifact(deps: RunDeps, tool_call_id: str, ref: str) -> None:
    """The queued audit of call `tool_call_id` names its spilled result (contracts `ReadAudit.artifact_ref`,
    §7.3 step 8). Step 7 queued it before the spill, and runtime's checkpoint (02.32) drains the queue
    after the step, so it is still there; `RunTally` has no update, so the queue is drained and queued
    again in its order, with no await between: one event loop owns a run."""
    tally, run_id = deps.tally, deps.identity.run_id
    for audit in tally.drain_audits():
        if (audit.run_id, audit.tool_call_id, audit.artifact_ref) == (run_id, tool_call_id, None):
            audit = audit.model_copy(update={"artifact_ref": ref})
        tally.queue_audit(audit)


@dataclass(frozen=True)
class _Admission:
    """What step 5 admits a read with (02.74): its bound in seconds, min(`timeout_s`, the run's time
    left), and for a paid read its budget attempt and the price it is settled at."""

    bound_s: float
    attempt_id: str | None = None
    price: Cost | None = None


class AuditWriter(Protocol):
    """Commits a `before_call` read's audit before the call (02.73; design §7.3 step 7, READ column):
    `audit_unit.FencedAudit`, which compose builds from state's units and runtime's run fence, as it builds
    the spill (02.75). One `tool.audited` event in a unit of work of its own that the run fence opens first
    (I9); it returns once that unit has committed. Raises `StaleGeneration` when the run is no longer this
    worker's, and writes nothing then."""

    async def write(self, deps: RunDeps, audit: ReadAudit) -> None: ...


# Pattern from hermes-agent@0a374d167 acp_adapter/edit_approval.py:_EDIT_APPROVAL_REQUESTER (L41;
# set and reset, L53–60): state for the call in flight, in a ContextVar set and reset around it. The
# SDK runs a sync tool in a thread with a copy of the context (`_utils.py:run_in_executor`).
_AUTHORIZED: ContextVar[AuthorizedAction | None] = ContextVar("agentogami_authorized_action", default=None)


def authorized_action() -> AuthorizedAction | None:
    """The `AuthorizedAction` of the tool call running now, or None outside one: what a connector
    reads instead of the model's arguments (design §5 L436–442, §7.3 step 6)."""
    return _AUTHORIZED.get()


@contextmanager
def _authorized(action: AuthorizedAction) -> Iterator[None]:
    reset = _AUTHORIZED.set(action)
    try:
        yield
    finally:
        _AUTHORIZED.reset(reset)



# model path's G10 and G11 checks), with the registry, the denial, the refusal check before each call
# and `after_run` dropping the run's kept values before its check added.
@dataclass(frozen=True)
class _KeptToolResult(Kept):
    # Retain the body's real outcome with the existing G11 record; denials and
    # failed reads cannot seed acknowledgement scratch even if their text imitates one.
    outcome: OutcomeKind | None = None


@dataclass
class KernelToolCapability(AbstractCapability[Any]):
    """The outermost `wrap_tool_execute` and the guards that verify it, and the last word on each
    model response (module docstring). `observer` is for the tool census; production leaves it
    unset. `policy` is the AgentSpec's `policy:` section, which `policy.evaluate` reads; compose
    (02.90) passes it.

    Keywords (02.74), which compose passes too: `budget` (budget's `Budget`, `bounds.BudgetPort`) and
    `units` (state's unit-of-work factory) give a read the run's time left and
    admit and settle a paid read; without them a read is bounded by its `timeout_s` alone and a paid
    read cannot run. `clock` is the time a run with no time left is judged by (`deadline` or
    `active_time`, steps 5–6); it must agree with the budget's.

    `replay_lookup` (03.02) reads existing operations in authenticated scope; compose always
    supplies it from the same units. A budget requires units; units without a budget are valid.
    Without a lookup, the reduced READ harness remains valid and writes are refused before
    callbacks. `client_deps` are compose's client-owned services, shared with native bodies.

    Keywords (02.75), which compose passes too: `spill` (`spill.SpillWriter`) stores a result too large
    for the model, so the model gets its `<persisted-output>` block; without it, the result's start and
    end (`spill.truncated`). `window` is the agent model's context window in tokens, which sets the
    step's budget (`spill.step_budget`; without one, 50K).

    Keyword (02.73), which compose passes too: `audit` (`AuditWriter`) commits the audit of a read declared
    `audit: before_call` before the call; without it such a read cannot run."""

    registry: ToolRegistry
    observer: DispatchObserver | None = None
    policy: PolicySpec | None = None
    _: KW_ONLY
    budget: BudgetPort | None = None
    units: UnitOfWorkFactory | None = None
    replay_lookup: ReplayLookup | None = None
    approvals: ApprovalWriter | None = None
    admission: Any = None  # internal 03.06 service; lazy database imports preserve api's driver-free surface
    execution: _ExecutionBinding | None = None
    client_deps: Any = field(default=None, repr=False)
    clock: Callable[[], datetime] = _utc_now
    spill: SpillWriter | None = None
    window: int | None = None
    audit: AuditWriter | None = None
    max_parallel_calls: int = MAX_PARALLEL_TOOL_CALLS
    # The tools the agent's pinned skills hold back until the conversation opens them (`compose/on_demand.py:HeldTools`);
    # compose passes it, and the request's `ToolExposure` reads the same one
    held: Any = None
    # The request's `ToolExposure` (context/tools.py), which `build_engine` sets: an unknown tool name is answered with
    # the names it offers, never the whole of the step's tools
    exposure: Any = None
    _client_context: ClientToolContext = field(init=False, repr=False)
    citations: CitationWriter | None = None
    _ledger: TokenLedger = field(default_factory=TokenLedger, init=False, repr=False)
    _returned: dict[CallKey, _KeptToolResult] = field(default_factory=dict, init=False, repr=False)
    _responses: dict[str | None, Kept] = field(default_factory=dict, init=False, repr=False)
    _slots: weakref.WeakValueDictionary[str | None, asyncio.Semaphore] = field(
        default_factory=weakref.WeakValueDictionary, init=False, repr=False)
    _mcp_tools: dict[str, Any] = field(default_factory=dict, init=False, repr=False)
    _namespace_capabilities: Mapping[str, str] = field(default_factory=dict, init=False, repr=False)
    _task_preflight: Any = field(default=None, init=False, repr=False)
    _verification_preflight: Any = field(default=None, init=False, repr=False)
    _email_preflight: Any = field(default=None, init=False, repr=False)
    _pr_preflight: Any = field(default=None, init=False, repr=False)
    _skill_preflight: Any = field(default=None, init=False, repr=False)
    _conditional_approval_defaults: Mapping = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.execution is not None and not isinstance(self.execution, _ExecutionBinding):
            raise TypeError("execution is an explicit trusted host binding")
        if self.budget is not None and self.units is None:
            raise TypeError("KernelToolCapability's budget requires units")
        self._client_context = ClientToolContext(deps=self.client_deps)

    @property
    def ledger(self) -> TokenLedger:
        """The ledger of this capability's tokens and kept refusals, read-only: the one its guards
        use, which compose hands the model guard (02.50), so both see one run's refusal (G10)."""
        return self._ledger

    def get_ordering(self) -> CapabilityOrdering:
        """Outermost by an edge to every other capability, not by position alone: an `outermost`
        position ties with any other outermost capability (the SDK adds some itself), and the list
        order then decides. A rival that also claims to wrap every capability makes a cycle, and
        building the agent fails with `UserError` (`capabilities/_ordering.py:_add_relative_edges`)."""
        return CapabilityOrdering(position="outermost", wraps=(AbstractCapability,))

    def guard(self, toolset: AbstractToolset[Any]) -> GuardToolset:
        """`toolset` behind a guard of this capability's tokens: compose puts one outermost on every
        toolset it builds. Inside the run-level guard it checks the call against the token that guard
        redeemed; without one, it redeems the token itself."""
        return GuardToolset(toolset, ledger=self._ledger, observer=self.observer, execution=self.execution)

    async def wrap_run(self, ctx: RunContext[Any], *, handler: Any) -> Any:
        # SDK-supported active-run lifetime; propagated to iter/tool tasks and
        # reset on success, failure or cancellation. Never export via metadata.
        with history_scope():
            return await handler()

    def get_wrapper_toolset(self, toolset: AbstractToolset[Any]) -> GuardToolset:
        """The run's whole toolset behind the run-level guard, outermost: the SDK hands each
        capability the run's non-output toolset, and the first capability wraps outermost
        (`agent/__init__.py:2615–2635`, `capabilities/combined.py:194–201`). Output tools are added
        outside it, as they skip the tool hooks too (G5)."""
        return GuardToolset(toolset, ledger=self._ledger, observer=self.observer, run_level=True,
                            registry=self.registry, execution=self.execution)

    def check(self, run_id: str | None) -> None:
        """Raises the run's refusal again, if it had one: the model guard (02.50) calls it before
        each model request, so a refused run asks the model nothing more."""
        self._ledger.check(run_id)

    async def wrap_tool_execute(
        self, ctx: RunContext[Any], *, call: ToolCallPart, tool_def: ToolDefinition,
        args: ValidatedToolArgs, handler: WrapToolExecuteHandler,
    ) -> Any:
        # Outside live_tool_call/run_bounded: timeout can abandon a native join
        # while its child still owns the worker token. SDK inner after hooks can
        # raise ModelRetry before our after hook, so the OUTER wrapper must regain
        # the token before any result/error reaches them. Genuine task cancellation
        # unwinds immediately; the host retains the child's tracked occupied slot.
        from agentogami.kernel.dispatch.child_execution import resume_execution
        try:
            async with self._turn_slot(ctx, call):
                result = await self._dispatch_tool_execute(ctx, call=call, tool_def=tool_def, args=args, handler=handler)
        except Exception:
            if isinstance(ctx.deps, RunDeps):
                await resume_execution(ctx.deps)
            raise
        if isinstance(ctx.deps, RunDeps):
            await resume_execution(ctx.deps)
        return result

    @asynccontextmanager
    async def _turn_slot(self, ctx: RunContext[Any], call: ToolCallPart) -> AsyncIterator[None]:
        """One of the run's `max_parallel_calls` slots, held for the call (H1-06). The SDK starts a task for every call
        of a response; a run executes one response's calls at a time, so a semaphore per run caps the response
        (Hermes `_MAX_TOOL_WORKERS`). The semaphore lives only while a call holds or waits for it (the table holds it
        weakly): a run that ends leaves nothing behind. A nested call (a `run_code` child, or a governed call made from
        a tool body) runs inside the slot of the call that made it, so it takes none: it would wait on its own parent."""
        from agentogami.kernel.dispatch.code_bridge import child_for
        if authorized_action() is not None or (
            isinstance(ctx.deps, RunDeps) and child_for(ctx.deps.identity.run_id, call.tool_call_id, call.tool_name) is not None
        ):
            yield
            return
        slots = self._slots.get(ctx.run_id)
        if slots is None:
            slots = self._slots[ctx.run_id] = asyncio.Semaphore(self.max_parallel_calls)
        async with slots:
            yield

    async def _dispatch_tool_execute(
        self,
        ctx: RunContext[Any],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: ValidatedToolArgs,
        handler: WrapToolExecuteHandler,
    ) -> Any:
        # Pattern from hermes-agent@0a374d167 agent/tool_executor.py:_execute_tool_calls_sequential
        # (L1850–1851): "Check interrupt BEFORE each tool so a 'stop' during the previous one skips
        # the rest". Here the stop is the run's refusal, which an inner capability may have turned
        # into a retry prompt; the calls of a sequential batch run one after another
        # (`_agent_graph.py:1903`).
        self._ledger.check(ctx.run_id)
        key = call_key(ctx)
        deps = ctx.deps
        from agentogami.kernel.dispatch.code_bridge import enter_child
        child = enter_child(ctx, call) if isinstance(deps, RunDeps) else None
        if child is not None and not child.allowed:
            reason = 'Tool is not available in run_code'
            _count_denial(deps, call.tool_call_id, call.tool_name, reason)
            return self._deny(ctx, call, _error(reason))
        human_no_progress = (isinstance(deps, RunDeps) and self.approvals is not None
                             and deps.stop.reason() == LimitReason.NO_PROGRESS.value
                             and deps.identity.principal.kind is PrincipalKind.USER
                             and deps.identity.parent_run_id is None)
        existing = None
        no_progress = human_no_progress and deps.tally.stop_result(call.tool_call_id) is not None
        if human_no_progress and not no_progress and self.replay_lookup is not None:
            # 03.03: COMMIT may survive without the transient stopped-call tally. Only
            # this scoped pending no-progress call may reach the fenced binding check
            # below; an absent operation retains the pre-ask stop (03.07 carry).
            existing = await replay_check((deps.identity.run_id, call.tool_call_id),
                                          principal=deps.identity.principal, lookup=self.replay_lookup)
            no_progress = (existing is not None and existing.status is OperationStatus.AWAITING_APPROVAL
                           and existing.approval_id is not None and existing.reason == "no_progress")
        if isinstance(deps, RunDeps) and deps.stop.is_set() and existing is None and self.replay_lookup is not None:
            existing = await replay_check((deps.identity.run_id, call.tool_call_id),
                                          principal=deps.identity.principal, lookup=self.replay_lookup)
        recorded = existing is not None and existing.status is not OperationStatus.AWAITING_APPROVAL
        # The run's stop signal (02.74; design §7.1 L574–577): once it is set, every new call is refused
        # with the stop's reason as its result, before the registry: no token, no policy call, no denial
        # count, no audit. A call already running finishes; runtime ends the segment at the step
        # boundary (02.33). Pattern from hermes-agent@0a374d167 agent/tool_executor.py:
        # execute_tool_calls_concurrent (L1560–1569: an interrupt skips the batch, each call with its
        # result) and `_execute_tool_calls_sequential` (L1850–1851: checked before each tool).
        if isinstance(deps, RunDeps) and deps.stop.is_set() and not no_progress and not recorded:
            # The call the no-progress guard stopped has its own result (02.73): runtime recorded it in the
            # tally before it set the stop. Every other call gets the skipped-call text. Pattern from
            # hermes-agent@0a374d167 run_agent.py:_guardrail_block_result (L1326-1328) and
            # agent/tool_executor.py:_append_skipped_tool_results (L320-347).
            given = deps.tally.stop_result(call.tool_call_id)
            return self._deny(ctx, call, _stopped(call.tool_name, deps.stop.reason()) if given is None else given)
        # A tool a pinned skill holds back, called before the conversation opened that skill (its definition was not in
        # the request): refused with the skill to open, counted as a denial, before the registry; nothing is prepared or run.
        if self.held is not None and isinstance(deps, RunDeps) and child is None:
            held = self.held.refusal(call.tool_name, ctx.messages, deps.scope.allowed_tools,
                                     child=deps.identity.parent_run_id is not None or deps.scope.depth > 0)
            if held is not None:
                _count_denial(deps, call.tool_call_id, call.tool_name, held)
                return self._deny(ctx, call, _error(held))
        # Pattern from hermes-agent@0a374d167 model_tools.py:handle_function_call (L876): coerce
        # the args (L892), the guards and policy (`_pre_dispatch_guards`, L944), then execute
        # (`_execute_tool`, L959); a blocked call returns its `tool_error` and nothing runs (L945–947).
        # Adapted: async, with the replay check, prepare and the token between them (§7.3).
        spec = self.registry.resolve(call.tool_name)
        if spec is None:
            return self._deny(ctx, call, denial(call.tool_name))
        # Step 1: validate. `ModelRetry` passes `on_tool_execute_error` by and is counted against the
        # tool's retries (`tool_manager.py:_run_execute_hooks`, L332, L341–350).
        mcp_call = call.tool_name in self._mcp_tools
        refused: str | None = None   # the refusal a repaired read is answered with when it turns out to ask (below)
        try:
            spec.input_model.model_validate(args)
        except ValidationError as error:
            # One lossless repair of what was refused (a bare value for a list, a JSON-encoded list, a JSON array for a
            # tuple, an exact integer for a float; `arg_repair.py`), ported from Hermes's `coerce_tool_args`. The repaired
            # arguments are the call's from here on: prepared, digested, tokenized and executed as one value. Only for a plain
            # read (`repair_applies`): a write's or an MCP call's arguments are never altered.
            repaired = (repaired_arguments(spec.input_model, args)
                        if repair_applies(spec.effect, mcp=mcp_call, asks=False) else None)
            # The error carries the refused input; a vault-registered value or a key-shaped token in it must not be repeated
            # to the model or stored in the history (tests/kernel/dispatch/test_read_path.py::test_a_secret_in_refused_arguments...).
            refused = _retry_text(error)
            if repaired is None:
                raise ModelRetry(refused) from None
            args = repaired
        if not isinstance(deps, RunDeps):
            return self._deny(ctx, call, _error(_NOT_AUTHORIZED))
        if spec.effect is EffectClass.EXECUTE and (
            self.execution is None or not self.execution.permits(spec.name)
        ):
            # I14 / spec 03.22 step 1: no preparation callbacks, operation,
            # approval, reservation or host callable when the backend is absent.
            if child is None and spec.name not in deps.scope.allowed_tools:
                # A tool outside the run's list stays policy's counted denial, backend or not
                reason = NOT_IN_RUN
                _count_denial(deps, call.tool_call_id, spec.name, reason)
                return self._deny(ctx, call, _error(reason))
            deps.tally.record_uncounted(ToolDenial(run_id=deps.identity.run_id, tool_call_id=call.tool_call_id, tool=spec.name,
                                                   reason=BACKEND_NOT_AVAILABLE, counted=False))
            return self._deny(ctx, call, _error(BACKEND_NOT_AVAILABLE))
        # Ported from hermes-agent@0a374d167 agent/tool_executor.py:715-726,
        # with changes: exact declared effect, canonical nested typed arguments,
        # and the existing kept/durable refusal result. No preparation callback,
        # approval, reservation, intent or dispatch token may precede this guard.
        try:
            cut_paths = ([] if spec.effect is EffectClass.READ else
                         context_pruned_argument_paths(spec.effect, canonical_args(args)))
        except Exception:
            return self._deny(ctx, call, _error(_NOT_AUTHORIZED))
        if cut_paths:
            return self._deny(ctx, call, _error(
                "This call contains a context-compression artifact. Recover the exact content from its "
                "durable source or read its reference before issuing a complete new call."
            ))
        # A tool of this run whose scopes the person's grant lacks is refused here, before any preparation callback (a host's
        # own preparation may refuse it too, but that refusal is told to the model only as "could not be authorized" and
        # counted nowhere): policy's own rule and sentence, counted as its denial, and recorded with the missing scopes by
        # name (`ToolDenial.missing_scopes`) so the run's `tool.denied` says which permission was missing. The run's principal
        # is fixed for the run, so no operation of this run can have been admitted under it: nothing to replay.
        if child is None and spec.name in deps.scope.allowed_tools and (missing := missing_scopes(spec, deps.identity)):
            _count_denial(deps, call.tool_call_id, spec.name, NOT_PERMITTED, missing=missing)
            return self._deny(ctx, call, _error(NOT_PERMITTED))
        # Steps 1-2: authenticated scoped lookup, then the recorded binding or new preparation.
        write = spec.effect in (EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE,
                                EffectClass.WRITE_UNSAFE, EffectClass.EXECUTE, EffectClass.UNKNOWN)
        # An unclassified legacy tool without durable services still reaches the
        # policy's fail-closed approval diagnostic; it can never execute below.
        if write and spec.effect is not EffectClass.UNKNOWN and (self.units is None or self.replay_lookup is None):
            return self._deny(ctx, call, _error(_CANNOT_RUN))
        try:
            if self.replay_lookup is not None and existing is None:
                existing = await replay_check((deps.identity.run_id, call.tool_call_id),
                                              principal=deps.identity.principal, lookup=self.replay_lookup)
            if existing is not None:
                if existing.status in (OperationStatus.ADMITTED, OperationStatus.UNKNOWN):
                    # Durable uncertainty outranks even a forged replay binding.
                    # Normal dispatch never owns the recovery attempt (03.16).
                    deps.stop.set("needs_reconciliation")
                prepared = stored_action(existing, deps.identity, spec, call.tool_call_id, args)
            elif write:
                with namespace_authority(key, deps, self._namespace_capabilities.get(spec.name), EffectClass.READ):
                    context = ClientToolContext(deps=await bind_client_deps(self.client_deps, deps.identity))
                    if (self._pr_preflight is not None and spec.name == "open_pr"
                            and self._namespace_capabilities.get(spec.name) == "exec"):
                        context = await self._pr_preflight.prepare(deps.identity, spec, context, self.registry,
                                                                 args=canonical_args(args))
                    if (self._skill_preflight is not None and spec.name == "propose_skill"
                            and self._namespace_capabilities.get(spec.name) == "exec"):
                        context = await self._skill_preflight.prepare(deps.identity, spec, context,
                            self.registry, args=canonical_args(args))
                    if self._verification_preflight is not None and self._namespace_capabilities.get(spec.name) == "ver":
                        context = await self._verification_preflight.prepare(deps.identity, spec, context, self.registry,
                                                                           args=canonical_args(args))
                    if self._task_preflight is not None and self._namespace_capabilities.get(spec.name) in {"tasks", "exec"}:
                        if spec.name in {"run_in_sandbox", "run_code", "install_packages", "test_scaffold", "revise_task", "set_task_state", "todo_write", "set_auto_resume", "ws_write", "ws_edit"}:
                            context = await self._task_preflight.prepare(deps.identity, spec, context, self.registry,
                                                                         args=canonical_args(args))
                        else:
                            context = await self._task_preflight.prepare(deps.identity, spec, context, self.registry)
                    if self._email_preflight is not None and self._namespace_capabilities.get(spec.name) == "email":
                        # Every guard the send would refuse with, before a card or a staff rule is asked
                        context = await self._email_preflight.prepare(deps.identity, spec, context, self.registry,
                                                                      args=canonical_args(args))
                    prepared = await prepare_write(deps.identity, spec, tool_call_id=call.tool_call_id,
                                                   args=args, context=context)
            else:
                prepared = prepare(deps.identity, spec, tool_call_id=call.tool_call_id, args=args)
        except StateUnavailable:
            raise  # I12: a store failure is not an absent call or a policy denial
        except Exception as error:
            log.warning("tool preparation refused (tool=%s error=%s)", call.tool_name, _describe(error))
            return self._deny(ctx, call, _error(_named_reason(error) or _NOT_AUTHORIZED))
        if existing is not None and existing.status is not OperationStatus.AWAITING_APPROVAL:
            return await self._replay(ctx, call, deps, prepared, spec, existing)
        # Step 3: evaluate. Policy fails closed itself: an error in it is a Deny.
        with namespace_authority(key, deps, self._namespace_capabilities.get(spec.name), EffectClass.READ):
            decision = (await child.decide(prepared, spec) if child is not None else
                _evaluate(deps.identity, prepared, scope=deps.scope, tool=spec, policy=self.policy,
                    conditional_default=self._conditional_approval_defaults.get(spec.name)))
        durable = write or existing is not None or mcp_call
        if refused is not None and not repair_applies(
                spec.effect, mcp=mcp_call, asks=isinstance(decision, Ask) or existing is not None or no_progress):
            # A repaired read that asks for approval: a person approves only the call the model sent, so it gets the refusal
            # its original form earned, as a counted retry, before any approval, operation or token (review 2026-11-25).
            raise ModelRetry(refused) from None
        if child is not None and isinstance(decision, Ask):
            return self._deny(ctx, call, _error('approval_required'))
        if child is None and authorized_action() is not None and (durable or isinstance(decision, Ask)):
            # Nested durable calls cannot ask or deadlock on their own run lock.
            # Ordinary non-durable reads retain 02.71's governed nested-call path.
            refusal = GuardViolation("nested tool call is not a new stored frontier")
            self._ledger.refuse(ctx.run_id, refusal)
            raise refusal
        if no_progress and not isinstance(decision, Deny):
            decision = Ask(reason="no_progress", reviewers=ReviewerRule(
                roles=frozenset(), count=1, subject_id=deps.identity.principal.subject_id,
            ))
        if existing is not None and not isinstance(decision, Ask) and self.admission is None:
            # A changed policy cannot turn a pending operation into an ordinary READ.
            # Only a matching still-pending ask may replay here; admission is 03.06.
            return self._deny(ctx, call, _error(_NOT_AUTHORIZED))
        # The SDK flag is only a routing hint. The admission transaction rereads the
        # durable approval and current authority; an inline ToolApproved grants nothing.
        resumed = existing is not None and ctx.tool_call_approved
        # A new Deny has no authority to admit. Existing pending calls still
        # revalidate their approval and current policy in the fenced transaction,
        # even when this snapshot's policy now denies them. Only a NEW ask may look
        # for a session grant: an existing ask without the SDK flag (its segment was
        # lost before the waiting end) is deferred again by `_ask` (H2-01; design 7.5).
        admit = (isinstance(decision, Allow) or
                 (existing is not None and (resumed or not isinstance(decision, Ask))) or
                 (existing is None and isinstance(decision, Ask) and not no_progress and (spec.effect in (
                     EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE)
                     # A new ask of such a write first asks admission whether a staff rule or the client's word approves it
                     or spec.name in getattr(self.admission, "rule_tools", ())
                     or spec.name in getattr(self.admission, "client_words", ()))))
        if durable and self.admission is not None and admit:
            mcp = self._mcp_tools.get(call.tool_name)
            if mcp is not None:
                # The server's one connection is never closed underneath another
                # in-flight call when dispatch requests session recovery.
                async with mcp.execution_lock:
                    return await self._durable(ctx, call, handler, key, prepared, deps, args, spec)
            return await self._durable(ctx, call, handler, key, prepared, deps, args, spec)
        if isinstance(decision, Ask):
            return await self._ask(ctx, call, deps, prepared, spec, decision)
        if isinstance(decision, Deny):
            if decision is not APPROVAL_NOT_ADMITTED:  # by identity: an ask denied in stage 2 (§10)
                _count_denial(deps, call.tool_call_id, prepared.tool, decision.reason)
            return self._deny(ctx, call, _error(decision.reason))
        if not isinstance(decision, Allow) or spec.effect is not EffectClass.READ:
            return self._deny(ctx, call, _error(_CANNOT_RUN))
        if spec.cost is not None and self.budget is None:  # a paid read, and no budget to admit it
            return self._deny(ctx, call, _error(_CANNOT_RUN))
        writer = self.audit if spec.audit is AuditMode.BEFORE_CALL else None
        if spec.audit is AuditMode.BEFORE_CALL and writer is None:  # no unit to commit its audit before the call
            return self._deny(ctx, call, _error(_CANNOT_RUN))
        # Step 5 (02.74): the read's bound and, for a paid read, its budget attempt, before the token.
        admission = await self._admit(deps, spec)
        if isinstance(admission, str):  # it must not start: the run stops
            deps.stop.set(admission)
            return self._deny(ctx, call, _stopped(call.tool_name, admission))
        # A parallel call may have set the stop while this one was admitted (§7.1 L574–577: every new
        # admission is refused once it is): the call does not run, with the first check's result. A
        # paid read's hold was admitted and never invoked, so it settles at 0, in a unit of its own,
        # shielded like `_execute`'s settlement.
        if deps.stop.is_set():
            await self._release(deps, call.tool_name, admission)
            return self._deny(ctx, call, _stopped(call.tool_name, deps.stop.reason()))
        # Step 7 of a read declared `audit: before_call` (02.73; §7.3 L644): its audit commits now, before the
        # token and the call, in a fenced unit of its own, and `_execute` queues none for the checkpoint.
        if writer is not None:
            await self._audit_first(writer, deps, call, prepared, admission)
        # Steps 6–8.
        result = await self._execute(
            ctx, call, handler, key, prepared, deps, args, admission, result_limit(spec), spec,
            audited=writer is not None
        )
        return result

    async def _replay(self, ctx, call, deps, prepared, spec, operation):
        # Pattern from langgraph@49cce0ca852be4cfb567a1cbe0e511ff325a1682
        # libs/langgraph/langgraph/pregel/_loop.py:_reapply_writes_to_succeeded_nodes
        # (736-750): restore persisted output, not execution. Design7.5 additionally
        # makes failed/resolved final and withholds unknown/admitted for recovery.
        from agentogami.kernel.dispatch.receipt import receipt_parts
        if operation.status in (OperationStatus.ADMITTED, OperationStatus.UNKNOWN):
            deps.stop.set("needs_reconciliation")
            result = "Operation outcome requires reconciliation; no action was retried."
        elif operation.status is OperationStatus.REJECTED:
            result = _error(operation.reason or "The stored operation was rejected.")
        elif self.admission is None or not await self.admission.replay_authorized(deps, operation, prepared, spec):
            result = "Operation result withheld: current authority does not permit access."
        else:
            if operation.status is OperationStatus.RESOLVED and operation.resolution is not None:
                # H2-06 (design 8.5): the model learns the operator's resolution, never the
                # evidence, instead of the unknown outcome's text.
                # An unknown outcome recorded in-process stored its "Tool outcome unavailable" return
                # before the run stopped, so its resolution never replays here: shows that stored
                # result as the resolution when the history is loaded (kernel/runtime/resolved_history).
                # A person's own answer (hosts/unknown_routes) is named as theirs; the same words as
                # kernel/runtime/resolved_history.resolution_sentence (a sibling layer; a test pins them equal)
                said = operation.resolution.value.replace("_", " ")
                evidence = operation.evidence
                who = ("The person" if isinstance(evidence, Mapping) and evidence.get("source") == "person"
                       else "An operator")
                result = f"{who} recorded this action as {said}; do not repeat it without asking."
            elif operation.receipt is None:
                result = "Operation result withheld: no stored result is available."
            else:
                _, result = receipt_parts(operation.model_dump(mode="json")["receipt"])
            result = await self._present(deps, call.tool_call_id, result, spec)
        self._keep(ctx, call, result)
        return result

    async def _ask(self, ctx, call, deps, prepared, spec, decision):
        from agentogami.kernel.dispatch.code_bridge import child_for
        if child_for(*prepared.call_key, spec.name) is not None:
            return self._deny(ctx, call, _error('approval_required'))
        if self.approvals is None:
            return self._deny(ctx, call, _error(APPROVAL_NOT_ADMITTED.reason))
        from agentogami.kernel.policy.authority import Blocked
        rule = None if self.policy is None else self.policy.approvals.get(spec.name)
        if rule is None:
            rule = self._conditional_approval_defaults.get(spec.name)
        try:
            await self.approvals.request(deps, prepared, decision,
                                         expires_after=None if rule is None else rule.expires_after)
        except (LimitReached, Cancelled) as stop:
            deps.stop.set(stop.reason.value if isinstance(stop, LimitReached) else "cancelled")
            return self._deny(ctx, call, _stopped(call.tool_name, deps.stop.reason()))
        except Blocked as error:   # told to the model and recorded as admission's own refusals are, never counted as a denial
            if self.admission is not None:
                await self.admission.reject(deps, prepared, str(error))
            return self._deny(ctx, call, _error(str(error)))
        raise ApprovalRequired()

    async def _durable(self, ctx, call, handler, key, prepared, deps, args, spec):
        """03.13: cancelling the SDK waiter signals, but does not erase admitted work."""
        from agentogami.kernel.dispatch.cancellation import CallCancellation, call_cancellation, retain_completion
        signal = CallCancellation()
        with call_cancellation(signal):
            task = asyncio.create_task(self._durable_completion(ctx, call, handler, key, prepared, deps, args, spec, signal))
        retain_completion(task)
        from agentogami.kernel.dispatch.code_bridge import retain_child
        retain_child(ctx, call, task)

        def finished(completion):
            if not completion.cancelled():
                error = completion.exception()
                if error is not None and signal.requested():
                    # Durable evidence remains unresolved on any persistence failure.
                    # Retrieve the exception without logging connector data/secrets.
                    log.warning("cancelled tool completion failed: %s", type(error).__name__)
        task.add_done_callback(finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            signal.request()
            if not signal.admitted:
                # No local permission to execute. Cancellation may interrupt COMMIT:
                # do not infer rollback, reject the operation, or release its holds.
                task.cancel()
            raise

    async def _durable_completion(self, ctx, call, handler, key, prepared, deps, args, spec, signal):
        """03.06 steps 5-8. One run lock spans admission COMMIT through outcome COMMIT."""
        from agentogami.kernel.policy.authority import Blocked, PolicyRefusal

        progress_candidate = (ctx.tool_call_approved and deps.stop.reason() == "no_progress"
                              and deps.identity.principal.kind is PrincipalKind.USER
                              and deps.identity.parent_run_id is None)

        def check_admission():
            self._ledger.check(ctx.run_id)
            if signal.requested():
                raise Cancelled()
            if deps.stop.is_set():
                # A routing candidate only: the fenced transaction must authenticate
                # and consume its exact requester approval before resetting anything.
                if progress_candidate and deps.stop.reason() == "no_progress":
                    if deps.tally.denials and deps.tally.denials >= deps.scope.limits.policy_denials:
                        raise LimitReached(LimitReason.DENIALS)
                    return
                if deps.stop.reason() == _CANCELLED:
                    raise Cancelled()
                if deps.stop.reason() == "needs_reconciliation":
                    raise Blocked("run is blocked pending reconciliation")
                raise LimitReached(deps.stop.reason())

        from agentogami.kernel.dispatch.code_bridge import admission_lock
        async with admission_lock(self.admission, deps, prepared):
            try:
                # Calls may have queued before another call stopped/refused the run.
                # Refresh transient authority after the wait, before any durable admission.
                check_admission()
                admitted = await self.admission.admit(deps, prepared, spec, check_admission)
                if isinstance(admitted, Ask):
                    return await self._ask(ctx, call, deps, prepared, spec, admitted)
                signal.admitted = True
            except GuardViolation as error:
                self._ledger.refuse(ctx.run_id, error)
                raise
            except StateUnavailable:
                deps.stop.set("needs_reconciliation")
                raise
            except (LimitReached, Cancelled) as stop:
                deps.stop.set(stop.reason.value if isinstance(stop, LimitReached) else "cancelled")
                return self._deny(ctx, call, _stopped(call.tool_name, deps.stop.reason()))
            except Blocked as error:  # busy or blocked: told to the model, not a policy denial (H2-04)
                return self._deny(ctx, call, _error(str(error)))
            except PolicyRefusal as error:
                _count_denial(deps, call.tool_call_id, prepared.tool, str(error))
                return self._deny(ctx, call, _error(str(error)))
            failures = []
            completions = []

            async def invoke(attempt):
                return await self._invoke_attempt(ctx, call, handler, key, prepared, deps, args, spec, attempt,
                                                  failures=failures, completions=completions)

            async def observe(attempt):
                return await self._lookup_attempt(ctx, call, key, prepared, deps, args, spec, attempt)

            try:
                outcome = await self._finish_durable(ctx, prepared, deps, spec, admitted,
                                                     invoke, observe, check_admission, call=call, failures=failures)
            except BaseException:
                # Admission is durable. Until outcome COMMIT is acknowledged the
                # call is unresolved, including failed follow-up/receipt persistence.
                deps.stop.set("needs_reconciliation")
                raise
        if signal.requested():
            raise asyncio.CancelledError()  # retain the receipt, discard every queued preview
        # Ported from hermes-agent@0a374d167 agent/tool_executor.py:_commit_tool_result
        # (1150-1157), with changes: design 7.3/03.19 gates even ephemeral result
        # previews on acknowledged outcome COMMIT. Failed/uncertain COMMIT emits
        # nothing; replay reads durable truth rather than sending the effect again.
        for frame in completions:
            publish_tool_frame(frame)
        # Presentation follows the committed bounded receipt, outside the run lock.
        result = await self._present(deps, call.tool_call_id, outcome.model_result, spec)
        self._keep(ctx, call, result, outcome=outcome.kind)
        return result

    async def _finish_durable(self, ctx, prepared, deps, spec, admitted, invoke, observe, check_admission,
                              *, call=None, failures=()):
        """Called under the run lock; acknowledge the outcome before returning."""
        from agentogami.kernel.dispatch.receipt import bounded_receipt
        from agentogami.kernel.policy.authority import PolicyRefusal
        outcome, propagated = await invoke(admitted)
        # An unavailable READ result has no external effect to reconcile.
        if spec.effect is EffectClass.READ and outcome.kind is OutcomeKind.UNCERTAIN:
            outcome = outcome.model_copy(update={"kind": OutcomeKind.NO_EFFECT_FAILURE})
        settlements = [(admitted, outcome)]
        mcp = None if call is None else self._mcp_tools.get(call.tool_name)
        # Ported from hermes-agent@0a374d167 tools/mcp_tool_handlers.py:
        # _handle_session_expired_and_retry / _retry_once / _tool_is_read_only.
        # moves reconnect permission and the sole resend into dispatch;
        # both calls require separately acknowledged attempts and fresh tokens.
        if (mcp is not None and spec.effect is EffectClass.READ and propagated is None
                and failures and mcp.is_session_drop(failures[-1])):
            try:
                check_admission()
                if await mcp.prepare_read_resend(ctx, call.tool_name):
                    resent = await self.admission.read_resend(deps, prepared, spec, admitted, check_admission)
                    with mcp._read_resend_scope(call.tool_name):
                        outcome, propagated = await invoke(resent)
                    settlements.append((resent, outcome))
            except (PolicyRefusal, LimitReached, Cancelled):
                pass  # commit the first failed READ; no new attempt/token/call
            except asyncio.CancelledError as error:
                propagated = error  # acknowledge the failed READ before propagating cancellation
        if outcome.kind is OutcomeKind.UNCERTAIN and propagated is None:
            # The original attempt's exception goes with it: a busy lock refusal waits its backoff first (followup.py).
            outcome, settlements, propagated = await self.admission.followup(
                deps, prepared, spec, admitted, outcome, invoke, observe, check_admission,
                failure=failures[-1] if failures else None)
        if propagated is None:
            from agentogami.kernel.dispatch.contained import settle_contained
            outcome = settle_contained(spec, outcome)
        receipt = bounded_receipt(outcome)
        committing = asyncio.create_task(self.admission.outcome(deps, admitted, outcome, receipt,
                                                               settlements=settlements))
        while not committing.done():
            try:
                await asyncio.shield(committing)
            except asyncio.CancelledError as error:
                propagated = error  # keep the run lock until the commit task has finished
        committing.result()
        if propagated is not None:
            if isinstance(propagated, GuardViolation):
                self._ledger.refuse(ctx.run_id, propagated)
            raise propagated
        return outcome

    async def _invoke_attempt(self, ctx, call, handler, key, prepared, deps, args, spec, admitted,
                              *, failures=None, completions=None):
        """03.11: a fresh single-use token for each acknowledged attempt."""
        operation = admitted.operation
        action = AuthorizedAction(prepared=prepared, approval_id=operation.approval_id,
            grant_id=operation.grant_id,
            reservation_id=admitted.attempt_id if admitted.price is not None else None,
            idempotency_key=operation.idempotency_key, generation=deps.identity.generation)
        token = self._ledger.mint(key, TokenBinding(prepared, deps.identity.principal, spec.input_model, args,
            execution_bound_s=admitted.bound_s if spec.effect is EffectClass.EXECUTE else None,
            idempotency_key=operation.idempotency_key))
        if self.observer is not None:
            self.observer.minted(ctx.run_id, call.tool_call_id, call.tool_name, token, prepared.digest)
        propagated = None
        from agentogami.kernel.dispatch.code_bridge import execution_call
        outer = None
        try:
            with execution_call(self, ctx, action) as outer, _authorized(action), citation_authority(key, deps.identity, action, self.citations, spec.max_result_tokens), namespace_authority(
                    key, deps, self._namespace_capabilities.get(spec.name),
                    EffectClass.READ if operation.generation != deps.identity.generation else spec.effect):
                try:
                    result = await live_tool_call(call, args, handler, admitted.bound_s,
                                                  retain_on_cancel=True, completions=completions)
                    self._ledger.check(ctx.run_id)
                    outcome = result if isinstance(result, ToolOutcome) else ToolOutcome.success(model_result=result)
                except BaseException as error:
                    if failures is not None:
                        failures.append(error)
                    # Adapted from hermes-agent@0a374d167 agent/tool_executor.py:
                    # _unfinished_tool_result (1494-1513): timeout has unknown effect.
                    # Design 7.6 extends this to every unexpected write exception.
                    kind = OutcomeKind.NO_EFFECT_FAILURE if spec.effect is EffectClass.READ else OutcomeKind.UNCERTAIN
                    if isinstance(error, Exception):
                        # An uncertain write must never be silent: the class and message are the only evidence of why.
                        log.warning("tool %r outcome %s (error=%s)", spec.name, kind.value, _describe(error))
                        if spec.contained:   # Its effects are the platform's own, so its traceback is ours to keep
                            log.warning("tool %r raised:\n%s", spec.name, _clean("".join(
                                traceback.format_exception(type(error), error, error.__traceback__))))
                    outcome = ToolOutcome(kind=kind, receipt=None, model_result="Tool outcome unavailable",
                                          artifact_refs=(), usage=None)
                    if not isinstance(error, Exception) or isinstance(error, _PASS_THROUGH):
                        propagated = error
        finally:
            if outer is not None:
                await outer.close()
            self._ledger.revoke(key, token)
        return outcome, propagated

    async def _lookup_attempt(self, ctx, call, key, prepared, deps, args, spec, admitted):
        """Observation uses the same binding and a single redemption, without action policy."""
        from agentogami.contracts import LookupAbsent, LookupFound, LookupIndeterminate, LookupResumable
        from agentogami.kernel.dispatch.receipt import bounded_receipt
        token = self._ledger.mint(key, TokenBinding(prepared, deps.identity.principal, spec.input_model, args))
        if self.observer is not None:
            self.observer.minted(ctx.run_id, call.tool_call_id, call.tool_name, token, prepared.digest)
        answer = propagated = None
        usage = ToolOutcome(kind=OutcomeKind.UNCERTAIN, receipt=None, model_result=None, artifact_refs=(), usage=None)
        try:
            self._ledger.redeem(key, spec.name, args)
            if self.observer is not None:
                self.observer.redeemed(ctx.run_id, call.tool_call_id, call.tool_name, token)
            try:
                mcp = self._mcp_tools.get(call.tool_name)
                if mcp is None:
                    async def native_lookup():
                        with namespace_authority(key, deps, self._namespace_capabilities.get(spec.name), EffectClass.READ), namespace_call(key):
                            context = ClientToolContext(deps=await bind_client_deps(self.client_deps, deps.identity))
                            return await spec.lookup_outcome(admitted.operation.idempotency_key, context)
                    answer = await run_bounded(native_lookup(), admitted.bound_s, label=spec.name + " lookup")
                else:
                    from agentogami.kernel.dispatch.guard import _lookup_outbound
                    lookup_name, lookup_args = mcp.lookup_arguments(spec.name, admitted.operation.idempotency_key)
                    with _lookup_outbound(self._ledger, key,
                            TokenBinding(prepared, deps.identity.principal, spec.input_model, args),
                            lookup_name, lookup_args):
                        answer = await run_bounded(spec.lookup_outcome(admitted.operation.idempotency_key,
                            ctx), admitted.bound_s, label=spec.name + " lookup")
                self._ledger.check(ctx.run_id)
                if isinstance(answer, LookupResumable):
                    # model_construct/model_copy bypass validation. Never let a
                    # hostile callback use those values as continuation authority.
                    answer = LookupResumable.model_validate(answer.model_dump(mode="json"))
                    if answer.op_id != prepared.op_id or answer.digest != prepared.digest:
                        raise ValueError("partial lookup differs from approved operation")
                    envelope = bounded_receipt(ToolOutcome.uncertain(receipt=answer.receipt, model_result=None))
                    if envelope["omitted"]:
                        raise ValueError("partial lookup evidence cannot be retained in full")
                if not isinstance(answer, (LookupFound, LookupAbsent, LookupIndeterminate, LookupResumable)):
                    answer = None
                else:
                    usage = ToolOutcome.success(model_result=None)
            except BaseException as error:
                answer = None
                if not isinstance(error, Exception) or isinstance(error, _PASS_THROUGH):
                    propagated = error
        finally:
            self._ledger.revoke(key, token)
        return answer, usage, propagated

    async def _release(self, deps: RunDeps, tool_name: str, admission: _Admission) -> None:
        """A paid read admitted and never invoked: its hold settles at 0, in a unit of its own, shielded like
        `_execute`'s settlement (02.74). A free read has nothing to release."""
        if admission.attempt_id is not None and admission.price is not None:
            nothing = Cost(amount=0, currency=admission.price.currency)
            await asyncio.shield(self._settle(deps, tool_name, admission.attempt_id, nothing))

    
    # tool's started row commits before the tool body runs, and a failure there raises, so the body never runs).
    async def _audit_first(
        self, writer: AuditWriter, deps: RunDeps, call: ToolCallPart, prepared: PreparedAction, admission: _Admission
    ) -> None:
        """Commits the audit of a read declared `audit: before_call` (02.73), its `ReadAudit` with no outcome yet,
        through `writer` (`audit_unit.FencedAudit`: one `tool.audited` in a fenced unit of its own). When that
        raises, the read does not run: a paid read's hold is released (`_release`), and the error goes on as
        raised, a stale worker's `StaleGeneration` and a run the fence cannot find (`NotFound`) included."""
        audit = ReadAudit(
            run_id=deps.identity.run_id,
            tool_call_id=call.tool_call_id,
            tool=prepared.tool,
            digest=prepared.digest,
            outcome=None,
            artifact_ref=None,
        )
        try:
            await writer.write(deps, audit)
        except Exception:
            await self._release(deps, call.tool_name, admission)
            raise

    async def _admit(self, deps: RunDeps, spec: ToolSpec) -> _Admission | str:
        """Step 5 (02.74; design §7.3 step 5, READ column): the read's bound, min(`timeout_s`, the run's
        `time_left_s`), and a paid read's budget attempt; or the reason the run stops, when the read
        must not start. Without a budget the bound is `timeout_s`.

        A free read reads the time left (budget `remaining`) in a unit of work of its own: no row is
        written ("Free read: no database step"). A paid read reads it in the unit that admits it ("a
        budget attempt record first"): purpose `tool`, the bound its `per_call` in the budget's currency
        (the root-run row's, `remaining`'s `cost_left`), a fresh attempt ID, the run's scope keys and
        fence. The unit commits before the handler runs. A refusal holds nothing (budget's savepoint
        rolls it back) and its reason stops the run: a `LimitReason` value, or `cancelled`.

        With no time left the read does not start, and a paid one is not admitted: the run stops as
        `deadline` once its deadline has passed, else as `active_time`, in the order of budget
        `admit`'s fence (the deadline before active time). `remaining` says how much is left, not why
        nothing is, so the deadline is the run's (`RunScope.deadline`, the `runs.deadline` the fence
        reads) and the time is `clock`'s.

        The host's admission guard may wait for a client lock; a unit refused busy runs again (`Admission.read_retried`)."""
        if self.admission is None:
            return await self._admit_once(deps, spec)
        return await self.admission.read_retried(deps, lambda: self._admit_once(deps, spec))

    async def _admit_once(self, deps: RunDeps, spec: ToolSpec) -> _Admission | str:
        """One try of `_admit`, in one unit."""
        budget, units = self.budget, self.units
        if budget is None or units is None:
            return _Admission(spec.timeout_s)
        identity = deps.identity
        
        # backend/app/repositories/agent_run_repo.py:create_model_attempt, L524–576: insert the attempt
        # with a fresh `uuid4().hex` and commit, and only then call out), copied, not imported (dispatch
        # does not import the gateway), with changes: the time left is read in the same unit, and a
        # refusal stops the run through its stop signal instead of raising (design §7.1 L575).
        attempt_id = uuid4().hex
        async with units(_scope(deps)) as uow:
            if spec.cost is None and self.admission is not None:
                try:
                    await self.admission._check_read(uow, identity)
                except Cancelled:
                    return _CANCELLED
            left = await budget.remaining(uow, identity.run_id)
            # 02.34 (design §7.7: "admission checks the flag, so nothing new is admitted"): a cancelled run starts
            # no read, a free one included, which `admit`'s fence never sees. First, as `admit`'s fence checks
            # the flag before the deadline.
            if left.cancel_requested:
                return _CANCELLED
            if left.time_left_s <= 0:
                return self._time_up(deps)
            bound_s = min(spec.timeout_s, left.time_left_s)
            if spec.cost is None:
                return _Admission(bound_s)
            price = Cost(amount=spec.cost.per_call, currency=left.cost_left.currency)
            decision = await budget.admit(
                uow,
                attempt_id,
                budget.scope_keys(identity),
                price,
                ReservationPurpose.TOOL,
                fence=RunFence(run_id=identity.run_id, generation=identity.generation),
                segment_id=identity.segment_id,
            )
        reason = refusal(decision)
        return reason if reason is not None else _Admission(bound_s, attempt_id, price)

    def _time_up(self, deps: RunDeps) -> str:
        """Why a run with no time left stops (see `_admit`)."""
        reason = LimitReason.DEADLINE if self.clock() >= deps.scope.deadline else LimitReason.ACTIVE_TIME
        return reason.value

    async def _execute(
        self,
        ctx: RunContext[Any],
        call: ToolCallPart,
        handler: WrapToolExecuteHandler,
        key: CallKey,
        prepared: PreparedAction,
        deps: RunDeps,
        args: ValidatedToolArgs,
        admission: _Admission,
        limit: float,
        spec: ToolSpec,
        *,
        audited: bool = False,
    ) -> Any:
        """Executes an allowed read with its token and `AuthorizedAction`, within its bound, queues its
        audit and presents its result, spilled when it is over `limit` tokens (the tool's
        `max_result_tokens`, infinite for a `read_artifact` page: `spill.result_limit`, `_present`). `args`
        are the ones `prepared` was made from. A read whose audit committed before the call (`audited`,
        `audit: before_call`, 02.73) has none queued.

        A paid read's hold settles at its price (§9.4 L958: a tool is charged for every invocation)
        whenever the tool's body ran, and stays otherwise (02.64: nothing but a settlement releases a
        hold; an outcome that is unknown keeps it). Case by case:
        - the body returned: settled;
        - the body raised and the error is the call's result (`failed_read`), a timeout included, since
          the body was started: settled. A `KernelStop` from the handler is one of these: the kernel raises
          none into a tool's path, so it is the body's (the 02.34 review's M3, `_PASS_THROUGH`);
        - `ToolRetryError` and `UnexpectedModelBehavior`: settled, and the error goes on as raised. The
          SDK makes them of a body's `ModelRetry` in `_raw_execute`, which `handler` ends in; a hook's
          `ModelRetry` is made one outside this capability's wrap (`_run_execute_hooks`), so only the
          body's reaches here as one (`_BODY_RAISED`);
        - a bare `ModelRetry`: the hold stays. A body's never reaches here bare, so it is an inner
          capability's, which may have refused before the body ran;
        - the kernel's own errors (`GuardViolation`, `GovernanceBypass`, `StaleGeneration`,
          `StateUnavailable`, `AuthorityWidening`) and a deferral (`CallDeferred`, `ApprovalRequired`):
          the hold stays. They decide the run or the call, and say nothing of whether the body ran;
        - `CancelledError`, the run's cancel: the hold stays. The read's outcome is unknown."""
        action = AuthorizedAction(
            prepared=prepared,
            approval_id=None,
            reservation_id=admission.attempt_id,  # a paid read's attempt: its reservation (§7.3 step 5)
            idempotency_key=prepared.op_id,
            generation=deps.identity.generation,
        )
        token = self._ledger.mint(key, TokenBinding(prepared, deps.identity.principal, spec.input_model, args))
        if self.observer is not None:
            self.observer.minted(ctx.run_id, call.tool_call_id, call.tool_name, token, prepared.digest)
        outcome = OutcomeKind.NO_EFFECT_FAILURE  # a read that raised was executed and failed (§7.3 step 6)
        invoked = False  # the tool's body ran, so a paid read is settled (the docstring)
        try:
            with _authorized(action), citation_authority(key, deps.identity, action, self.citations, spec.max_result_tokens), namespace_authority(
                    key, deps, self._namespace_capabilities.get(spec.name), EffectClass.READ):
                # The args the SDK validated, as the tool declared them (a datetime stays a datetime,
                # a tuple a tuple): the guard digests them in JSON mode as prepare did and refuses
                # any other, so what runs is what was prepared. A connector reads the canonical args
                # in `authorized_action().prepared.args` (§12.2 L1258). `prepared` is a separate
                # JSON copy: the tool can change nothing kept.
                # The handler runs in a task of its own, made here so it sees the action, for at most
                # the admission's bound (02.74): past it the task is cancelled and abandoned, and the
                # call is a failed read (`TimeoutError`). A cancel of the run propagates.
                try:
                    result = await live_tool_call(call, args, handler, admission.bound_s)
                    invoked = True
                except _BODY_RAISED:
                    invoked = True
                    raise
                except _PASS_THROUGH:
                    raise
                except Exception as error:  # noqa: BLE001 - a failed read is the call's result
                    invoked = True
                    result = failed_read(call.tool_name, error)
            outcome = result.kind if isinstance(result, ToolOutcome) else OutcomeKind.SUCCESS
        finally:
            # A token lives only while its hook runs: one left unused cannot be redeemed later.
            self._ledger.revoke(key, token)
            # Step 7: the audit, queued for runtime's checkpoint (02.32), never committed here; a read whose
            # audit committed before the call (02.73) has it written once, so none is queued.
            if not audited:
                deps.tally.queue_audit(
                    ReadAudit(
                        run_id=deps.identity.run_id,
                        tool_call_id=call.tool_call_id,
                        tool=prepared.tool,
                        digest=prepared.digest,
                        outcome=outcome,
                        artifact_ref=None,
                    )
                )
            # Step 7 (02.74): a paid read whose body ran was invoked, so it is settled at its price, a
            # failed read too (§9.4 L958: "for every invocation"), in a unit of its own (budget
            # `settle`'s lock rule), shielded: a cancel of the run while it settles does not stop it.
            # This is a `finally` so that `ToolRetryError` and `UnexpectedModelBehavior`, which go on as
            # raised, settle too; a read the docstring leaves unsettled keeps its hold.
            if invoked and admission.attempt_id is not None and admission.price is not None:
                await asyncio.shield(self._settle(deps, call.tool_name, admission.attempt_id, admission.price))
        # Step 8: present (02.75), after step 7: a result over the tool's limit is spilled, and the model
        # gets its block only once the artifact's row has committed.
        shown = result.model_result if isinstance(result, ToolOutcome) else result
        final = await self._present(deps, call.tool_call_id, shown, spec)
        self._keep(ctx, call, final, outcome=outcome)
        return final

    async def _present(self, deps: RunDeps, tool_call_id: str, result: Any, spec: ToolSpec) -> Any:
        """Step 8 (02.75; design §7.3 step 8): `result` as it is when it takes at most `limit` tokens as
        the model gets it (actual labelled SDK text blocks), else spilled (`_spill`). A
        failed read's text is a result like any other."""
        try:
            result = _redacted(normalize_result(result))
        except RecursionError:  # a structure deeper than the interpreter walks: refused like one past `_REDACT_DEPTH`
            raise LimitReached("context") from None
        shown = presented(result)
        limit = result_limit(spec)
        def measure(content):
            return result_tokens(ToolReturnPart(tool_name=spec.name, tool_call_id=tool_call_id, content=content),
                                 untrusted=spec.untrusted)
        if shown is None or measure(result) <= limit:
            return result
        final = await self._spill(deps, tool_call_id, result, shown, limit=limit, measure=measure)
        if measure(final) > limit:
            raise LimitReached("context")
        return final

    # Ported from hermes-agent@0a374d167 tools/tool_result_storage.py:maybe_persist_tool_result (L293-334:
    # persist, then the `<persisted-output>` block that names the saved output; when no write succeeds, the
    # inline truncation), with changes: the artifact store and its fenced row instead of a file
    # (`artifact_spill.ArtifactSpill`), the block names our tools, the end too and the content's sha256 (
    # (7)), a fitted block no smaller than its result is not worth a spill, and
    # the kernel's errors go on as raised (`_SPILL_PASS_THROUGH`: a stale worker's fence stops its run, I9).
    async def _spill(self, deps: RunDeps, tool_call_id: str, result: Any, shown: Presented, *,
                     limit: float = float("inf"), measure=None) -> Any:
        """Stores `shown` (the bytes, then the row, `spill.SpillWriter`) and returns its `<persisted-output>`
        block, which names the committed row; the read's queued audit names it too. With no spill writer,
        or when the store or the row fails, the model gets Hermes's inline truncation: the start and the
        end, and no reference to a row that may not exist. The kernel's errors and `NotFound` (no run for the
        fence) go on as raised. A result whose block is no smaller stays as it is."""
        if measure is None:
            measure = lambda content: presented(content).tokens
        # Apply the no-growth guard to the fitted replacement, including its
        # actual labels. Full 1,500-character previews can grow a result even
        # when a shorter complete reference block fits. Artifact IDs are 32 hex
        # characters; preflight before storing, then fit the committed reference.
        limit = min(limit, measure(result) - 1)
        def replacement_size(content):
            # Preserve the raw-text no-growth precaution too: image allowances
            # and repeated item labels cannot make a tiny serialized source
            # worth replacing by a larger persisted/truncated text block.
            return measure(content) if presented(content).tokens < shown.tokens else limit + 1
        render = lambda chars: persisted_block(shown.text, "0" * 32, shown.sha256, preview_chars=chars)
        try:
            bounded_excerpt(render, limit, replacement_size)
        except LimitReached:
            return result
        if self.spill is not None:
            try:
                ref = await self.spill.write(
                    deps, tool_call_id=tool_call_id, data=shown.data, media_type=shown.media_type
                )
            except _SPILL_PASS_THROUGH:
                raise
            except Exception as error:  # noqa: BLE001 - the model gets the start and the end instead
                log.warning(
                    "spilling the result of call %s failed (%s); the model gets its start and end",
                    tool_call_id,
                    type(error).__name__,
                )
            else:
                log.info("spilled the result of call %s (%d tokens) to artifact %s", tool_call_id, shown.tokens, ref)
                _name_the_artifact(deps, tool_call_id, ref)
                render = lambda chars: persisted_block(shown.text, ref, shown.sha256, preview_chars=chars)
                return bounded_excerpt(render, limit, replacement_size)
        render = lambda chars: truncated(shown.text, preview_chars=chars)
        return bounded_excerpt(render, limit, replacement_size)

    async def _settle(self, deps: RunDeps, tool_name: str, attempt_id: str, actual: Cost) -> None:
        """Settles a paid read's attempt at `actual` (its price once the body ran, 0 when it was admitted
        and never invoked) in a new unit of work, which does nothing after. A settlement that fails
        keeps the whole hold (02.64: nothing else releases one) and is logged at WARNING with its error
        class only; the read's result stands."""
        
        # does not import the gateway), with changes: a failure is logged, not raised, so the read's
        # result stands, and its message, which may name the store, is left out.
        budget, units = self.budget, self.units
        if budget is None or units is None:  # pragma: no cover - a paid read is admitted through them
            return
        try:
            async with units(_scope(deps)) as uow:
                await budget.settle(uow, attempt_id, actual)
        except Exception as error:  # noqa: BLE001 - the hold stays, and the run goes on
            log.warning(
                "settling attempt %s of the paid read %r failed (%s); its hold stays",
                attempt_id,
                tool_name,
                type(error).__name__,
            )

    def _deny(self, ctx: RunContext[Any], call: ToolCallPart, result: str) -> str:
        """Answers the call with `result`: no token, nothing runs."""
        if self.observer is not None:
            self.observer.denied(ctx.run_id, call.tool_call_id, call.tool_name, result)
        self._keep(ctx, call, result)
        return result

    async def after_tool_execute(
        self,
        ctx: RunContext[Any],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: ValidatedToolArgs,
        result: Any,
    ) -> Any:
        # Off the books first, so a refused run's parallel batch leaves no result behind.
        returned = self._returned.pop(call_key(ctx), None)
        self._ledger.check(ctx.run_id)
        # `returned` is None when `wrap_tool_execute` returned nothing: it raised, and an error hook
        # answered; or a capability outside it answered.
        if returned is None or not returned.holds(result, result_json(result)):
            self._refuse_result(ctx, call, "is not the one dispatch returned")
        accepted_result(ctx, call, result, eligible=(
            returned.outcome is OutcomeKind.SUCCESS
            and self.registry._acknowledges_history(call.tool_name)
        ))
        return result

    async def after_node_run(
        self,
        ctx: RunContext[Any],
        *,
        node: AgentNode[Any],
        result: NodeResult[Any],
    ) -> NodeResult[Any]:
        """The step's budget (02.75): when a step's tool calls have all run, their results are
        the parts of the next model request (`_agent_graph.py:1298`), which joins the history only when it
        runs (`:854`). This hook runs inside `AgentRun.next` (`run.py:303, 404`), before runtime's
        checkpoint stores that request (02.32), so the history stored is the request the model is sent.
        The kernel capability alone may implement a node hook (G13)."""
        if isinstance(node, CallToolsNode) and isinstance(result, ModelRequestNode) and isinstance(ctx.deps, RunDeps):
            self._answer_unknown_names(ctx, result.request)
            await self._fit_the_step(ctx.deps, result.request)
        return result

    def _answer_unknown_names(self, ctx: RunContext[Any], request: ModelRequest) -> None:
        """A call to a name the step has no tool for is answered by the SDK before any hook
        (`tool_manager.py:_resolve_tool`), listing every tool of the step's toolsets, which stay whole (`context/tools.py`):
        hidden and held tools too. Here, before the request is stored or sent, that answer lists the names the request offered
        instead. A retry is identified by structure, a retry part whose tool the step does not have, never by its words."""
        manager = ctx.tool_manager
        if self.exposure is None or manager is None or manager.tools is None:
            return
        parts = list(request.parts)
        offered: list[str] | None = None
        for index, part in enumerate(parts):
            if isinstance(part, RetryPromptPart) and part.tool_name is not None and manager.get_tool_def(part.tool_name) is None:
                if offered is None:
                    offered = self.exposure.offered_names(ctx, manager.tool_defs)
                # The SDK's own form of the sentence (`_resolve_tool`), with the offered names
                listed = f'Available tools: {", ".join(repr(name) for name in offered)}' if offered else 'No tools available.'
                parts[index] = replace(part, content=f'Unknown tool name: {part.tool_name!r}. {listed}')
        if offered is not None:
            request.parts = parts

    # Ported from hermes-agent@0a374d167 tools/tool_result_storage.py:enforce_turn_budget (L337-360: the largest
    # results not yet persisted first, until the turn's total is within its budget) and
    # agent/tool_executor.py:_finalize_tool_batch (L1190-1198: after the batch, before the next request),
    # with changes: the budget is `spill.step_budget` of the agent model's window, in tokens, the step's
    # results are the request's tool returns (the SDK's typed returns, such as a tool search's, are left as
    # they are), and a pinned tool's result (`spill.PINNED_RESULT_LIMITS`: a `read_artifact` page, 04.37) counts
    # toward the labelled total but is never persisted again. Bounded continuation pages use the shared
    # reader renderer; impossible framing refuses the request (fix F3, 04.37).
    async def _fit_the_step(self, deps: RunDeps, request: ModelRequest) -> None:
        """Spills the step's largest results until their total fits `step_budget(window)`, in place; a
        `read_artifact` page is shortened with an exact continuation instead of spilled."""
        parts = list(request.parts)
        shown = {
            index: found
            for index, part in enumerate(parts)
            if isinstance(part, ToolReturnPart) and part.tool_kind is None
            and (found := presented(part.content)) is not None
        }

        def tokens(index: int, content: Any) -> int:
            spec = self.registry.resolve(parts[index].tool_name)
            return result_tokens(replace(parts[index], content=content), untrusted=spec is not None and spec.untrusted)

        sizes = {index: tokens(index, parts[index].content) for index in shown}
        total = sum(sizes.values())
        budget = step_budget(self.window)
        if total <= budget:
            return

        def fit_previews() -> list[Any]:
            # Reuse the reader's shared-allocation loop for saved-output previews.
            # Work on a detached list: a later framing refusal commits no partial batch.
            bounded = [index for index in shown if parts[index].tool_name in PINNED_RESULT_LIMITS
                       or (isinstance(parts[index].content, str)
                           and parts[index].content.startswith(PERSISTED_OUTPUT_TAG + "\n"))]
            available = budget - sum(tokens(index, parts[index].content) for index in shown if index not in bounded)
            fitted = list(parts)
            for left, index in enumerate(bounded):
                allowance = available // (len(bounded) - left)
                part = parts[index]
                if part.tool_name in PINNED_RESULT_LIMITS:
                    if part.tool_name == "search_artifact":
                        from agentogami.kernel.dispatch.artifact_page import fit_search_result
                        replacement = fit_search_result(part.content, allowance)
                    else:
                        replacement = fit_artifact_page(part.content, allowance)
                else:
                    replacement = fit_persisted_output(part.content, allowance, lambda value: tokens(index, value))
                available -= tokens(index, replacement)
                fitted[index] = replace(part, content=replacement)
            return fitted
        candidates = [
            (index, sizes[index]) for index, found in shown.items()
            if PERSISTED_OUTPUT_TAG not in found.text and parts[index].tool_name not in PINNED_RESULT_LIMITS
        ]
        for index, size in sorted(candidates, key=lambda candidate: candidate[1], reverse=True):
            if total > budget:
                try:
                    fitted = fit_previews()
                except LimitReached:
                    pass  # remaining ordinary results may still spill and release room
                else:
                    parts = fitted
                    total = sum(tokens(index, parts[index].content) for index in shown)
            if total <= budget:
                break
            part = parts[index]
            replacement = await self._spill(deps, part.tool_call_id, part.content, shown[index],
                                            measure=lambda content: tokens(index, content))
            if replacement is not part.content:
                total += tokens(index, replacement) - size
                parts[index] = replace(part, content=replacement)
        if total > budget:
            parts = fit_previews()
            total = sum(tokens(index, parts[index].content) for index in shown)
        if total > budget:
            raise LimitReached("context")
        request.parts = parts

    async def before_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        self._drop_a_stale_response(ctx)
        return request_context

    async def wrap_model_request(
        self,
        ctx: RunContext[Any],
        *,
        request_context: ModelRequestContext,
        handler: WrapModelRequestHandler,
    ) -> ModelResponse:
        response = await handler(request_context)
        snapshot = response_json(response, ctx)
        if snapshot is not None:  # no JSON form: kept nowhere, so `after_model_request` refuses it
            self._responses[ctx.run_id] = Kept(response, snapshot)
        return response

    async def after_model_request(
        self, ctx: RunContext[Any], *, request_context: ModelRequestContext, response: ModelResponse
    ) -> ModelResponse:
        returned = self._responses.pop(ctx.run_id, None)
        model_returned = self._ledger.take_response(ctx.run_id)
        self._ledger.check(ctx.run_id)
        if self._ledger.model_guarded:
            returned = model_returned
        if returned is None or not returned.holds(response, response_json(response, ctx)):
            self._refuse_response(ctx)
        return response

    async def after_run(self, ctx: RunContext[Any], *, result: AgentRunResult[Any]) -> AgentRunResult[Any]:
        # The run's kept results and responses go first, so a refused run leaves none behind.
        for key in [key for key in self._returned if key[0] == ctx.run_id]:
            del self._returned[key]
        stale = self._take_a_stale_response(ctx)
        self._ledger.check(ctx.run_id)
        self._refuse_a_changed_response(ctx, stale)
        return result

    def _drop_a_stale_response(self, ctx: RunContext[Any]) -> None:
        """Drops the response kept for an earlier request of the run, which no `after_model_request`
        took: a `ModelRetry` from a `wrap_model_request` skips it, and the SDK stores that response
        (`_agent_graph.py:829–834`, `:747–753`). Refuses if it changed since the model returned it."""
        self._refuse_a_changed_response(ctx, self._take_a_stale_response(ctx))

    def _take_a_stale_response(self, ctx: RunContext[Any]) -> Kept | None:
        own = self._responses.pop(ctx.run_id, None)
        return self._ledger.take_response(ctx.run_id) if self._ledger.model_guarded else own

    def _refuse_a_changed_response(self, ctx: RunContext[Any], kept: Kept | None) -> None:
        if kept is not None and not kept.holds(kept.value, response_json(kept.value, ctx)):
            self._refuse_response(ctx)

    def _keep(self, ctx: RunContext[Any], call: ToolCallPart, result: Any, *, outcome: OutcomeKind | None = None) -> None:
        snapshot = result_json(result)
        if snapshot is None:
            self._refuse_result(ctx, call, "cannot be recorded: it has no JSON form")
        self._returned[call_key(ctx)] = _KeptToolResult(result, snapshot, outcome)

    def _refuse_result(self, ctx: RunContext[Any], call: ToolCallPart, why: str) -> NoReturn:
        refusal = GuardViolation(f"the result of {call.tool_name} (call {call.tool_call_id}) {why}")
        self._ledger.refuse(ctx.run_id, refusal)
        if self.observer is not None:
            self.observer.refused(ctx.run_id, call.tool_call_id, call.tool_name, str(refusal))
        raise refusal

    def _refuse_response(self, ctx: RunContext[Any]) -> NoReturn:
        refusal = GovernanceBypass(f"the response in run {ctx.run_id} is not the one the model returned")
        self._ledger.refuse(ctx.run_id, refusal)
        if self.observer is not None:
            self.observer.refused_response(ctx.run_id, str(refusal))
        raise refusal
