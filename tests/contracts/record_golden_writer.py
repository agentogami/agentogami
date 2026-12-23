"""Writes the record goldens: one JSON fixture for every contract record and for AgentSpec (work item
01.07; spec 01 section 4.1 and section 4.2).

    python tests/contracts/record_golden_writer.py            # write golden/records/*.json
    python tests/contracts/record_golden_writer.py --check    # exit 1 on any drift, write nothing

Each case is built from Python values (``build_cases``): the maintenance example of design section 12.2
(Acme, the work order on asset A-1001, the supervisors Alice and Bob) carried through the records of
design section 5 and the row shapes of section 8.1. Nothing is random and nothing reads a clock: ids are
fixed names, timestamps are fixed UTC instants of 2026-10-12, and a digest is the sha256 of the empty
string. Three kinds of value are the sha256 of a fixed short text instead (``sha``): the fingerprints
of a budget row, the image digest of an exec request, and the bytes of an artifact (so that its hash
and its size agree). The period strings of the budget rows follow gateway-budget §4: "run" for a run row,
the UTC day ("2026-10-12") for a deployment or principal row.

A case is written as ``<Record>.<case>.json`` in ``golden/records/``: the record's
``model_dump(mode="json")`` as it is (the contract itself dumps a set sorted, so the same bytes come
out under every PYTHONHASHSEED; ``test_contract_goldens.py`` proves it), then
``json.dumps(indent=2, sort_keys=True, ensure_ascii=False)`` and a final newline. Where a record has
optional fields or defaults, its ``full`` case sets every field that its own rules allow and its
``minimal`` case leaves the optional ones at their default or ``None``; a record with variants that
change its shape has one case per variant (a ``Decision``'s three kinds, an ``Operation``'s statuses,
a ``RunResult``'s statuses). A rename or a retype of a field then breaks the parse of its fixture.

Before 1.0.0 a change to a record regenerates the fixtures, with a progress.md line (spec 01 section
4.2); this script is that regeneration, and ``test_contract_goldens.py`` runs ``--check`` in-process.
A record that cannot be a JSON fixture by design is listed with its reason in that test's ``EXEMPT``.

Pattern from deepagents@4394bcd libs/deepagents/tests/unit_tests/smoke_tests/test_system_prompt.py:
_assert_snapshot (L55-64), with changes: Deep Agents writes the snapshot when a pytest flag or a
missing file asks for it and otherwise compares the rendered text; here the rendering and the
comparison are separate (``render``, ``check``), a missing or stale file is reported with the full list
(Hermes tui_gateway/contracts/registry.py:assert_complete, L145-162), and writing is the script's
default rather than a test flag.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from pydantic_ai.messages import ModelMessagesTypeAdapter

from agentogami import contracts as c
from test_contracts_agentspec import design_example, pin  # the design section 12.2 example, transcribed

GOLDEN_DIR = Path(__file__).resolve().parent / "golden" / "records"
REGENERATE = "python tests/contracts/record_golden_writer.py"

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()  # the digest wherever one is needed


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def render(record: BaseModel) -> str:
    return json.dumps(record.model_dump(mode="json"), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


# ---------------------------------------------------------------------------
# The fixed world: ids, instants, money (design section 12.2)
# ---------------------------------------------------------------------------


def at(hour: int, minute: int = 0, second: int = 0, day: int = 12) -> datetime:
    return datetime(2026, 10, day, hour, minute, second, tzinfo=timezone.utc)


CLIENT = TENANT = "acme"  # the tenant equals the client when it has no sub-tenants (design section 5)
SESSION, RUN, CHILD_RUN = "ses-1001", "run-1001", "run-1001-c1"
SEGMENT, SDK_RUN = "seg-1001-1", "sdk-run-1001-1"
OP, READ_OP = "op-1001-1", "op-1001-0"
APPROVAL, GRANT = "apr-1001-1", "grant-1001-1"
CALL, READ_CALL = "call-work-order-1", "call-get-contact-1"
ATTEMPT, TOOL_ATTEMPT, SETTLED_ATTEMPT = "att-1001-1", "att-1001-2", "att-1001-3"
ARTIFACT = "art-1001-1"
REQUESTER, REVIEWER = "sup-alice", "sup-bob"

ADMITTED_AT = at(9, 0, 0)
DEADLINE = at(9, 0, 0, day=15)  # `deadline: 72h` after admission (design section 12.2)
EXPIRES_AT = at(9, 0, 30, day=13)  # `expires_after: 24h` after the request

ARGS = {"asset_id": "A-1001", "priority": "high", "summary": "Replace the pump."}
DESCRIPTION = "Create a high work order for asset A-1001: Replace the pump."
PRECONDITIONS = {"expected_asset_version": 7}
RESOURCE = "acme:asset:A-1001"  # design section 12.2: the `workorders.create` resource key
POLICY_REVISION = 3
CORE_RELEASE = "0.1.0"


def usd(micro: int) -> c.Cost:
    return c.Cost(amount=micro, currency="USD")


PRINCIPAL = c.Principal(
    client_id=CLIENT, tenant_id=TENANT, subject_id=REQUESTER, kind=c.PrincipalKind.USER,
    # The design's `supervisor` role (design section 12.2).
    scopes=frozenset({"assets.read", "workorders.read", "workorders.write", "crm.read", "crm.write"}),
)
LIMITS = c.Limits(  # the design's per-run limits and its `per_run: 2.00` as micro-units
    model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=2_000_000,
)
SCOPE = c.RunScope(
    allowed_tools=frozenset({"workorders.create", "get_contact", "add_note"}), limits=LIMITS, depth=0, deadline=DEADLINE,
)
CHILD_SCOPE = c.RunScope(  # a child's scope is a subset of its parent's (I4)
    allowed_tools=frozenset({"get_contact"}),
    limits=c.Limits(model_requests=10, tool_calls=20, active_time_s=120.0, policy_denials=0, spend=500_000),
    depth=1, deadline=DEADLINE,
)
REVIEWERS = c.ReviewerRule(roles=frozenset({"supervisor"}), count=1, not_requester=True)  # design section 12.2
USAGE = c.UsageSummary(settled=usd(412_000), held=usd(600_000))

WRITE = c.PreparedAction(
    op_id=OP, call_key=(RUN, CALL), tool="workorders.create", tool_version="1",
    effect=c.EffectClass.WRITE_RECONCILABLE, args=ARGS, resource_key=RESOURCE,
    preconditions=PRECONDITIONS, description=DESCRIPTION, digest=EMPTY_SHA256,
)
READ = c.PreparedAction(
    op_id=READ_OP, call_key=(RUN, READ_CALL), tool="get_contact", tool_version="1", effect=c.EffectClass.READ,
    args={"contact_id": "C-204"}, resource_key=None, preconditions={}, description="Read contact C-204.",
    digest=EMPTY_SHA256,
)

ARTIFACT_BYTES = '{"contacts": [], "total": 0}\n'
BLOB = c.BlobRef(name="9c1f0e7a4b2d4e6f8a3b5c7d9e1f2a4b", sha256=sha(ARTIFACT_BYTES), size=len(ARTIFACT_BYTES))


def sdk_message(raw: dict[str, Any]) -> dict[str, Any]:
    """`raw` as the SDK writes it: through `ModelMessagesTypeAdapter` once, so the fixture holds the
    SDK's own canonical JSON of one message (a `MessageRow.payload`) and a payload the SDK cannot
    read fails here."""
    (message,) = ModelMessagesTypeAdapter.validate_json(json.dumps([raw]).encode("utf-8"))
    return json.loads(ModelMessagesTypeAdapter.dump_json([message]))[0]


# ---------------------------------------------------------------------------
# The cases
# ---------------------------------------------------------------------------


def build_cases() -> dict[str, BaseModel]:
    """Every case: `<Record>.<case>` -> the record. The writer, `--check` and the test all start here."""
    cases: dict[str, BaseModel] = {}

    def add(case: str, record: BaseModel) -> None:
        key = f"{type(record).__name__}.{case}"
        assert key not in cases, f"{key} is built twice"
        cases[key] = record

    identity(add)
    tool_path(add)
    runs_and_events(add)
    rows(add)
    ports(add)
    agent_spec(add)
    return cases


def identity(add: Any) -> None:
    add("design_example", LIMITS)
    add("design_example", SCOPE)
    add("supervisor", PRINCIPAL)
    add("current_run", c.CapabilityStoreContext(principal=PRINCIPAL, session_id=SESSION, run_id=RUN, scope=SCOPE))
    root = dict(
        principal=PRINCIPAL, acting_as=None, session_id=SESSION, run_id=RUN, segment_id=SEGMENT,
        root_run_id=RUN, parent_run_id=None, policy_revision=POLICY_REVISION, generation=1,
    )
    add("minimal", c.RunIdentity(**root))  # a root run, acting as the user
    add("full", c.RunIdentity(  # a child run acting as a service identity
        **{**root, "acting_as": "svc-acme-api", "run_id": CHILD_RUN, "parent_run_id": RUN, "generation": 2},
    ))
    add("tenant", c.Scope(client_id=CLIENT, tenant_id=TENANT))
    add("system", c.Scope.system(CLIENT))


def tool_path(add: Any) -> None:
    add("paid_call", c.ToolCost(per_call=50_000))
    add("usd", usd(125_000))
    add("write", WRITE)
    add("read", READ)
    add("full", c.AuthorizedAction(
        prepared=WRITE, approval_id=APPROVAL, reservation_id=TOOL_ATTEMPT, idempotency_key=OP, generation=1,
    ))
    add("minimal", c.AuthorizedAction(
        prepared=READ, approval_id=None, reservation_id=None, idempotency_key=READ_OP, generation=1,
    ))
    add("granted", c.AuthorizedAction(
        prepared=WRITE, approval_id=None, grant_id="grant_1", reservation_id=TOOL_ATTEMPT,
        idempotency_key=OP, generation=1,
    ))
    add("default", c.ApprovalNever())
    add("default", c.ApprovalAlways())
    add("found", c.LookupFound(receipt={"id": "WO-77"}))
    add("default", c.LookupAbsent())
    add("timed_out", c.LookupIndeterminate(reason="The work-order search timed out."))
    add("partial", c.LookupResumable(op_id=OP, digest=EMPTY_SHA256,
                                     receipt={"completed_phase": "branch", "branch": "approved-work"}))
    add("full", c.ReviewerRule(roles=frozenset({"supervisor", "plant-manager"}), count=1, not_requester=True))
    add("minimal", c.ReviewerRule(roles=frozenset({"supervisor"}), count=1, not_requester=False))
    add("subject", c.ReviewerRule(roles=frozenset(), count=1, subject_id="alice"))
    add("default", c.Allow())
    add("supervisor", c.Ask(reviewers=REVIEWERS, reason="Creating a work order changes the maintenance plan."))
    add("missing_scope", c.Deny(reason="The principal does not hold the workorders.write scope."))
    pending = dict(
        approval_id=APPROVAL, op_id=OP, digest=EMPTY_SHA256, tool_version="1", requested_by=REQUESTER,
        reviewers=REVIEWERS, decided_by=None, policy_revision=POLICY_REVISION, expires_at=EXPIRES_AT,
        revision=0, status=c.ApprovalStatus.PENDING,
    )
    add("pending", c.Approval(**pending))
    add("approved", c.Approval(**{**pending, "decided_by": REVIEWER, "revision": 1, "status": c.ApprovalStatus.APPROVED}))
    add("success", c.ToolOutcome(
        kind=c.OutcomeKind.SUCCESS, receipt={"id": "WO-77", "status": "open"}, model_result="Created work order WO-77.",
        artifact_refs=(ARTIFACT,), usage=usd(50_000),
    ))
    add("no_effect_failure", c.ToolOutcome(
        kind=c.OutcomeKind.NO_EFFECT_FAILURE, receipt=None, model_result="Asset A-1001 does not exist.",
        artifact_refs=(), usage=None,
    ))
    add("uncertain", c.ToolOutcome(
        kind=c.OutcomeKind.UNCERTAIN, receipt=None, model_result="The destination did not answer; the result is unknown.",
        artifact_refs=(), usage=None,
    ))
    add("full", c.ReadAudit(
        run_id=RUN, tool_call_id=READ_CALL, tool="get_contact", digest=EMPTY_SHA256,
        outcome=c.OutcomeKind.SUCCESS, artifact_ref=ARTIFACT,
    ))
    add("before_call", c.ReadAudit(  # `audit: before_call` commits before the call, so there is no outcome yet
        run_id=RUN, tool_call_id=READ_CALL, tool="get_contact", digest=EMPTY_SHA256, outcome=None, artifact_ref=None,
    ))
    add("full", c.ToolDenial(  # the reason is the fixed sentence the model read, never the rule behind it
        run_id=RUN, tool_call_id=READ_CALL, tool="get_contact", reason="This tool is not available in this run.",
    ))
    add("uncounted", c.ToolDenial(  # nothing refused it: this installation has no execution backend for the tool
        run_id=RUN, tool_call_id=READ_CALL, tool="run_script", reason="Not available here.", counted=False,
    ))


def runs_and_events(add: Any) -> None:
    request = dict(
        client_id=CLIENT, principal=PRINCIPAL, request_key="req-0001", fingerprint=EMPTY_SHA256, session_id=SESSION,
        input="Create a high-priority work order for asset A-1001: replace the pump.", supersede=False,
    )
    add("minimal", c.RunRequest(**request))
    add("full", c.RunRequest(**{**request, "supersede": True, "mode": "chat"}))
    add("mid_run", USAGE)
    result = dict(
        run_id=RUN, status=c.RunStatus.COMPLETED, output="The work order WO-77 was created for asset A-1001.",
        partial=None, limit_reason=None, verification_status=c.VerificationStatus.PASSED,
        pending_approvals=(), unresolved_operations=(), usage=USAGE,
    )
    add("completed", c.RunResult(**result))
    add("waiting_approval", c.RunResult(**{
        **result, "status": c.RunStatus.WAITING_APPROVAL, "output": None,
        "verification_status": c.VerificationStatus.NOT_REQUESTED, "pending_approvals": (APPROVAL,),
    }))
    add("limit_reached", c.RunResult(**{
        **result, "status": c.RunStatus.LIMIT_REACHED, "output": None, "limit_reason": c.LimitReason.MODEL_REQUESTS,
        "partial": "I found asset A-1001 but ran out of model requests before creating the work order.",
        "verification_status": c.VerificationStatus.NOT_REQUESTED,
    }))
    add("failed", c.RunResult(**{
        **result, "status": c.RunStatus.FAILED, "output": None, "partial": "I read the contact, then the CRM call failed.",
        "verification_status": c.VerificationStatus.UNVERIFIED,
    }))
    add("cancelled", c.RunResult(**{  # only a cancelled run may end with an unresolved operation
        **result, "status": c.RunStatus.CANCELLED, "output": None,
        "partial": "The work order request was sent, but its outcome is not known.",
        "verification_status": c.VerificationStatus.NOT_REQUESTED, "unresolved_operations": (OP,),
    }))
    add("default", c.FitOk())
    add("over", c.ContextLimit(needed=204_250, available=200_000))
    event = dict(
        schema_version=1, event_id="evt-1001-0001", seq=1, ts=ADMITTED_AT, type=c.EventType.RUN_ADMITTED,
        client_id=CLIENT, session_id=SESSION, run_id=RUN, segment_id=None, root_run_id=RUN, parent_run_id=None,
        op_id=None, attempt_id=None, payload={"request_key": "req-0001", "spec_hash": EMPTY_SHA256},
    )
    add("minimal", c.Event(**event))
    settled = {"purpose": "tool", "actual": {"amount": 50_000, "currency": "USD"}}
    add("full", c.Event(**{  # an event of a child run, about a priced tool call
        **event, "event_id": "evt-1001-0012", "seq": 12, "ts": at(9, 1, 31), "type": c.EventType.ATTEMPT_SETTLED,
        "run_id": CHILD_RUN, "segment_id": SEGMENT, "parent_run_id": RUN, "op_id": OP, "attempt_id": TOOL_ATTEMPT,
        "payload": settled,
    }))
    draft = dict(type=c.EventType.RUN_COMPLETED, run_id=RUN, segment_id=None, op_id=None, attempt_id=None,
                 payload={"status": "completed"})
    add("minimal", c.EventDraft(**draft))
    add("full", c.EventDraft(**{
        **draft, "type": c.EventType.ATTEMPT_SETTLED, "run_id": CHILD_RUN, "segment_id": SEGMENT, "op_id": OP,
        "attempt_id": TOOL_ATTEMPT, "payload": settled,
    }))


def rows(add: Any) -> None:
    base = dict(client_id=CLIENT, tenant_id=TENANT, created_at=at(9, 0, 5))

    run = dict(
        **base, run_id=RUN, session_id=SESSION, root_run_id=RUN, parent_run_id=None, status=c.RunStatus.COMPLETED,
        limit_reason=None, stop_reason=None, spec_hash=EMPTY_SHA256, core_release=CORE_RELEASE, principal=PRINCIPAL,
        scope=SCOPE, deadline=DEADLINE, policy_revision=POLICY_REVISION,
        input="Create a high-priority work order for asset A-1001: replace the pump.",
        result="The work order WO-77 was created for asset A-1001.", active_time_s=41.0, active_since=None,
        cancel_requested=False, generation=1, lease_owner=None, lease_expires_at=None, revision=12,
        resume_requested=False, policy_denials=0, mode="work",
    )
    add("completed", c.Run(**run))
    add("limit_reached", c.Run(**{  # the frontier refused the count: its stop is kept
        **run, "status": c.RunStatus.LIMIT_REACHED, "limit_reason": c.LimitReason.TOOL_CALLS,
        "stop_reason": c.LimitReason.TOOL_CALLS,
        "result": "I read 80 records and stopped before creating the work order.", "active_time_s": 188.5,
        "policy_denials": 1,
    }))
    add("running", c.Run(**{  # a child run: every nullable column is set (its frontier set the stop)
        **run, "run_id": CHILD_RUN, "parent_run_id": RUN, "status": c.RunStatus.RUNNING, "scope": CHILD_SCOPE,
        "contracts_version": c.CONTRACTS_VERSION,  # current/full; the legacy examples above remain unknown
        "stop_reason": c.LimitReason.NO_PROGRESS,
        "input": "Look up contact C-204.", "result": None, "active_time_s": 12.5, "active_since": at(9, 1, 0),
        "generation": 2, "lease_owner": "worker-1", "lease_expires_at": at(9, 2, 0), "revision": 7,
    }))
    add("generation_1", c.RunFence(run_id=RUN, generation=1))
    segment = dict(**base, segment_id=SEGMENT, run_id=RUN, generation=1, sdk_run_id=None, worker="worker-1",
                   started_at=at(9, 0, 5), ended_at=None, end_reason=None)
    add("open", c.RunSegment(**segment))
    add("ended", c.RunSegment(**{
        **segment, "sdk_run_id": SDK_RUN, "ended_at": at(9, 0, 40), "end_reason": "waiting_approval",
    }))

    user = sdk_message({
        "parts": [{"content": "Create a high-priority work order for asset A-1001: replace the pump.",
                   "timestamp": "2026-10-12T09:00:05Z", "part_kind": "user-prompt"}],
        "timestamp": "2026-10-12T09:00:05Z", "instructions": "Be brief.", "kind": "request", "run_id": SDK_RUN,
    })
    response = sdk_message({
        "parts": [
            {"content": "I will create the work order.", "part_kind": "text"},
            {"tool_name": "workorders.create", "args": ARGS, "tool_call_id": CALL, "part_kind": "tool-call"},
        ],
        "usage": {"input_tokens": 812, "output_tokens": 64}, "model_name": "claude-sonnet-5-5",
        "timestamp": "2026-10-12T09:00:20Z", "kind": "response", "provider_name": "anthropic",
        "finish_reason": "tool_call", "run_id": SDK_RUN,
    })
    message = dict(**base, run_id=RUN, idx=0, session_id=SESSION, segment_id=SEGMENT, payload=user,
                   sdk_version="1.107.1", tool_call_ids=())
    add("user_prompt", c.MessageRow(**message))
    add("tool_call", c.MessageRow(**{**message, "idx": 1, "payload": response, "tool_call_ids": (CALL,)}))

    op = dict(
        **base, op_id=OP, run_id=RUN, tool_call_id=CALL, tool="workorders.create", tool_version="1",
        effect=c.EffectClass.WRITE_RECONCILABLE, args=ARGS, resource_key=RESOURCE, preconditions=PRECONDITIONS,
        description=DESCRIPTION, digest=EMPTY_SHA256, idempotency_key=None, status=c.OperationStatus.AWAITING_APPROVAL,
        approval_id=APPROVAL, grant_id=None, generation=None, receipt=None, result_ref=None, reason=None,
        resolution=None, evidence=None, resolved_by=None, admitted_at=None, completed_at=None, resolved_at=None,
    )
    admitted = {"idempotency_key": OP, "generation": 1, "admitted_at": at(9, 1, 30)}
    sent = {**admitted, "receipt": {"id": "WO-77", "status": "open"}, "completed_at": at(9, 1, 31)}
    add("awaiting_approval", c.Operation(**op))
    add("read_awaiting_approval", c.Operation(**{  # a read needs approval too; it has no resource key
        **op, "op_id": READ_OP, "tool_call_id": READ_CALL, "tool": "get_contact", "effect": c.EffectClass.READ,
        "args": {"contact_id": "C-204"}, "resource_key": None, "preconditions": {}, "description": "Read contact C-204.",
        "approval_id": "apr-1001-2",
    }))
    add("rejected", c.Operation(**{
        **op, "status": c.OperationStatus.REJECTED, "reason": "Approval denied by sup-bob.",
    }))
    add("admitted", c.Operation(**{**op, **admitted, "status": c.OperationStatus.ADMITTED}))
    add("succeeded", c.Operation(**{
        **op, **sent, "status": c.OperationStatus.SUCCEEDED, "result_ref": ARTIFACT,
    }))
    add("granted", c.Operation(**{  # authorized by a session grant, not an approval
        **op, **sent, "status": c.OperationStatus.SUCCEEDED, "approval_id": None, "grant_id": GRANT,
    }))
    add("unknown", c.Operation(**{
        **op, **admitted, "status": c.OperationStatus.UNKNOWN,
        "reason": "The response was lost: the request was sent and the connection timed out.",
    }))
    add("resolved", c.Operation(**{
        **op, **admitted, "status": c.OperationStatus.RESOLVED, "resolution": c.OperationResolution.APPLIED,
        "evidence": {"checked_by": REVIEWER, "work_order": "WO-77", "note": "Found in the maintenance system."},
        "resolved_by": REVIEWER, "resolved_at": at(10, 15, 0),
    }))

    artifact = dict(
        **base, artifact_id=ARTIFACT, name=BLOB.name, sha256=BLOB.sha256, size=BLOB.size, media_type="application/json",
        data_class="tool_result", owner=REQUESTER, run_id=RUN, tool_call_id=READ_CALL,
    )
    add("full", c.Artifact(**artifact))
    add("upload", c.Artifact(**{  # an upload has no call
        **artifact, "artifact_id": "art-1001-2", "name": "4be07f12a9c34d58b6e0f13a77c2d9e5", "media_type": "application/pdf",
        "data_class": "upload", "run_id": None, "tool_call_id": None,
    }))
    add("example", c.PolicyRevision(
        **base, revision=POLICY_REVISION, content_hash=EMPTY_SHA256, author="admin-carol", effective_at=at(8, 0, 0),
        content={
            "roles": {"supervisor": ["assets.read", "workorders.read", "workorders.write", "crm.read", "crm.write"]},
            "approvals": {"workorders.create": {"reviewers": {"role": "supervisor", "not_requester": True}}},
            "max_policy_denials": 3,
        },
    ))
    grant = dict(  # sup-bob's "approve for this session" on the work order's approval
        **base, grant_id=GRANT, session_id=SESSION, tool="workorders.create", tool_version="1",
        policy_revision=POLICY_REVISION, granted_by=REVIEWER, approval_id=APPROVAL, ended_at=None, end_reason=None,
    )
    add("live", c.SessionGrant(**grant))
    add("ended", c.SessionGrant(**{  # a new policy revision ends every live grant made under the old one
        **grant, "ended_at": at(10, 0, 0), "end_reason": c.GrantEndReason.POLICY_REVISION,
    }))

    day = "2026-10-12"  # a deployment or principal row's period is its UTC day (gateway-budget §4)
    deployment = c.BudgetScopeKey(kind=c.BudgetScopeKind.DEPLOYMENT, key=CLIENT, period=day)
    principal = c.BudgetScopeKey(kind=c.BudgetScopeKind.PRINCIPAL, key=REQUESTER, period=day)
    root = c.BudgetScopeKey(kind=c.BudgetScopeKind.ROOT_RUN, key=RUN, period="run")
    add("root_run", root)
    add("root_run", c.BudgetScope(
        **base, kind=root.kind, key=root.key, period=root.period, allowance=usd(2_000_000), settled=usd(412_000),
        held=usd(600_000), max_model_requests=40, max_tool_calls=80, model_requests=6, tool_calls=9,
        recent_fingerprints=((sha("call-1"), sha("result-1")), (sha("call-2"), sha("result-2"))),
    ))
    add("deployment_day", c.BudgetScope(
        **base, kind=deployment.kind, key=deployment.key, period=deployment.period, allowance=usd(50_000_000),
        settled=usd(8_300_000), held=usd(600_000), max_model_requests=None, max_tool_calls=None, model_requests=0,
        tool_calls=0,
    ))
    reservation = dict(
        **base, attempt_id=ATTEMPT, run_id=RUN, root_run_id=RUN, segment_id=SEGMENT, generation=1,
        purpose=c.ReservationPurpose.MAIN, role="main", model="anthropic:claude-sonnet-5-5", bound=usd(300_000),
        held=usd(300_000), actual=None, scopes=(deployment, principal, root), status=c.ReservationStatus.HELD,
    )
    add("model_held", c.Reservation(**reservation))
    add("model_settled", c.Reservation(**{
        **reservation, "attempt_id": SETTLED_ATTEMPT, "held": usd(0), "actual": usd(212_000),
        "status": c.ReservationStatus.SETTLED,
    }))
    add("tool", c.Reservation(**{  # a paid tool call: no role or model, charged to the root run only
        **reservation, "attempt_id": TOOL_ATTEMPT, "purpose": c.ReservationPurpose.TOOL, "role": None, "model": None,
        "bound": usd(50_000), "held": usd(50_000), "scopes": (root,),
    }))
    assist = c.AgentSpec.model_validate(minimal_assist())
    add("assist", c.SpecSnapshot(
        **base, spec_hash=EMPTY_SHA256, core_release=CORE_RELEASE, spec=assist.model_dump(mode="json"),
        report={
            "profile": "assist", "capabilities": [], "spend_mode": "brake", "unverified": [], "approvals": [],
            "tools": [{"name": "get_asset", "effect": "read", "resource_key": None, "approval": "never"}],
            "limits": {"model_requests": None, "tool_calls": None, "active_time_s": None},
        },
    ))


def ports(add: Any) -> None:
    # Spec 04 v1 04.30: the required scope and a normalized, untrusted passage.
    add("tenant", c.TenantScope(client_id=CLIENT, tenant_id=TENANT))
    add("manual", c.Passage(id="manual-1001", text="Inspect asset A-1001.", source="maintenance-manual",
                            score=0.8, tenant_id=TENANT))
    add("design_example", c.SpecRef(client_id=CLIENT, name="acme-maintenance", version="0.3.0", spec_hash=EMPTY_SHA256))
    add("example", BLOB)
    add("example", c.FitRequest(window=200_000, input_tokens=41_250, output_limit=4_000))
    report = c.ExecFile(path="report.py", ref=BLOB)
    add("example", report)
    request = dict(
        op_id=OP, image_digest=f"sha256:{sha('image: python:3.12-slim')}", argv=("python", "report.py", "--asset", "A-1001"),
        files=(report, c.ExecFile(path="data/assets.csv", ref=BLOB)), scratch_quota_bytes=67_108_864,
        egress_hosts=("api.acme.example",),
    )
    add("full", c.ExecRequest(**request))
    add("minimal", c.ExecRequest(**{
        **request, "argv": ("echo", "hello"), "files": (), "scratch_quota_bytes": 1_048_576, "egress_hosts": (),
    }))
    add("example", c.ExecLimits(
        cpus=1.0, memory_bytes=536_870_912, max_processes=64, wall_time_s=30.0, output_bytes=65_536,
    ))
    result = dict(
        op_id=OP, exit_code=0, stdout_excerpt="Report written to out.csv\n", stderr_excerpt="", truncated=False,
        timed_out=False, scratch_files=(c.ExecFile(path="out.csv", ref=BLOB),), journal_ref="journal-1001-1",
    )
    add("success", c.ExecResult(**result))
    add("timed_out", c.ExecResult(**{
        **result, "exit_code": -9, "stdout_excerpt": "Reading 1,000,000 rows...\n", "stderr_excerpt": "Killed\n",
        "truncated": True, "timed_out": True, "scratch_files": (),
    }))
    add("anthropic", c.SecretRef(secret="acme/prod/anthropic"))  # a name from deploy/prod.yaml, never a value
    layers = (
        c.Instruction(layer=3, text="Confirm the asset id before you create a work order."),
        c.Instruction(layer=5, text="Reply in the language of the request."),
    )
    add("example", layers[0])
    add("instructions_only", c.CapabilityParts(instructions=layers))  # the one part of it that is data


def minimal_assist() -> dict[str, Any]:
    """An assist agent: one model role, one tool module (READ tools only), no MCP server."""
    return {
        "spec_version": 1, "name": "acme-assist", "version": "0.1.0", "profile": "assist",
        "models": {"main": {"model": "anthropic:claude-sonnet-5-5", "max_output_tokens": 4000}},
        "instructions": "You answer questions about Acme assets from the asset register. Be brief.",
        "tools": {"modules": ["acme_agent.tools"]},
    }


def mcp_with_policy() -> dict[str, Any]:
    """An act agent whose only tools are an MCP server's: reads, a reconcilable write and an unsafe
    write, policy approvals with reviewers and an expiry, and a budget written the way YAML reads it
    (`2.5` and `25`), which the record stores with six decimal places."""
    return {
        "spec_version": 1, "name": "acme-crm-assistant", "version": "1.0.0", "profile": "act",
        "models": {"main": {
            "model": "anthropic:claude-sonnet-5-5", "max_output_tokens": 4000, "fallback": ["anthropic:claude-haiku-4-5"],
        }},
        "instructions": "prompts/system.md",
        "skill_search": False,
        "mcp": {"crm": {"allow": {
            "get_contact": {
                "effect": "read", "scopes": ["crm.read"], "schema": pin("a"), "approval": "never",
                "timeout_s": 10.0, "max_result_tokens": 2000,
            },
            "find_note_by_ref": {"effect": "read", "scopes": ["crm.read"], "schema": pin("b"), "expose": False},
            "add_note": {
                "effect": "write_reconcilable", "scopes": ["crm.write"], "schema": pin("c"), "approval": "always",
                "resource": "crm:contact:{contact_id}", "lookup": "find_note_by_ref", "ref_arg": "external_ref",
            },
            "delete_contact": {
                "effect": "write_unsafe", "scopes": ["crm.write"], "schema": pin("d"), "approval": "always",
                "resource": "crm:contact:{contact_id}",
            },
        }}},
        "policy": {
            "roles": {"agent": ["crm.read"], "supervisor": ["crm.read", "crm.write"]},
            "approvals": {
                "crm.add_note": {"reviewers": {"role": "supervisor"}},
                "crm.delete_contact": {
                    "reviewers": {"role": "supervisor", "not_requester": True}, "expires_after": "4h",
                },
            },
            "max_policy_denials": 5,
        },
        "limits": {
            "per_run": {"model_requests": 20, "tool_calls": 40, "active_time_s": 300, "deadline": "24h"}, "max_depth": 0,
        },
        "budget": {"mode": "brake", "currency": "USD", "per_run": 2.5, "per_deployment_day": 25},
        "capabilities": {"retrieval": {
            "index": "crm-notes", "top_k": 5, "rerank": True, "min_score": 0.25, "tags": ["crm", "notes"],
            "filters": {"lang": "en"}, "cutoff": None,
        }},
    }


def agent_spec(add: Any) -> None:
    design = design_example()
    add("design_example", c.AgentSpec.model_validate(design))
    add("minimal", c.AgentSpec.model_validate(minimal_assist()))
    add("mcp_policy", c.AgentSpec.model_validate(mcp_with_policy()))
    # The parts of a spec, from the same example: what the record does with each optional field.
    main_role = design["models"]["main"]
    add("full", c.ModelRoleSpec.model_validate({**main_role, "fallback": ["anthropic:claude-haiku-4-5"]}))
    add("minimal", c.ModelRoleSpec.model_validate(design["models"]["summarizer"]))
    add("listed", c.SharedSkillSpec.model_validate(design["skills"][0]))
    add("unlisted", c.LocalSkillSpec.model_validate(design["skills"][1]))
    add("full", c.ToolModulesSpec.model_validate({"modules": ["acme_agent.tools", "acme_agent.reports"]}))
    add("minimal", c.ToolModulesSpec.model_validate({}))
    # A conversation tag of the client's closed list, with and without its meaning line
    add("full", c.ConversationTag.model_validate({"id": "billing", "label": "Billing", "meaning": "A question about an invoice or a payment"}))
    add("minimal", c.ConversationTag.model_validate({"id": "delivery", "label": "ارسال"}))
    # A typed answer: an invoice's fields with a local reference, the answer always an object; and the default flag
    add("full", c.OutputSpec.model_validate({"schema": {
        "type": "object", "required": ["number", "total"], "additionalProperties": False,
        "properties": {"number": {"type": "string"}, "total": {"type": "number"},
                       "lines": {"type": "array", "items": {"$ref": "#/$defs/line"}}},
        "$defs": {"line": {"type": "object", "properties": {"amount": {"type": "number"}}}}}, "always": True}))
    add("minimal", c.OutputSpec.model_validate({"schema": {"type": "object"}}))
    entries = design["mcp"]["crm"]["allow"]
    add("write_reconcilable", c.McpAllowEntry.model_validate({
        **entries["add_note"], "approval": "always", "timeout_s": 20.0, "max_result_tokens": 2000,
    }))
    add("read", c.McpAllowEntry.model_validate(entries["get_contact"]))
    add("hidden_lookup", c.McpAllowEntry.model_validate({**entries["find_note_by_ref"], "approval": "never"}))
    add("crm", c.McpServerSpec.model_validate(design["mcp"]["crm"]))
    add("full", c.ReviewersSpec.model_validate({"role": "supervisor", "not_requester": True}))
    add("minimal", c.ReviewersSpec.model_validate({"role": "technician"}))
    add("full", c.PolicyApprovalSpec.model_validate(design["policy"]["approvals"]["workorders.create"]))
    add("minimal", c.PolicyApprovalSpec.model_validate({"reviewers": {"role": "supervisor"}}))
    add("deployment", c.PolicyControlSpec(mode="emergency_stop"))
    add("scoped", c.PolicyControlSpec(mode="read_only", tenant_id="acme", tool="workorders.create"))
    add("full", c.PolicySpec.model_validate(design["policy"]))
    add("minimal", c.PolicySpec.model_validate({}))
    add("paused", c.PolicySpec(controls=(c.PolicyControlSpec(mode="read_only", tenant_id="acme"),)))
    add("full", c.RunLimitsSpec.model_validate(design["limits"]["per_run"]))
    add("minimal", c.RunLimitsSpec.model_validate({}))
    add("full", c.LimitsSpec.model_validate(design["limits"]))
    add("minimal", c.LimitsSpec.model_validate({}))
    add("full", c.BudgetSpec.model_validate(design["budget"]))
    add("minimal", c.BudgetSpec.model_validate({}))


# ---------------------------------------------------------------------------
# Writing and checking
# ---------------------------------------------------------------------------


def expected_files() -> dict[str, str]:
    """File name -> content, for every case."""
    return {f"{key}.json": render(record) for key, record in build_cases().items()}


def check(directory: Path = GOLDEN_DIR) -> list[str]:
    """What differs between `directory` and what the cases render: a missing file, a changed file
    and a file no case builds, one line each (empty when the folder is exactly the cases')."""
    expected = expected_files()
    present = {path.name: path for path in directory.iterdir() if path.is_file()} if directory.is_dir() else {}
    problems = [f"{name}: missing" for name in sorted(expected.keys() - present.keys())]
    problems += [
        f"{name}: differs from what the writer builds"
        for name in sorted(expected.keys() & present.keys())
        if present[name].read_text(encoding="utf-8") != expected[name]
    ]
    problems += [f"{name}: no case builds it" for name in sorted(present.keys() - expected.keys())]
    return problems


def write(directory: Path = GOLDEN_DIR) -> int:
    """Write every case and remove the files no case builds; the number written."""
    directory.mkdir(parents=True, exist_ok=True)
    expected = expected_files()
    for stale in sorted(path for path in directory.iterdir() if path.is_file() and path.name not in expected):
        stale.unlink()
        print(f"removed {stale.name}")
    for name, text in expected.items():
        (directory / name).write_text(text, encoding="utf-8", newline="\n")
    return len(expected)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the record goldens, or check that they are current.")
    parser.add_argument("--check", action="store_true", help="exit 1 if any fixture is missing, stale or changed; write nothing")
    args = parser.parse_args(argv)
    if args.check:
        problems = check()
        for problem in problems:
            print(problem, file=sys.stderr)
        if problems:
            print(f"{len(problems)} fixture(s) out of date: run `{REGENERATE}`", file=sys.stderr)
            return 1
        print(f"{len(expected_files())} fixtures are current")
        return 0
    print(f"wrote {write()} fixtures to {GOLDEN_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
