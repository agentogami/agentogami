"""The event type registry: one payload schema for each `EventType` member (work item 02.20;
state-events.md section 4 "Stage-2 event types" L68: "owners emit them and events registers each type
with its payload schema"; spec 01 section 4.2: a new `EventType` value is a MINOR bump).

`emit` validates every payload against its type's schema here and refuses a type with no schema, so
an undeclared payload is never written. No spec line pins a payload field: the owner lines below
name the types and who emits them, not what their payloads hold. So a schema is `OpenPayload`,
which takes any JSON object, until the owner that emits the type replaces its entry with a model of its
own fields when its item lands (`extra` stays allowed only for a field still open). `run.admitted` is
the first one pinned, by runtime's `start` (02.30); `run.claimed` and `segment.started` follow, by runtime's
`claim` (02.31), `run.completed` and `segment.ended` by runtime's `execute` (02.32), and `run.limit_reached` and
`run.failed` by the segment's end (02.33), `run.interrupted` and `run.resume_requested` by runtime's `recover` and
`resume` (02.35), and `run.cancel_requested` and `run.cancelled` by runtime's `cancel` (02.34; `run.cancelled` has one
payload for every path that ends a run `cancelled`). The test `test_every_event_type_has_a_payload_schema` fails when a member has no entry.

Pattern from hermes-agent@0a374d167 tui_gateway/contracts/registry.py:event and check_payload
(L70-74, L129-142: a declared payload model per event name, validated when it is emitted) and
tui_gateway/contracts/base.py:Payload (L16-17, L45-48: payload models allow extra keys only while a
field is open), with changes: the names are the closed `EventType` set, so the table is keyed by the
member, and a violation is refused (raised to `emit`'s caller, so the unit of work rolls back) where
Hermes logs it outside its test suite (registry.py:_report, L88-91).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer

from agentogami.contracts import BudgetScopeKind, Cost, EventType, JsonValue, LimitReason, OperationResolution
from agentogami.kernel.events.answer_signal import AnswerSignal
from agentogami.kernel.events.result_insert import Placed, Unplaced
from agentogami.kernel.events.attachment_limits import MAX_ATTACHMENTS_ELEVATED

__all__ = [
    "PAYLOAD_SCHEMAS", "OpenPayload", "RunAdmittedPayload", "RunCancelRequestedPayload", "RunCancelledPayload",
    "RunClaimedPayload", "RunCompletedPayload", "RunFailedPayload", "RunInterruptedPayload", "RunLimitReachedPayload",
    "RunResumeRequestedPayload", "SegmentEndedPayload", "SegmentStartedPayload", "UnregisteredEventType",
    "payload_schema", "validate_payload",
    "BYOK_KEY_UNAVAILABLE", "CitationPayload", "MODEL_SETTINGS_REFUSED", "OUTPUT_INVALID", "SessionEndedPayload", "PROVIDER_AUTH", "PROVIDER_POLICY", "PROVIDER_UNAVAILABLE", "RUN_FAILURE_REASONS", "RunFailureReason",
    "SHOWN_FAILURE_REASONS", "ShownFailureReason",
]


class UnregisteredEventType(ValueError):
    """`emit` was given a type with no payload schema: refused, nothing is queued."""


class OpenPayload(BaseModel):
    """A payload schema whose fields no spec line pins yet: any JSON object. A validation error never
    repeats the payload's values (`hide_input_in_errors`): an error message can reach a log."""

    model_config = ConfigDict(extra="allow", frozen=True, hide_input_in_errors=True)


class WorkspaceAttribution(BaseModel):
    """05.19: private host-verified destination, stored atomically by runtime."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)
    workspace_id: str = Field(pattern=r"^ws_[0-9a-f]{12}$")
    client_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    subject_id: str = Field(min_length=1)
    kind: Literal["user", "service", "trigger"]


class RunAdmittedPayload(BaseModel):
    """`run.admitted`, emitted by runtime's `start` in the transaction that inserts the run (02.30; design
    section 7.1 L553): the session, spec, release, policy revision and (03.30) trusted start origin.
    Old rows default to unclassified. An event reaches every viewer of the run's stream, so it never carries the input or
    the principal's scopes: a field added to the emitter is refused here (`extra="forbid"`), not stored.
    The values are strict (a revision of `"7"` or `True` is refused rather than converted), like
    `RunIdentity.policy_revision`, so what is stored is what was given."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)

    session_id: str
    spec_hash: str
    core_release: str
    policy_revision: int = Field(ge=0)
    # 03.30: old rows lack provenance and cannot confer session authority.
    origin: Literal["authenticated_human", "unclassified"] = "unclassified"
    attachment_refs: list[Annotated[str, Field(strict=True, min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$")]] = Field(
        default_factory=list, max_length=MAX_ATTACHMENTS_ELEVATED)
    fresh_from: str | None = None  # 03.17: scoped source only, never outcomes or caller history
    workspace: WorkspaceAttribution | None = None
    # W1: the worker a run was admitted and leased to in one unit, for a trusted host body (`Runtime.run_body`). Recovery
    # ends such a run `cancelled`, never `interrupted`: an explicit resume would hand it to a worker's agent loop.
    host_body: str | None = Field(default=None, min_length=1, max_length=128)
    # The names of files the person holds ready for another conversation (Home's message box): a label for this turn, never a reference
    # to an artifact and nothing this run can read.
    carried_files: list[str] = Field(default_factory=list, max_length=64)


class SessionEndedPayload(BaseModel):
    """03.30: immutable runtime evidence; later decisions cannot recreate grants."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)
    session_id: str = Field(min_length=1)


class RunClaimedPayload(BaseModel):
    """`run.claimed`, emitted by runtime's `claim` in the transaction that moves the run `running` (02.31;
    runtime-hosts.md section 4 "Transitions", row 1; design section 7.1 "Claim" L555): the generation the claim
    moved the run to, the segment it opened and the worker that holds it, exactly these fields, strict, as
    `RunAdmittedPayload`. A claim always moves a run past generation 0, so the generation is at least 1."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)

    generation: int = Field(ge=1)
    segment_id: str
    worker_id: str


class SegmentStartedPayload(BaseModel):
    """`segment.started`, emitted by runtime's `claim` with `run.claimed` (02.31; design section 7.1 "Claim":
    each claim opens a new segment): the segment and its generation, exactly these fields, strict."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)

    segment_id: str
    generation: int = Field(ge=1)


class RunCompletedPayload(BaseModel):
    """`run.completed`, emitted by runtime's `execute` in the transaction that moves the run `completed` (02.32;
    runtime-hosts.md section 5 row 02.32; design section 7.1 "Execute"): the generation that completed the run
    and its segment, exactly these fields, strict, as `RunClaimedPayload`. The run's output is its row's
    `result`, read through the API by whoever may see it; it never rides an event, which every viewer of the
    run's stream reads.

    `signal` is the answer signal of an agent whose spec asks for it (`answer_signal.py`): the three values the model
    wrote on the answer's last line, which runtime took out of the answer. The agent's own estimate, never a measurement.

    `inserted` lists each reply marker runtime replaced with a tool's text result of this run (the call, the tool, the
    inserted text's sha256 and length), and `unplaced` each one it removed and why; both left out when empty."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)

    generation: int = Field(ge=1)
    segment_id: str
    signal: AnswerSignal | None = Field(default=None, exclude_if=lambda value: value is None)
    # The reply markers runtime replaced with a tool's text result of this run, and those it removed (`result_insert.py`)
    inserted: list[Placed] | None = Field(default=None, exclude_if=lambda value: value is None)
    unplaced: list[Unplaced] | None = Field(default=None, exclude_if=lambda value: value is None)


class RunLimitReachedPayload(BaseModel):
    """`run.limit_reached`, emitted by runtime's `execute` in the transaction that ends the segment at a limit
    (02.33; design section 7.1 "Stopping rule" and section 7.6): the generation and the segment that ended the
    run, and why (`limit_reason`, a `LimitReason`), exactly these fields, strict, as `RunCompletedPayload`. The
    run's partial output is its row's `result`, read through the API by whoever may see it; it never rides an
    event, which every viewer of the run's stream reads.

    The deadline sweep (02.41) also emits it, for an `interrupted` run past its deadline: `generation` is then the
    run's generation after `recover`, the ended segment's generation + 1, and `segment_id` is that segment.

    The registry validates in Python mode (`validate_payload`), where a strict enum field takes only the member
    itself; runtime emits the reason as its string (`LimitReason.value`), so `limit_reason` is the one field that
    is not strict: it takes a member or a member's string, and refuses any other value. `limit_scope` (optional) is read
    the same way."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)

    generation: int = Field(ge=1)
    segment_id: str
    limit_reason: LimitReason = Field(strict=False)
    # Production 2026-12-11: for `budget`, the row that refused when the brake named it (`Refused.scope`: `deployment`,
    # the deployment's day; `principal`, the person's day; `root_run` or `child_run`, the run's own allowance); absent otherwise
    limit_scope: BudgetScopeKind | None = Field(default=None, strict=False)

    @model_serializer(mode="wrap")
    def _without_unnamed_scope(self, handler):
        # A stop with no named row is written and read exactly as before the field existed (no `limit_scope: null`)
        data = handler(self)
        if data.get("limit_scope") is None:
            data.pop("limit_scope", None)
        return data


PROVIDER_AUTH = "provider_auth"
"""The model provider refused the account or the key (HTTP 401 or 403, typed `Fatal(auth)` by the gateway): retrying
the same request does not help, someone has to check the provider account."""

PROVIDER_POLICY = "provider_policy"
"""The model provider's safety or policy system refused the request (typed `Fatal(policy)` by the gateway, from the
structure of its error): the same words would be refused again, so they are never sent again by the platform
(`runtime/failed_turns.py`)."""

PROVIDER_UNAVAILABLE = "provider_unavailable"
"""The model provider failed this request for a while (typed `Transient` by the gateway: a server error, an overload, a rate
limit, a timeout or a cut connection) and the gateway's own retries ran out. The same request may pass later: a self-test runs its
case once more after a wait (`hosts/quality_driver.py`). Kernel-only, like `provider_policy`: hosts leave it out of their wire."""

BYOK_KEY_UNAVAILABLE = "byok_key_unavailable"
"""The agent runs on its owner's own provider key, and that key is missing, no longer opens, or is not allowed here
(`hosts/byok_runtime.py:ByokKeyUnavailable`, at assembly or before an attempt): nothing was sent, on any key. Retrying does not
help until the owner adds or fixes the key in Models & Providers."""

MODEL_SETTINGS_REFUSED = "model_settings_refused"
"""The agent's own model settings (Models & Providers) cannot run here: a model this deployment does not serve, a model that is
not a chat model, a local model on Cloud, a thinking level the model cannot take (`kernel/compose/composer.py:ModelSettingsRefused`).
Nothing was sent. Retrying does not help until the owner chooses another setting."""

OUTPUT_INVALID = "output_invalid"
"""The agent's answer is typed (`AgentSpec.output`) and did not match its schema within the run's output retries, or no
longer matched it after redaction (`kernel/events/answer_schema.py:OutputInvalid`). No answer is stored. Kernel-only, like
`provider_policy`: hosts leave it out of their wire, and a person reads the page's failure line."""

RunFailureReason = Literal["provider_auth", "provider_policy", "provider_unavailable", "byok_key_unavailable", "model_settings_refused",
                           "output_invalid"]
"""The reason codes a `run.failed` event may carry. The error's own typed class sets one
(`gateway/errors.py:GatewayError.run_failure_reason`); runtime copies it only when it is one of these."""

RUN_FAILURE_REASONS: frozenset[str] = frozenset({PROVIDER_AUTH, PROVIDER_POLICY, PROVIDER_UNAVAILABLE, BYOK_KEY_UNAVAILABLE,
                                                  MODEL_SETTINGS_REFUSED, OUTPUT_INVALID})

ShownFailureReason = Literal["provider_auth", "byok_key_unavailable", "model_settings_refused"]
"""The reason codes a host shows (Studio's run result, the Go live first-chat check): 's. `provider_policy` is
the kernel's own, for the carry; hosts leave it out, so their wire is unchanged."""

SHOWN_FAILURE_REASONS: frozenset[str] = frozenset({PROVIDER_AUTH, BYOK_KEY_UNAVAILABLE, MODEL_SETTINGS_REFUSED})


class RunFailedPayload(BaseModel):
    """`run.failed`, emitted by runtime's `execute` in the transaction that ends the segment with the run failed
    (02.33; design section 7.1 "Ending a segment"): the generation and the segment that ended the run, and the
    error as its class name only (`pending_calls` for a run that ended with a call unanswered), exactly these
    fields, strict, as `RunCompletedPayload`. Never the error's message, which may name a path, a value or a
    secret, and never the run's partial output or input: an event reaches every viewer of the run's stream.

    `reason` (added with a default): a fixed code of `RUN_FAILURE_REASONS` when the error's typed class names one
    (`provider_auth`: the provider refused the account or the key), else absent; the key is written only when set, so
    every other run's event is what it was."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)

    generation: int = Field(ge=1)
    segment_id: str
    error: str
    reason: RunFailureReason | None = None


class RunInterruptedPayload(BaseModel):
    """`run.interrupted`, emitted by runtime's `recover` in the transaction that takes back a run whose lease ran
    out (02.35; design section 7.1 L580-582): the generation the recovery moved the run to (the old worker's
    plus one, which fences it) and the segment it ended, exactly these fields, strict, as `RunCompletedPayload`.
    A recovery that finds the run flagged for cancel emits `run.cancelled` instead (`RunCancelledPayload`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)

    generation: int = Field(ge=1)
    segment_id: str


class RunResumeRequestedPayload(BaseModel):
    """`run.resume_requested`, emitted by runtime's `resume` in the transaction that marks an `interrupted` run
    for the next claim (02.35): the generation the run is at, exactly this field, strict. No segment is
    open while a run is interrupted, and the actor and the reason are never named (an event reaches every viewer
    of the run's stream)."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)

    generation: int = Field(ge=1)


class RunCancelRequestedPayload(BaseModel):
    """`run.cancel_requested`, emitted by runtime's `cancel` for each run of the tree it flags, in the transaction that
    sets the flag (02.34; design section 7.7): the generation the run is at, exactly this field, strict. An admitted
    run is at generation 0. The actor is never named (an event reaches every viewer of the run's stream)."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)

    generation: int = Field(ge=0)


class RunCancelledPayload(BaseModel):
    """`run.cancelled`, the one payload of every path that ends a run `cancelled` (02.34; design section 7.7): the
    generation the run ended at, the segment that ended with it (`None` when no segment was open: a run no worker held,
    cancelled by `cancel` or superseded by `start`), and the run that superseded it (`None` for every other path),
    exactly these fields, strict, each always given. The worker's end and `recover` name their segment; `recover` names
    the generation it moved the run to. Never the actor, the input or the partial output."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)

    generation: int = Field(ge=0)
    segment_id: str | None
    superseded_by: str | None


class SegmentEndedPayload(BaseModel):
    """`segment.ended`, emitted when a segment ends (02.32: by runtime's `execute` with `run.completed`, its
    reason `completed`; 02.33 adds the other ends): the segment, its generation and the reason it ended
    (`run_segments.end_reason`), exactly these fields, strict."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)

    segment_id: str
    generation: int = Field(ge=1)
    end_reason: str


class OperationResolvedPayload(BaseModel):
    """03.15: stream-safe resolution; evidence and resolver remain in the scoped operator view."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    resolution: OperationResolution


class OperationLateReceiptPayload(BaseModel):
    """03.16: bounded evidence; flags disagreements without replacing final truth."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)
    status: Literal["succeeded", "failed", "unknown"]
    kind: Literal["success", "no_effect_failure", "uncertain"]
    receipt: dict[str, JsonValue]
    conflict: bool
    usage: dict[str, Cost | None]


class CitationPayload(BaseModel):
    """04.31: dispatch-owned source attribution, with no content or caller-supplied identity.

    `in_view`: a document the engine placed whole in the run's prompt (`context/tail.py`), not one a tool returned; left out when false."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)
    source_id: str
    source: str
    tool: str
    tool_call_id: str
    in_view: bool = Field(default=False, exclude_if=lambda value: value is False)


# The owner line of each type is where it is named; none of them names a payload field.
PAYLOAD_SCHEMAS: dict[EventType, type[BaseModel]] = {
    # runtime (state-events.md L68; run.admitted also runtime-hosts.md L13 and L83, design section 7.1 L553)
    EventType.RUN_ADMITTED: RunAdmittedPayload,
    EventType.RUN_CLAIMED: RunClaimedPayload,  # 02.31
    EventType.RUN_INTERRUPTED: RunInterruptedPayload,  # 02.35
    EventType.RUN_RESUME_REQUESTED: RunResumeRequestedPayload,  # 02.35
    EventType.RUN_CANCEL_REQUESTED: RunCancelRequestedPayload,  # 02.34
    EventType.RUN_COMPLETED: RunCompletedPayload,  # 02.32
    EventType.RUN_FAILED: RunFailedPayload,  # 02.33
    EventType.RUN_LIMIT_REACHED: RunLimitReachedPayload,  # 02.33
    EventType.RUN_CANCELLED: RunCancelledPayload,  # 02.34
    EventType.SEGMENT_STARTED: SegmentStartedPayload,  # 02.31
    EventType.SEGMENT_ENDED: SegmentEndedPayload,  # 02.32
    # gateway and budget (state-events.md L68; gateway-budget.md L48 and L59)
    EventType.ATTEMPT_ADMITTED: OpenPayload,
    # `usage` holds `input_tokens`, `output_tokens`, `cache_read_tokens` and `cache_write_tokens`. `input_tokens` INCLUDES
    # the cache reads and cache writes, on both wires (the SDK's count, not a provider's own field): the uncached input is
    # `input_tokens - cache_read_tokens - cache_write_tokens` (`gateway/cache_metrics.py:settlement_usage`).
    EventType.ATTEMPT_SETTLED: OpenPayload,
    EventType.BUDGET_OVERRUN: OpenPayload,
    EventType.HOLD_RELEASED: OpenPayload,  # H1-07: released, currency, operator, reason
    EventType.ATTEMPT_UNSETTLED: OpenPayload,  # Bound, currency
    EventType.LIMIT_REACHED: OpenPayload,
    EventType.PROGRESS_NOTICE: OpenPayload,
    # dispatch (state-events.md L68; dispatch-policy.md L59; tool.audited is the read audit that 02.71
    # names, queued in the run's tally and committed at runtime's checkpoint)
    EventType.TOOL_DENIED: OpenPayload,
    EventType.TOOL_AUDITED: OpenPayload,
    EventType.ARTIFACT_STORED: OpenPayload,
    # spec 03 section 4.1 L63 (its items emit them; L129 for approval.requested)
    EventType.APPROVAL_REQUESTED: OpenPayload,
    EventType.APPROVAL_DECIDED: OpenPayload,
    EventType.OPERATION_ADMITTED: OpenPayload,
    EventType.OPERATION_ATTEMPT: OpenPayload,
    EventType.OPERATION_REJECTED: OpenPayload,
    EventType.OPERATION_OUTCOME: OpenPayload,
    EventType.OPERATION_LATE_RECEIPT: OperationLateReceiptPayload,
    EventType.OPERATION_RESOLVED: OperationResolvedPayload,
    EventType.CITATION_EMITTED: CitationPayload,
    EventType.SESSION_ENDED: SessionEndedPayload,
}


def payload_schema(event_type: EventType) -> type[BaseModel]:
    """The schema registered for `event_type`; `UnregisteredEventType` if there is none."""
    schema = PAYLOAD_SCHEMAS.get(event_type)
    if schema is None:
        raise UnregisteredEventType(f"event type {event_type.value!r} has no payload schema: it cannot be emitted")
    return schema


def validate_payload(event_type: EventType, payload: Mapping[str, Any]) -> dict[str, Any]:
    """`payload` validated against its type's schema, as the JSON object to store. Raises
    `UnregisteredEventType`, or pydantic's `ValidationError` (a `ValueError`) without the input."""
    result = payload_schema(event_type).model_validate(payload).model_dump(mode="json")
    if event_type is EventType.RUN_ADMITTED and not result["attachment_refs"]:
        result.pop("attachment_refs")  # old/empty events retain their exact shape
    if event_type == EventType.RUN_ADMITTED and result.get("fresh_from") is None:
        result.pop("fresh_from", None)  # preserve the wire shape of ordinary/older admissions
    if event_type == EventType.RUN_ADMITTED and result.get("workspace") is None:
        result.pop("workspace", None)
    if event_type == EventType.RUN_ADMITTED and result.get("host_body") is None:
        result.pop("host_body", None)   # W1: only a host body's admission carries the marker
    if event_type == EventType.RUN_ADMITTED and not result["carried_files"]:
        result.pop("carried_files")     # only a Home turn with files names them
    if event_type == EventType.RUN_FAILED and result.get("reason") is None:
        result.pop("reason", None)      # Only a run failed for a named reason carries one
    return result
