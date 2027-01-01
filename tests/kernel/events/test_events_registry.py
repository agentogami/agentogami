"""T02.20, the type registry: one payload schema per `EventType` member (work item 02.20; state-events.md
section 4 "Stage-2 event types" L68; spec 03 section 4.1 L63; spec 01 section 4.2: a new `EventType`
value is a MINOR bump).

No spec line pins a payload field, so a schema is open (it takes any JSON object) until the owner that emits
the type pins its fields when its own item lands: `run.admitted` is the first (02.30). The registry still
names each member explicitly, so a member added without a schema fails here, and `emit` refuses a type with
no schema.
"""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ValidationError

from agentogami.contracts import EventType, LimitReason
from agentogami.kernel.events import registry


def test_every_event_type_has_a_payload_schema() -> None:
    """The registry covers the closed set exactly: a new member needs a schema here (and a golden),
    and a schema for a name outside the set cannot exist."""
    assert set(registry.PAYLOAD_SCHEMAS) == set(EventType)
    for event_type, schema in registry.PAYLOAD_SCHEMAS.items():
        assert isinstance(schema, type) and issubclass(schema, BaseModel), event_type
        assert registry.payload_schema(event_type) is schema


# The types whose emitting owner has pinned their fields (the owner pins them when its item lands): 02.30
# is the first emitter, 02.31 the second, 02.32 the third, 02.33 the fourth, 02.35 the fifth, 02.34 the sixth.
# Every other type stays open.
PINNED = {
    EventType.RUN_ADMITTED, EventType.RUN_CLAIMED, EventType.SEGMENT_STARTED, EventType.RUN_COMPLETED,
    EventType.SEGMENT_ENDED, EventType.RUN_LIMIT_REACHED, EventType.RUN_FAILED, EventType.RUN_INTERRUPTED,
    EventType.RUN_RESUME_REQUESTED, EventType.RUN_CANCEL_REQUESTED, EventType.RUN_CANCELLED,
    EventType.CITATION_EMITTED, EventType.SESSION_ENDED,
    EventType.OPERATION_RESOLVED, EventType.OPERATION_LATE_RECEIPT,
}


def test_payload_schemas_stay_open_until_a_spec_line_pins_a_field() -> None:
    """No field is invented: each schema whose owner has not pinned it takes any JSON object, nested values
    included."""
    payload = {"anything": [1, "two", {"three": None}], "flag": True}
    for event_type in EventType:
        if event_type in PINNED:
            continue
        assert registry.validate_payload(event_type, payload) == payload, event_type
        assert registry.validate_payload(event_type, {}) == {}, event_type


def test_late_receipt_payload_is_closed_and_preserves_bounded_evidence():
    payload = {"status": "succeeded", "kind": "success", "conflict": True,
        "receipt": {"version": 1, "destination": {"saved": True}, "model_result": "saved", "omitted": {}},
        "usage": {"attempt-1": {"amount": 19, "currency": "USD"}}}
    assert registry.validate_payload(EventType.OPERATION_LATE_RECEIPT, payload) == payload
    for invalid in ({}, {**payload, "conflict": "true"}, {**payload, "status": "resolved"},
                    {**payload, "kind": "invented"}, {**payload, "authority": "value-that-must-not-echo"}):
        with pytest.raises(ValidationError) as caught:
            registry.validate_payload(EventType.OPERATION_LATE_RECEIPT, invalid)
        assert "value-that-must-not-echo" not in str(caught.value)


def test_run_admitted_payload_has_strict_optional_trusted_origin() -> None:
    """02.30 pins `run.admitted` (runtime-hosts.md L13 and L83; design section 7.1 L553): the session, the
    spec hash, the core release and the policy revision, and nothing else. An event reaches every viewer of
    the run's stream, so a field added to the emitter (the input, the principal's scopes) is refused by the
    registry, not stored; a missing field or a field of another type is refused too, and the error repeats
    no value."""
    fields = {"session_id": "session-1", "spec_hash": "spec-hash-1", "core_release": "0.3.0", "policy_revision": 7}
    assert registry.PAYLOAD_SCHEMAS[EventType.RUN_ADMITTED] is registry.RunAdmittedPayload
    assert set(registry.RunAdmittedPayload.model_fields) == set(fields) | {"origin", "attachment_refs", "fresh_from", "workspace", "host_body",
                                                                                "carried_files"}
    assert registry.validate_payload(EventType.RUN_ADMITTED, fields) == {**fields, "origin": "unclassified"}
    trusted = {**fields, "origin": "authenticated_human"}
    assert registry.validate_payload(EventType.RUN_ADMITTED, trusted) == trusted
    workspace = {"workspace_id": "ws_0123456789ab", "client_id": "c1", "tenant_id": "t1", "subject_id": "u1", "kind": "user"}
    assert registry.validate_payload(EventType.RUN_ADMITTED, {**trusted, "workspace": workspace}) == {**trusted, "workspace": workspace}
    assert registry.validate_payload(EventType.RUN_ADMITTED, {**trusted, "workspace": None}) == trusted
    assert registry.validate_payload(EventType.RUN_ADMITTED, {**trusted, "carried_files": ["prices.pdf"]}) == {**trusted, "carried_files": ["prices.pdf"]}
    assert registry.validate_payload(EventType.RUN_ADMITTED, {**trusted, "carried_files": []}) == trusted

    refused = [
        {**fields, "input": "value-that-must-not-echo"},
        {**fields, "scopes": ["tools.read"]},
        *({name: value for name, value in fields.items() if name != missing} for missing in fields),
        {**fields, "policy_revision": "7"},
        {**fields, "policy_revision": True},
        {**fields, "policy_revision": -1},
        {**fields, "session_id": 1},
        *({**fields, "origin": origin} for origin in (True, None, "scheduled", "human")),
        *({**fields, "workspace": value} for value in (True, {}, {**workspace, "subject_id": False},
            {**workspace, "workspace_id": "arbitrary"}, {**workspace, "extra": "value-that-must-not-echo"})),
        {},
    ]
    for payload in refused:
        with pytest.raises(ValidationError) as caught:
            registry.validate_payload(EventType.RUN_ADMITTED, payload)
        assert "value-that-must-not-echo" not in str(caught.value), payload


def test_session_ended_payload_is_only_the_scoped_session_name():
    assert registry.validate_payload(EventType.SESSION_ENDED, {"session_id": "session-1"}) == {"session_id": "session-1"}
    for payload in ({}, {"session_id": 1}, {"session_id": ""}, {"session_id": "session-1", "origin": "human"}):
        with pytest.raises(ValidationError):
            registry.validate_payload(EventType.SESSION_ENDED, payload)


@pytest.mark.parametrize(
    ("event_type", "fields"),
    [
        (EventType.RUN_CLAIMED, {"generation": 1, "segment_id": "segment-1", "worker_id": "worker-1"}),
        (EventType.SEGMENT_STARTED, {"segment_id": "segment-1", "generation": 1}),
    ],
    ids=lambda value: value.value if isinstance(value, EventType) else "",
)
def test_claim_payloads_are_exactly_their_fields(event_type: EventType, fields: dict[str, object]) -> None:
    """02.31 pins the claim's two events (runtime-hosts.md section 4 "Transitions", row 1; design section 7.1
    "Claim"): `run.claimed` names the new generation, the new segment and the worker; `segment.started` the
    segment and its generation; nothing else. A field added to the emitter (the input, the principal) is
    refused, as a missing one, a generation that is not a strict int from 1 (a claim always moves a run past
    generation 0), and a name that is not a string; the error repeats no value."""
    schema = registry.PAYLOAD_SCHEMAS[event_type]
    assert set(schema.model_fields) == set(fields), event_type
    assert registry.validate_payload(event_type, fields) == fields

    refused = [
        {**fields, "input": "value-that-must-not-echo"},
        {**fields, "principal": {"subject_id": "value-that-must-not-echo"}},
        *({name: value for name, value in fields.items() if name != missing} for missing in fields),
        {**fields, "generation": "1"},
        {**fields, "generation": True},
        {**fields, "generation": 0},
        {**fields, "segment_id": 1},
        {},
    ]
    if "worker_id" in fields:
        refused.append({**fields, "worker_id": None})
    for payload in refused:
        with pytest.raises(ValidationError) as caught:
            registry.validate_payload(event_type, payload)
        assert "value-that-must-not-echo" not in str(caught.value), payload


@pytest.mark.parametrize(
    ("event_type", "fields"),
    [
        (EventType.RUN_COMPLETED, {"generation": 1, "segment_id": "segment-1"}),
        (EventType.SEGMENT_ENDED, {"segment_id": "segment-1", "generation": 1, "end_reason": "completed"}),
    ],
    ids=lambda value: value.value if isinstance(value, EventType) else "",
)
def test_completion_payloads_are_exactly_their_fields(event_type: EventType, fields: dict[str, object]) -> None:
    """02.32 pins the completion's two events (runtime-hosts.md section 5 row 02.32; design section 7.1
    "Execute"): `run.completed` names the generation and the segment that completed the run; `segment.ended`
    the segment, its generation and why it ended; nothing else, never the output, the input or the principal.
    A field added to the emitter is refused, as a missing one, a generation that is not a strict int from 1
    (a completing worker holds a claim) and a name or reason that is not a string; the error repeats no
    value. `run.completed` may also carry the answer's `signal` (the agent's own estimate, three values from closed
    sets); it is left out when there is none, so a completion without one is exactly the two fields. it may also carry
    `inserted` and `unplaced`, the reply markers runtime placed or removed (call, tool, sha256 and length; tool and reason)."""
    schema = registry.PAYLOAD_SCHEMAS[event_type]
    optional = {"signal", "inserted", "unplaced"} if event_type is EventType.RUN_COMPLETED else set()
    assert set(schema.model_fields) == set(fields) | optional, event_type
    assert registry.validate_payload(event_type, fields) == fields
    if optional:
        signal = {"confidence": "low", "resolved": "no", "sentiment": "neutral"}
        assert registry.validate_payload(event_type, {**fields, "signal": signal}) == {**fields, "signal": signal}
        for bad in ({**signal, "confidence": "sure"}, {**signal, "extra": "x"}, {"confidence": "low"}, "low"):
            with pytest.raises(ValidationError):
                registry.validate_payload(event_type, {**fields, "signal": bad})
        placed = [{"call_id": "c1", "tool": "weekly_report", "sha256": "a" * 64, "chars": 12}]
        unplaced = [{"tool": "lookup_order", "reason": "not_reply_tool"}]
        both = {**fields, "inserted": placed, "unplaced": unplaced}
        assert registry.validate_payload(event_type, both) == both
        for bad in ({"inserted": [{**placed[0], "sha256": "x"}]}, {"inserted": [{**placed[0], "text": "the report"}]},
                    {"unplaced": [{"tool": "t", "reason": "because"}]}):
            with pytest.raises(ValidationError):
                registry.validate_payload(event_type, {**fields, **bad})

    refused = [
        {**fields, "result": "value-that-must-not-echo"},
        {**fields, "input": "value-that-must-not-echo"},
        {**fields, "principal": {"subject_id": "value-that-must-not-echo"}},
        *({name: value for name, value in fields.items() if name != missing} for missing in fields),
        {**fields, "generation": "1"},
        {**fields, "generation": True},
        {**fields, "generation": 0},
        {**fields, "segment_id": 1},
        {},
    ]
    if "end_reason" in fields:
        refused.append({**fields, "end_reason": None})
    for payload in refused:
        with pytest.raises(ValidationError) as caught:
            registry.validate_payload(event_type, payload)
        assert "value-that-must-not-echo" not in str(caught.value), payload


@pytest.mark.parametrize(
    ("event_type", "fields", "bad"),
    [
        (
            EventType.RUN_LIMIT_REACHED,
            {"generation": 1, "segment_id": "segment-1", "limit_reason": "tool_calls"},
            # `limit_scope` is optional (a budget stop's refusing row), and only a `BudgetScopeKind`
            [{"limit_reason": "not_a_reason"}, {"limit_reason": None}, {"limit_reason": 1}, {"limit_reason": ""},
             {"limit_scope": "everyone"}, {"limit_scope": 1}],
        ),
        (
            EventType.RUN_FAILED,
            {"generation": 1, "segment_id": "segment-1", "error": "GuardViolation"},
            # `reason` is optional, and only one of the fixed codes
            [{"error": None}, {"error": 1}, {"reason": "value-that-must-not-echo"}, {"reason": 1}, {"reason": ""}],
        ),
    ],
    ids=lambda value: value.value if isinstance(value, EventType) else "",
)
def test_stop_payloads_are_exactly_their_fields(
    event_type: EventType, fields: dict[str, object], bad: list[dict[str, object]]
) -> None:
    """02.33 pins the two ends it adds (runtime-hosts.md section 5 row 02.33; design section 7.1 "Stopping rule"
    and section 7.6): `run.limit_reached` names the generation, the segment and the limit's reason (a
    `LimitReason`, given as its string, which is how runtime emits it); `run.failed` the generation, the segment
    and the error's class name, and, an optional fixed `reason` code; nothing else, never the partial output, the input
    or an error's message. A field
    added to the emitter is refused, as a missing one, a generation that is not a strict int from 1, a reason
    that is no `LimitReason`, and a name that is not a string; the error repeats no value."""
    schema = registry.PAYLOAD_SCHEMAS[event_type]
    assert schema is not registry.OpenPayload
    # `run.failed` adds one optional field, `reason` (a fixed code), and `run.limit_reached` one, `limit_scope` (the budget
    # row that refused); each written only when set
    optional = {"reason"} if event_type is EventType.RUN_FAILED else {"limit_scope"}
    assert set(schema.model_fields) == set(fields) | optional, event_type
    assert registry.validate_payload(event_type, fields) == fields
    (name,) = optional
    named = {**fields, name: {"reason": "provider_auth", "limit_scope": "principal"}[name]}
    assert registry.validate_payload(event_type, named) == named
    assert registry.validate_payload(event_type, {**fields, name: None}) == fields, f"an absent {name} is no key"

    refused = [
        {**fields, "result": "value-that-must-not-echo"},
        {**fields, "message": "value-that-must-not-echo"},
        {**fields, "input": "value-that-must-not-echo"},
        *({name: value for name, value in fields.items() if name != missing} for missing in fields),
        {**fields, "generation": "1"},
        {**fields, "generation": True},
        {**fields, "generation": 0},
        {**fields, "segment_id": 1},
        *({**fields, **change} for change in bad),
        {},
    ]
    for payload in refused:
        with pytest.raises(ValidationError) as caught:
            registry.validate_payload(event_type, payload)
        assert "value-that-must-not-echo" not in str(caught.value), payload


@pytest.mark.parametrize(
    ("event_type", "fields"),
    [
        (EventType.RUN_CANCEL_REQUESTED, {"generation": 0}),
        (EventType.RUN_CANCELLED, {"generation": 0, "segment_id": None, "superseded_by": None}),
        (EventType.RUN_CANCELLED, {"generation": 3, "segment_id": "segment-2", "superseded_by": None}),
        (EventType.RUN_CANCELLED, {"generation": 2, "segment_id": None, "superseded_by": "run-2"}),
    ],
    ids=["cancel-requested", "cancelled-not-held", "cancelled-by-its-worker-or-recover", "cancelled-superseded"],
)
def test_cancel_payloads_are_exactly_their_fields(event_type: EventType, fields: dict[str, object]) -> None:
    """02.34 pins the two cancel events (design section 7.7; the 02.35 review: one `run.cancelled` payload for every
    path). `run.cancel_requested` names the generation the flagged run is at; `run.cancelled` the generation it
    ended at, the segment that ended with it (`None` when none was open) and the run that superseded it (`None`
    otherwise). An admitted run is at generation 0. Every field is always given; a field added to the emitter is
    refused, as a missing one, a generation that is not a strict int from 0 and a segment or a superseding run
    that is not a string; the error repeats no value."""
    schema = registry.PAYLOAD_SCHEMAS[event_type]
    assert schema is not registry.OpenPayload
    # `run.failed` adds one optional field, `reason` (a fixed code), written only when set
    optional = {"reason"} if event_type is EventType.RUN_FAILED else set()
    assert set(schema.model_fields) == set(fields) | optional, event_type
    assert registry.validate_payload(event_type, fields) == fields
    if optional:
        named = {**fields, "reason": "provider_auth"}
        assert registry.validate_payload(event_type, named) == named
        assert registry.validate_payload(event_type, {**fields, "reason": None}) == fields, "an absent reason is no key"

    refused = [
        {**fields, "actor": {"subject_id": "value-that-must-not-echo"}},
        {**fields, "result": "value-that-must-not-echo"},
        {**fields, "reason": "value-that-must-not-echo"},
        *({name: value for name, value in fields.items() if name != missing} for missing in fields),
        {**fields, "generation": "1"},
        {**fields, "generation": True},
        {**fields, "generation": -1},
        {},
    ]
    if event_type is EventType.RUN_CANCELLED:
        refused += [{**fields, "segment_id": 1}, {**fields, "superseded_by": 2}]
    for payload in refused:
        with pytest.raises(ValidationError) as caught:
            registry.validate_payload(event_type, payload)
        assert "value-that-must-not-echo" not in str(caught.value), payload


@pytest.mark.parametrize(
    ("event_type", "fields"),
    [
        (EventType.RUN_INTERRUPTED, {"generation": 2, "segment_id": "segment-1"}),
        (EventType.RUN_RESUME_REQUESTED, {"generation": 2}),
    ],
    ids=lambda value: value.value if isinstance(value, EventType) else "",
)
def test_recovery_payloads_are_exactly_their_fields(event_type: EventType, fields: dict[str, object]) -> None:
    """02.35 pins the two events of an interrupted run (runtime-hosts.md section 4 "Transitions"; design section
    7.1 L580-582): `run.interrupted` names the generation the recovery moved the run to and the segment it ended;
    `run.resume_requested` the generation; nothing else, never the actor, the input or a result. A field added to
    the emitter is refused, as a missing one, a generation that is not a strict int from 1 and a segment that is
    not a string; the error repeats no value."""
    schema = registry.PAYLOAD_SCHEMAS[event_type]
    assert schema is not registry.OpenPayload
    # `run.failed` adds one optional field, `reason` (a fixed code), written only when set
    optional = {"reason"} if event_type is EventType.RUN_FAILED else set()
    assert set(schema.model_fields) == set(fields) | optional, event_type
    assert registry.validate_payload(event_type, fields) == fields
    if optional:
        named = {**fields, "reason": "provider_auth"}
        assert registry.validate_payload(event_type, named) == named
        assert registry.validate_payload(event_type, {**fields, "reason": None}) == fields, "an absent reason is no key"

    refused = [
        {**fields, "result": "value-that-must-not-echo"},
        {**fields, "actor": {"subject_id": "value-that-must-not-echo"}},
        {**fields, "input": "value-that-must-not-echo"},
        *({name: value for name, value in fields.items() if name != missing} for missing in fields),
        {**fields, "generation": "1"},
        {**fields, "generation": True},
        {**fields, "generation": 0},
        {},
    ]
    if "segment_id" in fields:
        refused.append({**fields, "segment_id": 1})
    for payload in refused:
        with pytest.raises(ValidationError) as caught:
            registry.validate_payload(event_type, payload)
        assert "value-that-must-not-echo" not in str(caught.value), payload


def test_every_limit_reason_passes_the_limit_reached_payload() -> None:
    """Every `LimitReason` runtime can end a run with is accepted as its string (the registry validates in
    Python mode, where a strict enum field would refuse the string runtime emits), and stored as that string."""
    for reason in LimitReason:
        payload = {"generation": 2, "segment_id": "segment-2", "limit_reason": reason.value}
        assert registry.validate_payload(EventType.RUN_LIMIT_REACHED, payload) == payload, reason


def test_unregistered_event_type_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A member whose schema is missing is refused, never written unchecked."""
    monkeypatch.delitem(registry.PAYLOAD_SCHEMAS, EventType.RUN_ADMITTED)
    with pytest.raises(registry.UnregisteredEventType, match="run.admitted"):
        registry.payload_schema(EventType.RUN_ADMITTED)
    with pytest.raises(registry.UnregisteredEventType):
        registry.validate_payload(EventType.RUN_ADMITTED, {})


def test_payload_failing_its_schema_is_refused_without_echoing_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Once an owner pins a field, a payload without it is refused, and the error does not repeat the
    payload's values."""

    class Pinned(registry.OpenPayload):
        reason: str

    monkeypatch.setitem(registry.PAYLOAD_SCHEMAS, EventType.TOOL_DENIED, Pinned)
    with pytest.raises(ValidationError) as caught:
        registry.validate_payload(EventType.TOOL_DENIED, {"other": "value-that-must-not-echo"})
    assert "value-that-must-not-echo" not in str(caught.value)
    assert registry.validate_payload(EventType.TOOL_DENIED, {"reason": "not allowed"}) == {"reason": "not allowed"}
