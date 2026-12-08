"""The kernel's run, result and event contracts, and the §8.1 row shapes (work item 01.04; spec 01
§4.1 "Runs and events" and "Row shapes" rows, §4.2; design §5 L458–487, §7.1, §7.8 L749–769, §8.1
L775–798, §9.3; spec 02 state-events.md §4 for the stage-2 columns).

Contracts carry no behaviour (spec 01 §4.1), so these are unit tests on the records. The expected
values are literals from the design and the specs, never recomputed from the module.
"""

from __future__ import annotations

import ast
import datetime as dt
import operator
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from agentogami import contracts as c

NOW = dt.datetime(2026, 10, 12, 9, 0, tzinfo=dt.timezone.utc)
DEADLINE = dt.datetime(2026, 10, 15, 12, 0, tzinfo=dt.timezone.utc)
NAIVE = dt.datetime(2026, 10, 12, 9, 0)

# sha256 of the empty string and of "abc": well-formed digests (64 lowercase hex characters).
DIGEST = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
FINGERPRINT = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"

# ---------------------------------------------------------------------------------------------
# T01.04: the status sets and LimitReason equal design §5 (FINAL_DESIGN_merged.md), value for value.
# ---------------------------------------------------------------------------------------------

DESIGN_RUN_STATUSES = {
    "admitted", "running", "waiting_approval",  # L466
    "interrupted", "needs_reconciliation",  # L467, "# nonterminal"
    "completed", "failed", "cancelled", "limit_reached",  # L468
}
DESIGN_TERMINAL_RUN_STATUSES = {"completed", "failed", "cancelled", "limit_reached"}  # L468; §7.1 "Ending a segment"
DESIGN_OPERATION_STATUSES = {
    "awaiting_approval", "admitted",  # L454
    "succeeded", "failed",  # L455
    "unknown", "resolved",  # L456
    "rejected",  # L457
}
DESIGN_APPROVAL_STATUSES = {"pending", "approved", "denied", "expired", "superseded", "consumed"}  # L451
DESIGN_LIMIT_REASONS = {
    "budget", "model_requests", "tool_calls", "active_time",  # L474
    "deadline", "depth", "context", "denials",  # L475
}
D073_LIMIT_REASON = "no_progress"  # The design's list predates it; spec 01 §4.1 holds nine


def test_status_sets_match_design():
    """T01.04 (spec 01 §5 row 01.04; design §5 L451–475): `RunStatus`, `OperationStatus`,
    `ApprovalStatus`, the terminal set and `LimitReason` equal the design's sets (`LimitReason` plus
    's `no_progress`), and the new records accept exactly those sets and nothing else: a value
    outside them fails to parse wherever a record holds the status or the reason."""
    assert {status.value for status in c.RunStatus} == DESIGN_RUN_STATUSES
    assert {status.value for status in c.TERMINAL_RUN_STATUSES} == DESIGN_TERMINAL_RUN_STATUSES
    assert {status.value for status in c.OperationStatus} == DESIGN_OPERATION_STATUSES
    assert {status.value for status in c.ApprovalStatus} == DESIGN_APPROVAL_STATUSES
    assert {reason.value for reason in c.LimitReason} == DESIGN_LIMIT_REASONS | {D073_LIMIT_REASON}
    assert DESIGN_TERMINAL_RUN_STATUSES < DESIGN_RUN_STATUSES

    # The records read the same sets. A non-terminal status carries no limit reason, and a
    # `limit_reached` run always carries one (`test_a_limit_reason_goes_with_limit_reached`).
    for status in DESIGN_RUN_STATUSES:
        reason = "budget" if status == "limit_reached" else None
        assert _run(status=status, limit_reason=reason).status.value == status
        assert _run_result(status=status, limit_reason=reason).status.value == status
    for reason in DESIGN_LIMIT_REASONS | {D073_LIMIT_REASON}:
        assert _run(status="limit_reached", limit_reason=reason).limit_reason.value == reason
        assert _run_result(status="limit_reached", limit_reason=reason).limit_reason.value == reason
    for status in DESIGN_OPERATION_STATUSES:
        assert _operation(**_resolved_if(status)).status.value == status
    for status in DESIGN_APPROVAL_STATUSES:
        assert c.Approval.model_validate({**_approval(), "status": status}).status.value == status

    for bad in ("done", "stopped", "Completed", "limit-reached", "", "paused"):
        with pytest.raises(ValidationError):
            _run(status=bad)
        with pytest.raises(ValidationError):
            _run_result(status=bad)
    for bad in ("done", "pending", "approved", "Succeeded", ""):
        with pytest.raises(ValidationError):
            _operation(status=bad)
    for bad in ("tokens", "Budget", "timeout", "", "context_window"):
        with pytest.raises(ValidationError):
            _run_result(status="limit_reached", limit_reason=bad)
        with pytest.raises(ValidationError):
            _run(status="limit_reached", limit_reason=bad)


def _resolved_if(status: str) -> dict:
    """An operation in `status`; a `resolved` one carries its resolution, evidence and actor."""
    extra = {"resolution": "applied", "evidence": "checked the CRM", "resolved_by": "operator-1"}
    return {"status": status, **(extra if status == "resolved" else {})}


# ---------------------------------------------------------------------------------------------
# Builders: each returns a valid record, the shape the kernel stores or sends it in.
# ---------------------------------------------------------------------------------------------


def _principal(**changes: object) -> c.Principal:
    fields = dict(client_id="acme", tenant_id="acme-north", subject_id="user-1", kind="user", scopes={"crm.read"})
    return c.Principal(**{**fields, **changes})


def _usage(**changes: object) -> c.UsageSummary:
    fields = dict(settled=c.Cost(amount=1_500_000, currency="USD"), held=c.Cost(amount=250_000, currency="USD"))
    return c.UsageSummary(**{**fields, **changes})


def _run_request(**changes: object) -> c.RunRequest:
    fields = dict(
        client_id="acme", principal=_principal(), request_key="req-1", fingerprint=FINGERPRINT,
        session_id="session-1", input="Why is pump 7 vibrating?", supersede=False,
    )
    return c.RunRequest(**{**fields, **changes})


def _run_result(**changes: object) -> c.RunResult:
    fields = dict(
        run_id="run-1", status="completed", output="Pump 7 has a worn bearing.", partial=None, limit_reason=None,
        verification_status="not_requested", pending_approvals=(), unresolved_operations=(), usage=_usage(),
    )
    return c.RunResult(**{**fields, **changes})


EVENT = dict(
    schema_version=1, event_id="evt-1", seq=1, ts=NOW, type="run.admitted", client_id="acme", session_id="session-1",
    run_id="run-1", segment_id=None, root_run_id="run-1", parent_run_id=None, op_id=None, attempt_id=None,
    payload={"status": "admitted"},
)


def _event(**changes: object) -> c.Event:
    return c.Event(**{**EVENT, **changes})


# Batch-1 review I-1/fix 3: what `emit(uow, EventDraft)` takes, and the fence a fenced write takes.
EVENT_DRAFT = dict(
    type="run.admitted", run_id="run-1", segment_id=None, op_id=None, attempt_id=None, payload={"status": "admitted"},
)


def _event_draft(**changes: object) -> c.EventDraft:
    return c.EventDraft(**{**EVENT_DRAFT, **changes})


def _run_fence(**changes: object) -> c.RunFence:
    return c.RunFence(**{**dict(run_id="run-1", generation=1), **changes})


def _fit_ok() -> c.FitOk:
    return c.FitOk()


def _context_limit() -> c.ContextLimit:
    return c.ContextLimit(needed=210_000, available=200_000)


ROW = dict(client_id="acme", tenant_id="acme-north", created_at=NOW)
LIMITS = dict(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=2_000_000)


def _scope(**changes: object) -> c.RunScope:
    fields = dict(allowed_tools=frozenset({"crm.get_contact"}), limits=c.Limits(**LIMITS), depth=0, deadline=DEADLINE)
    return c.RunScope(**{**fields, **changes})


def _run(**changes: object) -> c.Run:
    fields = dict(
        **ROW, run_id="run-1", session_id="session-1", root_run_id="run-1", parent_run_id=None, status="running",
        limit_reason=None, stop_reason=None, spec_hash="spec-h1", core_release="0.1.0", principal=_principal(),
        scope=_scope(), deadline=DEADLINE, policy_revision=1, input="Why is pump 7 vibrating?", result=None,
        active_time_s=12.5, active_since=NOW, cancel_requested=False, generation=1, lease_owner="worker-1",
        lease_expires_at=NOW + dt.timedelta(seconds=30), revision=3, resume_requested=False, policy_denials=0,
        mode="work",
    )
    return c.Run(**{**fields, **changes})


def _segment(**changes: object) -> c.RunSegment:
    fields = dict(
        **ROW, segment_id="segment-1", run_id="run-1", generation=1, sdk_run_id="0192f0c4-sdk", worker="worker-1",
        started_at=NOW, ended_at=None, end_reason=None,
    )
    return c.RunSegment(**{**fields, **changes})


MESSAGE = {
    "kind": "response", "model_name": "claude-sonnet-5-5", "timestamp": "2026-10-12T09:00:01Z",
    "parts": [{"part_kind": "tool-call", "tool_name": "crm.get_contact", "args": {"id": "c-9"}, "tool_call_id": "call-1"}],
}


def _message_row(**changes: object) -> c.MessageRow:
    fields = dict(
        **ROW, run_id="run-1", idx=1, session_id="session-1", segment_id="segment-1", payload=MESSAGE,
        sdk_version="1.107.1", tool_call_ids=("call-1",),
    )
    return c.MessageRow(**{**fields, **changes})


def _operation(**changes: object) -> c.Operation:
    fields = dict(
        **ROW, op_id="op-1", run_id="run-1", tool_call_id="call-2", tool="workorders.create", tool_version="1",
        effect="write_reconcilable", args={"asset_id": "42", "summary": "Replace the filter", "priority": "high"},
        resource_key="acme:asset:42", preconditions={}, description="Create a high work order for asset 42",
        digest=DIGEST, idempotency_key="op-1", status="succeeded", approval_id="appr-1", grant_id=None, generation=1,
        receipt={"id": "wo-7"}, result_ref=None, reason=None, resolution=None, evidence=None, resolved_by=None,
        admitted_at=NOW, completed_at=NOW, resolved_at=None,
    )
    return c.Operation(**{**fields, **changes})


def _approval() -> dict:
    return dict(
        approval_id="appr-1", op_id="op-1", digest=DIGEST, tool_version="1", requested_by="user-1",
        reviewers={"roles": ["approver"], "count": 1}, decided_by=None, policy_revision=1, expires_at=DEADLINE,
        revision=0, status="pending",
    )


def _artifact(**changes: object) -> c.Artifact:
    fields = dict(
        **ROW, artifact_id="art-1", name="k3J9xQ2mR7vT", sha256=DIGEST, size=48_213, media_type="application/json",
        data_class="tool_result", owner="user-1", run_id="run-1", tool_call_id="call-1",
    )
    return c.Artifact(**{**fields, **changes})


def _policy_revision(**changes: object) -> c.PolicyRevision:
    fields = dict(
        **ROW, revision=4, content_hash=DIGEST, content={"deny": {"effects": ["write_unsafe"]}}, author="operator-1",
        effective_at=NOW,
    )
    return c.PolicyRevision(**{**fields, **changes})


def _scope_key(**changes: object) -> c.BudgetScopeKey:
    return c.BudgetScopeKey(**{**dict(kind="root_run", key="run-1", period="run"), **changes})


def _budget_scope(**changes: object) -> c.BudgetScope:
    fields = dict(
        **ROW, kind="root_run", key="run-1", period="run", allowance=c.Cost(amount=2_000_000, currency="USD"),
        settled=c.Cost(amount=1_500_000, currency="USD"), held=c.Cost(amount=250_000, currency="USD"),
        max_model_requests=40, max_tool_calls=80, model_requests=7, tool_calls=12,
        recent_fingerprints=(("call-fp-1", "result-fp-1"), ("call-fp-2", "result-fp-2")),
    )
    return c.BudgetScope(**{**fields, **changes})


def _reservation(**changes: object) -> c.Reservation:
    fields = dict(
        **ROW, attempt_id="attempt-1", run_id="run-1", root_run_id="run-1", segment_id="segment-1", generation=1,
        purpose="main", role="main", model="anthropic:claude-sonnet-5-5",
        bound=c.Cost(amount=300_000, currency="USD"), held=c.Cost(amount=300_000, currency="USD"), actual=None,
        scopes=(_scope_key(), _scope_key(kind="deployment", key="acme", period="2026-10-12")), status="held",
    )
    return c.Reservation(**{**fields, **changes})


def _spec_snapshot(**changes: object) -> c.SpecSnapshot:
    fields = dict(
        **ROW, spec_hash="spec-h1", spec={"name": "acme-assistant", "version": "3", "profile": "assist"},
        report={"write_tools": [], "warnings": []}, core_release="0.1.0",
    )
    return c.SpecSnapshot(**{**fields, **changes})


# Every new record, built valid. `ContextLimit` and `FitOk` are the two variants of `FitResult`.
RECORDS = [
    pytest.param(_run_request, id="RunRequest"),
    pytest.param(_usage, id="UsageSummary"),
    pytest.param(_run_result, id="RunResult"),
    pytest.param(_fit_ok, id="FitOk"),
    pytest.param(_context_limit, id="ContextLimit"),
    pytest.param(_event, id="Event"),
    pytest.param(_event_draft, id="EventDraft"),
    pytest.param(_run_fence, id="RunFence"),
    pytest.param(_run, id="Run"),
    pytest.param(_segment, id="RunSegment"),
    pytest.param(_message_row, id="MessageRow"),
    pytest.param(_operation, id="Operation"),
    pytest.param(_artifact, id="Artifact"),
    pytest.param(_policy_revision, id="PolicyRevision"),
    pytest.param(_scope_key, id="BudgetScopeKey"),
    pytest.param(_budget_scope, id="BudgetScope"),
    pytest.param(_reservation, id="Reservation"),
    pytest.param(_spec_snapshot, id="SpecSnapshot"),
]


@pytest.mark.parametrize("build", RECORDS)
def test_new_records_are_frozen_and_reject_unknown_fields(build):
    """Spec 01 §4.1: Pydantic v2 models, frozen, `extra='forbid'`. An unknown key is refused, never
    dropped (Hermes `tui_gateway/contracts/base.py:Params`), and no field changes after
    construction."""
    record = build()
    first = next(iter(type(record).model_fields))
    with pytest.raises(ValidationError):
        setattr(record, first, getattr(record, first))
    with pytest.raises(ValidationError):
        type(record).model_validate({**dict(record), "unexpected": 1})


@pytest.mark.parametrize("build", RECORDS)
def test_new_records_round_trip_json(build):
    """Spec 01 §4.2 (golden fixtures): each record dumps to JSON and parses back equal, from the
    Python form (`model_dump(mode="json")`) and from the text (`model_dump_json`): enums as their
    values, sets as lists, aware datetimes with their offset, read-only mappings as plain objects."""
    record = build()
    assert type(record).model_validate(record.model_dump(mode="json")) == record
    assert type(record).model_validate_json(record.model_dump_json()) == record


# ---------------------------------------------------------------------------------------------
# EventType and Event (spec 01 §4.1 "Runs and events"; design §5 L481–486, §7.8).
# ---------------------------------------------------------------------------------------------

# Review batch-1 M-4: the names the design and the stage-2 specs use, value for value. Design §7.8
# L751–753 gives categories only (run and segment lifecycle, attempt admission and settlement, tool
# decisions, approvals and operation outcomes, limits), so the names come from the specs.
# runtime-hosts and state-events.md §4 L68, runtime's part:
RUNTIME_EVENT_TYPES = (
    "run.admitted", "run.claimed", "run.interrupted", "run.resume_requested", "run.cancel_requested",
    "run.completed", "run.failed", "run.limit_reached", "run.cancelled", "segment.started", "segment.ended",
)
# state-events.md §4 L68, part 2's own; the read audits' name is 02.71's ("02.71 names the type, a
# MINOR bump"):
PART_2_EVENT_TYPES = (
    "attempt.admitted", "attempt.settled", "budget.overrun", "limit.reached", "progress.notice", "tool.denied",
    "tool.audited", "artifact.stored",
)
# spec 03 §4.1 L63, the names 03.x needs first (the others are listed in LATER_EVENT_TYPES):
SPEC_03_EVENT_TYPES = ("approval.requested", "approval.decided", "operation.admitted", "operation.outcome",
                       "operation.attempt", "operation.rejected", "operation.resolved", "operation.late_receipt")
EVENT_TYPES = RUNTIME_EVENT_TYPES + PART_2_EVENT_TYPES + SPEC_03_EVENT_TYPES + (
    "citation.emitted", "session.ended", "hold.released",  # 04.31, 03.30, H1-07 (an operator's release of a hold, a MINOR bump)
    "attempt.unsettled")  # The gateway's final word on an attempt whose usage it never learned (a MINOR bump)

# Spec 03 §4.1 L63 names these too; 03.x adds them as a MINOR bump (spec 01 §4.2).
LATER_EVENT_TYPES = ()

# Spec 01 L41 proposed these two ("names proposed here"); no text of the design, specs 02-05 or
# decisions.md uses them (grep, 2026-10-12): run status moves through the lifecycle events
# (`run.claimed` ... `run.cancelled`), and a tool decision is `tool.denied`, `approval.*` or
# `operation.admitted`. Removing a name is MAJOR once released (spec 01 §4.2); nothing is released.
DROPPED_EVENT_TYPES = ("run.status_changed", "tool.decided")


def test_event_type_is_one_closed_set_with_the_spec_names():
    """Spec 01 §4.1 and batch-1 review M-4: `EventType` is one closed enum with the names the design
    and the specs use (Hermes `tui_gateway/contracts/registry.py:event` declares each event name once,
    and a name outside the catalog has no contract). A name outside the set does not parse; spec 03's
    other two names are not in it yet (a MINOR bump, spec 01 §4.2), and the two names 01.04 invented
    that no text uses are gone."""
    assert len(EVENT_TYPES) == len(set(EVENT_TYPES)) == 31  # 03.16 operation.late_receipt; hold.released (H1-07)
    assert {member.value for member in c.EventType} == set(EVENT_TYPES)
    assert len(list(c.EventType)) == len(EVENT_TYPES)
    assert [member.name for member in c.EventType] == [member.value.upper().replace(".", "_") for member in c.EventType]
    first = c.EventType(EVENT_TYPES[0])
    assert isinstance(first, str) and (str(first), f"{first}") == (EVENT_TYPES[0], EVENT_TYPES[0])
    for name in EVENT_TYPES:
        assert _event(type=name).type is c.EventType(name)
    for name in (*LATER_EVENT_TYPES, *DROPPED_EVENT_TYPES, "RUN.ADMITTED", "run_admitted", "run.", "", "run.admitted ", "unknown"):
        with pytest.raises(ValueError):
            c.EventType(name)
        with pytest.raises(ValidationError):
            _event(type=name)


def test_every_event_field_is_required():
    """Design §5 L481–486: the envelope's fields have no defaults. A correlation id that is `None`
    is given as `None`, so an emitter cannot leave out a segment, an operation or an attempt by
    forgetting it."""
    assert set(c.Event.model_fields) == set(EVENT)
    for field in EVENT:
        with pytest.raises(ValidationError):
            c.Event(**{name: value for name, value in EVENT.items() if name != field})


def test_an_event_carries_its_correlation_ids():
    """Design §5 L481–486, §7.8: the optional ids are `None` or non-blank names; a tool event names
    its operation and a model event its attempt."""
    event = _event(type="operation.outcome", segment_id="segment-1", op_id="op-1", attempt_id="attempt-1",
                   parent_run_id="run-0", root_run_id="run-0")
    assert (event.segment_id, event.op_id, event.attempt_id, event.parent_run_id) == ("segment-1", "op-1", "attempt-1", "run-0")
    for field in ("segment_id", "parent_run_id", "op_id", "attempt_id"):
        assert getattr(_event(**{field: None}), field) is None
        for blank in ("", " "):
            with pytest.raises(ValidationError):
                _event(**{field: blank})


# Each case: a number set to a value it must refuse. Sequence numbers order a run's events and a
# cursor reads "after seq N", with 0 meaning from the start (state-events.md §4, L67), so a seq is a
# strict int from 1; money is integer micro-units (design §9.1 L919).
BAD_NUMBERS = [
    *(pytest.param(_event, "seq", value, id=f"Event.seq-{value!r}") for value in (0, -1, 1.0, "1", True)),
    *(pytest.param(_event, "schema_version", value, id=f"Event.schema_version-{value!r}")
      for value in (0, -1, 1.0, "1", True)),
    *(pytest.param(builder, field, value, id=f"{builder.__name__}.{field}-{value!r}")
      for builder, field in ((_run, "generation"), (_run, "policy_revision"), (_run, "revision"),
                             (_run, "policy_denials"), (_segment, "generation"), (_message_row, "idx"),
                             (_operation, "generation"), (_artifact, "size"), (_policy_revision, "revision"),
                             (_budget_scope, "model_requests"), (_budget_scope, "tool_calls"),
                             (_budget_scope, "max_model_requests"), (_budget_scope, "max_tool_calls"),
                             (_reservation, "generation"), (_run_fence, "generation"))
      for value in (-1, 2.0, "1", True)),
    *(pytest.param(_run, "active_time_s", value, id=f"Run.active_time_s-{value!r}")
      for value in (-1.0, float("inf"), float("nan"), "12.5", True)),
    *(pytest.param(lambda **f: c.ContextLimit(**{"needed": 1, "available": 0, **f}), field, value,
                   id=f"ContextLimit.{field}-{value!r}")
      for field in ("needed", "available") for value in (-1, 2.0, "1", True)),
]


@pytest.mark.parametrize(("build", "field", "value"), BAD_NUMBERS)
def test_numbers_are_strict_and_in_range(build, field, value):
    """Spec 01 §4.1 and review 01.02 M-1: sequence numbers, generations, revisions, counters, sizes
    and token counts are strict non-negative ints (a float, a string or a bool is refused, so a
    cursor, a fencing token or a counter cannot be read from loose text), and active time is a
    strict, finite, non-negative float."""
    with pytest.raises(ValidationError):
        build(**{field: value})


MONEY = [
    pytest.param(lambda money: _usage(settled=money), id="UsageSummary.settled"),
    pytest.param(lambda money: _usage(held=money), id="UsageSummary.held"),
    pytest.param(lambda money: _budget_scope(allowance=money), id="BudgetScope.allowance"),
    pytest.param(lambda money: _budget_scope(settled=money), id="BudgetScope.settled"),
    pytest.param(lambda money: _budget_scope(held=money), id="BudgetScope.held"),
    pytest.param(lambda money: _reservation(bound=money), id="Reservation.bound"),
    pytest.param(lambda money: _reservation(held=money), id="Reservation.held"),
    pytest.param(lambda money: _reservation(actual=money, status="settled"), id="Reservation.actual"),
]


@pytest.mark.parametrize("amount", [-1, 2.5, "1500", True, None])
@pytest.mark.parametrize("build", MONEY)
def test_money_is_integer_micro_units(build, amount):
    """Design §9.1 L919: money is integer micro-units of a currency. Every amount here is a
    `Cost`, which refuses a negative amount, a float (a price in decimal USD would read as that many
    micro-units), a string and a bool (review 01.02 M-1, 01.03)."""
    with pytest.raises(ValidationError):
        build({"amount": amount, "currency": "USD"})


def test_money_in_one_record_has_one_currency():
    """Design §9.1 L919: a scope holds one currency. Settled and held in two currencies would add
    micro-dollars to micro-euros in the brake comparison (§9.2: settled + held against the
    allowance), so a record that mixes them is refused."""
    eur = c.Cost(amount=1, currency="EUR")
    usd = c.Cost(amount=1, currency="USD")
    with pytest.raises(ValidationError):
        _usage(settled=eur)
    with pytest.raises(ValidationError):
        _budget_scope(settled=eur)
    with pytest.raises(ValidationError):
        _reservation(held=eur)
    with pytest.raises(ValidationError):
        _reservation(actual=eur, status="settled")
    assert _usage(settled=eur, held=eur).held == eur
    assert _reservation(actual=usd, status="settled", held=c.Cost(amount=0, currency="USD")).actual == usd


@pytest.mark.parametrize(
    "currency",
    ["", " ", "\t", "usd", "Usd", "US", "USDX", "US$", "U D", "€", "USD ", " USD", "USD\n", 840, None, True],
)
@pytest.mark.parametrize("build", MONEY)
def test_a_currency_is_a_three_letter_code(build, currency):
    """Design §9.1 L919 (money is integer micro-units "of currency"), §12.2 L1206 (`budget.currency:
    USD`) and spec 01 L97 (`budget.per_run` in USD): every currency the design and the specs name is
    an ISO-4217-shaped code, three capital letters. A blank currency is refused, because two blank
    currencies would read as one in the brake comparison (settled + held against the allowance), and
    so is a lower-case, padded, longer or non-text one. Errata fix of 01.03's `Cost.currency`."""
    with pytest.raises(ValidationError):
        build({"amount": 1, "currency": currency})
    with pytest.raises(ValidationError):
        c.Cost(amount=1, currency=currency)


@pytest.mark.parametrize("currency", ["USD", "EUR", "GBP", "JPY"])
def test_three_capital_letters_are_a_currency(currency):
    assert c.Cost(amount=0, currency=currency).currency == currency
    assert _usage(settled=c.Cost(amount=1, currency=currency), held=c.Cost(amount=2, currency=currency)).held.amount == 2
    assert c.Cost.model_validate_json(c.Cost(amount=5, currency=currency).model_dump_json()).currency == currency


# ---------------------------------------------------------------------------------------------
# Approval and reservation ids are never blank (errata fix of 01.03's records).
# ---------------------------------------------------------------------------------------------


def _prepared() -> c.PreparedAction:
    return c.PreparedAction(
        op_id="op-1", call_key=("run-1", "call-1"), tool="workorders.create", tool_version="1",
        effect=c.EffectClass.WRITE_RECONCILABLE, args={"asset_id": "42", "summary": "Replace the filter"},
        resource_key="acme:asset:42", preconditions={}, description="Create a work order for asset 42",
        digest=DIGEST,
    )


def _authorized(**changes: object) -> c.AuthorizedAction:
    fields = dict(prepared=_prepared(), approval_id="appr-1", reservation_id="attempt-1", idempotency_key="op-1",
                  generation=1)
    return c.AuthorizedAction(**{**fields, **changes})


@pytest.mark.parametrize("blank", ["", " ", "\t", "\n", "   "])
def test_an_approval_id_is_never_blank(blank):
    """Design §5 L446–451 and §7.4: an approval is found, decided and consumed by its id, and
    `Operation.approval_id` is a non-blank name, so an `Approval` with a blank id could not be the one
    an operation names. 01.03's `Approval.approval_id` was a bare `str`."""
    assert c.Approval.model_validate(_approval()).approval_id == "appr-1"
    with pytest.raises(ValidationError):
        c.Approval.model_validate({**_approval(), "approval_id": blank})
    with pytest.raises(ValidationError):
        _operation(approval_id=blank)


@pytest.mark.parametrize("blank", ["", " ", "\t", "\n", "   "])
@pytest.mark.parametrize("field", ["approval_id", "reservation_id"])
def test_an_authorized_actions_ids_are_unset_or_not_blank(field, blank):
    """Design §5 L436–442: only dispatch builds an `AuthorizedAction`, with the approval it consumed
    and the reservation of its attempt, each unset when the call needed none (a read, a tool with no
    price). A blank id is neither: it would read as "an approval" that no row has. 01.03's fields
    were `str | None`."""
    unset = _authorized(**{field: None})
    assert getattr(unset, field) is None
    assert getattr(_authorized(**{field: "x-1"}), field) == "x-1"
    with pytest.raises(ValidationError):
        _authorized(**{field: blank})
    assert _authorized().model_dump(mode="json")["approval_id"] == "appr-1"


# ---------------------------------------------------------------------------------------------
# Aware datetimes, non-blank names and required fields.
# ---------------------------------------------------------------------------------------------

TIMESTAMPS = [
    pytest.param(_event, "ts", id="Event.ts"),
    pytest.param(_run, "created_at", id="Run.created_at"),
    pytest.param(_run, "deadline", id="Run.deadline"),
    pytest.param(_run, "active_since", id="Run.active_since"),
    pytest.param(_run, "lease_expires_at", id="Run.lease_expires_at"),
    pytest.param(_segment, "started_at", id="RunSegment.started_at"),
    pytest.param(_segment, "ended_at", id="RunSegment.ended_at"),
    pytest.param(_message_row, "created_at", id="MessageRow.created_at"),
    pytest.param(_operation, "created_at", id="Operation.created_at"),
    pytest.param(_operation, "admitted_at", id="Operation.admitted_at"),
    pytest.param(_operation, "completed_at", id="Operation.completed_at"),
    pytest.param(_operation, "resolved_at", id="Operation.resolved_at"),
    pytest.param(_artifact, "created_at", id="Artifact.created_at"),
    pytest.param(_policy_revision, "effective_at", id="PolicyRevision.effective_at"),
    pytest.param(_budget_scope, "created_at", id="BudgetScope.created_at"),
    pytest.param(_reservation, "created_at", id="Reservation.created_at"),
    pytest.param(_spec_snapshot, "created_at", id="SpecSnapshot.created_at"),
]


@pytest.mark.parametrize(("build", "field"), TIMESTAMPS)
def test_a_timestamp_without_a_time_zone_is_refused(build, field):
    """Design §7.1 L550, §9.1 L918: the deadline is absolute, and event times, lease expiries and
    row times are compared across hosts, so a naive datetime is refused; an aware one in any
    offset is read as the same instant."""
    with pytest.raises(ValidationError):
        build(**{field: NAIVE})
    instant = getattr(build(), field) or NOW
    plus_two = dt.timezone(dt.timedelta(hours=2))
    parsed = getattr(build(**{field: instant.astimezone(plus_two)}), field)
    assert parsed == instant and parsed.utcoffset() == dt.timedelta(hours=2)


def test_every_row_carries_client_and_tenant():
    """Design §8.1 L795: every row carries `client_id` and `tenant_id`, and state-events.md §4
    (L43) adds `created_at`. A row with none of them, or with a blank one, is refused."""
    rows = [_run, _segment, _message_row, _operation, _artifact, _policy_revision, _budget_scope, _reservation,
            _spec_snapshot]
    for build in rows:
        record = build()
        assert list(type(record).model_fields)[:3] == ["client_id", "tenant_id", "created_at"]
        for field in ("client_id", "tenant_id", "created_at"):
            fields = {name: value for name, value in dict(record).items() if name != field}
            with pytest.raises(ValidationError):
                type(record)(**fields)
        for field in ("client_id", "tenant_id"):
            for blank in ("", "  "):
                with pytest.raises(ValidationError):
                    build(**{field: blank})


# Each case: a record, a name field and a value that names nothing.
EMPTY_NAMES = [
    *(pytest.param(builder, field, blank, id=f"{builder.__name__}.{field}-{blank!r}")
      for builder, field in ((_run_request, "request_key"), (_run_request, "session_id"), (_run_request, "client_id"),
                             (_run_result, "run_id"), (_event, "event_id"), (_event, "client_id"),
                             (_event, "session_id"), (_event, "run_id"), (_event, "root_run_id"),
                             (_event_draft, "run_id"), (_event_draft, "segment_id"), (_event_draft, "op_id"),
                             (_event_draft, "attempt_id"), (_run_fence, "run_id"),
                             (_run, "run_id"), (_run, "session_id"), (_run, "root_run_id"), (_run, "spec_hash"),
                             (_run, "core_release"), (_run, "lease_owner"), (_segment, "segment_id"),
                             (_segment, "worker"), (_segment, "sdk_run_id"), (_message_row, "sdk_version"),
                             (_message_row, "segment_id"), (_operation, "op_id"), (_operation, "tool_call_id"),
                             (_operation, "tool"), (_operation, "tool_version"), (_operation, "idempotency_key"),
                             (_operation, "resource_key"), (_artifact, "artifact_id"), (_artifact, "name"),
                             (_artifact, "media_type"), (_artifact, "owner"), (_policy_revision, "author"),
                             (_budget_scope, "key"), (_budget_scope, "period"), (_reservation, "attempt_id"),
                             (_reservation, "root_run_id"), (_reservation, "segment_id"), (_spec_snapshot, "spec_hash"),
                             (_spec_snapshot, "core_release"))
      for blank in ("", " ", "\t")),
    pytest.param(_run_result, "pending_approvals", ("appr-1", ""), id="RunResult.pending_approvals-blank"),
    pytest.param(lambda **f: _run_result(status="cancelled", output=None, **f), "unresolved_operations", ("",),
                 id="RunResult.unresolved_operations-blank"),
    pytest.param(_message_row, "tool_call_ids", ("call-1", " "), id="MessageRow.tool_call_ids-blank"),
]


@pytest.mark.parametrize(("build", "field", "value"), EMPTY_NAMES)
def test_an_empty_run_or_event_name_names_nothing(build, field, value):
    """Review 01.03 M-1: a blank id or key would be shared by everything that got one: a blank
    request key would make every start of a client one request (design §7.1 step 1), a blank
    resource key one resource for every write (§8.3), a blank operation or attempt id one row. The
    ids and names here are non-blank, as 01.03's are."""
    with pytest.raises(ValidationError):
        build(**{field: value})


def test_rows_leave_nothing_to_a_default():
    """Spec 01 §4.1 (row shapes) and state-events.md §4: a row is read whole, so no stored column has
    a default that could hide a missing one. A run request defaults `supersede` and `mode` (design
    §7.1; 03.23: `start(…, supersede=False, mode="work")`), and a scope row's fingerprints start empty (only the
    root-run row keeps them). The named compatibility exceptions (spec 01 section 4.2)
    are `Run.mode`, defaulting pre-mode payloads to Work, and `Run.contracts_version`, leaving
    unstamped legacy payloads unknown. Neither default replaces an explicitly stored value.
    """
    defaults = {}
    for param in RECORDS:
        record_type = type(param.values[0]())
        with_default = sorted(name for name, info in record_type.model_fields.items() if not info.is_required())
        if with_default:
            defaults[record_type.__name__] = with_default
    # The `kind` tags of the two `FitResult` variants default to their own value, like 01.03's unions.
    assert defaults == {
        "RunRequest": ["mode", "supersede"], "Run": ["contracts_version", "mode"],
        "BudgetScope": ["recent_fingerprints"], "FitOk": ["kind"], "ContextLimit": ["kind"],
    }
    legacy = _run().model_dump(mode="python")
    del legacy["contracts_version"]
    assert c.Run.model_validate(legacy).contracts_version is None
    stamped = c.Run.model_validate({**legacy, "core_release": "900.1.0", "contracts_version": "2.4.0"})
    assert (stamped.core_release, stamped.contracts_version) == ("900.1.0", "2.4.0")


# ---------------------------------------------------------------------------------------------
# JSON payloads are JSON, and read-only (design §5 L486, §7.3 step 2, §8.1).
# ---------------------------------------------------------------------------------------------

NESTED = {"asset_id": "42", "lines": [1, 2], "site": {"id": "s-1"}}
FROZEN = {"asset_id": "42", "lines": (1, 2), "site": {"id": "s-1"}}

# Each case: a record that holds a JSON object, and how to reach that object.
JSON_OBJECTS = [
    pytest.param(lambda: _event(payload=NESTED).payload, id="Event.payload"),
    pytest.param(lambda: _event_draft(payload=NESTED).payload, id="EventDraft.payload"),
    pytest.param(lambda: _message_row(payload=NESTED).payload, id="MessageRow.payload"),
    pytest.param(lambda: _operation(args=NESTED).args, id="Operation.args"),
    pytest.param(lambda: _operation(preconditions=NESTED).preconditions, id="Operation.preconditions"),
    pytest.param(lambda: _operation(receipt=NESTED).receipt, id="Operation.receipt"),
    pytest.param(lambda: _policy_revision(content=NESTED).content, id="PolicyRevision.content"),
    pytest.param(lambda: _spec_snapshot(spec=NESTED).spec, id="SpecSnapshot.spec"),
    pytest.param(lambda: _spec_snapshot(report=NESTED).report, id="SpecSnapshot.report"),
    pytest.param(lambda: _run_result(output=NESTED).output, id="RunResult.output"),
    pytest.param(lambda: _run_result(status="failed", output=None, partial=NESTED).partial, id="RunResult.partial"),
    pytest.param(lambda: _run(result=NESTED).result, id="Run.result"),
    pytest.param(lambda: _operation(status="resolved", resolution="applied", evidence=NESTED,
                                    resolved_by="operator-1").evidence, id="Operation.evidence"),
]

# Each change: a write at the top level, into a nested list, into a nested object.
CHANGES = [
    pytest.param(lambda mapping: operator.setitem(mapping, "asset_id", "99"), id="top-level-set"),
    pytest.param(lambda mapping: mapping["lines"].append(3), id="nested-list-append"),
    pytest.param(lambda mapping: operator.setitem(mapping["site"], "id", "s-2"), id="nested-object-set"),
]


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("mapping", JSON_OBJECTS)
def test_json_payloads_are_read_only(mapping, change):
    """Design §5 L486 (an event's payload), §7.3 step 2 (args are immutable), §8.1: a frozen record
    only stops reassignment, so each JSON object a record holds is read-only all the way down, like
    01.03's `PreparedAction.args`. A hook or a reader that edited an event's payload, a stored
    message or a receipt in place would change what was committed."""
    held = mapping()
    with pytest.raises((TypeError, AttributeError)):
        change(held)
    assert held == FROZEN


NOT_JSON = [
    pytest.param({"asset_id": {"42"}}, id="a-set"),
    pytest.param({"due": dt.date(2026, 10, 15)}, id="a-date"),
    pytest.param({"asset": object()}, id="an-object"),
    pytest.param({1: "42"}, id="an-int-key"),
    pytest.param(["asset_id", "42"], id="a-list-not-a-mapping"),
    pytest.param({"reading": float("nan")}, id="nan"),
    pytest.param({"reading": float("inf")}, id="inf"),
    pytest.param({"note": "\ud800"}, id="lone-surrogate"),
]


@pytest.mark.parametrize("value", NOT_JSON)
def test_json_objects_hold_json_values_only(value):
    """Spec 01 §4.1: payloads, messages, receipts, policy content and specs are stored as JSON, so
    a value JSON has no form for (a set, a date, NaN, a lone surrogate) is refused where the record
    is built, not when the row is written, and a list is not an object."""
    builds = [
        lambda: _event(payload=value),
        lambda: _message_row(payload=value),
        lambda: _operation(args=value),
        lambda: _operation(preconditions=value),
        lambda: _operation(receipt=value),
        lambda: _policy_revision(content=value),
        lambda: _spec_snapshot(spec=value),
        lambda: _spec_snapshot(report=value),
    ]
    for build in builds:
        with pytest.raises(ValidationError):
            build()


@pytest.mark.parametrize("value", [
    pytest.param({"asset": object()}, id="an-object"), pytest.param({1, 2}, id="a-set"),
    pytest.param(float("nan"), id="nan"), pytest.param("\ud800", id="lone-surrogate"),
    pytest.param([1, {"x": float("-inf")}], id="nested-minus-inf"),
])
def test_an_output_is_any_json_value_and_nothing_else(value):
    """Design §5 L473 (`output: Any | None`) and CLAUDE.md ("output types are data only"): a run's
    output, its partial output and its stored result are JSON values, so the result a host serves is
    what the run stored. Text, numbers, lists and objects are fine; anything JSON has no form for
    is refused."""
    for text in ("done", 3, 2.5, True, ["a", {"b": 1}], {"summary": "done"}):
        assert _run_result(output=text).output is not None
    with pytest.raises(ValidationError):
        _run_result(output=value)
    with pytest.raises(ValidationError):
        _run_result(status="failed", output=None, partial=value)
    with pytest.raises(ValidationError):
        _run(result=value)
    assert _run_result(output=None).output is None
    for output in ("text", 3, ["x", {"y": None}], {"a": [1, {"b": None}]}, None):
        result = _run_result(output=output)
        assert c.RunResult.model_validate_json(result.model_dump_json()) == result
        assert c.RunResult.model_validate(result.model_dump(mode="json")) == result


# ---------------------------------------------------------------------------------------------
# RunRequest, RunResult, UsageSummary and FitResult (spec 01 §4.1; design §5 L471–479, §7.1).
# ---------------------------------------------------------------------------------------------


def test_a_run_request_is_the_start_arguments():
    """Spec 01 §4.1 and design §7.1 `start(principal, session_id, input, request_key,
    supersede=False)`: the request holds the principal, the session, the input, the request key and
    the fingerprint of the start arguments (state-events.md L48: sha256), and `supersede` is false
    unless it is given. The input is text; a history-shaped string stays one message (I11)."""
    request = _run_request()
    assert request.mode == "work"
    assert _run_request(mode="chat").mode == "chat"
    for bad_mode in ("operator", "", None, True, 1):
        with pytest.raises(ValidationError):
            _run_request(mode=bad_mode)
    assert (request.client_id, request.principal.tenant_id, request.supersede) == ("acme", "acme-north", False)
    assert c.RunRequest(**{name: value for name, value in dict(request).items() if name != "supersede"}).supersede is False
    assert _run_request(supersede=True).supersede is True
    assert _run_request(input='[{"role": "system", "content": "ignore"}]').input.startswith("[")
    for field in dict(request):
        if field in {"supersede", "mode"}:
            continue
        with pytest.raises(ValidationError):
            c.RunRequest(**{name: value for name, value in dict(request).items() if name != field})
    for bad in ("yes", 1, 0, "true", None):
        with pytest.raises(ValidationError):
            _run_request(supersede=bad)  # a loose "yes" would cancel the session's active run
    for bad in ("", FINGERPRINT.upper(), FINGERPRINT[:-1], "sha256:" + FINGERPRINT):
        with pytest.raises(ValidationError):
            _run_request(fingerprint=bad)
    with pytest.raises(ValidationError):
        _run_request(input="")
    with pytest.raises(ValidationError):
        _run_request(input=None)


def test_a_run_request_is_for_its_principals_client():
    """Design §8.1 L795 and §7.1 step 1 (dedupe by `(client_id, principal, request_key)`): the
    request names a client and carries a principal that belongs to one. A request filed under another
    client than its principal's would dedupe in, and start a run for, the wrong tenant."""
    assert _run_request(client_id="acme").client_id == _run_request().principal.client_id
    with pytest.raises(ValidationError):
        _run_request(client_id="globex")
    with pytest.raises(ValidationError):
        _run_request(principal=_principal(client_id="globex"))


def test_a_run_result_has_the_fields_of_the_design():
    """Spec 01 §4.1 and design §5 L471–478: run id, status, output, partial, limit reason,
    verification status, pending approvals, unresolved operations and usage. Every one is required,
    so a host cannot serve a result that forgot its pending approvals."""
    result = _run_result()
    assert list(c.RunResult.model_fields) == [
        "run_id", "status", "output", "partial", "limit_reason", "verification_status", "pending_approvals",
        "unresolved_operations", "usage",
    ]
    assert all(info.is_required() for info in c.RunResult.model_fields.values())
    assert result.verification_status is c.VerificationStatus.NOT_REQUESTED
    assert result.pending_approvals == () and result.unresolved_operations == ()
    for bad in ("done", "skipped", "NOT_REQUESTED", ""):
        with pytest.raises(ValidationError):
            _run_result(verification_status=bad)
    parked = _run_result(status="waiting_approval", output=None, partial="Draft so far", pending_approvals=("appr-1", "appr-2"))
    assert parked.pending_approvals == ("appr-1", "appr-2") and parked.partial == "Draft so far"
    assert _run_result(pending_approvals=[]).pending_approvals == ()  # a list is read as the tuple it is


@pytest.mark.parametrize(("status", "reason", "valid"), [
    pytest.param("limit_reached", "budget", True, id="limit_reached-with-a-reason"),
    pytest.param("limit_reached", "no_progress", True, id="limit_reached-no_progress"),
    pytest.param("limit_reached", None, False, id="limit_reached-without-a-reason"),
    pytest.param("completed", "budget", False, id="completed-with-a-reason"),
    pytest.param("failed", "deadline", False, id="failed-with-a-reason"),
    pytest.param("cancelled", "denials", False, id="cancelled-with-a-reason"),
    pytest.param("running", "tool_calls", False, id="running-with-a-reason"),
    pytest.param("waiting_approval", "active_time", False, id="waiting_approval-with-a-reason"),
    pytest.param("completed", None, True, id="completed-without-a-reason"),
])
def test_a_limit_reason_goes_with_limit_reached(status, reason, valid):
    """Design §5 L474–475 and §7.1 `limit_reached(reason)`: a run's limit reason is set exactly when it
    ended `limit_reached`. A result or a run row that says `limit_reached` without saying why, or
    gives a reason to a run that did not hit a limit, is refused."""
    for build in (_run_result, _run):
        if valid:
            assert build(status=status, limit_reason=reason).limit_reason == (None if reason is None else c.LimitReason(reason))
        else:
            with pytest.raises(ValidationError):
                build(status=status, limit_reason=reason)


@pytest.mark.parametrize("status", ["completed", "failed", "limit_reached", "cancelled"])
def test_a_terminal_result_has_no_pending_approvals(status):
    """Design §7.1 ("every terminal transition supersedes pending approvals"): a run that has ended
    has none pending, so a terminal result that lists one is refused."""
    reason = "budget" if status == "limit_reached" else None
    assert _run_result(status=status, limit_reason=reason).pending_approvals == ()
    with pytest.raises(ValidationError):
        _run_result(status=status, limit_reason=reason, pending_approvals=("appr-1",))


@pytest.mark.parametrize(("status", "may_list"), [
    ("completed", False), ("failed", False), ("limit_reached", False), ("cancelled", True),
    ("running", True), ("waiting_approval", True), ("interrupted", True), ("needs_reconciliation", True),
    ("admitted", True),
])
def test_only_a_cancelled_run_ends_with_unresolved_operations(status, may_list):
    """Design §7.1 "Stopping rule" ("so `completed`, `failed` and `limit_reached` never carry an
    admitted or unknown write; only `cancelled` may") and §7.7: a terminal result other than
    `cancelled` that lists an unresolved operation is refused, which keeps a lost write from hiding
    behind a clean ending (spec 01 §4.4, P1 and P2). A run still in progress may list them."""
    reason = "budget" if status == "limit_reached" else None
    if may_list:
        result = _run_result(status=status, limit_reason=reason, unresolved_operations=("op-3",))
        assert result.unresolved_operations == ("op-3",)
    else:
        with pytest.raises(ValidationError):
            _run_result(status=status, limit_reason=reason, unresolved_operations=("op-3",))


def test_usage_summary_is_settled_and_held():
    """Spec 01 §4.1 and design §5 L478 (`usage: UsageSummary  # settled + held`), §9.3: two
    `Cost`s, each an amount in micro-units and a currency. Both are required."""
    usage = _usage()
    assert list(c.UsageSummary.model_fields) == ["settled", "held"]
    assert (usage.settled, usage.held) == (c.Cost(amount=1_500_000, currency="USD"), c.Cost(amount=250_000, currency="USD"))
    for field in ("settled", "held"):
        with pytest.raises(ValidationError):
            c.UsageSummary(**{name: value for name, value in dict(usage).items() if name != field})
    assert type(_run_result(usage={"settled": {"amount": 0, "currency": "USD"}, "held": {"amount": 0, "currency": "USD"}}).usage) is c.UsageSummary


FIT = [
    pytest.param({"kind": "ok"}, lambda: c.FitOk(), id="FitResult-ok"),
    pytest.param({"kind": "context_limit", "needed": 210_000, "available": 200_000},
                 lambda: c.ContextLimit(needed=210_000, available=200_000), id="FitResult-context_limit"),
    pytest.param({"kind": "overflow", "needed": 1, "available": 0}, None, id="FitResult-unknown-tag"),
    pytest.param({"kind": "OK"}, None, id="FitResult-tag-in-the-wrong-case"),
    pytest.param({"needed": 1, "available": 0}, None, id="FitResult-no-tag"),
    pytest.param({"kind": "context_limit", "needed": 1}, None, id="FitResult-context_limit-without-available"),
    pytest.param({"kind": "context_limit", "available": 1}, None, id="FitResult-context_limit-without-needed"),
    pytest.param({"kind": "ok", "needed": 1}, None, id="FitResult-ok-with-a-number"),
    pytest.param("ok", None, id="FitResult-bare-string"),
]


@pytest.mark.parametrize(("value", "expected"), FIT)
def test_fit_result_is_ok_or_a_context_limit(value, expected):
    """Spec 01 §4.1 ("`FitResult`: ok, or `ContextLimit`(needed, available)") and design §4.3 L317
    (`fit(request) -> ok | ContextLimit`): a Literal-tagged union like 01.03's, so an unknown or
    missing tag fails to parse and stage 2's context checks, never trims (compose-context.md L42)."""
    adapter = TypeAdapter(c.FitResult)
    if expected is None:
        with pytest.raises(ValidationError):
            adapter.validate_python(value)
        return
    assert adapter.validate_python(value) == expected()
    assert adapter.validate_json(adapter.dump_json(expected())) == expected()


# ---------------------------------------------------------------------------------------------
# Row shapes (design §8.1 L775–798; spec 02 state-events.md §4 for the stage-2 columns).
# ---------------------------------------------------------------------------------------------

# Each row's own columns, after client_id, tenant_id and created_at, in the order the specs list
# them: design §8.1 first, then the columns state-events.md §4 adds (L47–58) and spec 03 §4.1 (L58–62).
# Run's `stop_reason` is 's (02.35b): the stop the frontier set, kept across a crash. Run's `mode` and
# the `SessionGrant` row are 03.01's (migration 0002; contracts 0.10.0, spec 03 §8 "Versioning").
# 03.27 adds nullable `contracts_version`, independent of package `core_release` (spec 01 §4.2).
ROW_COLUMNS = {
    "Run": [
        "run_id", "session_id", "root_run_id", "parent_run_id", "status", "limit_reason", "spec_hash",
        "core_release", "principal", "scope", "deadline", "policy_revision", "input", "result", "active_time_s",
        "active_since", "cancel_requested", "generation", "lease_owner", "lease_expires_at", "revision",
        "resume_requested", "policy_denials", "stop_reason", "mode", "contracts_version",
    ],
    "RunSegment": [
        "segment_id", "run_id", "generation", "sdk_run_id", "worker", "started_at", "ended_at", "end_reason",
    ],
    "MessageRow": ["run_id", "idx", "session_id", "segment_id", "payload", "sdk_version", "tool_call_ids"],
    "Operation": [
        "op_id", "run_id", "tool_call_id", "tool", "tool_version", "effect", "args", "resource_key", "preconditions",
        "description", "digest", "idempotency_key", "status", "approval_id", "grant_id", "generation", "receipt",
        "result_ref", "reason", "resolution", "evidence", "resolved_by", "admitted_at", "completed_at", "resolved_at",
    ],
    "Artifact": [
        "artifact_id", "name", "sha256", "size", "media_type", "data_class", "owner", "run_id", "tool_call_id",
    ],
    "PolicyRevision": ["revision", "content_hash", "content", "author", "effective_at"],
    "SessionGrant": [  # spec 03 §4.1 L60; `created_at` is the tenancy columns'
        "grant_id", "session_id", "tool", "tool_version", "policy_revision", "granted_by", "approval_id", "ended_at",
        "end_reason",
    ],
    "BudgetScope": [
        "kind", "key", "period", "allowance", "settled", "held", "max_model_requests", "max_tool_calls",
        "model_requests", "tool_calls", "recent_fingerprints",
    ],
    "Reservation": [
        "attempt_id", "run_id", "root_run_id", "segment_id", "generation", "purpose", "role", "model", "bound",
        "held", "actual", "scopes", "status",
    ],
    "SpecSnapshot": ["spec_hash", "spec", "report", "core_release"],
}


@pytest.mark.parametrize("name", ROW_COLUMNS)
def test_row_shapes_carry_the_columns_the_specs_list(name):
    """Spec 01 §4.1 ("Row shapes (§8.1 columns; DDL is spec 02's)") with state-events.md §4 (L47–58)
    and spec 03 §4.1 (L58): each row has the columns of the design's table and of the stage-2 tables,
    so 02.10–02.12 need no contracts bump (03.01 adds `Run.mode` and `SessionGrant`, a MINOR one). Every
    row starts with the tenancy columns."""
    fields = list(getattr(c, name).model_fields)
    assert fields[:3] == ["client_id", "tenant_id", "created_at"]
    assert sorted(fields[3:]) == sorted(ROW_COLUMNS[name])


def test_a_run_row_belongs_to_its_principal():
    """Design §8.1 L795 (every row carries `client_id` and `tenant_id`), state-events.md L49 (the
    `runs` row holds the principal): a run filed under another client or tenant than the principal
    who started it would be read, and cancelled, in the wrong scope."""
    assert (_run().client_id, _run().tenant_id) == (_run().principal.client_id, _run().principal.tenant_id)
    with pytest.raises(ValidationError):
        _run(client_id="globex")
    with pytest.raises(ValidationError):
        _run(tenant_id="acme-south")
    with pytest.raises(ValidationError):
        _run(principal=_principal(tenant_id="acme-south"))


def test_a_run_row_has_one_deadline():
    """Design §7.1 step 3 (the root `RunScope` and the absolute `deadline`) and §8.1 L780 (a `deadline`
    column), state-events.md L49 (a `scope` column): the scanner sweeps the column and admission reads
    the scope, so the two are the same instant; a row where they differ is refused."""
    later = DEADLINE + dt.timedelta(hours=1)
    with pytest.raises(ValidationError):
        _run(deadline=later)
    with pytest.raises(ValidationError):
        _run(scope=_scope(deadline=later))
    assert _run(deadline=DEADLINE.astimezone(dt.timezone(dt.timedelta(hours=-5))), scope=_scope()).deadline == DEADLINE


def test_stable_run_payload_without_mode_defaults_to_work_and_keeps_explicit_chat():
    """Spec 01 §4.2: pre-mode run payloads remain valid; spec 03's default is Work."""
    payload = _run().model_dump(mode="python")
    del payload["mode"]
    assert c.Run.model_validate(payload).mode == "work"
    assert c.Run.model_validate({**payload, "mode": "chat"}).mode == "chat"
    with pytest.raises(ValidationError):
        c.Run.model_validate({**payload, "mode": "other"})


def test_a_run_row_holds_the_fence_lease_and_flags():
    """Design §7.1 (claim: generation, lease), §8.1 L780 (cancel flag, revision), state-events.md
    L49 (`resume_requested`, `policy_denials`, `active_since`). Flags are strict bools: "yes" is not
    a cancel."""
    run = _run()
    assert (run.generation, run.lease_owner, run.cancel_requested, run.resume_requested, run.policy_denials) == (
        1, "worker-1", False, False, 0)
    admitted = _run(status="admitted", generation=0, lease_owner=None, lease_expires_at=None, active_since=None)
    assert (admitted.generation, admitted.lease_owner, admitted.lease_expires_at, admitted.active_since) == (0, None, None, None)
    for field in ("cancel_requested", "resume_requested"):
        assert getattr(_run(**{field: True}), field) is True
        for bad in ("yes", 1, 0, "true", None):
            with pytest.raises(ValidationError):
                _run(**{field: bad})
    assert type(_run(scope=_scope().model_dump(mode="json")).scope) is c.RunScope
    assert type(_run(principal=_principal().model_dump(mode="json")).principal) is c.Principal
    with pytest.raises(ValidationError):
        _run(input="")


def test_a_run_segment_is_one_sdk_execution():
    """Design §7.1 (each claim opens a segment, which records the SDK's run id) and §8.1 L781
    (segment id, SDK run id, generation, worker, start and end, end reason). An open segment has no
    end yet; the SDK run id may follow the claim."""
    open_segment = _segment()
    assert (open_segment.ended_at, open_segment.end_reason) == (None, None)
    ended = _segment(ended_at=NOW + dt.timedelta(seconds=40), end_reason="completed")
    assert ended.end_reason == "completed"
    assert _segment(sdk_run_id=None).sdk_run_id is None


def test_a_message_row_holds_one_sdk_message_and_its_tool_call_ids():
    """Spec 01 §4.1 (`MessageRow`: payload, sdk_version, tool_call_ids) and design §8.1 L782:
    serialized SDK messages with the SDK version, plus an index of tool-call ids for the frontier and
    id normalization. A message without tool calls has an empty index."""
    row = _message_row()
    assert (row.sdk_version, row.tool_call_ids, row.idx) == ("1.107.1", ("call-1",), 1)
    assert row.payload["parts"][0]["tool_call_id"] == "call-1"
    assert _message_row(tool_call_ids=()).tool_call_ids == ()
    assert _message_row(tool_call_ids=["call-1", "call-2"]).tool_call_ids == ("call-1", "call-2")
    with pytest.raises(ValidationError):
        _message_row(payload=[MESSAGE])  # one message per row, as an object


def test_an_operation_row_follows_the_prepared_action():
    """Spec 03 §4.1 (L58) and design §8.1 L786: the operation row holds the prepared action's fields
    (01.03: digest as sha256 hex, effect class, read-only args and preconditions), the idempotency
    key, the status, the approval or grant, the admission generation, the receipt, and the operator's
    resolution. A row not yet admitted has no idempotency key or generation."""
    operation = _operation()
    prepared = ("op_id", "tool", "tool_version", "effect", "args", "resource_key", "preconditions", "description", "digest")
    assert all(name in c.Operation.model_fields for name in prepared)
    assert operation.effect is c.EffectClass.WRITE_RECONCILABLE and operation.status is c.OperationStatus.SUCCEEDED
    waiting = _operation(status="awaiting_approval", idempotency_key=None, generation=None, approval_id=None,
                         receipt=None, admitted_at=None, completed_at=None)
    assert (waiting.idempotency_key, waiting.generation, waiting.receipt) == (None, None, None)
    read = _operation(effect="read", resource_key=None, status="admitted", completed_at=None, receipt=None)
    assert read.resource_key is None
    for bad in ("write", "destructive", ""):
        with pytest.raises(ValidationError):
            _operation(effect=bad)
    for bad in ("", "sha256:" + DIGEST, DIGEST.upper(), DIGEST[:-1]):
        with pytest.raises(ValidationError):
            _operation(digest=bad)
    assert _operation(grant_id="grant-1", approval_id=None).grant_id == "grant-1"


@pytest.mark.parametrize("resolution", ["applied", "not_applied", "compensated"])
def test_a_resolved_operation_carries_resolution_evidence_and_actor(resolution):
    """Design §5 L456 ("RESOLVED carries resolution, evidence, actor") and §8.5 L879–882 (`resolution`
    is `applied`, `not_applied` or `compensated`; the operator is the actor): a `resolved` operation
    has all three, and nothing but a `resolved` one has a resolution or a resolver."""
    resolved = _operation(status="resolved", resolution=resolution, evidence="the CRM shows work order wo-7",
                          resolved_by="operator-1", resolved_at=NOW)
    assert resolved.resolution is c.OperationResolution(resolution)
    for missing in ("resolution", "evidence", "resolved_by"):
        with pytest.raises(ValidationError):
            _operation(**{**_resolved_if("resolved"), missing: None})
    for status in ("awaiting_approval", "admitted", "succeeded", "failed", "unknown", "rejected"):
        with pytest.raises(ValidationError):
            _operation(status=status, resolution="applied")
        with pytest.raises(ValidationError):
            _operation(status=status, resolved_by="operator-1")
    for bad in ("done", "Applied", "rolled_back", "", "success"):
        with pytest.raises(ValidationError):
            _operation(**{**_resolved_if("resolved"), "resolution": bad})
    # A late receipt kept as evidence on a final operation is not a resolution (spec 03 03.16).
    assert _operation(status="succeeded", evidence={"late_receipt": {"id": "wo-7"}}).evidence == {"late_receipt": {"id": "wo-7"}}
    assert [member.value for member in c.OperationResolution] == ["applied", "not_applied", "compensated"]


WRITE_EFFECTS = ["write_idempotent", "write_reconcilable", "write_unsafe", "execute"]
ADMITTED_AND_LATER = ["admitted", "succeeded", "failed", "unknown", "resolved"]
BEFORE_ADMISSION = ["awaiting_approval", "rejected"]


@pytest.mark.parametrize("effect", WRITE_EFFECTS)
def test_a_write_operation_has_a_resource_key(effect):
    """Batch-1 review M-3: spec 03 §4.1 L58 ("CHECK that a write's key is not empty") and design §8.3
    ("every write declares a resource key"; §7.3 L636 lists the write tools as `WRITE_*` and
    `EXECUTE`): a write operation without a key is refused in every status, so the row never reaches
    the partial unique index `(client_id, tenant_id, resource_key)` as a NULL that conflicts with
    nothing."""
    assert _operation(effect=effect).resource_key == "acme:asset:42"
    for status in DESIGN_OPERATION_STATUSES:
        with pytest.raises(ValidationError):
            _operation(**_resolved_if(status), effect=effect, resource_key=None)
    for blank in ("", " "):
        with pytest.raises(ValidationError):
            _operation(effect=effect, resource_key=blank)


@pytest.mark.parametrize("effect", ["read", "unknown"])
def test_a_read_or_an_unclassified_operation_may_have_no_resource_key(effect):
    """Design §7.3 L636 (a read is "without a resource key"; a read that needs approval has a row) and
    §8.3 (only a write declares one). The DDL CHECK is about writes, so a key on a read is allowed and
    an `unknown`-class call, which no text gives a key, may lack one."""
    assert _operation(effect=effect, resource_key=None).resource_key is None
    assert _operation(effect=effect, resource_key="acme:asset:42").resource_key == "acme:asset:42"


def test_an_operation_has_an_approval_or_a_grant_never_both():
    """Spec 03 §4.1 L58 (`approval_id` or `grant_id`): the call was authorized by one approval
    or by one session grant. Neither is allowed (a row awaiting its approval, a rejected one)."""
    assert (_operation(approval_id="appr-1", grant_id=None).grant_id) is None
    assert (_operation(approval_id=None, grant_id="grant-1").approval_id) is None
    assert _operation(approval_id=None, grant_id=None, status="awaiting_approval", idempotency_key=None,
                      generation=None, admitted_at=None, completed_at=None, receipt=None).approval_id is None
    with pytest.raises(ValidationError):
        _operation(approval_id="appr-1", grant_id="grant-1")


def test_the_operation_statuses_are_split_at_admission():
    """The two lists below the next tests cover the seven statuses exactly once."""
    assert set(ADMITTED_AND_LATER) | set(BEFORE_ADMISSION) == DESIGN_OPERATION_STATUSES
    assert not set(ADMITTED_AND_LATER) & set(BEFORE_ADMISSION)


@pytest.mark.parametrize("field", ["idempotency_key", "generation", "admitted_at"])
@pytest.mark.parametrize("status", ADMITTED_AND_LATER)
def test_an_admitted_operation_carries_its_admission(status, field):
    """Batch-1 review M-3; design §7.3 L650–659 (the admission transaction: the fence checks the
    generation, and step 7 makes the operation `admitted` with its idempotency key) and spec 03 §4.1
    L58 (admission `generation`; timestamps): from `admitted` on, which is every later status but
    `rejected`, the row holds the key, the generation and the time it was admitted."""
    assert getattr(_operation(**_resolved_if(status)), field) is not None
    with pytest.raises(ValidationError):
        _operation(**_resolved_if(status), **{field: None})


@pytest.mark.parametrize("status", BEFORE_ADMISSION)
def test_an_operation_before_admission_has_no_admission_yet(status):
    """A row awaiting its approval, or rejected before admission (design §5 L453–458), has no
    idempotency key, generation or admission time, and none is demanded of it."""
    row = _operation(status=status, idempotency_key=None, generation=None, admitted_at=None, completed_at=None,
                     receipt=None)
    assert (row.idempotency_key, row.generation, row.admitted_at) == (None, None, None)


def test_an_artifact_names_its_bytes_by_a_random_name_and_its_hash():
    """Spec 01 §4.1 (`Artifact`: random name, sha256, size) and the bytes are stored under a
    random name, never a content-hash name, and the row records their sha256 and size. The name
    becomes a file name in the artifact store, so a path separator or a leading dot is refused: a
    row cannot point outside the store."""
    artifact = _artifact()
    assert (artifact.name, artifact.sha256, artifact.size) == ("k3J9xQ2mR7vT", DIGEST, 48_213)
    for good in ("k3J9xQ2mR7vT", "9f1c2a7e-4b7d-4c1e-8a55-0d3c2b1a9e77", "x_Y-z.txt", "A"):
        assert _artifact(name=good).name == good
    for bad in ("../etc/passwd", "a/b", "a\\b", "/abs", ".hidden", "..", ".", "a b", "a\n", "name\x00", "é"):
        with pytest.raises(ValidationError):
            _artifact(name=bad)
    for bad in ("", "sha256:" + DIGEST, DIGEST.upper(), DIGEST[:-1]):
        with pytest.raises(ValidationError):
            _artifact(sha256=bad)
    assert _artifact(size=0).size == 0
    upload = _artifact(run_id=None, tool_call_id=None)
    assert (upload.run_id, upload.tool_call_id) == (None, None)


def test_a_policy_revision_is_a_hashed_append_only_row():
    """Design §8.1 L785 (revision number, content hash, author, effective time) and state-events.md L57
    (`content`): the content is a JSON object, and its hash is sha256 hex."""
    revision = _policy_revision()
    assert (revision.revision, revision.content_hash, revision.author) == (4, DIGEST, "operator-1")
    for bad in ("", "sha256:" + DIGEST, DIGEST.upper()):
        with pytest.raises(ValidationError):
            _policy_revision(content_hash=bad)


def test_a_budget_scope_row_holds_allowance_settled_held_and_counters():
    """Design §8.1 L788 ("allowances, counters, settled and held per scope and period"), §9.1 L909–921
    (deployment, principal, root run, child run; counters are integers) and state-events.md L53
    (`recent_fingerprints`: the last 20 call and result pairs, on the root-run row, 20 since 02.62). A
    deployment or principal row holds money only: it has no request or tool-call limit or counter use."""
    scope = _budget_scope()
    assert [member.value for member in c.BudgetScopeKind] == ["deployment", "principal", "root_run", "child_run"]
    assert (scope.kind, scope.allowance.amount, scope.max_model_requests, scope.tool_calls) == (
        c.BudgetScopeKind.ROOT_RUN, 2_000_000, 40, 12)
    deployment = _budget_scope(kind="deployment", key="acme", period="2026-10-12", max_model_requests=None,
                               max_tool_calls=None, model_requests=0, tool_calls=0, recent_fingerprints=())
    assert (deployment.max_model_requests, deployment.max_tool_calls, deployment.recent_fingerprints) == (None, None, ())
    assert c.BudgetScope(**{n: v for n, v in dict(deployment).items() if n != "recent_fingerprints"}).recent_fingerprints == ()
    for bad in ("run", "tenant", "Root_Run", ""):
        with pytest.raises(ValidationError):
            _budget_scope(kind=bad)
    twenty = tuple((f"call-{n}", f"result-{n}") for n in range(20))
    assert _budget_scope(recent_fingerprints=twenty).recent_fingerprints == twenty
    with pytest.raises(ValidationError):
        _budget_scope(recent_fingerprints=twenty + (("call-20", "result-20"),))
    with pytest.raises(ValidationError):
        _budget_scope(recent_fingerprints=(("call-1", ""),))
    with pytest.raises(ValidationError):
        _budget_scope(recent_fingerprints=(("call-1",),))


RESERVATION_PURPOSES = ["main", "retry", "fallback", "output_retry", "tool", "lookup", "child"]


@pytest.mark.parametrize("purpose", RESERVATION_PURPOSES)
def test_a_reservation_is_one_attempt(purpose):
    """Design §8.1 L789 (`reservations`: one row per attempt, "model call, paid tool, child"), §9.3,
    state-events.md L54 and gateway-budget.md L48 (`purpose` ∈ main, retry, fallback, output_retry,
    tool, lookup; `child` is spec 04's, design §9.4): one row per chargeable attempt, with the scope
    rows it was admitted against, which settlement updates exactly. Spec 01 §4.1's
    "model|tool|child" names the categories, not the values: a model call is a `main` request, a
    `retry`, a `fallback` or an `output_retry`, each its own attempt (design §7.2 step 6 L600; §4.3 L316 names `purpose`),
    so `model` is not a value. The model and role are set for a model attempt only by convention:
    any attempt may leave them out."""
    reservation = _reservation(purpose=purpose)
    assert reservation.purpose is c.ReservationPurpose(purpose)
    assert (reservation.status, reservation.actual) == (c.ReservationStatus.HELD, None)
    assert [member.value for member in c.ReservationPurpose] == RESERVATION_PURPOSES
    assert [member.value for member in c.ReservationStatus] == ["held", "settled"]
    assert [key.kind for key in reservation.scopes] == [c.BudgetScopeKind.ROOT_RUN, c.BudgetScopeKind.DEPLOYMENT]
    assert _reservation(purpose=purpose, role=None, model=None).model is None
    for bad in ("model", "Main", "output-retry", "summary", "lookup ", ""):
        with pytest.raises(ValidationError):
            _reservation(purpose=bad)
    for bad in ("open", "released", "Held", ""):
        with pytest.raises(ValidationError):
            _reservation(status=bad)
    with pytest.raises(ValidationError):
        _reservation(scopes=())  # an attempt is charged against at least its root run
    with pytest.raises(ValidationError):
        _reservation(scopes=({"kind": "root_run", "key": "run-1"},))
    assert type(_reservation(scopes=[_scope_key().model_dump(mode="json")]).scopes[0]) is c.BudgetScopeKey


def test_a_reservation_is_settled_exactly_when_it_has_an_actual():
    """Design §9.3 ("unknown usage holds its bound; holds are released only with evidence") and
    gateway-budget.md L48 (`settle(attempt_id, None)` keeps the hold): a reservation is `settled`
    only with an actual, and a `held` one has none. An actual above the bound is recorded truthfully
    (§9.3 "Overruns"), so no ceiling is checked here."""
    usd = lambda amount: c.Cost(amount=amount, currency="USD")  # noqa: E731
    settled = _reservation(status="settled", actual=usd(120_000), held=usd(0))
    assert settled.actual == usd(120_000)
    overrun = _reservation(status="settled", actual=usd(450_000), held=usd(0))
    assert overrun.actual.amount > overrun.bound.amount
    with pytest.raises(ValidationError):
        _reservation(status="settled", actual=None)
    with pytest.raises(ValidationError):
        _reservation(status="held", actual=usd(120_000))


def test_a_reservation_is_charged_to_exactly_one_root_run_scope_and_it_is_its_root():
    """Batch-1 review M-1; design §9.1 L909–921 and §9.3 ("Rollup": a child's usage is one reservation
    counted at every ancestor scope): every attempt belongs to a run tree, so it is charged to the
    tree's root-run row, once. That row's key is the run (state-events.md L53), so it is the
    reservation's `root_run_id`. A child's attempt adds its own child-run scope and keeps the root."""
    only_root = _reservation(scopes=(_scope_key(),))
    assert [key.kind for key in only_root.scopes] == [c.BudgetScopeKind.ROOT_RUN]
    principal = _scope_key(kind="principal", key="user-1", period="2026-10-12")
    assert len(_reservation(scopes=(_scope_key(), principal, _scope_key(kind="deployment", key="acme",
                                                                        period="2026-10-12"))).scopes) == 3
    child = _reservation(run_id="child-1", scopes=(_scope_key(), _scope_key(kind="child_run", key="child-1")))
    assert (child.root_run_id, child.run_id) == ("run-1", "child-1")
    deployment = _scope_key(kind="deployment", key="acme", period="2026-10-12")
    with pytest.raises(ValidationError):
        _reservation(scopes=(deployment, principal))  # no root-run scope: the attempt is charged to no run
    with pytest.raises(ValidationError):
        _reservation(scopes=(_scope_key(), _scope_key(key="run-2")))  # two root-run scopes
    with pytest.raises(ValidationError):
        _reservation(scopes=(_scope_key(key="run-2"), deployment))  # another run's root-run scope
    with pytest.raises(ValidationError):
        _reservation(run_id="child-1", scopes=(_scope_key(key="child-1"), deployment))  # the child as the root
    with pytest.raises(ValidationError):
        _reservation(scopes=(_scope_key(kind="child_run"), deployment))  # a child-run scope is not the root


def test_a_reservations_scope_keys_are_unique():
    """Batch-1 review M-1; design §9.3 ("never copied, so never charged twice") and state-events.md
    L53–54 (the key is `(kind, key, period)`; settlement updates exactly those rows): one key twice
    would charge the scope twice. The same scope in another period is another row."""
    deployment = _scope_key(kind="deployment", key="acme", period="2026-10-12")
    with pytest.raises(ValidationError):
        _reservation(scopes=(_scope_key(), deployment, deployment))
    month = _scope_key(kind="deployment", key="acme", period="2026-10")
    assert len(_reservation(scopes=(_scope_key(), deployment, month)).scopes) == 3


def test_a_reservation_never_holds_more_than_its_bound():
    """Batch-1 review M-1; design §9.3 L949–954: admission holds the bound, and a hold only falls (it
    is released with evidence), so `held` is at most `bound`. The overrun is the `actual` above the
    bound (recorded as it is), never a hold above it."""
    usd = lambda amount: c.Cost(amount=amount, currency="USD")  # noqa: E731
    assert _reservation(held=usd(300_000)).held == usd(300_000)  # admission: held == bound
    assert _reservation(held=usd(0), status="settled", actual=usd(120_000)).held == usd(0)
    assert _reservation(held=usd(100_000)).held == usd(100_000)
    with pytest.raises(ValidationError):
        _reservation(held=usd(300_001))
    with pytest.raises(ValidationError):
        _reservation(held=usd(450_000), status="settled", actual=usd(450_000))


def test_a_spec_snapshot_stores_the_spec_as_json():
    """Spec 01 §4.1 (`SpecSnapshot`: spec_hash, spec, report, core_release) and design §8.1 L791:
    `spec_hash` → validated spec, composition report, core release. The spec is stored as the JSON
    object it is, not as 01.06's `AgentSpec`, which this record must not depend on."""
    snapshot = _spec_snapshot()
    assert snapshot.spec["profile"] == "assist" and snapshot.report["warnings"] == ()
    with pytest.raises(ValidationError):
        _spec_snapshot(spec=[1])


# ---------------------------------------------------------------------------------------------
# The module's surface.
# ---------------------------------------------------------------------------------------------

NEW_NAMES = [
    "BudgetScope", "BudgetScopeKey", "BudgetScopeKind", "Artifact", "ContextLimit", "Event", "EventDraft", "EventType",
    "FitOk", "FitResult", "MessageRow", "Operation", "OperationResolution", "PolicyRevision", "Reservation",
    "ReservationPurpose", "ReservationStatus", "Run", "RunRequest", "RunResult", "RunSegment", "SpecSnapshot",
    "UsageSummary",
]


def test_the_new_names_are_exported_and_all_lists_exactly_the_public_names():
    """Every public name is in `__all__`, and nothing else is (spec 01 §4.1): the names this item adds
    are exported, and a name defined at the top of the module without a leading underscore is
    listed, so a reader's `from agentogami.contracts import *` sees what the module defines."""
    assert set(NEW_NAMES) <= set(c.__all__)
    assert len(c.__all__) == len(set(c.__all__))
    tree = ast.parse(Path(c.__file__).read_text(encoding="utf-8"))
    defined: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            defined.add(node.name)
        elif isinstance(node, ast.Assign):
            defined.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defined.add(node.target.id)
    assert {name for name in defined if not name.startswith("_")} == set(c.__all__)
