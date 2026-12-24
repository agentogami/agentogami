"""The kernel's contracts: the records, enums, ports and errors every kernel component imports
(spec 01 §4.1; design §5 L374–513; the path is 's).

The module is semver'd (spec 01 §4.2). Its only behaviour is validation, the checks a record makes
when it is parsed, plus `RunScope.narrow` (I4), the `Scope.system` constructor, `Secret`'s masking,
`BudgetSpec`'s micro-unit conversion (`per_run_micro`, `per_deployment_day_micro`) and `RunTally`'s
count and queue (02.71). No I/O,
clock, randomness, SDK or policy logic. It imports only the standard library, `pydantic` and
`typing_extensions` (spec 01 §4.6, enforced from 01.09), so no SDK type reaches a contract and the
design's Plan B stays open (§3.3 L217).

Work item 01.02 holds the enums, identity and scope, `Limits`, `RunScope.narrow`, `RunDeps` and the
errors. 01.03 adds the tool-path records and `DIGEST_INPUTS`; 01.04 the run, result and event records
and the §8.1 row shapes; 01.05 the ports; 01.06 `AgentSpec`.
"""

from __future__ import annotations

import math
import json
import re
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Annotated, Any, AsyncContextManager, ClassVar, Literal, Protocol, TypeVar, runtime_checkable

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    InstanceOf,
    JsonValue,
    PlainSerializer,
    StringConstraints,
    WrapSerializer,
    field_validator,
    model_validator,
)
from typing_extensions import TypeAliasType

# The version of the records, ports and errors here (spec 01 §4.2). It starts at 0.1.0; stage 2's
# gate cuts 1.0.0 for the first client, and from then on a run resumes only where it can be read
# (design §12.6): `kernel/runtime/compatibility.py` maps each major to the stored format it wrote (RF-03), so a
# major bump must add its major there, with a new stored format only when something persisted became unreadable
# (`tests/contracts/stored_format_snapshot.py`). 6.0.0: the Docker feature's three optional host settings
# and a test-kit fixture's new base, a change the surface tool's rows do not cover and so count as MAJOR.
# 6.1.0 (H1-07): the event type `hold.released`, an operator's release of a hold of unknown usage (MINOR).
# 7.0.0 (root, following ): `identity.google` on the deploy file's `IdentitySpec` (Studio's invite-only Google
# sign-in) with `GoogleSpec` and `GoogleAllowSpec`; the surface tool counts a field added to a record reachable from
# `api.load_client`, `check_agent` and `check_environment` as MAJOR.
# 8.0.0 (root, following and 7.0.0 never shipped): `allow[].admin` and `invite_grant` on `identity.google` of the
# deploy file (the admin panel's admin by Gmail and panel invites): `GoogleAllowSpec.admin`, `GoogleSpec.invite_grant` and
# `InviteGrantSpec`, which the surface tool counts as MAJOR for the same reason as 7.0.0.
# 9.0.0 (root, RF-02, review finding K10): `CompileMeta.summarizer` (`ModelRoleSpec | None = None`), the role that makes a
# platform-built agent compact a long conversation. A trailing defaulted parameter of a host-side compile record that nothing stores: no
# caller breaks and no persisted record changes (stored format stays 1), but the surface tool counts an `__init__` signature change as
# MAJOR, as it did for `embedding` and `audience` (5.0.0).
# 9.1.0 (brain build list item 10): `Passage.address` (`str | None = None`), where a retrieved passage sits in its source. An
# optional field with a default (MINOR); nothing stores a Passage.
# 9.2.0: `ToolSpec.contained` (`bool = False`), a WRITE_RECONCILABLE tool whose effects stay in the platform's own records. An
# optional field with a default (MINOR); a ToolSpec is never stored.
# 9.3.0: `AgentSpec.answer_signals` (`bool = False`, left out of the dump when off, so an older spec keeps its bytes and
# hash) and `AssembledAgent.answer_signals` (`bool = False`): the platform asks for the hidden answer signal line. MINOR.
# 9.4.0: `EventType.ATTEMPT_UNSETTLED` (`attempt.unsettled`), the gateway's last word on a model attempt whose usage is
# unknown: its hold stays and no settlement follows. A new event type (MINOR, spec 01 §4.2).
# 9.5.0: `ToolSpec.reply` (`bool = False`), a tool whose text result the model may place in its reply with a marker,
# and `AssembledAgent.reply_tools` (`tuple[str, ...] = ()`), the names of such tools in an assembled agent. Optional fields with
# defaults (MINOR); neither record is stored.
# 9.6.0: `AgentSpec.conversation_tags` (a tuple of `ConversationTag`, `()` and left out of the dump when empty, so an older
# spec keeps its bytes and hash) and `AssembledAgent.conversation_tags` (`tuple[str, ...] = ()`, the ids). The client's closed list of
# conversation tags the live agent picks from on its answer signal line. Optional fields with defaults (MINOR).
# 10.0.0: `ProviderSpec.wire` (the deploy file) also accepts `"gemini"`, the native Gemini wire. Old deploy files keep their
# meaning; the surface tool counts a widened field type reachable from `api.load_client`, `check_agent` and
# `check_environment` as MAJOR (as for 7.0.0 and 8.0.0). Nothing stored changed: stored format 1 continues.
# 10.1.0: `ToolDenial.kind` (`"missing_scope"` or `None`) and `ToolDenial.missing_scopes` (`()`), both left out when unset.
# Optional fields with defaults (MINOR).
# 10.2.0: `GoogleSpec.qa_people` (the deploy file; a tuple of `QaPersonSpec`, `()` by default), the operator's QA sign-in
# addresses. An optional field with a default on a record reachable from `api.load_client`, `check_agent` and
# `check_environment`, and a new reachable record: the surface tool now classifies reachable records by the same table
# as public ones (MINOR). Nothing stored changed: stored format 1 continues.
# 10.3.0: `AgentSpec.output` (an `OutputSpec` or `None`, left out of the dump when `None`, so an older spec keeps its bytes and
# hash), the new spec record `OutputSpec` with its limits `ANSWER_SCHEMA_MAX_DEPTH` and `ANSWER_SCHEMA_MAX_CHARS`, and
# `AssembledAgent.output` (`None` by default): a typed answer. Optional fields with defaults and new names (MINOR).
# 10.4.0: `ToolDenial.counted` (`bool = True`, left out of the dump when true, so a counted denial's payload keeps its bytes)
# and `RunTally.record_uncounted`: a call this installation has no execution backend for is recorded as `tool.denied` with
# `counted: false`. An optional field with a default and a new method (MINOR).
# 10.5.0: `AgentSpec.trim_on_return` (`bool = False`, left out of the dump when off, so an older spec keeps its bytes and hash):
# after a long pause the agent is sent the old part of the conversation trimmed (kernel/context/tail.py). MINOR.
CONTRACTS_VERSION = "10.5.0"


# ---------------------------------------------------------------------------------------------
# Enums: closed string sets (spec 01 §4.1, Enums row). Adding a value to a status enum,
# `EffectClass`, `OutcomeKind` or `LimitReason` is a MAJOR change; to `Profile` or `BudgetMode`,
# a MINOR one (spec 01 §4.2).
# ---------------------------------------------------------------------------------------------


# Ported from hermes-agent@0a374d167 tui_gateway/contracts/base.py:WireEnum, with changes: Hermes
# subclasses `enum.StrEnum` (3.11+); this is Hermes's other closed-set form,
# `class X(str, Enum)` (tools/connectors/contract.py:TargetState), printing its value like StrEnum.
class _ClosedEnum(str, Enum):
    def __str__(self) -> str:
        return str.__str__(self)


class RunStatus(_ClosedEnum):
    """A run's status (design §5 L465–468, §7.1). The last four are terminal."""

    ADMITTED = "admitted"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    INTERRUPTED = "interrupted"
    NEEDS_RECONCILIATION = "needs_reconciliation"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    LIMIT_REACHED = "limit_reached"


TERMINAL_RUN_STATUSES = frozenset(
    {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.LIMIT_REACHED}
)


class OperationStatus(_ClosedEnum):
    """An operation's status: writes, and reads that need approval (design §5 L453–458)."""

    AWAITING_APPROVAL = "awaiting_approval"
    ADMITTED = "admitted"
    SUCCEEDED = "succeeded"
    FAILED = "failed"  # known to have had no effect
    UNKNOWN = "unknown"
    RESOLVED = "resolved"  # carries resolution, evidence and actor
    REJECTED = "rejected"  # denied, expired or cancelled before admission


class ApprovalStatus(_ClosedEnum):
    """An approval's status (design §5 L451)."""

    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
    SUPERSEDED = "superseded"
    CONSUMED = "consumed"


class GrantEndReason(_ClosedEnum):
    """Why a session grant ended (spec 03 §4.3 "Session grants"; the `session_grants` CHECK, 03.01).
    names the endings and no words for them, so these are 03.01's names for its four cases."""

    SESSION_ENDED = "session_ended"  # its session ended
    POLICY_REVISION = "policy_revision"  # a new policy revision, a pause included
    TOOL_VERSION = "tool_version"  # the tool's version changed
    AUTHORITY_LOST = "authority_lost"  # its giver lost approval authority (read through `AuthorityPort`)


class EffectClass(_ClosedEnum):
    """What a tool call can do to the world (design §5 L379–384)."""

    READ = "read"  # no external change; replay is safe
    WRITE_IDEMPOTENT = "write_idempotent"  # the destination honours our key: a re-send with it is safe
    WRITE_RECONCILABLE = "write_reconcilable"  # an outcome lookup exists: look up before any re-send
    WRITE_UNSAFE = "write_unsafe"  # neither: a lost response becomes `unknown`
    EXECUTE = "execute"  # code or shell, only in an isolated backend (I14)
    UNKNOWN = "unknown"  # unclassified: asked on every call, WRITE_UNSAFE in recovery


class LimitReason(_ClosedEnum):
    """Why a run ended `limit_reached` (design §5 L474–475, §7.6; `no_progress` is 's)."""

    BUDGET = "budget"
    MODEL_REQUESTS = "model_requests"
    TOOL_CALLS = "tool_calls"
    ACTIVE_TIME = "active_time"
    DEADLINE = "deadline"
    DEPTH = "depth"
    CONTEXT = "context"
    DENIALS = "denials"
    NO_PROGRESS = "no_progress"


class OutcomeKind(_ClosedEnum):
    """A tool call's outcome (design §5 L461)."""

    SUCCESS = "success"
    NO_EFFECT_FAILURE = "no_effect_failure"
    UNCERTAIN = "uncertain"


class VerificationStatus(_ClosedEnum):
    """A run result's verification status (design §5 L476)."""

    NOT_REQUESTED = "not_requested"
    UNVERIFIED = "unverified"
    PASSED = "passed"
    FAILED = "failed"


class PrincipalKind(_ClosedEnum):
    """Who a principal is (design §5 L408)."""

    USER = "user"
    SERVICE = "service"
    TRIGGER = "trigger"


class Profile(_ClosedEnum):
    """A deployment's tested composition (design §10.3). Each adds to the one before, in this
    order: `operator` is `research` plus EXECUTE."""

    ASSIST = "assist"
    ACT = "act"
    RESEARCH = "research"
    OPERATOR = "operator"


class BudgetMode(_ClosedEnum):
    """How spend is limited. Only `brake` in v1: ceiling is not built (design §9.2)."""

    BRAKE = "brake"


class AuditMode(_ClosedEnum):
    """When a READ call's audit event is written (design §5 L398; §7.1 checkpoints)."""

    BATCHED = "batched"
    BEFORE_CALL = "before_call"


# ---------------------------------------------------------------------------------------------
# Identity and scope (spec 01 §4.1; design §5 L402–423, I4).
# ---------------------------------------------------------------------------------------------


class _Record(BaseModel):
    """Every contract record: frozen, and an unknown field is refused, never dropped. A record
    handed in as a field is validated again: `model_copy(update=…)` and `model_construct` skip
    validation, and Pydantic would otherwise take such an instance as it is (review 01.02 I-1)."""

    model_config = ConfigDict(frozen=True, extra="forbid", revalidate_instances="always")


# A set field dumps its elements sorted in JSON (work item 01.07, finding F-1). A `frozenset` iterates
# in an order that depends on the process's `PYTHONHASHSEED`, so an unsorted dump gave a different
# string on each run, and so a different digest or hash over it (approval and spec digests, goldens).
# `PlainSerializer(when_used="json")` sorts on `model_dump(mode="json")` and `model_dump_json()` only:
# a Python dump keeps the `frozenset`, and validation is unchanged (a JSON list still reads as a set).
# Every `frozenset` field of a record is written `_SortedSet[...]`. Pattern from hermes-agent@0a374d167
# plugins/hermes-achievements/dashboard/plugin_api.py:_json_safe (L191-198: a set becomes `sorted(...)`
# before `json.dumps(..., sort_keys=True)`), with changes: Hermes sorts at its one write site; here the
# record's own serializer does, so every dump path agrees. Neither Hermes nor Deep Agents has a pydantic
# serializer for this.
_T = TypeVar("_T")


def _sorted_list(value: Iterable[Any]) -> list[Any]:
    return sorted(value)


_SortedSet = Annotated[frozenset[_T], PlainSerializer(_sorted_list, return_type=list[Any], when_used="json")]


class Principal(_Record):
    """Who a run acts for. The host derives it from authentication, never from the model or a spec
    (spec 01 §4.1 "Narrowing"). `tenant_id` equals `client_id` when the client has no sub-tenants."""

    client_id: str
    tenant_id: str
    subject_id: str
    kind: PrincipalKind
    scopes: _SortedSet[str]


class RunIdentity(_Record):
    """A run's identity, built by runtime, never by the caller (design §5 L411–418). `run_id` is
    the logical run and survives pauses and restarts; `segment_id` is one SDK execution;
    `generation` is the fencing token (I9). `acting_as` is the service identity used toward
    destinations, when it is not the user's. The policy revision and the generation bind authority,
    so they are strict non-negative ints, like `AuthorizedAction.generation` (review 01.03 M-7)."""

    principal: Principal
    acting_as: str | None
    session_id: str
    run_id: str
    segment_id: str
    root_run_id: str
    parent_run_id: str | None
    policy_revision: int = Field(ge=0, strict=True)
    generation: int = Field(ge=0, strict=True)


class Limits(_Record):
    """A run's limits, all finite (spec 01 §4.1; design I8). Counters are integers, `spend` is in
    integer micro-units of the budget's currency (design §9.1 L919), and `active_time_s` is
    execution time summed over segments (§9.1 L918). Inf, NaN and negative values are refused:
    NaN compares false with everything, so `RunScope.narrow` could not see it grow. The numbers
    are strict: a float, a string or a bool is refused where an int belongs (so a budget in
    decimal USD is not read as micro-units), and a string or a bool where the float belongs."""

    model_requests: int = Field(ge=0, strict=True)
    tool_calls: int = Field(ge=0, strict=True)
    active_time_s: float = Field(ge=0, allow_inf_nan=False, strict=True)
    policy_denials: int = Field(ge=0, strict=True)
    spend: int = Field(ge=0, strict=True)


class RunScope(_Record):
    """What a run may do. It is fixed at admission and only ever narrowed (I4; design §5 L420–423):
    a run's scope is a subset of its principal's, and a child's a subset of its parent's.
    `depth` counts delegation levels (design §10.4 L1062), a strict non-negative int. `deadline` is
    absolute and spans approval waits (design §7.1, §9.1 L918)."""

    allowed_tools: _SortedSet[str]
    limits: Limits
    depth: int = Field(ge=0, strict=True)
    deadline: AwareDatetime

    def narrow(self, *, tools: Iterable[str] | None = None, limits: Limits | None = None,
               depth: int | None = None, deadline: datetime | None = None) -> RunScope:
        """A new scope with fewer tools/limits, no smaller depth and no later deadline. `None`
        keeps the current value; an empty set means no tools.

        Raises `AuthorityWidening` unless `tools ⊆ allowed_tools` and no limit grows: a widening is
        refused whole, never filtered. The caller computes the subset: Chat mode's (through
        `policy.root_scope`, 02.84) or a task's remaining allowance.
        """
        # Ported from hermes-agent@0a374d167 tools/delegate_tool_toolsets.py:_resolve_child_toolsets,
        # with changes: Hermes intersects a child's requested toolsets with its parent's, which drops
        # the extra ones silently, and reads an empty request as "inherit everything"; here a tool
        # outside the scope or a grown limit raises, and only `None` means "unchanged".
        narrowed = RunScope(
            allowed_tools=self.allowed_tools if tools is None else tools,
            limits=self.limits if limits is None else limits,
            depth=self.depth if depth is None else depth,
            deadline=self.deadline if deadline is None else deadline,
        )
        added = sorted(narrowed.allowed_tools - self.allowed_tools)
        # `not (new <= old)`, not `new > old`: NaN on either side counts as growth. Validation keeps
        # NaN out of `narrowed`; this also covers a `self` that was copied in without validation.
        grown = [
            name for name in Limits.model_fields
            if not getattr(narrowed.limits, name) <= getattr(self.limits, name)
        ]
        if added or grown or narrowed.depth < self.depth or narrowed.deadline > self.deadline:
            raise AuthorityWidening(f"narrow would widen the scope: tools not in it {added}, limits raised {grown}")
        return narrowed


@runtime_checkable
class StopSignal(Protocol):
    """The run's stop signal (spec 01 §4.1 ports table; runtime → gateway, dispatch). A limit
    refusal or an `unknown` outcome sets it; dispatch then refuses every new admission, and runtime
    ends the segment at the step boundary (design §7.1 L574–577). Declared here only because
    `RunDeps` carries it: 01.05 owns the ports, this one's reason type included."""

    def is_set(self) -> bool: ...

    def reason(self) -> str | None: ...

    def set(self, reason: str) -> None: ...


# Ported from hermes-agent@0a374d167 tools/approval.py:_record_denial (L77-85: increment the count and
# return it) and agent/prompt_builder.py:drain_truncation_warnings (L1193-1198: return what was
# queued and clear it), with changes: Hermes keeps a module dict of counts keyed by session, under a
# lock and with eviction, and resets a count on an approval; here each run holds its own, in its
# deps, so there is no key, lock or eviction, and every policy denial of the run counts
# (design §7.6 L729). Hermes's warnings queue is a ContextVar; these two (the counted denials,
# 02.73, and the read audits) are the run's.
class RunTally:
    """The mutable part of a run's deps: the run's policy-denial count, the denials and the
    read audits queued since the last checkpoint (spec 02 dispatch-policy §4, "Read audit", "Denial
    count" and `outbox_events`; §5 rows 02.71 and 02.73: mutable holders, because `RunDeps` is
    frozen). Dispatch counts and queues each policy denial, queues without counting each call this
    installation has no execution backend for, and queues each executed read's audit; runtime seeds
    the count at claim (`denials`) and, at its step checkpoint, reads the audits and the denials in
    the transaction that persists the count, so the count and its events commit together (design
    §7.1 L560; 02.32); it clears both once that transaction has committed (`clear_denials`; the
    audits are drained and queued again, then dropped after the commit, the 02.34 review's M1). It also
    holds the one result a stopped call is given (`set_stop_result`, 02.73).
    It stores nothing itself, and one event loop owns a run, so it has no lock."""

    def __init__(self, denials: int = 0) -> None:
        if isinstance(denials, bool) or not isinstance(denials, int):
            raise TypeError(f"a denial count is an int, not {type(denials).__name__}")
        if denials < 0:
            raise ValueError("a denial count is never negative")
        self._denials = denials
        self._denied: list[ToolDenial] = []
        self._audits: list[ReadAudit] = []
        self._stop_results: dict[str, str] = {}

    @property
    def denials(self) -> int:
        """The run's policy denials so far, the seeded count included."""
        return self._denials

    def count_denial(self, denial: ToolDenial) -> int:
        """Counts one policy denial, queues it for the next checkpoint, and returns the run's count."""
        if not isinstance(denial, ToolDenial):
            raise TypeError(f"a counted denial is a ToolDenial, not {type(denial).__name__}")
        if not denial.counted:
            raise ValueError("a denial that says it was not counted is never counted")
        self._denials += 1
        self._denied.append(denial)
        return self._denials

    def record_uncounted(self, denial: ToolDenial) -> None:
        """Queues a call that was not run and is no policy denial (`ToolDenial.counted` false) for the next
        checkpoint, in its place among the counted ones. The run's count does not move."""
        if not isinstance(denial, ToolDenial):
            raise TypeError(f"an uncounted denial is a ToolDenial, not {type(denial).__name__}")
        if denial.counted:
            raise ValueError("a policy denial is counted (`count_denial`), never recorded as uncounted")
        self._denied.append(denial)

    def queued_denials(self) -> tuple[ToolDenial, ...]:
        """The denials queued since the last `clear_denials`, in order; the queue is kept. Runtime reads them
        inside the checkpoint's unit and clears them once the unit has committed, so a unit that fails leaves
        the count and its queued events as they were."""
        return tuple(self._denied)

    def clear_denials(self, committed: int) -> None:
        """Drops the first `committed` queued denials: the ones `queued_denials` returned, whose events the
        unit has now committed. A denial queued after that read stays queued."""
        if isinstance(committed, bool) or not isinstance(committed, int):
            raise TypeError(f"a committed count is an int, not {type(committed).__name__}")
        if not 0 <= committed <= len(self._denied):
            raise ValueError(f"{committed} denials were committed, and {len(self._denied)} are queued")
        del self._denied[:committed]

    def set_stop_result(self, tool_call_id: str, result: str) -> None:
        """Gives the call `tool_call_id` its own result for when the run's stop is set (02.73): the call the
        no-progress guard stopped gets the guard's synthetic result, where every other call of its response gets
        dispatch's skipped-call text. Runtime sets it before it sets the stop; dispatch reads it (`stop_result`)
        and stays the only author of a call's result (I3)."""
        if not isinstance(tool_call_id, str) or not tool_call_id.strip():
            raise ValueError("a call is named by its tool call ID")
        if not isinstance(result, str) or not result:
            raise ValueError("a call's result is a non-empty string")
        self._stop_results[tool_call_id] = result

    def stop_result(self, tool_call_id: str) -> str | None:
        """The result `set_stop_result` gave the call `tool_call_id`, or `None`: dispatch then answers it with the
        skipped-call text."""
        return self._stop_results.get(tool_call_id)

    def queue_audit(self, audit: ReadAudit) -> None:
        """Queues an executed read's audit for the next checkpoint."""
        if not isinstance(audit, ReadAudit):
            raise TypeError(f"a read audit is a ReadAudit, not {type(audit).__name__}")
        self._audits.append(audit)

    def drain_audits(self) -> tuple[ReadAudit, ...]:
        """The audits queued since the last drain, in order; the queue is empty after."""
        drained = tuple(self._audits)
        self._audits.clear()
        return drained


class RunDeps(_Record):
    """The SDK deps of a kernel run (`RunContext.deps`), built by runtime from the run's identity,
    its scope and the stop signal (spec 01 §4.1; design §7.1 L557–558). A live object: it is never
    stored or serialized, and it is frozen, so a run's scope cannot be swapped mid-run. `tally` is
    its one mutable part, the run's denial count and read-audit queue (`RunTally`, 02.71): runtime
    passes one seeded at claim, and a new run's starts empty."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    identity: RunIdentity
    scope: RunScope
    stop: StopSignal
    tally: RunTally = Field(default_factory=RunTally)


# ---------------------------------------------------------------------------------------------
# Tool path (spec 01 §4.1, Tool path row; design §5 L387–463, §7.3, §7.4, §8.3). Dispatch prepares
# an action, policy decides on it, admission authorizes it, and a connector gets only the
# `AuthorizedAction`. The three tagged unions (`ApprovalRule`, `Lookup`, `Decision`) refuse an
# unknown or missing `kind`: a kernel record is never read tolerantly (spec 01 §9, "Unknown
# variants").
# Ported from hermes-agent@0a374d167 tui_gateway/contracts/connectors.py:ConnectorPolicyBody
# (pattern only): one model per variant, each with a `Literal` tag, joined by a discriminated union.
# ---------------------------------------------------------------------------------------------


class ToolCost(_Record):
    """A paid tool's price for every invocation: the first send, each re-send and each lookup
    (design §9.4 L959). In integer micro-units of the budget's currency, like `Limits.spend`."""

    per_call: int = Field(ge=0, strict=True)


# A currency is a code of three capital letters (ISO-4217-shaped). The only one the design and the
# specs name is `USD` (design §12.2 L1206 `budget.currency`; spec 01 L97); every other would be a code
# of that shape, and a blank one is refused so two blank currencies never read as one.
_Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class Cost(_Record):
    """An amount of money in integer micro-units of `currency`, a three-letter code (design §9.1
    L919). A tool call's usage here; 01.04's `UsageSummary` holds two of them, settled and held (spec
    01 §4.1)."""

    amount: int = Field(ge=0, strict=True)
    currency: _Currency


# The inputs of `PreparedAction.digest`, in this order (spec 01 §4.1; design §5 L434, §7.4).
# Contracts fix them; dispatch computes the digest at §7.3 step 2 and recomputes it at admission
# from server-persisted history (§7.4). Changing this tuple is a MAJOR bump (spec 01 §4.2).
# client and principal come from `RunIdentity.principal`; tool, version, args, resource and
# preconditions are `PreparedAction.tool`, `.tool_version`, `.args`, `.resource_key` and
# `.preconditions`.
# Ported from hermes-agent@0a374d167 agent/tool_guardrails.py:ToolCallSignature, with changes:
# Hermes hashes a tool name and its canonical args (the sha256 hex of sorted, compact JSON) to spot
# a repeated call; an approval binds more than that, so the digest covers all seven inputs.
DIGEST_INPUTS: tuple[str, ...] = ("client", "principal", "tool", "version", "args", "resource", "preconditions")

# A digest as hashlib's `hexdigest()` writes it (Hermes `agent/tool_guardrails.py:_sha256`): 64
# lowercase hex characters. An empty or malformed digest on both an action and its approval would
# still match, binding the approval to nothing, so any other string is refused.
_Sha256Hex = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

# A name that names something: a string with at least one non-space character (review 01.03
# M-1). An empty or blank resource key, role, version, tool, operation or idempotency key would
# be shared by everything that got one (design §8.3: "admission denies an empty key").
_Name = Annotated[str, Field(pattern=r"\S")]


# A JSON object that cannot change after validation (design §5 L430, §7.3 step 2: args are immutable
# once prepared; review 01.03 I-1). A frozen record only stops reassignment, so each object becomes a
# read-only `MappingProxyType` and each array a tuple, all the way down. Validation thaws a frozen
# value first, so a record handed in as a field revalidates; serialization thaws it back to plain
# dicts and lists. `json.dumps` cannot read a proxy: dump the record (`model_dump(mode="json")`).
# The same proxy keeps a record that holds one from being copied deeply, pickled or hashed: `deepcopy`,
# `model_copy(deep=True)`, `pickle.dumps` and `hash()` all raise `TypeError` on such a record (review
# batch-1 M-7). A shallow `copy.copy` or `model_copy()` works, because the object is read-only and
# safe to share. A value crosses a process boundary as `model_dump(mode="json")` (or
# `model_dump_json()`), and `model_validate` on the other side rebuilds the read-only form.
# NaN, infinity and text that is not UTF-8 are refused (review 01.03 I-2): JSON has no form for
# them, so the stored value would differ from the digested one (`model_dump_json` writes NaN as
# `null`), or fail to serialize after the effect happened (a lone surrogate). Hermes's
# `_canonical_json` keeps json.dumps's `allow_nan=True`; we refuse at the record instead.


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(item) for item in value]
    return value


def _utf8(text: str) -> str:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("a JSON string must be valid UTF-8 text: a lone surrogate is not") from None
    return text


def _freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({_utf8(key): _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("a JSON number must be finite: NaN and infinity have no JSON form")
    if isinstance(value, str):
        return _utf8(value)
    return value


_JsonObject = Annotated[
    Mapping[str, JsonValue], BeforeValidator(_thaw), AfterValidator(_freeze), PlainSerializer(_thaw, return_type=Any)
]


class PreparedAction(_Record):
    """A tool call after dispatch's step 2, prepared and not yet authorized: it grants nothing
    (design §5 L425–434, §7.3). `op_id` is server-generated and stable across retries and resumes;
    `call_key` is `(run_id, tool_call_id)`, the replay key (§7.5). `args` are the canonical
    arguments, immutable from step 2. `resource_key` is set for every write and `None` for a read
    (§8.3). Every digest input it carries is required, `None` included, so none drops out of the
    digest by being left out. `args` and `preconditions` hold JSON values only: they are digested as
    canonical JSON and stored with the operation, and a value JSON has no form for would need a
    fallback that gives two values one digest (Hermes `_canonical_json` uses `default=str`). Both
    are read-only all the way down (`_JsonObject`); admission still recomputes the digest from
    persisted history (§7.4), never from this object."""

    op_id: _Name
    call_key: tuple[_Name, _Name]
    tool: _Name
    tool_version: _Name
    effect: EffectClass
    args: _JsonObject
    resource_key: _Name | None
    preconditions: _JsonObject
    description: str
    digest: _Sha256Hex


class AuthorizedAction(_Record):
    """What a connector receives. Only dispatch builds it, after the admission transaction commits
    (design §5 L436–442, §7.3 step 5), so a tool never sees raw model arguments, only
    `prepared.args` (§12.2 L1258). `idempotency_key` comes from `op_id`, or from the tool's
    `domain_key` when it declares one (spec 03 §4.3). It is never empty or blank: operations sharing
    such a key would look like one write and its re-send to a destination that honours keys. A trust
    contract between trusted modules, not isolation from hostile Python (design §5 L442)."""

    prepared: PreparedAction
    approval_id: _Name | None
    reservation_id: _Name | None
    idempotency_key: _Name
    generation: int = Field(ge=0, strict=True)
    grant_id: _Name | None = None


class ApprovalNever(_Record):
    """The tool is never asked about by its own rule; policy may still ask (an `UNKNOWN` effect
    class) or deny."""

    kind: Literal["never"] = "never"


class ApprovalAlways(_Record):
    """Every call to the tool is asked about (design §12.2 L1246, `approval=ALWAYS`)."""

    kind: Literal["always"] = "always"


class ApprovalWhen(_Record):
    """A call is asked about when `predicate(prepared)` is true (design §5 L393). The predicate is
    reviewed tool code, run by policy on the prepared action."""

    kind: Literal["when"] = "when"
    predicate: Callable[[PreparedAction], bool]


ApprovalRule = Annotated[ApprovalNever | ApprovalAlways | ApprovalWhen, Field(discriminator="kind")]


class LookupFound(_Record):
    """The destination holds our reference: the operation succeeded (design §8.3 L838)."""

    kind: Literal["found"] = "found"
    receipt: _JsonObject


class LookupAbsent(_Record):
    """Our reference is absent, and the original request can no longer take effect, so a re-send
    under the same operation is safe (design §8.3 L838, L842)."""

    kind: Literal["absent"] = "absent"


class LookupIndeterminate(_Record):
    """The lookup cannot tell, so the operation becomes `unknown` (design §8.3 L838, L842; spec 03
    §4.2 lists it beside found and absent)."""

    kind: Literal["indeterminate"] = "indeterminate"
    reason: str


class LookupResumable(_Record):
    """D178: completed-phase evidence; unchanged invocation cannot duplicate an uncertain phase.

    Observation only. Dispatch binds this proof to the approved operation, retains
    UNKNOWN durably, then admits a fresh attempt under current authority.
    """

    kind: Literal["resumable"] = "resumable"
    op_id: Annotated[str, Field(min_length=1)]
    digest: _Sha256Hex
    receipt: _JsonObject

    @model_validator(mode="after")
    def _bounded_partial_receipt(self):
        # Same 64KiB ceiling as dispatch's receipt envelope. Dispatch additionally
        # requires the full evidence to fit that envelope without omission.
        value = self.model_dump(mode="json")["receipt"]
        if not value or len(json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                                       allow_nan=False).encode("utf-8")) > 64 * 1024:
            raise ValueError("partial receipt must be nonempty and bounded to 64KiB")
        return self


Lookup = Annotated[LookupFound | LookupAbsent | LookupIndeterminate | LookupResumable, Field(discriminator="kind")]


class ToolSpec(_Record):
    """The declaration every tool needs, from any source, or dispatch denies it (design §5
    L387–401; spec 01 §4.1). Classification is declared in reviewed code (§8.3 L843). It holds a
    model class and callables, so it is a live object like `RunDeps`: it is never stored or
    serialized. What is stored about a tool is its name and version, on operations and approvals.

    `version` is bound into approvals, and a change supersedes pending ones. `scopes` are the
    principal scopes required. `resolve_resource` gives a write's resource key, `system:kind:id` or
    the coarse `system` (§8.3); `resolve_preconditions` optionally reads the destination state
    the approval must bind, defaulting to an empty mapping (03.02; spec 03 §4.4); `describe` the reviewer-facing text; `domain_key` an optional
    cross-run business dedupe key; `lookup_outcome` the outcome lookup a `WRITE_RECONCILABLE` tool
    needs. `audit` says when a READ call's audit event is written. `timeout_s` bounds a call (30 s,
    design §5 L399); a result over `max_result_tokens` (10,000) is spilled to an artifact
    after commit. `cost` prices a paid tool. A `polling` tool is exempt from the no-progress guard
   , so only a strict bool turns it on. An `untrusted` tool's results carry outside content
    (a fetched page, a search result, another system's text): each request labels them as data, on
    the copy sent, never in the stored history (design §10.1 L996, layer 7). It is declared in
    reviewed code, as `polling` is, and only a strict bool turns it on. A `contained` WRITE_RECONCILABLE tool's effects stay in the
    platform's own records (a trial run, a test world, a receipt) and reach no client system and no outside party: when its body
    raised and its outcome lookup could not tell, the call is a failed result the model reads, not an uncertain write that stops
    the run. Declared in reviewed code, and only a strict bool turns it on. A `reply` tool's success result is
    finished text for the person (a mapping whose `result` is a string; a failure is a mapping with `error`): the model may
    write `[[result:<name>]]` in its reply and the run's end puts that text there (`kernel/events/result_insert.py`).
    Only a strict bool turns it on."""

    name: _Name
    version: _Name
    input_model: type[BaseModel]
    effect: EffectClass
    scopes: _SortedSet[str]
    approval: ApprovalRule
    # `ToolContext` (design §5 L394, L397; §12.2 L1238) is the SDK-free Protocol that 01.05 defines in
    # the ports section below; `ToolSpec.model_rebuild()` follows it (review 01.03 M-4).
    resolve_resource: Callable[[BaseModel, ToolContext], str] | None = None
    # Optional declared destination state read at preparation (03.02; spec 03 section 4.4).
    # Absence means no preconditions. Dispatch snapshots its JSON mapping and runs the synchronous
    # callback off the event loop; arbitrary argument names never imply a precondition.
    resolve_preconditions: Callable[[BaseModel, ToolContext], Mapping[str, Any]] | None = None
    describe: Callable[[BaseModel], str] | None = None
    # 03.24: tenant-bound reviewer text over the SAME captured preconditions.
    # An explicit contextual hook takes precedence; legacy describe is unchanged.
    describe_context: Callable[[BaseModel, Mapping[str, Any], ToolContext], str] | None = None
    domain_key: Callable[[BaseModel], str] | None = None
    lookup_outcome: Callable[[str, ToolContext], Awaitable[Lookup]] | None = None
    # / spec 03 section 4.2: declared retention, never an invented default.
    # Composition requires it for WRITE_IDEMPOTENT; admission time anchors it.
    idempotency_window_s: float | None = Field(default=None, gt=0, allow_inf_nan=False, strict=True)
    audit: AuditMode = AuditMode.BATCHED
    timeout_s: float = Field(default=30.0, gt=0, allow_inf_nan=False, strict=True)
    max_result_tokens: int = Field(default=10_000, ge=1, strict=True)
    cost: ToolCost | None = None
    polling: bool = Field(default=False, strict=True)
    untrusted: bool = Field(default=False, strict=True)
    contained: bool = Field(default=False, strict=True)
    reply: bool = Field(default=False, strict=True)


class ReviewerRule(_Record):
    """Who may decide an approval: `count` reviewers holding one of `roles` (design §7.4 L682,
    "role, separation of duties"). No role, or fewer than one reviewer, names nobody, and an
    approval no one may decide would only wait for its expiry, so both are refused. `count` is a
    strict int. `not_requester` keeps the requester from deciding their own call (§12.2 L1201); it
    is off by default, since 's build approval is the requester's own confirmation. Spec 03's
    `policy.decide` enforces it."""

    # 03.03 adds subject_id for . A subject binding is exclusive with roles,
    # names exactly the initiating person in the approval's client/tenant, and is
    # enforced by decide (03.04); it never maps scopes to roles.
    roles: _SortedSet[_Name]
    count: int = Field(ge=1, strict=True)
    not_requester: bool = Field(default=False, strict=True)
    subject_id: _Name | None = None

    @model_validator(mode="after")
    def _one_reviewer_binding(self) -> ReviewerRule:
        # 03.03 / exact initiating-person review is distinct from role review.
        # Never interpret these as OR alternatives: that would widen role restrictions.
        if self.subject_id is None:
            if not self.roles:
                raise ValueError("role reviewers require at least one role")
        elif self.roles or self.count != 1 or self.not_requester:
            raise ValueError("subject review requires no roles, count 1 and requester permitted")
        return self


class Allow(_Record):
    """Policy allows the call (design §7.3 step 3)."""

    kind: Literal["allow"] = "allow"


class Ask(_Record):
    """Policy asks `reviewers` first: dispatch records a pending approval and the run pauses (design
    §7.3 step 4). `reason` is shown to the reviewers."""

    kind: Literal["ask"] = "ask"
    reviewers: ReviewerRule
    reason: str


class Deny(_Record):
    """Policy denies the call; `reason` goes back to the model as the tool result (design §7.3)."""

    kind: Literal["deny"] = "deny"
    reason: str


Decision = Annotated[Allow | Ask | Deny, Field(discriminator="kind")]


class Approval(_Record):
    """An approval request and its decision, bound to one operation (design §5 L446–451, §7.4).
    `digest` and `tool_version` must still match at admission; `policy_revision` is the revision at
    request time; `expires_at` is never later than the run's deadline; `revision` is the optimistic
    concurrency token a decision names."""

    approval_id: _Name
    op_id: _Name
    digest: _Sha256Hex
    tool_version: _Name
    requested_by: _Name
    reviewers: ReviewerRule
    decided_by: _Name | None
    policy_revision: int = Field(ge=0, strict=True)
    expires_at: AwareDatetime
    revision: int = Field(ge=0, strict=True)
    status: ApprovalStatus


class ToolOutcome(_Record):
    """What a tool call did (design §5 L459–463, §7.3 steps 6–7). A timeout or an unexpected
    exception on a write is `uncertain`, never a failure. `receipt` is the destination's reference
    and normalized result, stored with the operation, so it holds JSON values only; `model_result`
    is what the model is shown; large output goes to `artifact_refs`."""

    kind: OutcomeKind
    receipt: _JsonObject | None
    model_result: Any
    artifact_refs: tuple[str, ...]
    usage: Cost | None

    @classmethod
    def success(
        cls,
        *,
        receipt: Mapping[str, Any] | None = None,
        model_result: Any,
        artifact_refs: tuple[str, ...] = (),
        usage: Cost | None = None,
    ) -> ToolOutcome:
        """The call did what it was asked (design §12.2 L1255, `ToolOutcome.success(receipt=...,
        model_result=...)`). A read has no destination reference, so its `receipt` is None."""
        return cls(
            kind=OutcomeKind.SUCCESS,
            receipt=receipt,
            model_result=model_result,
            artifact_refs=artifact_refs,
            usage=usage,
        )

    @classmethod
    def no_effect_failure(
        cls,
        *,
        receipt: Mapping[str, Any] | None = None,
        model_result: Any,
        artifact_refs: tuple[str, ...] = (),
        usage: Cost | None = None,
    ) -> ToolOutcome:
        """The destination proves no effect (spec 03 section 4.2; design 7.6).

        Like success, this convenience constructor uses the record's validation.
        It adds no retry, recovery or usage-settlement behavior.
        """
        return cls(kind=OutcomeKind.NO_EFFECT_FAILURE, receipt=receipt, model_result=model_result,
                   artifact_refs=artifact_refs, usage=usage)

    @classmethod
    def uncertain(
        cls,
        *,
        receipt: Mapping[str, Any] | None = None,
        model_result: Any,
        artifact_refs: tuple[str, ...] = (),
        usage: Cost | None = None,
    ) -> ToolOutcome:
        """The effect is unknown (spec 03 section 4.2; design 7.6/8.4)."""
        return cls(kind=OutcomeKind.UNCERTAIN, receipt=receipt, model_result=model_result,
                   artifact_refs=artifact_refs, usage=usage)


class ReadAudit(_Record):
    """The audit of one READ call, which has no operation row (spec 02 dispatch-policy.md §4, "Read
    audit"; design §7.3 step 7). Dispatch queues it in the run's deps, and runtime commits the
    queue in its step checkpoint (§7.1 L560). With `audit: before_call` dispatch commits it in a
    fenced transaction before the call (§7.3 L644), so `outcome` is `None` then. `artifact_ref`
    names the spilled result, when there is one (§7.3 step 8)."""

    run_id: _Name
    tool_call_id: _Name
    tool: _Name
    digest: _Sha256Hex
    outcome: OutcomeKind | None
    artifact_ref: str | None


class ToolDenial(_Record):
    """A call dispatch answered without running it, kept in the run's record: a policy denial the run counts (spec 02
    dispatch-policy §4, "Denial count" and `outbox_events`; design §7.6 L727-729; 02.73), or, with `counted=False`, a
    call of an EXECUTE tool this installation has no execution backend for (spec 03.22). Nothing refused the second one,
    so it moves no count and never ends the run. Dispatch queues each in the run's `RunTally`, and runtime's checkpoint
    emits it as `tool.denied` in the transaction that persists the step and the count. `reason` is the fixed sentence
    the model read as the call's result (a denial's is policy's `Deny.reason`): no rule, role or pattern. One class of
    denial is named for the account's own record: `kind="missing_scope"`, a call whose tool needs scopes the person's
    grant lacks, with those scopes by name in `missing_scopes` (the reason the model read names none). Dispatch's other
    answers (an approval stage 2 cannot ask for, a tool dispatch does not know, a call the run's stop skipped) are
    neither counted nor recorded here."""

    run_id: _Name
    tool_call_id: _Name
    tool: _Name
    reason: _Name
    # left out when unset, so every other denial's record and `tool.denied` payload is what it was
    kind: Literal["missing_scope"] | None = Field(default=None, exclude_if=lambda value: value is None)
    missing_scopes: tuple[_Name, ...] = Field(default=(), exclude_if=lambda value: not value)
    counted: bool = Field(default=True, strict=True, exclude_if=lambda value: value)


# ---------------------------------------------------------------------------------------------
# Runs, results and events, and the §8.1 row shapes (work item 01.04; spec 01 §4.1, rows "Runs and
# events" and "Row shapes"; design §5 L465–486, §7.1, §7.8 L749–769, §8.1 L775–798, §9.3). The DDL
# is spec 02's: a row shape here is the record the single writer builds and the repositories return.
# It holds the columns spec 02 state-events.md §4 (L43–58) and spec 03 §4.1 (L58) name for the
# record, so 02.10–02.12 and 03.01 need no contracts bump for a column. Keys, indexes, partial unique
# constraints and the CHECKs that span rows are the migration's; a CHECK a record can state about
# its own fields is repeated in its validator, with the spec line it mirrors. Every row carries
# `client_id`, `tenant_id` and `created_at` (design §8.1 L796; state-events.md L43).
# Pattern from hermes-agent@0a374d167 tui_gateway/contracts/registry.py:event, with changes: Hermes
# declares each event name once in a catalog and checks a payload against its model; here the names
# are one closed `EventType`, the payload is the redacted JSON object whose per-type schema 02.20
# registers, and the envelope carries `schema_version` and `seq` (a replay cursor).

# run's lifecycle in one row with a typed status and typed stop reasons; here the columns are §8.1's,
# the status and the reason are `RunStatus` and `LimitReason`, the counters are strict non-negative
# ints, and every row carries `client_id` and `tenant_id`.
# ---------------------------------------------------------------------------------------------


class EventType(_ClosedEnum):
    """The durable event types (spec 01 §4.1, "Runs and events"; design §7.8 L751–753 gives the
    categories: run and segment lifecycle, model-attempt admission and settlement, tool decisions,
    approvals and operation outcomes, limits; the names are the specs'). One closed set: a name
    outside it does not parse (Hermes `tui_gateway/contracts/registry.py:event`: no undeclared event
    name), and adding one is a MINOR bump, removing one a MAJOR bump (spec 01 §4.2).

    The names are state-events.md L68, "Stage-2 event types" (the runtime's `run.admitted` ...
    `segment.ended`, and part 2's own `attempt.admitted` ... `artifact.stored`), and the four of spec
    03 §4.1 L63 that its first items emit (`approval.requested`, `approval.decided`,
    `operation.admitted`, `operation.outcome`). Spec 03 also names `operation.attempt`, `.rejected`,
    `.resolved` and `.late_receipt`, which 03.x adds as MINOR; part 2's read audits are `tool.audited`,
    which 02.71 names (state-events.md L68: "02.71 names the type, a MINOR bump"), for the audits
    runtime commits at its checkpoint and 02.73's before-call audit alike. 01.04's `run.status_changed` and `tool.decided` are gone: no text
    uses them (the run's lifecycle events carry its status, and a tool decision is `tool.denied`,
    `approval.*` or `operation.admitted`). 02.20 registers each payload schema."""

    # runtime (state-events.md L68)
    RUN_ADMITTED = "run.admitted"
    RUN_CLAIMED = "run.claimed"
    RUN_INTERRUPTED = "run.interrupted"
    RUN_RESUME_REQUESTED = "run.resume_requested"
    RUN_CANCEL_REQUESTED = "run.cancel_requested"
    RUN_COMPLETED = "run.completed"
    RUN_FAILED = "run.failed"
    RUN_LIMIT_REACHED = "run.limit_reached"
    RUN_CANCELLED = "run.cancelled"
    SEGMENT_STARTED = "segment.started"
    SEGMENT_ENDED = "segment.ended"
    # part 2: gateway, budget, dispatch (state-events.md L68)
    ATTEMPT_ADMITTED = "attempt.admitted"
    ATTEMPT_SETTLED = "attempt.settled"
    BUDGET_OVERRUN = "budget.overrun"
    LIMIT_REACHED = "limit.reached"
    PROGRESS_NOTICE = "progress.notice"
    TOOL_DENIED = "tool.denied"
    TOOL_AUDITED = "tool.audited"
    ARTIFACT_STORED = "artifact.stored"
    # spec 03 §4.1 L63
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_DECIDED = "approval.decided"
    OPERATION_ADMITTED = "operation.admitted"
    OPERATION_ATTEMPT = "operation.attempt"
    OPERATION_REJECTED = "operation.rejected"
    OPERATION_OUTCOME = "operation.outcome"
    # spec 04 v1, 04.31: dispatch owns the guarded citation writer.
    CITATION_EMITTED = "citation.emitted"
    SESSION_ENDED = "session.ended"  # 03.30 runtime tombstone for grants
    OPERATION_RESOLVED = "operation.resolved"  # 03.15, spec 03 section 4.1
    OPERATION_LATE_RECEIPT = "operation.late_receipt"  # 03.16, spec 03 section 4.1
    HOLD_RELEASED = "hold.released"  # design §9.3: an operator's decision, with its reason (H1-07); budget emits it
    # The gateway is done with a model attempt whose usage it never learned (a timeout, a cut): the hold stays at its bound
    # and no settlement follows from that request. Budget emits it, only on the gateway's own settle.
    ATTEMPT_UNSETTLED = "attempt.unsettled"


class OperationResolution(_ClosedEnum):
    """How an operator resolved an `unknown` operation: the `resolution` of
    `resolve_operation(op_id, resolution, evidence, actor)` (design §8.5 L879–882)."""

    APPLIED = "applied"
    NOT_APPLIED = "not_applied"
    COMPENSATED = "compensated"


class BudgetScopeKind(_ClosedEnum):
    """The budget scopes, in lock order: deployment, principal, root run, child run (design §9.1
    L909–921). Child runs are designed now and built later (§10.4)."""

    DEPLOYMENT = "deployment"
    PRINCIPAL = "principal"
    ROOT_RUN = "root_run"
    CHILD_RUN = "child_run"


class ReservationPurpose(_ClosedEnum):
    """What a reservation pays for, the `purpose` of `budget.admit(uow, attempt_id, scopes, bound,
    purpose)` (design §4.3 L316; gateway-budget.md L48: "`purpose` ∈ main, retry, fallback,
    output_retry, tool, lookup"). Design §8.1 L789 names the categories, "model call, paid tool,
    child", and spec 01 §4.1's "model|tool|child" repeats them: they are categories, not values. A
    model call is a `main` request, a `retry`, a `fallback` or an `output_retry`, because each retry
    or fallback is its own attempt (§7.2 step 6 L600); the step-limit summary (02.65) is the last
    allowed request, so it is `main`. A `tool` is a priced invocation, a `lookup` a reconciliation
    read that `budget.admit` exempts from the cancel and deadline fence (§8.4 L861; spec 03
    03.11), and a `child` a child run's allowance (§9.4 L956–960; spec 04)."""

    MAIN = "main"
    RETRY = "retry"
    FALLBACK = "fallback"
    OUTPUT_RETRY = "output_retry"
    TOOL = "tool"
    LOOKUP = "lookup"
    CHILD = "child"


class ReservationStatus(_ClosedEnum):
    """A reservation holds its bound until its usage is settled (state-events.md L54: `held` or
    `settled`; design §9.3 L949–954)."""

    HELD = "held"
    SETTLED = "settled"


# Any JSON value, read-only all the way down, built from the same pieces as `_JsonObject`: a run's
# output is `Any | None` in the design (§5 L473), and output types are data only (CLAUDE.md), so
# what a run stores and a host serves is a JSON value; `None` is no value.
_JsonValue = Annotated[
    JsonValue, BeforeValidator(_thaw), AfterValidator(_freeze), PlainSerializer(_thaw, return_type=Any)
]

# The name an artifact's bytes are stored under (a random name, never a content-hash name).
# It becomes a file name in the artifact store, so it starts with a letter or a digit and holds only
# letters, digits, `.`, `_` and `-`: no path separator, no `..` segment, no hidden file, no space.
_BlobName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")]


def _one_currency(*costs: Cost | None) -> None:
    """Money in one record has one currency (design §9.1 L919): the brake rule adds settled and held
    and compares the sum with the allowance (§9.2), which micro-dollars and micro-euros cannot do."""
    currencies = sorted({cost.currency for cost in costs if cost is not None})
    if len(currencies) > 1:
        raise ValueError(f"the amounts in one record share a currency, not {currencies}")


def _limit_reason_agrees(status: RunStatus, limit_reason: LimitReason | None) -> None:
    """A run has a limit reason exactly when it ended `limit_reached(reason)` (design §5 L474–475,
    §7.1 "Ending a segment"; state-events.md L49: a CHECK on `limit_reason`)."""
    if (status is RunStatus.LIMIT_REACHED) != (limit_reason is not None):
        raise ValueError("a run has a limit reason exactly when its status is limit_reached")


class RunRequest(_Record):
    """The arguments of `start(principal, session_id, input, request_key, supersede=False)` (spec 01
    §4.1; design §7.1). `(client_id, principal, request_key)` is the dedupe key, and `fingerprint`
    the sha256 of the start arguments (state-events.md L48; runtime-hosts.md L48): the same key with
    the same fingerprint is the same run, with another a conflict. `input` is the user's text, one
    message however it reads (I11). `client_id` is the principal's: a request filed under another
    client would dedupe into, and start a run for, the wrong one. `supersede` is a strict bool:
    a loose "yes" would cancel the session's active run. Mode is fixed at start (03.23),
    defaults to Work, and participates in the fingerprint."""

    client_id: _Name
    principal: Principal
    request_key: _Name
    fingerprint: _Sha256Hex
    session_id: _Name
    input: str = Field(min_length=1)
    supersede: bool = Field(default=False, strict=True)
    mode: Literal["work", "chat"] = "work"

    @model_validator(mode="after")
    def _client_is_the_principals(self) -> RunRequest:
        if self.client_id != self.principal.client_id:
            raise ValueError("a run request is filed under its principal's client")
        return self


class UsageSummary(_Record):
    """What a run has spent: `settled` is final, `held` is reserved and not yet settled (design §5
    L478, §9.3). Each is a `Cost`, in integer micro-units of one currency."""

    settled: Cost
    held: Cost

    @model_validator(mode="after")
    def _one_currency(self) -> UsageSummary:
        _one_currency(self.settled, self.held)
        return self


class RunResult(_Record):
    """What a run came to (design §5 L471–478; spec 01 §4.1). Every field is required. `output` is the
    run's output and `partial` what it produced when it did not complete (`limit_reached`, `failed`,
    `cancelled`: design §7.1); both are JSON values, and `None` is no value. `limit_reason` is set
    exactly when the status is `limit_reached`. `pending_approvals` holds approval ids and
    `unresolved_operations` operation ids (admitted or unknown writes). A run that has ended has no
    pending approval (every terminal transition supersedes them, §7.1), and only a `cancelled` one
    may list an unresolved operation: `completed`, `failed` and `limit_reached` never carry an
    admitted or unknown write (§7.1 "Stopping rule", §7.7; spec 01 §4.4, P1 and P2)."""

    run_id: _Name
    status: RunStatus
    output: _JsonValue
    partial: _JsonValue
    limit_reason: LimitReason | None
    verification_status: VerificationStatus
    pending_approvals: tuple[_Name, ...]
    unresolved_operations: tuple[_Name, ...]
    usage: UsageSummary

    @model_validator(mode="after")
    def _agrees_with_its_status(self) -> RunResult:
        _limit_reason_agrees(self.status, self.limit_reason)
        if self.status in TERMINAL_RUN_STATUSES:
            if self.pending_approvals:
                raise ValueError("a run that has ended has no pending approval")
            if self.unresolved_operations and self.status is not RunStatus.CANCELLED:
                raise ValueError("only a cancelled run ends with unresolved operations")
        return self


class FitOk(_Record):
    """The request fits the model's window (design §4.3 L317: `fit(request) -> ok | ContextLimit`)."""

    kind: Literal["ok"] = "ok"


class ContextLimit(_Record):
    """The request does not fit: it needs `needed` tokens and the window leaves `available` (design
    §4.3 L317). Stage 2 only checks and never drops messages (compose-context.md L42); the run ends
    `limit_reached(context)`."""

    kind: Literal["context_limit"] = "context_limit"
    needed: int = Field(ge=0, strict=True)
    available: int = Field(ge=0, strict=True)


FitResult = Annotated[FitOk | ContextLimit, Field(discriminator="kind")]


class Event(_Record):
    """The envelope of a durable event (design §5 L481–486; §7.8 L751–759; spec 01 §4.1). `seq` is
    allocated per run, in the control transaction, and a reader's cursor is "after seq N" with 0 the
    start (state-events.md L66–67), so it is a strict int from 1. `schema_version` is the envelope's
    own version (spec 01 §4.2): 1 now, and older versions stay readable. Every field is required,
    `None` included, so an emitter cannot forget a segment, operation or attempt id. `payload` is the
    event's redacted JSON object, read-only: events writes it redacted (02.20), and contracts holds
    no secret and no redaction logic. A run's children are linked by `root_run_id` and
    `parent_run_id`. The outbox row adds `tenant_id`, `created_at` and `exported_at` (state-events.md
    L43, L55)."""

    schema_version: int = Field(ge=1, strict=True)
    event_id: _Name
    seq: int = Field(ge=1, strict=True)
    ts: AwareDatetime
    type: EventType
    client_id: _Name
    session_id: _Name
    run_id: _Name
    segment_id: _Name | None
    root_run_id: _Name
    parent_run_id: _Name | None
    op_id: _Name | None
    attempt_id: _Name | None
    payload: _JsonObject


class EventDraft(_Record):
    """What `emit(uow, EventDraft)` takes (state-events.md L41): the caller's part of an `Event`.
    The caller says what happened: the `type`, the `run_id`, the `segment_id`, `op_id` and
    `attempt_id` it concerns (`None` when none applies, given explicitly like the envelope's), and
    the `payload`. Events assigns the rest when it flushes in the control transaction (02.20): `seq`
    (per run, under the sequence lock), `event_id`, `ts` and `schema_version`, and it reads the run's
    own `client_id`, `session_id`, `root_run_id` and `parent_run_id` from the run row in the same
    transaction. So an emitter cannot choose its place in the order or write another client's id, and
    an emitter that holds no session id (budget) needs none. A field a draft shares with `Event` has
    the same type, and an unknown field is refused, so a `seq` or a timestamp cannot be passed in.
    Pattern from opencode@aec0b9a packages/core/src/event.ts:commitDurableEvent, with changes: there
    the caller gives the event's data and the committer reads the sequence row in its transaction and
    assigns `seq`; here the draft is a record, and the identity columns come from the run row."""

    type: EventType
    run_id: _Name
    segment_id: _Name | None
    op_id: _Name | None
    attempt_id: _Name | None
    payload: _JsonObject


class _Row(_Record):
    """A stored row: `client_id` and `tenant_id` on every row (design §8.1 L796; repositories take a
    scope derived from the `Principal`), and `created_at` (state-events.md L43)."""

    client_id: _Name
    tenant_id: _Name
    created_at: AwareDatetime


class Run(_Row):
    """The `runs` row (runtime is its writer; design §8.1 L780 and state-events.md L49).

    Design §8.1: `run_id`, `session_id`, `root_run_id`, `parent_run_id`, `status`, `spec_hash`,
    `core_release`, `deadline`, `active_time_s`, `cancel_requested` (the cancel flag), `generation`,
    the lease (`lease_owner`, `lease_expires_at`) and `revision`. State-events.md adds `principal`,
    `scope`, `policy_revision`, `input`, `result`, `active_since` (when the current segment began
    counting active time), `resume_requested` and `policy_denials` (dispatch's count, persisted at the
    checkpoint), and a CHECK on `limit_reason`. Spec 03 adds `mode` (03.01):
    `work` or `chat`, written once at `start` (03.23). The column defaults to `work` (every
    stage-2 run is `work`, state-events.md L146); the record shares that default so stage-2 payloads remain
    valid. Current repository and runtime reads select the complete row, preserving a stored `chat` mode.

    `principal` is the principal at start; current authority is read through the host's port at use
    (spec 03 §4.3). `result` is what the run stored when it ended: its output, or its partial output
    if it did not complete (02.33 reads `RunResult.output` and `.partial` from it); `RunResult`
    itself is not stored, since its approvals, operations and usage change after the run ends. The row
    belongs to its principal's client and tenant; `deadline` is the scope's, one instant (the
    scanner sweeps the column and admission reads the scope); `limit_reason` is set exactly when the
    status is `limit_reached`. `stop_reason` is the stop runtime's frontier set while the run was `running`
    (a refused tool-call count or the no-progress stop; 02.35b), written in the frontier's unit so a
    resumed run keeps it, and kept after the end as evidence; it is not tied to the status (the row's CHECK
    holds the frontier's reasons). Counters and revisions are strict ints, flags strict bools."""

    run_id: _Name
    session_id: _Name
    root_run_id: _Name
    parent_run_id: _Name | None
    status: RunStatus
    limit_reason: LimitReason | None
    stop_reason: LimitReason | None
    spec_hash: _Name
    core_release: _Name
    principal: Principal
    scope: RunScope
    deadline: AwareDatetime
    policy_revision: int = Field(ge=0, strict=True)
    input: str = Field(min_length=1)
    result: _JsonValue
    active_time_s: float = Field(ge=0, allow_inf_nan=False, strict=True)
    active_since: AwareDatetime | None
    cancel_requested: bool = Field(strict=True)
    generation: int = Field(ge=0, strict=True)
    lease_owner: _Name | None
    lease_expires_at: AwareDatetime | None
    revision: int = Field(ge=0, strict=True)
    resume_requested: bool = Field(strict=True)
    policy_denials: int = Field(ge=0, strict=True)
    mode: Literal["work", "chat"] = "work"
    # The originating contract release, independent of installed package/SDK
    # labels. Legacy rows remain unknown; a reader must not infer this value.
    contracts_version: str | None = None

    @model_validator(mode="after")
    def _agrees_with_its_principal_scope_and_status(self) -> Run:
        if (self.client_id, self.tenant_id) != (self.principal.client_id, self.principal.tenant_id):
            raise ValueError("a run belongs to its principal's client and tenant")
        if self.deadline != self.scope.deadline:
            raise ValueError("a run has one deadline: the column is its scope's")
        _limit_reason_agrees(self.status, self.limit_reason)
        return self


class RunFence(_Record):
    """The predicate every fenced write takes (runtime-hosts.md L45, "part 2's admissions included"):
    the run and the `generation` the writer holds, the fencing token of I9 (design §8.2: every
    transition is a conditional write on `generation`; §7.3 step 5 check 1: the admission
    transaction's fence). A write whose generation no longer matches the run's raises
    `StaleGeneration`. `generation` is a strict int from 0, the type of `Run.generation` and
    `RunSegment.generation`, so a fence built from a run row is always valid. The class is data only:
    the conditional write itself is runtime's and the repositories'.
    Pattern from hermes-agent@0a374d167 gateway/hosted_room_driver.py:TaskAttempt ("the exact
    running generation authorized to settle one task") and `_run_fence`, with changes: Hermes binds a
    gateway id, a process generation and a lease generation in a SQLite statement; here the run's one
    `generation` is the token, because the claim bumps it (design §7.1 "Claim"). reference
    (prior baseline) has no run lease or generation."""

    run_id: _Name
    generation: int = Field(ge=0, strict=True)


class RunSegment(_Row):
    """The `run_segments` row: one SDK execution (design §7.1 "Claim", §8.1 L781; state-events.md L50:
    PK `segment_id`, UNIQUE `(run_id, generation)`). `sdk_run_id` is the SDK's own run id, which may
    follow the claim; `ended_at` and `end_reason` are unset while the segment is open."""

    segment_id: _Name
    run_id: _Name
    generation: int = Field(ge=0, strict=True)
    sdk_run_id: _Name | None
    worker: _Name
    started_at: AwareDatetime
    ended_at: AwareDatetime | None
    end_reason: _Name | None


class MessageRow(_Row):
    """The `messages` row: one SDK message, insert-only (design §8.1 L782; state-events.md L51–52;
    spec 01 §4.1). `payload` is the message as `ModelMessagesTypeAdapter` dumps it to JSON, read-only;
    `sdk_version` is the PydanticAI version that wrote it, because the SDK's messages carry none
    (App. A); `tool_call_ids` is the index of the tool calls it holds, for the frontier and id
    normalization (state-events.md L52 keeps one `message_tool_calls` row per id, with the tool name,
    which the writer reads from `payload`). `(run_id, idx)` is the key.

    To reload a row, dump it and give the SDK's adapter a one-message list:
    `ModelMessagesTypeAdapter.validate_json(json.dumps([row.model_dump()["payload"]]).encode())`.
    `row.payload` is a read-only mapping, which `json.dumps` cannot read (it raises `TypeError`);
    `row.model_dump()["payload"]` is plain JSON, as is `model_dump(mode="json")`. The adapter has no
    format version, so read a row with the SDK version in `sdk_version` or one the goldens have
    round-tripped (spec 01 §4.2; `tests/contracts/test_message_goldens.py`)."""

    run_id: _Name
    idx: int = Field(ge=0, strict=True)
    session_id: _Name
    segment_id: _Name
    payload: _JsonObject
    sdk_version: _Name
    tool_call_ids: tuple[_Name, ...]


# The effect classes that are writes and so declare a resource key (design §7.3 L636 "Write tools
# (`WRITE_*`, `EXECUTE`)"; §8.3), and the statuses before admission, when an operation has no
# idempotency key, generation or admission time yet (design §5 L453–457).
_KEYED_EFFECTS = frozenset(
    {EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE, EffectClass.WRITE_UNSAFE, EffectClass.EXECUTE}
)
_BEFORE_ADMISSION = frozenset({OperationStatus.AWAITING_APPROVAL, OperationStatus.REJECTED})


class Operation(_Row):
    """The `operations` row: a write, or a read that needed approval (dispatch is its writer; design
    §8.1 L786, §5 L453–458; spec 03 §4.1 L58, spec 01 §4.1). It holds the prepared action's fields
    (`PreparedAction`, 01.03; `call_key` is `run_id` and `tool_call_id`), and then the
    `idempotency_key` (written at admission, so unset before it), `status`, the `approval_id` or the
    session `grant_id`, the admission `generation`, the `receipt` and `result_ref` (an
    artifact for a spilled result), a `reason` (a denial, an expiry), and the operator's
    `resolution`, `evidence` and `resolved_by`. The timestamps are `admitted_at`, `completed_at`
    (the outcome committed) and `resolved_at`: spec 03 says "timestamps" without naming them.

    A `resolved` operation carries its resolution, evidence and actor (design §5 L456), and no other
    carries a resolution or a resolver. `evidence` may also be set on a final operation: a late
    receipt is kept as evidence (design §8.6, spec 03 03.16), so it is a JSON value, not text only.

    Three more rules, each a statement about the row's own fields. (1) A write has a resource key:
    spec 03 §4.1 L58 has "CHECK that a write's key is not empty", and design §8.3 "every write
    declares a resource key"; the writes are `WRITE_*` and `EXECUTE` (design §7.3 L636), and a read or
    an `unknown`-class call, which no text gives a key, may have none. (2) It was authorized by an
    approval or by a session grant, never both: spec 03 L58 has "`approval_id` or `grant_id`" (
    neither is allowed, for a row still awaiting its approval or rejected). (3) From `admitted` on (every
    status but `awaiting_approval` and `rejected`, which are before admission) it holds the
    `idempotency_key`, the `generation` and the `admitted_at` time: design §7.3 L648–661 makes the
    operation `admitted` "with its idempotency key" after the fence has matched the generation. Only
    (1) is a literal CHECK in the spec 03 DDL; (2) and (3) are the design's and the column list's
    statements, which 03.01's DDL repeats (migration 0002: `ck_operations_write_key`,
    `ck_operations_one_authorization`, `ck_operations_admission`)."""

    op_id: _Name
    run_id: _Name
    tool_call_id: _Name
    tool: _Name
    tool_version: _Name
    effect: EffectClass
    args: _JsonObject
    resource_key: _Name | None
    preconditions: _JsonObject
    description: str
    digest: _Sha256Hex
    idempotency_key: _Name | None
    status: OperationStatus
    approval_id: _Name | None
    grant_id: _Name | None
    generation: int | None = Field(ge=0, strict=True)
    receipt: _JsonObject | None
    result_ref: _Name | None
    reason: str | None
    resolution: OperationResolution | None
    evidence: _JsonValue
    resolved_by: _Name | None
    admitted_at: AwareDatetime | None
    completed_at: AwareDatetime | None
    resolved_at: AwareDatetime | None

    @model_validator(mode="after")
    def _a_resolved_operation_carries_its_resolution(self) -> Operation:
        if self.status is OperationStatus.RESOLVED:
            if self.resolution is None or self.evidence is None or self.resolved_by is None:
                raise ValueError("a resolved operation carries its resolution, evidence and actor")
        elif self.resolution is not None or self.resolved_by is not None:
            raise ValueError("only a resolved operation has a resolution and a resolver")
        return self

    @model_validator(mode="after")
    def _a_write_has_a_key_one_authorization_and_an_admission(self) -> Operation:
        if self.effect in _KEYED_EFFECTS and self.resource_key is None:
            raise ValueError("a write operation has a resource key (spec 03 L58; design §8.3)")
        if self.approval_id is not None and self.grant_id is not None:
            raise ValueError("an operation has an approval or a session grant, not both (spec 03 L58)")
        if self.status not in _BEFORE_ADMISSION and (
            self.idempotency_key is None or self.generation is None or self.admitted_at is None
        ):
            raise ValueError(
                "an operation from admitted on has its idempotency key, generation and admission time (design §7.3)"
            )
        return self


class Artifact(_Row):
    """The `artifacts` row: metadata for one spilled result or file (dispatch is its writer; design
    §8.1 L787; state-events.md L58; spec 01 §4.1; as amended by ). The bytes live in the
    `ArtifactStore` under `name`, a random name, and the row records their `sha256` and `size`: the
    row commits after the bytes. `owner` is the subject who owns the data, and `run_id` and
    `tool_call_id` name the call that produced it (unset for an upload); `data_class` is the retention
    class, whose values design §16 leaves open. The columns stay flat. 02.12's insert takes the store's
    `BlobRef` (the ports section), whose `name`, `sha256` and `size` have these same types."""

    artifact_id: _Name
    name: _BlobName
    sha256: _Sha256Hex
    size: int = Field(ge=0, strict=True)
    media_type: _Name
    data_class: _Name
    owner: _Name
    run_id: _Name | None
    tool_call_id: _Name | None


class PolicyRevision(_Row):
    """An append-only `policy_revisions` row (policy is its writer; design §8.1
    L785; state-events.md L57; spec 03 §4.1 L61). It is append-only: `revision`, the sha256
    `content_hash` of `content`, the `author` and the time it takes effect. `content` is a JSON object
    whose shape policy owns (02.81, 03.09)."""

    revision: int = Field(ge=0, strict=True)
    content_hash: _Sha256Hex
    content: _JsonObject
    author: _Name
    effective_at: AwareDatetime


class SessionGrant(_Row):
    """The `session_grants` row: a person allowed one classified write tool for the rest of a session
    (policy is its writer; spec 03 §4.1 L60, §4.3 "Session grants"; spec 01 L59). It records the
    tool and its version, the policy revision it was given under, who gave it (`granted_by`) and the
    approval it was given on. It is live until it ends, and then it has its time and its reason, never
    one without the other. An operation it authorizes records its `grant_id` (`Operation.grant_id`).
    Pattern from hermes-agent@0a374d167 tools/approval.py:approve_session (L250-253: a session's approved
    keys) and clear_session (L286-307), with changes: a durable row per session and tool, ended (never
    deleted) with its reason, so the operation that used it can still name it."""

    grant_id: _Name
    session_id: _Name
    tool: _Name
    tool_version: _Name
    policy_revision: int = Field(ge=0, strict=True)
    granted_by: _Name
    approval_id: _Name
    ended_at: AwareDatetime | None
    end_reason: GrantEndReason | None

    @model_validator(mode="after")
    def _ends_with_a_time_and_a_reason(self) -> SessionGrant:
        if (self.ended_at is None) != (self.end_reason is None):
            raise ValueError("a session grant ends with its time and its reason, and a live one has neither")
        return self


class BudgetScopeKey(_Record):
    """The key of a `budget_scopes` row: its kind, key (the deployment, the subject or the run) and
    period (state-events.md L53: PK `(client_id, kind, key, period)`). A reservation records the keys
    it was admitted against, so settlement updates exactly those rows (L54)."""

    kind: BudgetScopeKind
    key: _Name
    period: _Name


class BudgetScope(_Row):
    """The `budget_scopes` row: allowance, counters, settled and held for one scope and period (budget
    is its writer; design §8.1 L788, §9.1 L909–921; state-events.md L53). Money is a `Cost` in integer
    micro-units of one currency. A root-run row also limits and counts model requests and tool calls
    (`max_*` and the counters, all integers) and keeps the last 20 call and result fingerprint pairs
    (`recent_fingerprints`, the budget's no-progress guard, 02.62; 20 = a period-4 cycle to its
    5th lap); a deployment or principal row holds money only, with `None` limits. Part 2 confirms these columns before 02.11 merges (state-events.md
    L141, §10 #2)."""

    kind: BudgetScopeKind
    key: _Name
    period: _Name
    allowance: Cost
    settled: Cost
    held: Cost
    max_model_requests: int | None = Field(ge=0, strict=True)
    max_tool_calls: int | None = Field(ge=0, strict=True)
    model_requests: int = Field(ge=0, strict=True)
    tool_calls: int = Field(ge=0, strict=True)
    recent_fingerprints: tuple[tuple[_Name, _Name], ...] = Field(default=(), max_length=20)

    @model_validator(mode="after")
    def _one_currency(self) -> BudgetScope:
        _one_currency(self.allowance, self.settled, self.held)
        return self


class Reservation(_Row):
    """The `reservations` row: one per chargeable attempt, and the attempt record itself (budget is
    its writer; design §8.1 L789, §9.3 L949–954; state-events.md L54; spec 01 §4.1). `attempt_id` is
    unique, `scopes` are the `budget_scopes` keys it was admitted against, `bound` is what admission
    held, `held` what is held now, and `actual` the usage once known. A reservation is `settled`
    exactly when it has an `actual`: unknown usage keeps its bound held until evidence arrives (§9.3),
    and an `actual` above the bound is recorded as it is. `role` and `model` say which model a model
    attempt used. `purpose` is `ReservationPurpose`.

    Three rules about the row itself. (1) `scopes` holds exactly one root-run key, and its `key` is
    the `root_run_id`: every attempt belongs to a run tree and is charged to the tree's root once
    (§9.1 L909–921; §9.3 "Rollup": a child's usage is one reservation counted at every ancestor scope,
    so a child's attempt adds its child-run key and keeps the root's; state-events.md L53: a root-run
    row's key is the run). (2) The keys are unique: a key twice would charge its scope twice (§9.3
    "never copied, so never charged twice"); the same scope in another period is another key. (3)
    `held <= bound`: admission holds the bound and a hold only falls, released with evidence (§9.3
    L949–954), and an overrun is an `actual` above the bound, never a hold above it."""

    attempt_id: _Name
    run_id: _Name
    root_run_id: _Name
    segment_id: _Name
    generation: int = Field(ge=0, strict=True)
    purpose: ReservationPurpose
    role: _Name | None
    model: _Name | None
    bound: Cost
    held: Cost
    actual: Cost | None
    scopes: tuple[BudgetScopeKey, ...] = Field(min_length=1)
    status: ReservationStatus

    @model_validator(mode="after")
    def _settled_exactly_when_it_has_an_actual(self) -> Reservation:
        _one_currency(self.bound, self.held, self.actual)
        if (self.status is ReservationStatus.SETTLED) != (self.actual is not None):
            raise ValueError("a reservation is settled exactly when it has an actual")
        if self.held.amount > self.bound.amount:
            raise ValueError("a reservation never holds more than its bound (design §9.3)")
        roots = [key for key in self.scopes if key.kind is BudgetScopeKind.ROOT_RUN]
        if len(roots) != 1 or roots[0].key != self.root_run_id:
            raise ValueError("a reservation is charged to exactly one root-run scope, its root run (design §9.3)")
        if len(set(self.scopes)) != len(self.scopes):
            raise ValueError("a reservation's scope keys are unique: one key twice would charge its scope twice")
        return self


class SpecSnapshot(_Row):
    """The `spec_snapshots` row: `spec_hash` → the validated spec, its composition report and the core
    release (compose is its writer; design §8.1 L791; state-events.md L47: PK `(client_id,
    spec_hash)`). `spec` is stored as the JSON object it is, not as `AgentSpec` (01.06): this record
    does not depend on it, and compose validates a spec before it stores one. `spec_hash` is a name:
    compose owns how it is computed."""

    spec_hash: _Name
    spec: _JsonObject
    report: _JsonObject
    core_release: _Name


# ---------------------------------------------------------------------------------------------
# Ports (work item 01.05; spec 01 §4.1 Port table, §4.3; design §3.3 L217, §4.3 L311–322, §5
# L488–498, §12.1–12.2). A port is a `typing.Protocol` plus the records its signatures need: the
# owner implements it and the caller depends on it, so no kernel component imports another's code
# and no SDK type reaches a signature (the design's Plan B stays open; T01.05 walks every annotation).
# A port that does I/O is `async def`; a pure in-memory one is sync. Each is `runtime_checkable`
# so bootstrap can assert it wired every port (T02.40). Where spec 02, 03 or 04 refines a row of spec
# 01's table, the later spec's shape is used (the differences are spec 01 errata). `StopSignal`
# (above) is the one port declared earlier, because `RunDeps` carries it.
# Pattern from hermes-agent@0a374d167 agent/secret_sources/base.py:SecretSource and ErrorKind, and
# tools/environments/base.py:BaseEnvironment, and
# (each is cited with its port below).
# ---------------------------------------------------------------------------------------------


class TenantScope(_Record):
    """Required retrieval scope, derived from the run's principal at call time
    (spec 04 v1, 04.30; design section 10.2, I4). No unscoped/default tenant."""

    client_id: str
    tenant_id: str


class Passage(_Record):
    """Untrusted retrieved data (spec 04 v1 Contracts, 04.30; design section 10.2).
    Adapters re-check the record's tenant even after a scoped index search."""

    id: str
    text: str
    source: str
    score: float = Field(ge=0, le=1, allow_inf_nan=False)
    tenant_id: str
    # 9.1.0: where the passage sits in its source, one line of document text ("Leave policy.pdf › Annual leave, page 4",
    # "Shipping · /help/returns", "Prices.csv · columns: sku, name"). None: the retriever does not know (a hosted index, a fake).
    address: str | None = None


@runtime_checkable
class Retriever(Protocol):
    """Client-owned retrieval, always scoped by both client and tenant (04.30).
    An index filter is not authority: search returns only the scope's records;
    fetch returns None for an absent or foreign id. Embedding models, if needed,
    are governed handles from BuildContext.models("embedding")."""

    async def search(self, query: str, *, scope: TenantScope, top_k: int) -> list[Passage]: ...

    async def fetch(self, passage_id: str, *, scope: TenantScope) -> Passage | None: ...


@runtime_checkable
class ToolContext(Protocol):
    """What a tool's `resolve_resource`, `lookup_outcome` and body receive besides their arguments
    (design §5 L394, L397; §12.2 L1238–1255). The one member the design uses is `deps`: compose's
    typed deps (02.90) and the connector kit's clients (03.14; design §7.1 L558), so the client's
    tool reaches its own client library and nothing of the SDK (`ctx.deps.acme.find_work_orders`).
    `deps` is `Any`: its type is the client's, which contracts cannot name. Review 01.03 M-4."""

    deps: Any


@runtime_checkable
class CancellationToolContext(ToolContext, Protocol):
    """Optional read-only cooperative cancellation for admitted tools (03.13/7.7).

    A true value requests stopping; it is not evidence that an effect did not
    happen. Return the actual ToolOutcome. Threads may ignore the request and
    finish later; dispatch retains their outcome independently of the run waiter.
    """

    def cancellation_requested(self) -> bool: ...


@runtime_checkable
class CitationToolContext(ToolContext, Protocol):
    """Optional citation-capable subprotocol (04.31); base ToolContext stays compatible.
    Only bounded source attribution is accepted. Dispatch supplies the call/run/
    generation and commits through its fenced outbox writer before returning.
    Use outside the active guarded body is refused, including retained contexts."""

    async def cite(self, source_id: str, source: str) -> None: ...


# `ToolSpec` (above) names `ToolContext`, which did not exist when its class body ran.
ToolSpec.model_rebuild()


class SpecRef(_Record):
    """Which spec to assemble: a client's agent by name and version, pinned to the validated
    content's hash (spec 01 L48; design §5 L488; compose-context.md L14). `spec_hash` is a name:
    compose owns how it is computed (see `SpecSnapshot`)."""

    client_id: _Name
    name: _Name
    version: _Name
    spec_hash: _Name


class AssembledAgent(_Record):
    """What compose hands runtime: a runnable agent and what runtime must know about it (spec 01
    L48; design §5 L488). `ceiling` is the most the agent's scope may ever be; runtime narrows it per
    run (I4). `engine` is the SDK agent, opaque (`object`): contracts never name it, so Plan B (a
    thin loop on the same gateway and dispatch) keeps the port as it is (§3.3 L217). It is a live
    object like `RunDeps`: it is never stored or serialized, so a dump and a repr leave it out."""

    spec_hash: _Name
    profile: Profile
    ceiling: RunScope
    sdk_version: _Name
    engine: object = Field(exclude=True, repr=False)
    # The spec asks for the answer signal, so runtime keeps a well-formed final line as the answer's signal.
    answer_signals: bool = False
    # The agent's tools marked `reply`, whose text result the run's end may place where the model wrote its marker.
    reply_tools: tuple[_Name, ...] = ()
    # The ids of the spec's conversation tags; runtime keeps a signal's topic only when it is one of them.
    conversation_tags: tuple[_Name, ...] = ()
    # The spec's typed answer (`AgentSpec.output`); runtime validates the stored answer once more after redaction.
    output: OutputSpec | None = None


@runtime_checkable
class AgentAssembler(Protocol):
    """compose → runtime: `assemble(spec_ref) -> AssembledAgent` (design §4.3 L311; compose-context.md
    L14, L39). `async`: assembling loads and checks the spec's skill hashes at every assemble (04.20)
    and reads the snapshot `register` wrote (02.90), which is file and database I/O. Raises
    `SpecRejected` when the spec no longer validates. Runtime receives built agents here, so it
    never imports compose."""

    async def assemble(self, spec_ref: SpecRef) -> AssembledAgent: ...


class Scope(_Record):
    """The tenancy of a unit of work (state-events.md L38): every repository takes one, so tenant B
    cannot read tenant A (design §8.1 L797). It comes from the `Principal`. `tenant_id` is required,
    and `None` means a system scope, for the scanner and the relay only (`Scope.system`): a caller
    cannot reach it by leaving the tenant out. Not `RunScope`, which is what a run may do."""

    client_id: _Name
    tenant_id: _Name | None

    @classmethod
    def system(cls, client_id: str) -> Scope:
        """The scope of a job that works across a client's tenants (the L2 scanner, the outbox relay)."""
        return cls(client_id=client_id, tenant_id=None)


# A commit hook: `before_commit` hooks run inside the transaction (the outbox flush), `after_commit`
# hooks after it (publish a delta, spill an artifact; design §10.1 L1003).
_CommitHook = Callable[[], Awaitable[None]]


@runtime_checkable
class UnitOfWork(Protocol):
    """One database transaction for one scope (design §4.3 L318; state-events.md L38; one
    session per unit of work, never shared between parallel tool calls). `async with
    unit_of_work(scope) as uow:` commits on a clean exit and rolls back and re-raises on an error.
    `before_commit(fn)` hooks run inside the transaction, in registration order, and an error from
    one rolls it back; `after_commit(fn)` hooks run once the commit is durable, and an error from one
    never undoes it. Raises `StateUnavailable` when the store is unavailable (I12), with
    `commit_unknown=True` when the connection drops during COMMIT, because the transaction may have
    landed (state-events.md L64). The typed repositories
    are `state`'s own attributes on its implementation: this is the part a port's signature needs.
    """

    scope: Scope

    def before_commit(self, fn: _CommitHook) -> None: ...

    def after_commit(self, fn: _CommitHook) -> None: ...

    async def __aenter__(self) -> UnitOfWork: ...

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> bool | None: ...


@runtime_checkable
class UnitOfWorkFactory(Protocol):
    """`unit_of_work(scope) -> UnitOfWork` (state-events.md L38): the call is sync and cheap, and the
    session opens on `__aenter__`. state offers it; components that open a unit of work (runtime,
    dispatch, budget, events) take it by injection."""

    def __call__(self, scope: Scope) -> UnitOfWork: ...


@runtime_checkable
class PendingRejector(Protocol):
    """dispatch → runtime: in the caller's transaction, supersede the run's pending approvals and
    reject their operations (spec 03 §4.2 L72; runtime-hosts.md L46: "a no-op until spec 03"). It
    writes through `uow`, so the cancel or terminal transition and the rejection commit together
    (design §7.1 L578, L742). `async`: it reads and writes rows."""

    async def reject_pending(self, uow: UnitOfWork, run_id: str) -> None: ...


@runtime_checkable
class OperationReconciler(Protocol):
    """dispatch → runtime, hosts: recovery's and the operator's hands on writes of uncertain outcome
    (spec 03 §4.2 L72, 03.15–03.16; design §8.4–8.5). Both are `async`: they read rows, look up
    outcomes at the destination and write attempts.

    `reconcile_admitted(run_id)` applies the failure matrix to each admitted write and closes
    admitted reads as `failed`; it is idempotent by `op_id` and `attempt_id`. It returns the ids of
    the operations still `unknown` afterwards: runtime ends the segment `needs_reconciliation` when
    any remain, else `interrupted` (03.17).

    `resolve_operation(op_id, resolution, evidence, actor)` is the operator's record that an
    `unknown` write was applied, not applied or compensated (design §8.5 L879–882). `actor` is the
    authenticated `Principal`: policy re-reads its current authority from the host (B2) and refuses
    unless it holds the operator scope; `Operation.resolved_by` stores its `subject_id`. It returns
    the updated row."""

    async def reconcile_admitted(self, run_id: str) -> tuple[str, ...]: ...

    async def resolve_operation(
        self, op_id: str, resolution: OperationResolution, evidence: JsonValue, actor: Principal
    ) -> Operation: ...


class FitRequest(_Record):
    """What `ContextFitter.fit` is asked: the model's window, the conservative count of the request's
    input tokens and the role's output limit, all counted by the gateway before admission (02.53;
    Hermes `agent/model_metadata.py:estimate_request_tokens_rough`). Counts, not messages, so `fit`
    stays pure and no SDK message type crosses the port."""

    window: int = Field(ge=1, strict=True)
    input_tokens: int = Field(ge=0, strict=True)
    output_limit: int = Field(ge=0, strict=True)


@runtime_checkable
class ContextFitter(Protocol):
    """context → gateway: `fit(request) -> ok | ContextLimit` (design §4.3 L317; compose-context.md
    L42). Pure, so sync. Stage 2 only checks and never drops messages: the request needs `input_tokens
    + output_limit` and the window leaves `window`, and the run ends `limit_reached(context)` (I13)."""

    def fit(self, request: FitRequest) -> FitResult: ...


class BlobRef(_Record):
    """Where an artifact's bytes are and what they must hash to (state-events.md L40; 02.12):
    a random `name` (never a content-hash name), the `sha256` and the `size`. The `artifacts` row
    insert takes one, so the bytes always precede the row. The field types are `Artifact`'s."""

    name: _BlobName
    sha256: _Sha256Hex
    size: int = Field(ge=0, strict=True)


@runtime_checkable
class ArtifactStore(Protocol):
    """state → all: the bytes of spilled results and files (design §10.1 L1003; state-events.md L40;
    02.12). All `async`: filesystem I/O.

    `put(scope, data, media_type)` writes to a temp file, fsyncs and renames it to a random name, then
    returns the `BlobRef`; the caller commits the row after. `open(ref)` returns the bytes and raises
    `ArtifactMissing` when the file is gone or its hash no longer matches `ref.sha256`: a repairable
    error, not a crash. `collect_unreferenced(older_than)` removes bytes no row names that are older
    than `older_than` (the grace period, computed by the caller) and returns how many it removed.
    Pattern from hermes-agent@0a374d167 utils.py:atomic_write_bytes, with changes: a random name,
    then the row."""

    async def put(self, scope: Scope, data: bytes, media_type: str) -> BlobRef: ...

    async def open(self, ref: BlobRef) -> bytes: ...

    async def collect_unreferenced(self, older_than: AwareDatetime) -> int: ...


@runtime_checkable
class Exporter(Protocol):
    """events' relay → an exporter (a structured log, later OTel or a webhook): `export(batch)` (state-events.md
    L41; design §7.8 L753: "Exporters read the outbox asynchronously. A failing exporter never changes an outcome
    (I12)"). `async`: a log sink or the network. The relay (work item 02.23) hands it the committed events it has
    not delivered, redacted by the outbox, in `seq` order per run, at most one batch at a time.

    A return means the whole batch is delivered. A raise, or no answer within the relay's timeout, means "not
    delivered": the relay marks nothing and later sends the same events again, so delivery is at least once and
    an exporter that needs exactly once dedupes on `Event.event_id`. An exporter never decides anything, and
    nothing in the kernel waits for it (a control transaction never does).
    Pattern from hermes-agent@0a374d167 agent/monitoring/emitter.py:MonitoringEmitter._dispatch (L91-97: a
    subscriber is called with a batch of events and a failure is isolated), with changes: a failure is the
    relay's to retry, not the exporter's to swallow, because here the outbox keeps the events."""

    async def export(self, batch: Sequence[Event]) -> None: ...


class SecretRef(_Record):
    """A reference to a secret, the `{secret: name}` entry of `deploy/<env>.yaml` (spec 01 L55; design
    §12.1 L1123, §12.2 L1212–1223): the name, never a value. An `AgentSpec` has no field for either."""

    secret: _Name


class SecretErrorKind(_ClosedEnum):
    """Why a secret could not be resolved. Hermes `agent/secret_sources/base.py:ErrorKind` without
    `binary_missing` (a helper-CLI failure). A failed refresh of an expiring credential is
    `auth_expired` or `auth_failed`: it fails the call as an auth error, with no hidden retry."""

    NOT_CONFIGURED = "not_configured"  # the backend is not set up, or the reference is unmapped
    REF_INVALID = "ref_invalid"  # the reference failed validation
    AUTH_FAILED = "auth_failed"  # the backend rejected our credentials
    AUTH_EXPIRED = "auth_expired"  # they were valid and no longer are
    NETWORK = "network"  # transport failure
    EMPTY_VALUE = "empty_value"  # the backend returned nothing for the reference
    TIMEOUT = "timeout"  # the fetch ran out of time
    INTERNAL = "internal"  # anything else


_REDACTED = "**********"


class Secret:
    """A resolved secret value. It never prints, serializes or enters an event (spec 01 L55; design
    §12.1 L1123): `repr`, `str` and `format` show `**********`; JSON and a record's JSON fields refuse
    it, pickle refuses it (so no cache, queue or checkpoint stores it), and it has no `__dict__`. The
    value comes out only through `reveal()`, at the call that uses it. It is immutable, so `copy` and
    `deepcopy` share it. Empty and blank values are refused: a failed lookup must not pass for a
    credential (Hermes `ErrorKind.EMPTY_VALUE`).

    Not `pydantic.SecretStr`: that masks `repr` too, but it pickles, dumps as `**********` into JSON
    (a secret in an event payload would pass instead of being refused) and compares by value. Hermes
    has no such type: its `FetchResult` holds plain strings."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError(f"a secret is a string, not {type(value).__name__}")
        if not value.strip():
            raise ValueError("a secret is a non-blank string")
        object.__setattr__(self, "_value", value)

    def reveal(self) -> str:
        return self._value

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("a Secret is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("a Secret is immutable")

    def __repr__(self) -> str:
        return f"Secret({_REDACTED!r})"

    def __str__(self) -> str:
        return _REDACTED

    def __format__(self, format_spec: str) -> str:
        return format(_REDACTED, format_spec)

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("a Secret cannot be pickled")

    def __copy__(self) -> Secret:
        return self

    def __deepcopy__(self, memo: Any) -> Secret:
        return self


@runtime_checkable
class SecretResolver(Protocol):
    """adapters/secrets → hosts, gateway, capabilities: `resolve(ref) -> Secret` (spec 01 L55;
    runtime-hosts.md 02.49). `async`: a vault, a file or a cloud call. Callers resolve at use, not
    once at boot (the DSN is the exception; an adapter may cache briefly), so a rotated secret needs
    no restart. An expiring credential (OAuth) is refreshed inside its adapter, never by the kernel.
    Raises `SecretUnavailable` with a `SecretErrorKind`; the error carries the reference's name and
    never a value.
    Pattern from hermes-agent@0a374d167 agent/secret_sources/base.py:SecretSource, with changes:
    Hermes's `fetch(cfg, home_path)` returns a `FetchResult` of plain strings, once at startup and
    synchronously; here one async call resolves one reference at use and returns a `Secret`."""

    async def resolve(self, ref: SecretRef) -> Secret: ...


class ToolBinding(_Record):
    """A capability's tool: the callable and its `ToolSpec` (spec 04 README "Contracts"). Every tool
    from any source has a spec, or dispatch denies it (design §5 L387). `fn` is the reviewed tool body,
    for a write tool `async def f(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome` (design
    §12.2 L1253)."""

    spec: ToolSpec
    fn: Callable[..., Any]
    # 03.14: opaque offline fixture declarations; testing verifies their binding
    # against compose's actual callback. They grant no runtime authority.
    fixtures: tuple[object, ...] = ()


class ToolsetBinding(_Record):
    """A toolset a capability brings, for example MCP, with the `ToolSpec`s of the tools it may
    expose (spec 04 README "Contracts"). `toolset` is the SDK toolset, opaque (`object`): compose
    wraps it in dispatch's guard and filters it to `specs`."""

    toolset: object
    specs: tuple[ToolSpec, ...]


class Instruction(_Record):
    """One instruction a capability contributes, tagged with the context layer (1 to 8) it belongs to
    (design §10.1; compose-context.md 02.95–02.99)."""

    layer: int = Field(ge=1, le=8, strict=True)
    text: str = Field(min_length=1)


@runtime_checkable
class VerificationReader(Protocol):
    """04.90 / P04-8: read authoritative verification for an owned run.

    Only the trusted host implementation may be retained by compose. The
    principal and run identifier scope a read; they never authorize a write.
    Missing, stale or unverifiable evidence cannot return PASSED.
    """

    async def status(self, run_id: str, principal: Principal) -> VerificationStatus: ...


class CapabilityParts(_Record):
    """What a capability's `build` returns (spec 04 README "Contracts", which refines spec 01's
    `tool_specs` and `sdk_parts`): its tools, toolsets, instructions, history processors and harness
    capabilities. The SDK objects (`toolsets`' toolsets, `processors`, `sdk_capabilities`) are opaque
    (`object`): compose places them inside the kernel capability and contracts never name their types
    (§3.3 L217). Each defaults to nothing. The lost-response `fixtures` (03.14) are opaque offline
    declarations retained by compose; testing binds them to the registered callback. The optional
    verifier (04.90 / P04-8) is retained only when it is the host-registered reader."""

    tools: tuple[ToolBinding, ...] = ()
    toolsets: tuple[ToolsetBinding, ...] = ()
    instructions: tuple[Instruction, ...] = ()
    processors: tuple[object, ...] = ()
    sdk_capabilities: tuple[object, ...] = ()
    fixtures: tuple[object, ...] = ()
    verifier: InstanceOf[VerificationReader] | None = None


class CapabilityStoreContext(_Record):
    """Detached current runtime identity (04.40 / ); data confers no authority."""

    principal: Principal
    session_id: str
    run_id: str
    scope: RunScope


@runtime_checkable
class CapabilityTransaction(Protocol):
    """SQL-free, call-scoped access to host-registered table aliases (04.40).

    Returned rows are detached and immutable. Identity fields are injected by the
    store; every operation checks current call authority. A missed CAS returns None.
    """

    async def get(self, table: str, key: str) -> Mapping[str, JsonValue] | None: ...

    async def list(self, table: str, *, equal: Mapping[str, JsonValue], limit: int) -> tuple[Mapping[str, JsonValue], ...]: ...

    async def insert(self, table: str, values: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]: ...

    async def compare_and_set(self, table: str, key: str, *, expected_revision: int,
                              values: Mapping[str, JsonValue]) -> Mapping[str, JsonValue] | None: ...


@runtime_checkable
class CapabilityStore(Protocol):
    """One shipped capability's namespace and current Principal (04.40 / ).

    No SQL, table handles, caller identity, scope or database session crosses this
    port. Transactions require the current redeemed tool call and close with it.
    READ and recovery authority cannot mutate rows.
    """

    current: CapabilityStoreContext

    def transaction(self) -> AsyncContextManager[CapabilityTransaction]: ...


@runtime_checkable
class BuildContext(Protocol):
    """What compose hands a capability's `build` (spec 04 README "Contracts"); nothing else: no
    database, policy, events or raw provider client. `config` is the validated `config_model`
    instance; `binding` this capability's slice of `deploy/<env>.yaml`; `env` the environment name.
    `models(role)` is a governed handle (opaque, `object`: the gateway's model, whose type is the
    SDK's). `secret(ref)` resolves at use through `SecretResolver` and is `async`, so a tool awaits it
    in its body, not `build` at boot. `resolve_path(rel)` is a canonical path inside the client
    package and refuses an escape."""

    config: BaseModel
    binding: Mapping[str, JsonValue]
    env: str
    store: CapabilityStore | None

    def models(self, role: str) -> object: ...

    async def secret(self, ref: SecretRef) -> Secret: ...

    def resolve_path(self, rel: str) -> Path: ...


@runtime_checkable
class CapabilityDescriptor(Protocol):
    """A capability's static catalog entry (design §5 L491–494; spec 04 README "Contracts"):
    capabilities → compose. `provides` and `requires` are capability names; an unmet `requires` or a
    `kernel_compat` (a version specifier checked against the core release) that excludes this core
    stops composition (R10). `build(ctx)` only assembles objects, so it is sync; the I/O happens when
    a tool runs."""

    id: str
    version: str
    provides: frozenset[str]
    requires: frozenset[str]
    config_model: type[BaseModel]
    kernel_compat: str

    def build(self, ctx: BuildContext) -> CapabilityParts: ...


# A pinned image: `sha256:` and 64 lowercase hex characters. A tag can move, so it is refused.
_ImageDigest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


class ExecFile(_Record):
    """One file of a task's manifest, mounted read-only, or one scratch file offered back: a relative
    `path` and the `BlobRef` of its bytes (brain-growth.md L87–88; 04.45: bytes first, random names)."""

    path: _Name
    ref: BlobRef


class ExecRequest(_Record):
    """A command to run in the sandbox (brain-growth.md L87): the `op_id` of the EXECUTE operation, a
    pinned image digest, the argv (not a shell string), the task's `files` manifest, a scratch quota in
    bytes and the approved egress hosts. Every field is required, so the empty case (no files, no
    egress) is stated, not assumed."""

    op_id: _Name
    image_digest: _ImageDigest
    argv: tuple[str, ...] = Field(min_length=1)
    files: tuple[ExecFile, ...]
    scratch_quota_bytes: int = Field(ge=0, strict=True)
    egress_hosts: tuple[_Name, ...]

    @model_validator(mode="after")
    def _the_command_is_named(self) -> ExecRequest:
        if not self.argv[0].strip():
            raise ValueError("the first argument of a command is the program, not blank")
        return self


class ExecLimits(_Record):
    """What a sandboxed command may use (brain-growth.md L87): CPUs, memory, processes, wall time and
    output bytes, all finite and positive, and all required: a run without a wall time is a bug.
    Pattern from hermes-agent@0a374d167 tools/environments/docker.py:_resource_args (cpu, memory)."""

    cpus: float = Field(gt=0, allow_inf_nan=False, strict=True)
    memory_bytes: int = Field(ge=1, strict=True)
    max_processes: int = Field(ge=1, strict=True)
    wall_time_s: float = Field(gt=0, allow_inf_nan=False, strict=True)
    output_bytes: int = Field(ge=1, strict=True)


class ExecResult(_Record):
    """What a sandboxed command did (brain-growth.md L88): the exit code, bounded output excerpts
    (the full output is spilled after commit), whether the output was cut and whether the wall time
    ended the command, the scratch files offered to `ws_write`, and the journal reference.
    Every field is required. Pattern from hermes-agent@0a374d167 tools/environments/base.py:
    BaseEnvironment.execute, with changes: Hermes returns `{output, returncode}` and marks a timeout
    with returncode 124; here the timeout is a flag and the output is split."""

    op_id: _Name
    exit_code: int = Field(strict=True)
    stdout_excerpt: str
    stderr_excerpt: str
    truncated: bool = Field(strict=True)
    timed_out: bool = Field(strict=True)
    scratch_files: tuple[ExecFile, ...]
    journal_ref: _Name


@runtime_checkable
class ExecutionBackend(Protocol):
    """capabilities → dispatch: run code in an isolated backend, reachable only through dispatch for
    an EXECUTE tool (I14; design §5 L497; brain-growth.md L86). Both `async`: a container.

    `run(req, limits)` journals `begun` before the process launches and returns the result.
    `result(op_id)` reads the journal for recovery (P04-8): the result if the command finished,
    else `None`. Pattern from hermes-agent@0a374d167 tools/environments/base.py:BaseEnvironment
    (the shape of `execute`, with a timeout), with changes: an image digest, limits, a read-only
    manifest and a journal."""

    async def run(self, req: ExecRequest, limits: ExecLimits) -> ExecResult: ...

    async def result(self, op_id: str) -> ExecResult | None: ...


# ---------------------------------------------------------------------------------------------
# Errors (spec 01 §4.1, Errors row).
# ---------------------------------------------------------------------------------------------


class KernelStop(Exception):
    """The kernel stops the run. Raised where an admission is refused, so the SDK never sees a
    provider error it might retry (design §7.2 step 2); runtime ends the segment with its status."""


class LimitReached(KernelStop):
    """A limit refused an admission: the run ends `limit_reached(reason)` with its partial output
    (design §7.6). `reason` is a `LimitReason`; any other value raises `ValueError`."""

    def __init__(self, reason: LimitReason | str) -> None:
        self.reason = LimitReason(reason)
        super().__init__(self.reason)


class Cancelled(KernelStop):
    """The run was cancelled: no new admission, and in-flight usage stays held (design §7.7)."""


class AuthorityWidening(Exception):
    """A narrowing that would widen authority (I4): a tool outside the scope, or a grown limit."""


class ConflictKind(_ClosedEnum):
    """Why a request conflicts with the state it meets (runtime-hosts.md L43, `start`): the host maps
    each to a 409 whose body is `{kind, active_run_id?, status?}` (L67). `request_key_reused` is a
    request key seen before with another body (I10; design §7.1 step 1, `RunRequest.fingerprint`);
    `session_busy` is a start on a session that has a nonterminal run (I10), or a `resume` of a
    run still `admitted` or `running`; `cancel_first` and `resolve_first` are a start the run's state
    does not allow even with `supersede`: a `running` run is cancelled first (runtime-hosts.md L13:
    `supersede` never takes a `running` run), and a run that holds an unresolved operation has it
    resolved first (design §7.1 stopping rule; 02.30 says which states). `resolve_first` is also a
    `resume` of a run that waits on a decision (`waiting_approval`, `needs_reconciliation`), and
    `not_resumable` a `resume` of a run that has ended (`completed`, `failed`, `limit_reached`,
    `cancelled`: nothing resolves it; the manager's ruling D1 on the 02.35 review). Pattern from
    hermes-agent@0a374d167 gateway/platforms/api_server_runs.py (L1199, L1229-1231, L1263-1265: one
    409 code per action a run's state refuses)."""

    REQUEST_KEY_REUSED = "request_key_reused"
    SESSION_BUSY = "session_busy"
    CANCEL_FIRST = "cancel_first"
    RESOLVE_FIRST = "resolve_first"
    NOT_RESUMABLE = "not_resumable"


class Conflict(Exception):
    """A request conflicts with the state it meets (state-events.md L39, `Conflict(kind, detail)`;
    runtime-hosts.md L43). `kind` is a `ConflictKind`; any other value raises `ValueError`. `detail`
    is a short human line for logs and the 409 message. A `session_busy` conflict names the run that
    holds the session and its status, as typed attributes (`active_run_id`, a name, and `status`, a
    `RunStatus`), so the host builds the 409 body without parsing text, and both are required for it;
    the other kinds take neither.
    Pattern from hermes-agent@0a374d167 gateway/hosted_rooms.py:RoomConflictError and
    gateway/hosted_room_driver.py:TaskConflictError (an idempotency key reused for different state),
    and agent/turn_facade_lease.py (`failure_reason: "session_busy"`), with changes: one error with a
    closed kind instead of one class per case. opencode `packages/opencode/src/session/session.ts:
    BusyError`, mapped to 409 by `server/routes/instance/httpapi/errors.ts:SessionBusyError`, is the
    busy-session precedent; reference `backend/app/exceptions.py:ConcurrentStreamError` (raised at
    `app/api/v1/chat.py`) is the baseline."""

    def __init__(
        self,
        kind: ConflictKind | str,
        detail: str,
        active_run_id: str | None = None,
        status: RunStatus | str | None = None,
    ) -> None:
        self.kind = ConflictKind(kind)
        self.detail = detail
        self.active_run_id = active_run_id
        self.status = None if status is None else RunStatus(status)
        if self.kind is ConflictKind.SESSION_BUSY:
            if not isinstance(active_run_id, str) or not active_run_id.strip() or self.status is None:
                raise ValueError("a session_busy conflict names the active run and its status")
        elif active_run_id is not None or self.status is not None:
            raise ValueError(f"only a session_busy conflict names a run, not {self.kind.value}")
        super().__init__(self.kind, detail, active_run_id, self.status)

    def __str__(self) -> str:
        return f"{self.kind.value}: {self.detail}"


class StaleGeneration(Exception):
    """A stale writer: the generation in its `RunFence` no longer matches the run's, so it cannot
    admit work, checkpoint or change run state (I9; runtime-hosts.md L45).
    Pattern from hermes-agent@0a374d167 gateway/hosted_room_driver.py:StaleLeaseError ("a lease
    generation can no longer mutate room state")."""


class StateUnavailable(Exception):
    """Durable control state is unavailable, so nothing is admitted (I12; state-events.md L39).
    `commit_unknown` says whether a transaction may have committed: it is `True` when the
    connection dropped during COMMIT, and then the caller stops and never retries, because
    the work may have landed; the fence and the scanner settle the run (state-events.md L64). It is
    `False` when the store was never reached or the transaction failed before COMMIT. It has no
    default, so a raise site cannot forget the difference; any value that is not a bool raises
    `ValueError`.
    """

    def __init__(self, commit_unknown: bool) -> None:
        if not isinstance(commit_unknown, bool):
            raise ValueError(f"commit_unknown is True or False, not {commit_unknown!r}")
        self.commit_unknown = commit_unknown
        super().__init__(commit_unknown)

    def __str__(self) -> str:
        return "durable state is unavailable" + (" (the commit may have landed)" if self.commit_unknown else "")


class NotFound(Exception):
    """The row or artifact asked for does not exist, or is not the caller's to see: a cross-tenant id
    is `NotFound`, not a refusal that confirms it exists (state-events.md L39; scenario 12, design
    §14). The host maps it to 404.
    Pattern from opencode@aec0b9a packages/opencode/src/server/routes/instance/httpapi/errors.ts:
    ApiNotFoundError (404) and hermes-agent@0a374d167 gateway/hosted_rooms.py:RoomNotFoundError."""


class GuardViolation(Exception):
    """A tool call reached the guard toolset without a dispatch token (I3; spec 01 §6 row 2)."""


class ExecutionBusy(RuntimeError):
    """A sandbox execution was refused before anything began: the host is at its admission caps or the
    queue wait ended. Nothing was staged, journaled or started, so dispatch reports a failure with no
    effect (never an uncertain operation) and the caller may try again later. The adapter's own
    refusal subclasses this; the kernel catches this one and imports no adapter."""


class GovernanceBypass(Exception):
    """A model request would skip the governed model, for example a hook that replaces
    `request_context.model` (P01-2, spec 01 App. A G1)."""


class SpecRejected(Exception):
    """`compose.validate` refused an AgentSpec; `report` says why (design §10.3)."""

    def __init__(self, report: object) -> None:
        self.report = report
        super().__init__(report)


class IncompatibleContract(Exception):
    """Work written under another contract version than this release reads: a run resumes only from
    rows of this release's stored format (the format its contract major wrote, RF-03) and stored messages
    this release's SDK decodes (design §12.6; spec 01 §8)."""

    def __init__(self, found: str, expected: str) -> None:
        self.found = found
        self.expected = expected
        super().__init__(found, expected)

    def __str__(self) -> str:
        return f"contract version {self.found} found, {self.expected} expected"


# Work item 01.05: the errors its ports raise.

_ARTIFACT_MISSING_REASONS = ("missing", "hash_mismatch")


class ArtifactMissing(Exception):
    """An artifact's bytes are gone, or no longer hash to what the row recorded: a repairable error
    from `ArtifactStore.open`, never a crash (state-events.md L40, 02.12). `reason` is `missing` or
    `hash_mismatch`; any other value raises `ValueError`."""

    def __init__(self, name: str, reason: str) -> None:
        if reason not in _ARTIFACT_MISSING_REASONS:
            raise ValueError(f"an artifact is missing for one of {_ARTIFACT_MISSING_REASONS}, not {reason!r}")
        self.name = name
        self.reason = reason
        super().__init__(name, reason)

    def __str__(self) -> str:
        return f"artifact {self.name}: {self.reason}"


class SecretUnavailable(Exception):
    """A secret could not be resolved: `SecretResolver.resolve` fails the call with the reference's
    `name` and a `SecretErrorKind`, never a value (spec 01 L55; 02.49: "an unresolvable reference
    stops bootstrap"). Any other kind raises `ValueError`."""

    def __init__(self, name: str, kind: SecretErrorKind | str) -> None:
        self.name = name
        self.kind = SecretErrorKind(kind)
        super().__init__(name, self.kind)

    def __str__(self) -> str:
        return f"secret {self.name!r} is unavailable: {self.kind.value}"


# ---------------------------------------------------------------------------------------------
# AgentSpec: the `agent.yaml` schema (work item 01.06; spec 01 §4.1 AgentSpec row; design §5
# L500–510, §12.2 L1168–1209). `agent.yaml` says what the agent is; `deploy/<env>.yaml` says where
# it runs and with which secrets (design §1 row 19). So AgentSpec has no field for a secret, a DSN,
# a URL or an environment path, refuses unknown keys at every level, and refuses such a value
# wherever text can hold one (`_deploy_details`). Its JSON Schema is committed as
# `agentogami/schemas/agentspec.schema.json`, written by `scripts/gen_agentspec_schema.py`.
# ---------------------------------------------------------------------------------------------

# Named schema definitions, so that every map in the JSON Schema constrains its keys
# (`propertyNames`) and the schema is closed everywhere.

# A name: a model role, MCP server or tool, scope, role, approval key, capability id or capability
# config key. It is the charset MCP allows in a tool name (the `mcp` SDK, a dependency:
# `shared/tool_name_validation.py:TOOL_NAME_REGEX`), so a name never holds a URL, a path or a space.
_SpecName = TypeAliasType("Name", Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]+$")])
# `provider:model`, as the deployment's model catalog names it (spec 01 §4.5 L97).
_ModelId = TypeAliasType("ModelId", Annotated[str, StringConstraints(pattern=r"^\S+$")])
# A dotted Python import path (design §12.2 L1183), never a file path.
_ModulePath = TypeAliasType(
    "ModulePath",
    Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")],
)
# A shared skill, `<library>/<name>@<x.y.z>` (spec 04 v1 L47; design §12.6 "Shared skills").
_SkillRef = TypeAliasType(
    "SkillRef",
    Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+@[0-9]+\.[0-9]+\.[0-9]+$")],
)
# A path inside the client package. Compose resolves it and refuses an escape (spec 04 README
# L28, `resolve_path(rel)`); `_deploy_details` already refuses absolute, home and `..` paths.
_ProjectPath = TypeAliasType("ProjectPath", Annotated[str, StringConstraints(pattern=r"^\S+$")])
# A content pin: a skill's or an MCP tool definition's.
_Pin = TypeAliasType("Pin", Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")])
# A resource-key template over a tool's arguments, such as `crm:contact:{contact_id}` (design §8.3).
_ResourceKey = TypeAliasType("ResourceKey", Annotated[str, StringConstraints(pattern=r"^\S+$")])
# A duration with its unit: `30s`, `5m`, `24h`, `3d`. Pattern from hermes-agent@0a374d167
# hermes_cli/kanban.py:_parse_duration (its units), with changes: a whole number and a unit are
# both required, so no unit is guessed, and the text is kept, so the spec round-trips.
_Duration = TypeAliasType("Duration", Annotated[str, StringConstraints(pattern=r"^[0-9]+[smhd]$")])
# An ISO 4217 currency code: 01.04's `_Currency`, named for the schema.
_SpecCurrency = TypeAliasType("Currency", _Currency)
# Capability configuration: JSON values whose map keys are names. A capability's `config_model`
# validates its own slice at compose (spec 04 README L26–28); `_deploy_details` first keeps
# secrets, URLs, paths and environment references out of it.
_ConfigKey = TypeAliasType("ConfigKey", Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]+$")])
_ConfigValue = TypeAliasType(
    "ConfigValue",
    "Annotated[str, Field(strict=True)] | Annotated[int, Field(strict=True)]"
    " | Annotated[float, Field(strict=True, allow_inf_nan=False)] | Annotated[bool, Field(strict=True)]"
    " | None | list[_ConfigValue] | dict[_ConfigKey, _ConfigValue]",
)

# The numbers of `Limits`: strict, finite and not negative. Flags are real booleans.
_Count = Annotated[int, Field(ge=0, strict=True)]
_Seconds = Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True)]
_Flag = Annotated[bool, Field(strict=True)]


def _amount_as_written(value: object) -> object:
    # A float becomes a Decimal through its shortest text, so the 2.00 YAML reads as a float is
    # exactly 2.0 and 0.1 is one tenth, never 0.1000000000000000055…; a bool is not an amount.
    if isinstance(value, bool):
        raise ValueError("an amount is a number, not a boolean")
    if isinstance(value, float):
        return Decimal(str(value))
    return value


_MICRO = Decimal("0.000001")


def _one_form(amount: Decimal) -> Decimal:
    # One form per amount (review 01.06 F7): six places and no sign on zero, so `2`, `2.0`, "2.00"
    # and "2E0" dump, compare and digest alike. Past 22 whole digits the decimal context cannot
    # hold six places; that is refused, never raised as an arithmetic error.
    try:
        return amount.quantize(_MICRO).copy_abs()
    except InvalidOperation:
        raise ValueError("an amount has at most 22 digits before the decimal point") from None


# Money as `agent.yaml` writes it: an amount of currency, such as `2.00` (design §12.2 L1206). A
# YAML number or a decimal string; finite, not negative, at most six decimal places, so that it
# converts exactly to the integer micro-units `Limits.spend` counts (design §9.1 L919).
_Money = Annotated[
    Decimal,
    Field(ge=0, decimal_places=6, allow_inf_nan=False),
    BeforeValidator(_amount_as_written),
    AfterValidator(_one_form),
]


def _micro_units(amount: Decimal | None) -> int | None:
    # Exact: an amount has at most six decimal places.
    return None if amount is None else int(amount.scaleb(6))


# Maps in a spec cannot change after validation (review 01.06 F2): 01.03's read-only
# `MappingProxyType` (see `_JsonObject`), thawed back to a dict to serialize. Validation reads a
# proxy as a mapping, so a spec revalidates.
_READ_ONLY = AfterValidator(MappingProxyType)
_AS_DICT = WrapSerializer(lambda value, serialize: serialize(dict(value)))


def _hashable(value: object) -> object:
    if isinstance(value, Mapping):
        return frozenset((key, _hashable(item)) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return tuple(_hashable(item) for item in value)
    return value


# What `_deploy_details` refuses.
#
# Secret-shaped literals, anywhere in any text. Ported from hermes-agent@0a374d167
# agent/redact.py:_PREFIX_PATTERNS (verbatim, with its block comments trimmed),
# _compile_prefix_matcher and _JWT_RE (verbatim), and the header of _PRIVATE_KEY_RE, so that a
# truncated key is refused too. Hermes masks a match in output; here a match refuses the spec.
_SECRET_PREFIX_PATTERNS = [
    r"sk-[A-Za-z0-9_-](?:\.?[A-Za-z0-9_-]){9,}",
    r"ghp_[A-Za-z0-9]{10,}",            # GitHub PAT (classic)
    r"github_pat_[A-Za-z0-9_]{10,}",    # GitHub PAT (fine-grained)
    r"gho_[A-Za-z0-9]{10,}",            # GitHub OAuth access token
    r"ghu_[A-Za-z0-9]{10,}",            # GitHub user-to-server token
    r"ghs_[A-Za-z0-9]{10,}",            # GitHub server-to-server token
    r"ghr_[A-Za-z0-9]{10,}",            # GitHub refresh token
    r"xapp-\d+-[A-Za-z0-9-]{10,}",      # Slack app-Level token
    r"xox[baprs]-[A-Za-z0-9-]{10,}",    # Slack bot/app/user tokens
    r"AIza[A-Za-z0-9_-]{30,}",          # Google API keys
    r"pplx-[A-Za-z0-9]{10,}",           # Perplexity
    r"fal_[A-Za-z0-9_-]{10,}",          # Fal.ai
    r"fc-[A-Za-z0-9]{10,}",             # Firecrawl
    r"bb_live_[A-Za-z0-9_-]{10,}",      # BrowserBase
    r"gAAAA[A-Za-z0-9_=-]{20,}",        # Codex encrypted tokens
    r"AKIA[A-Z0-9]{16}",                # AWS Access Key ID
    r"sk_live_[A-Za-z0-9]{10,}",        # Stripe secret key (live)
    r"sk_test_[A-Za-z0-9]{10,}",        # Stripe secret key (test)
    r"rk_live_[A-Za-z0-9]{10,}",        # Stripe restricted key
    r"SG\.[A-Za-z0-9_-]{10,}",          # SendGrid API key
    r"hf_[A-Za-z0-9]{10,}",             # HuggingFace token
    r"r8_[A-Za-z0-9]{10,}",             # Replicate API token
    r"npm_[A-Za-z0-9]{10,}",            # npm access token
    r"pypi-[A-Za-z0-9_-]{10,}",         # PyPI API token
    r"dop_v1_[A-Za-z0-9]{10,}",         # DigitalOcean PAT
    r"doo_v1_[A-Za-z0-9]{10,}",         # DigitalOcean OAuth
    r"am_(?:org_)?[A-Za-z0-9]{20,}",
    r"sk_[A-Za-z0-9_]{10,}",            # ElevenLabs TTS key (sk_ underscore, not sk- dash)
    r"tvly-[A-Za-z0-9]{10,}",           # Tavily search API key
    r"exa_[A-Za-z0-9]{10,}",            # Exa search API key
    r"gsk_[A-Za-z0-9]{10,}",            # Groq Cloud API key
    r"syt_[A-Za-z0-9]{10,}",            # Matrix access token
    r"retaindb_[A-Za-z0-9]{10,}",       # RetainDB API key
    r"hsk-[A-Za-z0-9]{10,}",            # Hindsight API key
    r"mem0_[A-Za-z0-9]{10,}",           # Mem0 Platform API key
    r"brv_[A-Za-z0-9]{10,}",            # ByteRover API key
    r"xai-[A-Za-z0-9]{30,}",            # xAI (Grok) API key
    r"ntn_[A-Za-z0-9]{10,}",            # Notion internal integration token
    r"fw-[A-Za-z0-9]{30,}",             # Fireworks AI API key
    r"fw_[A-Za-z0-9]{30,}",             # Fireworks AI API key
    r"fpk_[A-Za-z0-9]{30,}",            # Fireworks AI project key
    r"glpat-[A-Za-z0-9_\-]{10,}",       # GitLab personal access token
    r"gloas-[A-Za-z0-9_\-]{10,}",       # GitLab OAuth application secret
    r"gldt-[A-Za-z0-9_\-]{10,}",        # GitLab deploy token
    r"glrt-[A-Za-z0-9_.\-]{10,}",       # GitLab runner authentication token (routable tokens are dotted)
    r"glrtr-[A-Za-z0-9_.\-]{10,}",      # GitLab runner registration token (routable)
    r"glcbt-[A-Za-z0-9_\-]{10,}",       # GitLab CI/CD job token
    r"glptt-[A-Za-z0-9_\-]{10,}",       # GitLab pipeline trigger token
    r"glft-[A-Za-z0-9_\-]{10,}",        # GitLab feed token
    r"glimt-[A-Za-z0-9_\-]{10,}",       # GitLab incoming mail token
    r"glagent-[A-Za-z0-9_\-]{10,}",     # GitLab agent (KAS) token
    r"glsoat-[A-Za-z0-9_\-]{10,}",      # GitLab service-account access token
    r"glffct-[A-Za-z0-9_\-]{10,}",      # GitLab feature-flags client token
    r"glwt-[A-Za-z0-9_\-]{10,}",        # GitLab workspace token
    r"GR1348941[A-Za-z0-9_\-]{10,}",    # GitLab legacy runner registration token
    r"pk-lf-[A-Za-z0-9\-]{8,}",         # Langfuse public key (sk-lf- already covered by sk- pattern)
]


def _compile_prefix_matcher(patterns: list) -> "re.Pattern[str]":
    return re.compile(r"(?<![A-Za-z0-9_-])(" + "|".join(patterns) + r")(?![A-Za-z0-9_-])")


_SECRET_PREFIX_RE = _compile_prefix_matcher(_SECRET_PREFIX_PATTERNS)
# Hermes's _JWT_RE with a lookbehind (review 01.06 F9): `eyJ` inside a word, as in
# `surveyJourneyStage`, does not start a token.
_JWT_RE = re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_=-]{4,}){0,2}")
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN[A-Z ]*PRIVATE KEY-----")

# Credentials in a URL, a header or an assignment, anywhere in any text, prose included (review
# 01.06 F3). Ported from hermes-agent@0a374d167 agent/redact.py (verbatim, comments trimmed):
# _DB_CONNSTR_RE L520, _URL_USERINFO_RE L552, _URL_BARE_TOKEN_RE L536, _AUTH_HEADER_RE L496,
# _SECRET_HEADER_NAMES and _SECRET_HEADER_RE L500–501, _TELEGRAM_RE L508, _SECRET_ENV_NAMES,
# _ENV_ASSIGN_RE and _ENV_ASSIGN_LOWER_RE L220–230.
_DB_CONNSTR_RE = re.compile(
    r"((?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://[^:\s]+:)([^@\s]+)(@)",
    re.IGNORECASE,
)
_URL_USERINFO_RE = re.compile(r"(https?|wss?|ftp)://([^/\s:@]+):([^/\s@]+)@")
_URL_BARE_TOKEN_RE = re.compile(
    r"((?:https?|wss?|git|ssh|ftp|ftps|sftp)://)"  # scheme
    r"([^\s:@/]{8,})"                               # bare token (no colon/slash/@), 8+ chars
    r"(@[^\s]+)",                                   # @host...
    re.IGNORECASE,
)
_AUTH_HEADER_RE = re.compile(r"((?:Proxy-)?Authorization:\s*)([A-Za-z][\w.+-]*\s+)?([^\s\"']+)", re.IGNORECASE)
_SECRET_HEADER_NAMES = r"(?:x-api-key|x-goog-api-key|api-key|apikey|x-api-token|x-auth-token|x-access-token)"
_SECRET_HEADER_RE = re.compile(rf"({_SECRET_HEADER_NAMES}\s*:\s*)(\S+)", re.IGNORECASE)
_TELEGRAM_RE = re.compile(r"(?<!\d)(bot)?(\d{8,}):([-A-Za-z0-9_]{30,})")
_SECRET_ENV_NAMES = r"(?:API_?KEY|KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASS|PW|CREDENTIAL|AUTH)"
_ENV_ASSIGN_RE = re.compile(rf"([A-Z0-9_]{{0,50}}{_SECRET_ENV_NAMES}[A-Z0-9_]{{0,50}})\s*=\s*(['\"]?)(\S+)\2")
_ENV_ASSIGN_LOWER_RE = re.compile(
    rf"(?<![a-z0-9_])([a-z0-9_]+(?:_|^)(?:key|pass|pw|token|secret|password|passwd|credential|auth)(?=[^a-z0-9_]|$))\s*=\s*(['\"]?)(\S+)\2",
    re.IGNORECASE,
)

# Hermes's gate on an assignment, so `MAX_TOKENS=4096` or `sort_key=updated_at` is not a secret.
# Ported from hermes-agent@0a374d167 agent/redact.py (verbatim, comments trimmed): _KEY_KEYWORD_RE
# L309, _STRONG_KEY_KEYWORD_RE L319, _PASSWORD_KEY_RE L327, _SHELL_VAR_REF and
# _PATH_OR_VAR_VALUE_RE L337–338, _OPAQUE_PATH_SEGMENT_RE L343, _is_word_start, _is_word_end,
# _has_word_bounded_keyword, _key_has_secret_keyword, _looks_like_opaque_credential and
# _should_redact_assignment (L346–420).
_KEY_KEYWORD_RE = re.compile(
    r"(?:api|auth|access|refresh|session|secret)[ _.\\-]?(?:key|token)"
    r"|token|secret|passwd|password|pass|pw|credential|auth|key",
    re.IGNORECASE,
)
_STRONG_KEY_KEYWORD_RE = re.compile(
    r"(?:api|auth|access|refresh|session|id|bearer)[ _.\\-]?(?:key|token)"
    r"|key[ _.\\-]?material|secret|passwd|password|pass|pw|credential|auth|bearer",
    re.IGNORECASE,
)
_PASSWORD_KEY_RE = re.compile(r"passwd|password|pass|pw", re.IGNORECASE)
# With changes from Hermes (batch-1 review): a name is one leading letter here, and the rest of it is read by the plain-character
# class that follows. Hermes's `[A-Za-z_]\w*` let `$Ab1cdefg` be split between this and that class in every way, so a value of
# several such parts that ended in an odd character took time that grew eightfold with each part; `\{[A-Za-z_]\w*[^}]*\}` took
# time in proportion to the length squared when the brace never closed. The strings it accepts are the same.
_SHELL_VAR_REF = r"\$(?:\{[A-Za-z_][^}]*\}|[A-Za-z_])"
_PATH_OR_VAR_VALUE_RE = re.compile(rf"^(?:{_SHELL_VAR_REF}|\$\(|~|/)(?:[\w./:-]|{_SHELL_VAR_REF})*$")
_OPAQUE_PATH_SEGMENT_RE = re.compile(r"(?=[^.]*[a-z])(?=[^.]*[A-Z])(?=[^.]*[0-9])[^.]{16,}")


def _is_word_start(s: str, i: int) -> bool:
    """True if position ``i`` in ``s`` begins a word (edge, non-letter before, camelCase/acronym boundary)."""
    if i == 0:
        return True
    prev, cur = s[i - 1], s[i]
    if not prev.isalpha() or (cur.isupper() and prev.islower()):  # clientSecret
        return True
    return cur.isupper() and prev.isupper() and i + 1 < len(s) and s[i + 1].islower()  # APIToken


def _is_word_end(s: str, j: int, *, allow_plural: bool = True) -> bool:
    """True if position ``j`` (exclusive end) in ``s`` ends a word; one trailing ``s`` is absorbed."""
    if j >= len(s):
        return True
    cur = s[j]
    if not cur.isalpha() or (cur.isupper() and s[j - 1].islower()):  # secretKey
        return True
    return allow_plural and cur in "sS" and _is_word_end(s, j + 1, allow_plural=False)


def _has_word_bounded_keyword(key: str, keyword_re: "re.Pattern[str]") -> bool:
    """True if ``keyword_re`` matches ``key`` at a word boundary (see _KEY_KEYWORD_RE)."""
    return any(_is_word_start(key, m.start()) and _is_word_end(key, m.end()) for m in keyword_re.finditer(key))


def _key_has_secret_keyword(key: str) -> bool:
    """Post-match key validator: ``API_KEY``/``DB_PW`` count, ``KEYBOARD``/``secretary`` do not."""
    return _has_word_bounded_keyword(key, _KEY_KEYWORD_RE)


def _looks_like_opaque_credential(value: str) -> bool:
    """Credential-like shape test for ambiguous ``token``/``key`` values, so short
    technical scalars (``CPU``, ``local``) are not masked merely for their key name."""
    if value == "***" or value.startswith("«redacted:"):
        return True
    if len(value) >= 16 and re.fullmatch(r"[A-Fa-f0-9]+", value):
        return True
    if len(value) >= 20 and re.fullmatch(r"[A-Za-z0-9_./+=-]+", value):
        return True
    if len(value) < 12:
        return False
    return sum(bool(re.search(p, value)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]")) >= 2


def _should_redact_assignment(key: str, value: str, *, check_keyword: bool) -> bool:
    """Shared gate for the ENV / JSON / YAML assignment passes: skip programmatic env
    lookups used as values, optionally require a word-bounded keyword in the key,
    then redact when the key is unambiguously credential-bearing or the value looks opaque."""
    if _ENV_LOOKUP_VALUE_RE.match(value):
        return False
    if value == "***" or value.startswith("«redacted"):
        return False
    if check_keyword and not _key_has_secret_keyword(key):
        return False
    if _PATH_OR_VAR_VALUE_RE.match(value) and not _has_word_bounded_keyword(key, _PASSWORD_KEY_RE):
        if value[0] == "$" or not any(_OPAQUE_PATH_SEGMENT_RE.fullmatch(seg) for seg in value.split("/")):
            return False
    return (_has_word_bounded_keyword(key, _STRONG_KEY_KEYWORD_RE)
            or _looks_like_opaque_credential(value))


def _credential_spans(text: str, *, prose: bool) -> Iterator[tuple[tuple[int, int], tuple[int, int]]]:
    """Hermes's credential shapes, as `agent/redact.py:_redact_url_credentials`, the header passes
    of `redact_sensitive_text` and `_redact_assignments` apply them, with changes: in prose a header
    counts only when its value looks like a credential (Hermes's `_looks_like_opaque_credential`), so
    "authorization: the supervisor approves" stays prose. Each finding is `(credential, fallback)`,
    lazily, so a caller that needs only the first one stops there: the span of what Hermes masks (a
    URL's userinfo with its `@`, a header's or an assignment's value), and the span to hide instead
    when the credential is too short to carry a marker, one that leaves no credential when it is
    covered by padding alone (an assignment's `=` and value, a header whole, a userinfo itself)."""
    for match in _DB_CONNSTR_RE.finditer(text):
        userinfo = match.start(1) + match.group(1).index("://") + 3
        yield (userinfo, match.end()), (userinfo, match.end())
    for match in _URL_USERINFO_RE.finditer(text):
        yield (match.start(2), match.end()), (match.start(2), match.end())
    for match in _URL_BARE_TOKEN_RE.finditer(text):
        yield (match.start(2), match.start(3) + 1), (match.start(2), match.start(3) + 1)
    for match in _TELEGRAM_RE.finditer(text):
        yield match.span(3), match.span()
    for header in (_AUTH_HEADER_RE, _SECRET_HEADER_RE):
        for match in header.finditer(text):
            if not prose or _looks_like_opaque_credential(match.groups()[-1]):
                yield match.span(len(match.groups())), match.span()
    if "=" in text:
        # Hermes skips lowercase names in a URL, whose query may say `token=` (issue #77484).
        for assignment in (_ENV_ASSIGN_RE,) if "://" in text else (_ENV_ASSIGN_RE, _ENV_ASSIGN_LOWER_RE):
            for match in assignment.finditer(text):
                groups = match.groups()
                if _should_redact_assignment(groups[0], groups[-1], check_keyword=True):
                    yield (match.start(2), match.end()), (match.end(1), match.end())


def _holds_credential(text: str, *, prose: bool) -> bool:
    """Whether `text` holds one of `_credential_spans`: any match refuses where Hermes masks it."""
    return next(_credential_spans(text, prose=prose), None) is not None


# Where a private key block ends: Hermes's _PRIVATE_KEY_RE (agent/redact.py L510) is the BEGIN line
# through this one. The check refuses on the BEGIN line alone, so a truncated key is refused too.
_PRIVATE_KEY_END_RE = re.compile(r"-----END[A-Z ]*PRIVATE KEY-----")


def _private_key_block(text: str, start: int) -> tuple[int, bool]:
    """Where the private key block that runs at `start` ends, and whether its END line is in `text`."""
    end = _PRIVATE_KEY_END_RE.search(text, start)
    return (len(text), False) if end is None else (end.end(), True)


def _secret_spans(text: str, *, prose: bool) -> Iterator[tuple[tuple[int, int], tuple[int, int]]]:
    """Every secret-shaped literal `_text_leak` refuses, as `_credential_spans` gives them: a prefixed
    key or a JWT whole, a private key block from its BEGIN line through its END line (or the end of
    the text), and a credential in a URL, a header or an assignment. The one source of both the check
    (`_text_leak`: any span refuses) and of hiding (`hosts/client_export_knowledge.hide_secret_literals`),
    so the two cannot drift apart."""
    for match in _SECRET_PREFIX_RE.finditer(text):
        yield match.span(1), match.span(1)
    for match in _JWT_RE.finditer(text):
        yield match.span(), match.span()
    for match in _PRIVATE_KEY_RE.finditer(text):
        block = (match.start(), _private_key_block(text, match.end())[0])
        yield block, block
    yield from _credential_spans(text, prose=prose)
    if not prose:
        for match in _CONNSTR_PASSWORD_RE.finditer(text):
            yield match.span(), match.span()
# Environment references, anywhere in any text: `${NAME}` (the braced form of Hermes's
# agent/redact.py:_SHELL_VAR_REF) and opencode's `{env:NAME}` and `{file:path}`
# (opencode@aec0b9a6d packages/opencode/src/config/variable.ts:substitute).
_ENV_REF_RE = re.compile(r"\$\{|\{(?:env|file):")
# Checked on each whitespace-separated word of a value; prose instructions skip them, so prose may
# mention a URL or a path. A word that reads the environment: `$NAME` or `$(…)` (Hermes's
# _SHELL_VAR_REF and _PATH_OR_VAR_VALUE_RE), `%NAME%`, or Hermes's _ENV_LOOKUP_VALUE_RE (copied).
_ENV_WORD_RE = re.compile(r"^\$[A-Za-z_{(]|%[A-Za-z_]\w*%")
_ENV_LOOKUP_VALUE_RE = re.compile(r"^(?:os\.(?:getenv|environ)|process\.env|\$ENV\{)")
_ABSOLUTE_PATH_RE = re.compile(r"^(?:[/\\~]|[A-Za-z]:(?:[/\\]|$))")  # root, home, drive or UNC
_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:[/\\]")  # `scheme://…`, `file:/…`
# `user:password@host…`, a connection string with its scheme left off.
_USERINFO_RE = re.compile(r"^[^\s:@/]+:[^\s@/]+@[^\s@/]")
# `host:port`: the host has a letter or a dot, the port two to five digits, so a time (`09:00`), a
# ratio (`16:9`) or a queue index (`queue:1`) is not one (review 01.06 F8).
_HOST_PORT_RE = re.compile(r"^(?=[^:]*[A-Za-z.])[A-Za-z0-9._-]+:[0-9]{2,5}(?:/|$)")
_PARENT_SEGMENT_RE = re.compile(r"(?:^|[/\\])\.\.(?:[/\\]|$)")
# A password in a connection string with no scheme, checked outside prose only (prose may say
# "password="): libpq's `host=… password=…` and ADO.NET's `…;Password=…;` or `Pwd=` (review 01.06
# F3). Hermes's _CFG_ANCHORED_RE finds `password=` only at the start of a line.
_CONNSTR_PASSWORD_RE = re.compile(r"(?<![A-Za-z0-9_])(?:password|passwd|pwd)\s*=", re.IGNORECASE)

# Capability config keys that name a secret or where something runs, refused whatever their value.
# `agent.yaml` "holds no secrets and no environment details" (design §12.2 L1168), and every
# `{secret: …}` lives in `deploy/<env>.yaml` (§12.2 L1215–1223; spec 01 §4.1 SecretResolver row):
# (4)'s "references" are names of deploy bindings, not secret references (manager, 01.06 fix
# round). Ported from hermes-agent@0a374d167 hermes_cli/config.py:_SECRET_CONFIG_KEYS L2925 and
# _SECRET_CONFIG_KEY_SUFFIXES L2931 (verbatim, Hermes's bare `_key` included) and
# _is_secret_config_key (the leaf after the last dot, `-` folded to `_`), with changes (review
# 01.06 F4, F10): the names of data keys are exempt from `_key`; `access_key`, `secret_key`,
# `passphrase`, `pwd`, `cookie` and their suffixes, `_credential(s)` and `_auth` are added; a key
# with a credential word anywhere (`credentials_json`) counts, by Hermes's _has_word_bounded_keyword
# over the credential words of its _STRONG_KEY_KEYWORD_RE plus `passphrase`; camelCase is folded;
# the names of where something runs are added; and a match refuses the spec where Hermes masks it.
_SECRET_CONFIG_KEYS = frozenset({
    "api_key", "apikey", "key", "token", "access_token", "refresh_token", "id_token",
    "secret", "client_secret", "password", "passwd", "authorization",
    "private_key", "bearer", "jwt"}) | {"access_key", "secret_key", "passphrase", "pwd", "cookie"}
_SECRET_CONFIG_KEY_SUFFIXES = ("_api_key", "_token", "_secret", "_password", "_key", "_access_key") + (
    "_credential", "_credentials", "_auth", "_passphrase", "_pwd", "_cookie")
_DATA_KEY_NAMES = frozenset({"sort_key", "cache_key", "partition_key", "primary_key", "group_key"})
_CREDENTIAL_WORD_RE = re.compile(r"credential|passwd|password|passphrase", re.IGNORECASE)
_DEPLOY_CONFIG_KEYS = frozenset({
    "auth", "credential", "credentials", "url", "uri", "dsn", "endpoint", "host", "hostname", "port",
    "server", "proxy", "socket", "env", "environment", "connection_string"})
_DEPLOY_CONFIG_KEY_SUFFIXES = (
    "_url", "_uri", "_dsn", "_host", "_endpoint", "_env", "_port", "_server", "_proxy", "_socket")


def _is_deploy_config_key(key: str) -> bool:
    leaf = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key.rsplit(".", 1)[-1]).lower().replace("-", "_")
    if leaf in _DATA_KEY_NAMES:
        return False
    return (leaf in _SECRET_CONFIG_KEYS or leaf.endswith(_SECRET_CONFIG_KEY_SUFFIXES)
            or _has_word_bounded_keyword(leaf, _CREDENTIAL_WORD_RE)
            or leaf in _DEPLOY_CONFIG_KEYS or leaf.endswith(_DEPLOY_CONFIG_KEY_SUFFIXES))


def _word_leak(word: str) -> str | None:
    if _ENV_WORD_RE.search(word) or _ENV_LOOKUP_VALUE_RE.match(word):
        return "reads the environment"
    if _ABSOLUTE_PATH_RE.match(word):
        return "is an absolute or home path"
    if _URL_RE.search(word) or _USERINFO_RE.match(word):
        return "is a URL or connection string"
    if _HOST_PORT_RE.match(word):
        return "is a host and port"
    if _PARENT_SEGMENT_RE.search(word):
        return "reaches outside the project"
    return None


def _text_leak(text: str, *, prose: bool) -> str | None:
    if next(_secret_spans(text, prose=prose), None) is not None:
        return "holds a secret-shaped literal"
    if _ENV_REF_RE.search(text):
        return "reads the environment"
    if not prose:
        for word in text.split():
            if why := _word_leak(word):
                return why
    return None


_DEPLOY_DETAILS = (
    "agent.yaml says what the agent is; where it runs and its secrets belong in deploy/<env>.yaml "
    "(design §12.2): "
)
_REDACTED_KEY = "<redacted key>"


def _key_leaks(node: object, where: str = "", schema_at: str | None = None) -> list[str]:
    """Where a raw spec uses a secret, a URL, a path or an environment reference as a map key. It
    runs before any field is validated (review 01.06 F5), so no error location ever carries such a
    key, and a finding names it `<redacted key>`. Under `schema_at` (the path of an answer's JSON Schema,
    `OutputSpec`), the schema's own `$` keywords (`_SCHEMA_OWN_KEYS`) are not read as environment references; every
    other key there is checked as anywhere else, and so is every value (`_deploy_details`)."""
    found: list[str] = []
    if isinstance(node, Mapping):
        inside = schema_at is not None and (where == schema_at or where.startswith(schema_at + "."))
        for key, child in node.items():
            own = inside and key in _SCHEMA_OWN_KEYS
            why = _text_leak(key, prose=False) if isinstance(key, str) and not own else None
            shown = _REDACTED_KEY if why else str(key)
            here = f"{where}.{shown}" if where else shown
            if why:
                found.append(f"{here}: the key {why}")
            found += _key_leaks(child, here, schema_at)
    elif isinstance(node, (list, tuple)):
        for index, child in enumerate(node):
            found += _key_leaks(child, f"{where}.{index}", schema_at)
    return found


def _deploy_details(spec: dict[str, object]) -> list[str]:
    """Where a dumped AgentSpec holds what belongs in deploy/<env>.yaml: one `<where>: <why>` per
    finding, never the value (design §1 row 19, §10.3 L1050). Keys were checked before
    the fields (`_key_leaks`). Inside `capabilities.<id>`, a key that names a secret or an
    environment binding is refused whatever its value, so a secret reference cannot hide there
    either."""
    found: list[str] = []

    def walk(node: object, where: str, config: bool) -> None:
        if isinstance(node, dict):
            for key, child in node.items():
                here = f"{where}.{key}" if where else key
                if config and _is_deploy_config_key(key):
                    found.append(f"{here}: names a secret or an environment binding")
                walk(child, here, config or where == "capabilities")
        elif isinstance(node, list):
            for index, child in enumerate(node):
                walk(child, f"{where}.{index}", config)
        elif isinstance(node, str):
            why = _text_leak(node, prose=where == "instructions" and len(node.split()) > 1)
            if why:
                found.append(f"{where}: {why}")

    walk(spec, "", False)
    return found


class _SpecRecord(_Record):
    """A record of `agent.yaml`. A refusal never echoes the input, which may hold the secret it
    refuses (review 01.06 F6): `str()` hides it, and `errors()` and `json()` hold it only when not
    called with `include_input=False`, as a `SpecRejected` report calls them. Keys are checked
    before any field (F5). Its maps are read-only views, which have no hash of their own, so a
    record hashes its fields by content (F2)."""

    model_config = ConfigDict(hide_input_in_errors=True)
    # Where in this record's raw data an answer's JSON Schema sits (`OutputSpec`), for the key check; none for most
    _answer_schema_at: ClassVar[str | None] = None

    @model_validator(mode="before")
    @classmethod
    def _no_leaking_key(cls, data: object) -> object:
        if isinstance(data, Mapping) and (found := _key_leaks(data, schema_at=cls._answer_schema_at)):
            raise ValueError(_DEPLOY_DETAILS + "; ".join(found))
        return data

    def __hash__(self) -> int:
        return hash(_hashable(self.__dict__))


class ModelRoleSpec(_SpecRecord):
    """A model role: the model and its output limit (design §12.2 L1175–1177). `fallback` lists
    backup models in order; empty means off."""

    model: _ModelId
    max_output_tokens: int = Field(gt=0, strict=True)
    fallback: tuple[_ModelId, ...] = ()


class SharedSkillSpec(_SpecRecord):
    """A shared skill, by library reference (design §12.2 L1180), pinned by content hash (as
    amended by ). A listed skill is named in the prompt; the others are found with
    `skill_search`."""

    ref: _SkillRef
    hash: _Pin
    listed: _Flag


class LocalSkillSpec(_SpecRecord):
    """A skill in the client package, by its path there (design §12.2 L1181), pinned and listed like
    a shared one."""

    path: _ProjectPath
    hash: _Pin
    listed: _Flag


class ToolModulesSpec(_SpecRecord):
    """The client's tool modules, by import path (design §12.2 L1182–1183)."""

    modules: tuple[_ModulePath, ...] = ()


class McpAllowEntry(_SpecRecord):
    """One allowlisted tool of an MCP server (design §12.2 L1186–1195, §10.5 L1068–1072; spec 04 v1
    L44). `schema` pins the tool's definition; `approval` overrides the default by effect;
    `expose: false` keeps a tool for dispatch only, such as a `lookup`. A write adds a `resource`
    template, and `write_reconcilable` its `lookup` and `ref_arg`: compose checks those rules
    (04.10). `approval: never` is for a read only (design §10.3 L1053)."""

    model_config = ConfigDict(
        serialize_by_alias=True,
        # The key is `schema`; the field name is read too, so a record revalidates (review 01.06 F1).
        validate_by_name=True,
        # `_never_is_for_a_read`, for an editor that checks agent.yaml against the committed schema.
        json_schema_extra={
            "if": {"properties": {"approval": {"const": "never"}}, "required": ["approval"]},
            "then": {"properties": {"effect": {"const": EffectClass.READ.value}}},
        },
    )

    effect: EffectClass
    scopes: tuple[_SpecName, ...]
    # A field named `schema` would shadow `BaseModel.schema`: the key stays, the field is renamed.
    schema_hash: _Pin = Field(alias="schema")
    approval: Literal["never", "always"] | None = None
    expose: _Flag = True
    resource: _ResourceKey | None = None
    lookup: _SpecName | None = None
    ref_arg: _SpecName | None = None
    # / 04.13: a reviewed destination retention window, not a timeout.
    idempotency_window_s: float | None = Field(default=None, gt=0, allow_inf_nan=False, strict=True)
    timeout_s: Annotated[float, Field(gt=0, allow_inf_nan=False, strict=True)] | None = None
    max_result_tokens: Annotated[int, Field(gt=0, strict=True)] | None = None

    @model_validator(mode="after")
    def _never_is_for_a_read(self) -> McpAllowEntry:
        # Design §10.3 L1053, a write, an execute or an unknown effect keeps its
        # approval; `agent.yaml` may skip it for a read only (manager, 01.06 fix round 2).
        if self.approval == "never" and self.effect is not EffectClass.READ:
            raise ValueError(f"approval: never is for a read; a {self.effect.value} tool keeps its approval")
        return self


class McpServerSpec(_SpecRecord):
    """An MCP server's allowlist, tool name → entry (design §12.2 L1184–1195). Its URL and
    credentials are in deploy/<env>.yaml (design §12.2 L1221)."""

    allow: Annotated[dict[_SpecName, McpAllowEntry], _READ_ONLY, _AS_DICT]


class ReviewersSpec(_SpecRecord):
    """Who may approve: a role, and whether the requester is excluded (design §12.2 L1201). Left
    out, the requester may approve, as in the brain's build."""

    role: _SpecName
    not_requester: _Flag = False


class PolicyApprovalSpec(_SpecRecord):
    """An approval rule for an action (design §12.2 L1200–1201). Policy may add approvals and choose
    reviewers, never remove one a `ToolSpec` requires (design §10.3 L1054)."""

    reviewers: ReviewersSpec
    expires_after: _Duration | None = None


class PolicyControlSpec(_SpecRecord):
    """A non-READ admission pause (03.09; design section 7.4 L704-709).

    No tenant/tool means the authenticated deployment; either selector only narrows it.
    The two modes have the same admission floor and retain their operator intent.
    """

    mode: Literal["emergency_stop", "read_only"]
    tenant_id: _Name | None = None
    tool: _SpecName | None = None


class PolicySpec(_SpecRecord):
    """Roles, each a list of scopes; approval rules by action; the denial limit (design §12.2
    L1196–1202). `None` leaves the limit to dispatch's default. Controls impose
    scoped non-READ pauses (03.09, section 7.4) without changing approval rules."""

    roles: Annotated[dict[_SpecName, tuple[_SpecName, ...]], _READ_ONLY, _AS_DICT] = Field(
        default_factory=dict, validate_default=True
    )
    approvals: Annotated[dict[_SpecName, PolicyApprovalSpec], _READ_ONLY, _AS_DICT] = Field(
        default_factory=dict, validate_default=True
    )
    max_policy_denials: _Count | None = None
    controls: tuple[PolicyControlSpec, ...] = ()


class RunLimitsSpec(_SpecRecord):
    """A root run's limits (design §12.2 L1204, §9.1 L918): the numbers of `Limits`, and a deadline
    counted from admission. `None` leaves a limit to compose's default for the profile."""

    model_requests: _Count | None = None
    tool_calls: _Count | None = None
    active_time_s: _Seconds | None = None
    deadline: _Duration | None = None


class LimitsSpec(_SpecRecord):
    """Run limits, and how deep delegation may go (design §12.2 L1203–1205)."""

    per_run: RunLimitsSpec = Field(default_factory=RunLimitsSpec)
    max_depth: _Count | None = None


class BudgetSpec(_SpecRecord):
    """Spend limits (design §12.2 L1206, §9.1–9.2). Amounts are written in `currency`, as the
    design writes them (`per_run: 2.00`); `Limits.spend` counts integer micro-units (§9.1 L919), and
    compose converts with `per_run_micro` and `per_deployment_day_micro` (spec 02). An amount needs
    its currency. Only `brake` is built (§9.2)."""

    mode: BudgetMode = BudgetMode.BRAKE
    currency: _SpecCurrency | None = None
    per_run: _Money | None = None
    per_deployment_day: _Money | None = None

    @model_validator(mode="after")
    def _amounts_need_a_currency(self) -> BudgetSpec:
        if self.currency is None and (self.per_run is not None or self.per_deployment_day is not None):
            raise ValueError("a budget amount needs its currency")
        return self

    @property
    def per_run_micro(self) -> int | None:
        """`per_run` in integer micro-units of `currency` (design §9.1 L919): 2.00 is 2_000_000."""
        return _micro_units(self.per_run)

    @property
    def per_deployment_day_micro(self) -> int | None:
        """`per_deployment_day` in integer micro-units of `currency` (design §9.1 L919)."""
        return _micro_units(self.per_deployment_day)


# The client's conversation tags. Limits OBSERVED in pilot_client (reference-connector-app `api/v1/helpdesk.py:TagIn`: a name of
# at most 60 characters and a "when to use it" of at most 300; `agents/runtime.py`: at most 30 tags offered to the model).
MAX_CONVERSATION_TAGS = 30
TAG_LABEL_CHARS = 60
TAG_MEANING_CHARS = 300
_OneLine = Annotated[str, StringConstraints(pattern=r"^[^\n\r]*$")]


class ConversationTag(_SpecRecord):
    """One tag of the client's closed list. `id` is what the agent writes on its answer signal line (`topic=<id>`) and
    what a count is kept under, so it never changes; `label` is what people read (the client may rename it); `meaning` is the
    one line that tells the agent when the tag fits."""

    id: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
    label: Annotated[_OneLine, StringConstraints(min_length=1, max_length=TAG_LABEL_CHARS, strip_whitespace=False)]
    meaning: Annotated[_OneLine, StringConstraints(max_length=TAG_MEANING_CHARS)] = ""


def _unique_tag_ids(tags: tuple[ConversationTag, ...]) -> tuple[ConversationTag, ...]:
    ids = [tag.id for tag in tags]
    if len(set(ids)) != len(ids):
        raise ValueError("each conversation tag has its own id")
    return tags


# A typed answer's JSON Schema (`OutputSpec.schema`; docs/REFERENCE-PARAMETERS.md, "A typed answer"): how deeply its
# objects and arrays may nest and how long its compact JSON may be. A schema describes one answer for another system, such as
# an invoice's fields; these bound what the kernel's output check compiles and walks.
ANSWER_SCHEMA_MAX_DEPTH = 16
ANSWER_SCHEMA_MAX_CHARS = 32_768
# The JSON Schema keywords that start with `$` and that the key check lets through inside an answer schema: the environment
# check reads any `$word` key as a variable. `$ref` and `$defs` are allowed (a reference inside the schema), `$schema` and
# `$id` are refused below with their own reason; any other `$` key stays refused by the key check.
_SCHEMA_OWN_KEYS = frozenset({"$ref", "$defs", "$schema", "$id"})


def _resolves_inside(root: Mapping[str, Any], ref: str) -> bool:
    """Whether `ref` is a JSON pointer into `root` itself (`#` or `#/...`) that names a schema there. The fragment is
    unquoted and read as `referencing` reads it (`_core.py:Resource.pointer`), so the check and the validator agree."""
    if ref == "#":
        return True
    if not ref.startswith("#/"):
        return False
    from urllib.parse import unquote
    node: Any = root
    for segment in unquote(ref[2:]).split("/"):
        segment = segment.replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping) and segment in node:
            node = node[segment]
        elif isinstance(node, (list, tuple)) and segment.isdigit() and int(segment) < len(node):
            node = node[int(segment)]
        else:
            return False
    return isinstance(node, (Mapping, bool))


def _answer_schema_problems(schema: Mapping[str, Any]) -> list[str]:
    """What an answer schema may not be (`OutputSpec`): a root that is not an object, a schema that names another document
    (`$schema`, `$id`, a `$ref` that leaves this one or names nothing in it), deeper or longer than the limits. Each problem
    names where, never a value."""
    plain = _thaw(schema)
    problems: list[str] = []
    if plain.get("type") != "object":
        problems.append("schema: the answer is one JSON object, so the schema's root says `type: object`")
    if len(json.dumps(plain, separators=(",", ":"), ensure_ascii=False)) > ANSWER_SCHEMA_MAX_CHARS:
        problems.append(f"schema: longer than {ANSWER_SCHEMA_MAX_CHARS} characters of JSON")
    deep = False

    def walk(node: Any, depth: int, where: str) -> None:
        nonlocal deep
        if isinstance(node, (Mapping, list)) and depth > ANSWER_SCHEMA_MAX_DEPTH:
            if not deep:
                problems.append(f"schema: nested deeper than {ANSWER_SCHEMA_MAX_DEPTH} levels")
            deep = True
            return
        if isinstance(node, Mapping):
            for key, child in node.items():
                here = f"{where}.{key}"
                if key in ("$schema", "$id"):
                    problems.append(f"{here}: the schema is its own document and names no other")
                elif key == "$ref" and not (isinstance(child, str) and _resolves_inside(plain, child)):
                    problems.append(f"{here}: a reference points inside this schema (#/...) at a schema that is there")
                walk(child, depth + 1, here)
        elif isinstance(node, list):
            for index, child in enumerate(node):
                walk(child, depth + 1, f"{where}.{index}")

    walk(plain, 1, "schema")
    return problems


class OutputSpec(_SpecRecord):
    """A typed answer (`AgentSpec.output`): the JSON Schema an answer that is a JSON object must match. The kernel's output
    check validates such an answer within the run's output retries (`kernel/context/typed_answer.py`); with `always`, an
    answer that is not a JSON object goes back to the model too. The schema is refused here when it names another document,
    when its root is not an object, or when it is deeper or longer than the limits; `compose.validate` checks it against the
    JSON Schema meta-schema."""

    model_config = ConfigDict(
        serialize_by_alias=True,
        # The key is `schema`; the field name is read too, so a record revalidates (as `McpAllowEntry`).
        validate_by_name=True,
    )
    _answer_schema_at: ClassVar[str | None] = "schema"

    # A field named `schema` would shadow `BaseModel.schema`: the key stays, the field is renamed.
    json_schema: _JsonObject = Field(alias="schema")
    always: _Flag = False

    @field_validator("json_schema")
    @classmethod
    def _a_closed_object_schema(cls, value: Mapping[str, Any]) -> Mapping[str, Any]:
        if problems := _answer_schema_problems(value):
            raise ValueError("; ".join(problems))
        return value


class AgentSpec(_SpecRecord):
    """What an agent is: the `agent.yaml` schema (design §5 L500–510, §12.2 L1168–1209). It holds no
    secret and no environment detail (design §1 row 19): an unknown key is refused at every level,
    and a secret, URL, connection string, absolute or escaping path or environment reference is
    refused wherever text can hold one. `compose.validate` checks the rest (design §10.3)."""

    _answer_schema_at: ClassVar[str | None] = "output.schema"   # the key check reads a typed answer's schema as a schema

    # Its maps are read-only, and capability config is read-only all the way down (01.03's
    # `_JsonObject`), so a validated spec cannot change (review 01.06 F2).
    spec_version: Literal[1]
    name: _SpecName
    version: _SpecName
    profile: Profile
    # 04.59 / execution requires an explicit internal audience.
    # Keep implicit customer serialization identical to pre-3.1 immutable pins.
    audience: Literal["customer", "internal"] = Field(default="customer", exclude_if=lambda value: value == "customer")
    models: Annotated[dict[_SpecName, ModelRoleSpec], Field(min_length=1), _READ_ONLY, _AS_DICT]
    # Text, or a file in the client package such as `prompts/system.md` (design §12.2 L1178).
    instructions: str = Field(min_length=1)
    skills: tuple[SharedSkillSpec | LocalSkillSpec, ...] = ()
    skill_search: _Flag = True
    # The platform asks the agent for a hidden signal line on each answer (kernel/events/answer_signal.py).
    # Off unless the spec says so, and left out of the dump when off, so a spec from before keeps its bytes and its hash.
    answer_signals: _Flag = Field(default=False, exclude_if=lambda value: value is False)
    # After a long pause (kernel/context/tail.py `RETURN_AFTER`) the part of a conversation before it is sent trimmed: each restated
    # section's newest statement only, old tool results as one line. Off unless the spec says so, and left out of the dump when off.
    trim_on_return: _Flag = Field(default=False, exclude_if=lambda value: value is False)
    # The client's closed list of conversation tags (the person writes it in Settings; the build compiles it in). The agent
    # picks at most one per answer on its signal line; empty, the default, is left out of the dump so an older spec keeps its hash.
    conversation_tags: Annotated[tuple[ConversationTag, ...], Field(max_length=MAX_CONVERSATION_TAGS),
                                 AfterValidator(_unique_tag_ids)] = Field(default=(), exclude_if=lambda value: not value)
    # A typed answer: the JSON Schema an answer that is a JSON object must match (`OutputSpec`). None, the default, is left out
    # of the dump, so a spec from before keeps its bytes and its hash.
    output: OutputSpec | None = Field(default=None, exclude_if=lambda value: value is None)
    tools: ToolModulesSpec = Field(default_factory=ToolModulesSpec)
    mcp: Annotated[dict[_SpecName, McpServerSpec], _READ_ONLY, _AS_DICT] = Field(
        default_factory=dict, validate_default=True
    )
    policy: PolicySpec = Field(default_factory=PolicySpec)
    limits: LimitsSpec = Field(default_factory=LimitsSpec)
    budget: BudgetSpec = Field(default_factory=BudgetSpec)
    # Capability id → its configuration (design §12.2 L1207–1209). The version is the catalog
    # descriptor's (spec 04 README L26–34).
    capabilities: Annotated[
        dict[_SpecName, dict[_ConfigKey, _ConfigValue]],
        BeforeValidator(_thaw),
        AfterValidator(_freeze),
        PlainSerializer(_thaw, return_type=Any),
    ] = Field(default_factory=dict, validate_default=True)

    @field_validator("spec_version", mode="before")
    @classmethod
    def _spec_version_is_an_int(cls, value: object) -> object:
        # `strict` cannot apply to a literal, and `Literal[1]` alone takes True and 1.0.
        if type(value) is not int:
            raise ValueError("spec_version is the integer 1")
        return value

    @field_validator("version", mode="before")
    @classmethod
    def _version_is_text(cls, value: object) -> object:
        # YAML reads `version: 1.0` as a number; the version stays text (review 01.06 F13).
        if not isinstance(value, str):
            raise ValueError('version is text: quote it in YAML, such as version: "1.0"')
        return value

    @model_validator(mode="after")
    def _no_deploy_details(self) -> AgentSpec:
        found = _deploy_details(self.model_dump(mode="json"))
        if found:
            raise ValueError(_DEPLOY_DETAILS + "; ".join(found))
        return self


AssembledAgent.model_rebuild()  # its `output` names `OutputSpec`, defined with the agent spec above

__all__ = [
    "CONTRACTS_VERSION",
    "ANSWER_SCHEMA_MAX_CHARS",
    "ANSWER_SCHEMA_MAX_DEPTH",
    "ConversationTag",
    "MAX_CONVERSATION_TAGS",
    "OutputSpec",
    "TAG_LABEL_CHARS",
    "TAG_MEANING_CHARS",
    # enums
    "ApprovalStatus",
    "AuditMode",
    "BudgetMode",
    "EffectClass",
    "GrantEndReason",
    "LimitReason",
    "OperationStatus",
    "OutcomeKind",
    "PrincipalKind",
    "Profile",
    "RunStatus",
    "TERMINAL_RUN_STATUSES",
    "VerificationStatus",
    # identity and scope
    "Limits",
    "Principal",
    "RunDeps",
    "RunIdentity",
    "RunScope",
    "RunTally",
    "StopSignal",
    # tool path
    "Allow",
    "Approval",
    "ApprovalAlways",
    "ApprovalNever",
    "ApprovalRule",
    "ApprovalWhen",
    "Ask",
    "AuthorizedAction",
    "Cost",
    "DIGEST_INPUTS",
    "Decision",
    "Deny",
    "Lookup",
    "LookupAbsent",
    "LookupFound",
    "LookupIndeterminate",
    "LookupResumable",
    "PreparedAction",
    "ReadAudit",
    "ReviewerRule",
    "ToolCost",
    "ToolDenial",
    "ToolOutcome",
    "ToolSpec",
    # errors
    "AuthorityWidening",
    "Cancelled",
    "Conflict",
    "ConflictKind",
    "ExecutionBusy",
    "GovernanceBypass",
    "GuardViolation",
    "IncompatibleContract",
    "KernelStop",
    "LimitReached",
    "NotFound",
    "SpecRejected",
    "StaleGeneration",
    "StateUnavailable",
    # runs, results and events (01.04)
    "Artifact",
    "BudgetScope",
    "BudgetScopeKey",
    "BudgetScopeKind",
    "ContextLimit",
    "Event",
    "EventDraft",
    "EventType",
    "FitOk",
    "FitResult",
    "MessageRow",
    "Operation",
    "OperationResolution",
    "PolicyRevision",
    "Reservation",
    "ReservationPurpose",
    "ReservationStatus",
    "Run",
    "RunFence",
    "RunRequest",
    "RunResult",
    "RunSegment",
    "SessionGrant",
    "SpecSnapshot",
    "UsageSummary",
    # agent spec (01.06)
    "AgentSpec",
    "BudgetSpec",
    "LimitsSpec",
    "LocalSkillSpec",
    "McpAllowEntry",
    "McpServerSpec",
    "ModelRoleSpec",
    "PolicyApprovalSpec",
    "PolicyControlSpec",
    "PolicySpec",
    "ReviewersSpec",
    "RunLimitsSpec",
    "SharedSkillSpec",
    "ToolModulesSpec",
    # ports and their records, and the errors they raise (01.05)
    "AgentAssembler",
    "ArtifactMissing",
    "ArtifactStore",
    "AssembledAgent",
    "BlobRef",
    "BuildContext",
    "CapabilityStore",
    "CapabilityStoreContext",
    "CapabilityTransaction",
    "CapabilityDescriptor",
    "CapabilityParts",
    "VerificationReader",
    "ContextFitter",
    "ExecFile",
    "ExecLimits",
    "ExecRequest",
    "ExecResult",
    "ExecutionBackend",
    "Exporter",
    "FitRequest",
    "Instruction",
    "OperationReconciler",
    "PendingRejector",
    "Passage",
    "Retriever",
    "Scope",
    "Secret",
    "SecretErrorKind",
    "SecretRef",
    "SecretResolver",
    "SecretUnavailable",
    "SpecRef",
    "ToolBinding",
    "ToolContext",
    "CitationToolContext",
    "CancellationToolContext",
    "ToolsetBinding",
    "TenantScope",
    "UnitOfWork",
    "UnitOfWorkFactory",
]
