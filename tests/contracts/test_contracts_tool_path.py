"""The kernel's tool-path contracts: `ToolSpec` with `ApprovalRule` and `ToolCost`, `Lookup`,
`PreparedAction`, `DIGEST_INPUTS`, `AuthorizedAction`, `Decision`, `Approval` and `ToolOutcome`
(work item 01.03; spec 01 §4.1 Tool path row, §4.2; design §5 L374–513, §7.3, §7.4, §8.3).

Contracts carry no behaviour (spec 01 §4.1), so these are unit tests on the records. The expected
values are literals from spec 01 §4.1, and the design's client write tool (§12.2 L1227–1258),
never recomputed from the module.
"""

from __future__ import annotations

import datetime as dt
import operator
from typing import Literal

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from agentogami import contracts as c

# sha256 of the empty string: a well-formed digest (64 lowercase hex characters, hashlib's
# `hexdigest()`, the form of Hermes `agent/tool_guardrails.py:_sha256`).
DIGEST = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
DEADLINE = dt.datetime(2026, 10, 15, 12, 0, tzinfo=dt.timezone.utc)


class CreateWorkOrder(BaseModel):
    """The input model of design §12.2's client write tool (L1233–1236)."""

    asset_id: str
    summary: str
    priority: Literal["low", "normal", "high"]


async def _find_work_order_by_ref(ref: str, ctx: object) -> object:
    """Design §12.2 L1238–1241: Acme enforces a unique external_ref, so `absent` is authoritative."""
    return c.LookupFound(receipt={"id": "wo-7"}) if ref == "op-1" else c.LookupAbsent()


def _tool_spec(**changes: object) -> c.ToolSpec:
    """Design §12.2 L1243–1250: `workorders.create`, WRITE_RECONCILABLE, asked every time."""
    fields = dict(
        name="workorders.create", version="1", input_model=CreateWorkOrder,
        effect=c.EffectClass.WRITE_RECONCILABLE, scopes=frozenset({"workorders.write"}),
        approval=c.ApprovalAlways(),
        resolve_resource=lambda args, ctx: f"acme:asset:{args.asset_id}",
        describe=lambda args: f"Create a {args.priority} work order for asset {args.asset_id}: {args.summary}",
        lookup_outcome=_find_work_order_by_ref,
    )
    return c.ToolSpec(**{**fields, **changes})


ARGS = {"asset_id": "42", "summary": "Replace the filter", "priority": "high"}
PREPARED = dict(
    op_id="op-1", call_key=("run-1", "call-1"), tool="workorders.create", tool_version="1",
    effect=c.EffectClass.WRITE_RECONCILABLE, args=ARGS, resource_key="acme:asset:42",
    preconditions={}, description="Create a high work order for asset 42: Replace the filter", digest=DIGEST,
)
OUTCOME = dict(kind=c.OutcomeKind.SUCCESS, receipt={"id": "wo-7"}, model_result="Created work order wo-7",
               artifact_refs=(), usage=None)


def _prepared(**changes: object) -> c.PreparedAction:
    return c.PreparedAction(**{**PREPARED, **changes})


def _reviewers() -> c.ReviewerRule:
    return c.ReviewerRule(roles=frozenset({"approver"}), count=1)


def _approval(**changes: object) -> c.Approval:
    fields = dict(
        approval_id="appr-1", op_id="op-1", digest=DIGEST, tool_version="1", requested_by="user-1",
        reviewers=_reviewers(), decided_by=None, policy_revision=1, expires_at=DEADLINE, revision=0,
        status=c.ApprovalStatus.PENDING,
    )
    return c.Approval(**{**fields, **changes})


def _authorized(**changes: object) -> c.AuthorizedAction:
    fields = dict(prepared=_prepared(), approval_id="appr-1", reservation_id=None, idempotency_key="op-1",
                  generation=0)
    return c.AuthorizedAction(**{**fields, **changes})


def _outcome(**changes: object) -> c.ToolOutcome:
    return c.ToolOutcome(**{**OUTCOME, **changes})


# Each parser reads one tool-path value the way a stored row or a policy result reaches the kernel.
PARSERS = {
    "Decision": lambda value: TypeAdapter(c.Decision).validate_python(value),
    "ApprovalRule": lambda value: TypeAdapter(c.ApprovalRule).validate_python(value),
    "Lookup": lambda value: TypeAdapter(c.Lookup).validate_python(value),
    "ToolOutcome.kind": lambda value: _outcome(kind=value).kind,
    "ToolSpec.effect": lambda value: _tool_spec(effect=value).effect,
    "PreparedAction.effect": lambda value: _prepared(effect=value).effect,
}

ASK = {"kind": "ask", "reviewers": {"roles": ["approver"], "count": 1}, "reason": "writes to the CRM"}

# Each case: (parser, input, a factory for the expected value; None when the input must not parse).
VARIANTS = [
    pytest.param("Decision", {"kind": "allow"}, lambda: c.Allow(), id="Decision-allow"),
    pytest.param("Decision", ASK, lambda: c.Ask(reviewers=_reviewers(), reason="writes to the CRM"), id="Decision-ask"),
    pytest.param("Decision", {"kind": "deny", "reason": "outside the run's scope"},
                 lambda: c.Deny(reason="outside the run's scope"), id="Decision-deny"),
    pytest.param("Decision", {"kind": "escalate"}, None, id="Decision-unknown-tag"),
    pytest.param("Decision", {"kind": "Allow"}, None, id="Decision-tag-in-the-wrong-case"),
    # A reviewer's `approve_for_session` (spec 03) is a decision on an approval, not policy's.
    pytest.param("Decision", {"kind": "approve_for_session"}, None, id="Decision-approve_for_session"),
    pytest.param("Decision", {"reason": "no tag"}, None, id="Decision-no-tag"),
    pytest.param("Decision", "allow", None, id="Decision-bare-string"),
    pytest.param("ApprovalRule", {"kind": "always"}, lambda: c.ApprovalAlways(), id="ApprovalRule-always"),
    pytest.param("ApprovalRule", {"kind": "never"}, lambda: c.ApprovalNever(), id="ApprovalRule-never"),
    pytest.param("ApprovalRule", {"kind": "sometimes"}, None, id="ApprovalRule-unknown-tag"),
    pytest.param("ApprovalRule", {"kind": "when"}, None, id="ApprovalRule-when-without-predicate"),
    pytest.param("Lookup", {"kind": "found", "receipt": {"id": "wo-7"}},
                 lambda: c.LookupFound(receipt={"id": "wo-7"}), id="Lookup-found"),
    pytest.param("Lookup", {"kind": "absent"}, lambda: c.LookupAbsent(), id="Lookup-absent"),
    # Design §8.3 L838–842 and spec 03 §4.2: a status that cannot be read is `indeterminate`.
    pytest.param("Lookup", {"kind": "indeterminate", "reason": "status unreadable"},
                 lambda: c.LookupIndeterminate(reason="status unreadable"), id="Lookup-indeterminate"),
    pytest.param("Lookup", {"kind": "maybe"}, None, id="Lookup-unknown-tag"),
    pytest.param("Lookup", {"kind": "found"}, None, id="Lookup-found-without-receipt"),
    pytest.param("ToolOutcome.kind", "uncertain", lambda: c.OutcomeKind.UNCERTAIN, id="OutcomeKind-uncertain"),
    pytest.param("ToolOutcome.kind", "no_effect_failure", lambda: c.OutcomeKind.NO_EFFECT_FAILURE,
                 id="OutcomeKind-no_effect_failure"),
    # `unknown` is an operation status (design §5 L456), never a tool outcome: a lost response is
    # `uncertain`, which recovery turns into `unknown` (§7.3 steps 6–7).
    pytest.param("ToolOutcome.kind", "unknown", None, id="OutcomeKind-unknown-is-not-an-outcome"),
    pytest.param("ToolOutcome.kind", "partial", None, id="OutcomeKind-partial"),
    pytest.param("ToolOutcome.kind", "SUCCESS", None, id="OutcomeKind-name-not-value"),
    # UNKNOWN is a member: an unclassified tool parses, and policy asks on every call.
    pytest.param("ToolSpec.effect", "unknown", lambda: c.EffectClass.UNKNOWN, id="EffectClass-unknown-is-a-member"),
    pytest.param("ToolSpec.effect", "write_unsafe", lambda: c.EffectClass.WRITE_UNSAFE, id="EffectClass-write_unsafe"),
    pytest.param("PreparedAction.effect", "unknown", lambda: c.EffectClass.UNKNOWN,
                 id="PreparedAction-EffectClass-unknown-is-a-member"),
    pytest.param("ToolSpec.effect", "write", None, id="EffectClass-write"),
    # A legacy `@tool` flag is not an effect class (such a tool is `unknown`).
    pytest.param("ToolSpec.effect", "destructive", None, id="EffectClass-legacy-destructive-flag"),
    pytest.param("ToolSpec.effect", "", None, id="EffectClass-empty"),
    pytest.param("PreparedAction.effect", "read_only", None, id="PreparedAction-EffectClass-read_only"),
]


@pytest.mark.parametrize(("parser", "value", "expected"), VARIANTS)
def test_tool_path_unions_reject_unknown_variants(parser, value, expected):
    """T01.03 (spec 01 §5 row 01.03; §4.1 Tool path; design §5): a value outside `Decision`,
    `OutcomeKind` or `EffectClass` fails to parse, and so does one outside the other tool-path
    unions, `ApprovalRule` and `Lookup`. Each union is Literal-tagged, so an unknown or missing tag
    fails (Hermes `tui_gateway/contracts/connectors.py:ConnectorPolicyBody`); a kernel record is
    never read tolerantly (spec 01 §9, "Unknown variants": fail closed). `EffectClass.UNKNOWN` is a
    member, not a parse error."""
    parse = PARSERS[parser]
    if expected is None:
        with pytest.raises(ValidationError):
            parse(value)
        return
    assert parse(value) == expected()


def test_digest_inputs_are_the_seven_in_the_spec():
    """Spec 01 §4.1: `DIGEST_INPUTS` is client, principal, tool, version, args, resource,
    preconditions (design §5 L434, §7.4). Fixed here, computed by dispatch (§7.3 step 2); a change
    is a MAJOR bump (spec 01 §4.2), so it is an immutable tuple in the spec's order."""
    assert c.DIGEST_INPUTS == ("client", "principal", "tool", "version", "args", "resource", "preconditions")
    assert type(c.DIGEST_INPUTS) is tuple


def test_toolspec_defaults_follow_the_design_and_d099():
    """Design §5 L387–401 and spec 01 §4.1: `timeout_s=30`, `max_result_tokens=10000` (changed the design's 4,000), READ audits `batched`, no cost, not a polling tool, and every
    callable optional."""
    spec = c.ToolSpec(
        name="crm.get_contact", version="1", input_model=CreateWorkOrder, effect=c.EffectClass.READ,
        scopes=frozenset({"crm.read"}), approval=c.ApprovalNever(),
    )
    assert (spec.timeout_s, spec.max_result_tokens) == (30.0, 10_000)
    assert spec.audit is c.AuditMode.BATCHED
    assert (spec.cost, spec.polling) == (None, False)
    assert spec.untrusted is False, "a tool's results are labelled only when it declares them untrusted"
    assert (spec.resolve_resource, spec.describe, spec.domain_key, spec.lookup_outcome) == (None, None, None, None)


RECORDS = [
    pytest.param(_tool_spec, id="ToolSpec"),
    pytest.param(lambda: c.ToolCost(per_call=1_500), id="ToolCost"),
    pytest.param(lambda: c.ApprovalNever(), id="ApprovalNever"),
    pytest.param(lambda: c.ApprovalAlways(), id="ApprovalAlways"),
    pytest.param(lambda: c.ApprovalWhen(predicate=lambda prepared: prepared.resource_key is not None),
                 id="ApprovalWhen"),
    pytest.param(lambda: c.LookupFound(receipt={"id": "wo-7"}), id="LookupFound"),
    pytest.param(lambda: c.LookupAbsent(), id="LookupAbsent"),
    pytest.param(lambda: c.LookupIndeterminate(reason="status unreadable"), id="LookupIndeterminate"),
    pytest.param(_prepared, id="PreparedAction"),
    pytest.param(_authorized, id="AuthorizedAction"),
    pytest.param(_reviewers, id="ReviewerRule"),
    pytest.param(lambda: c.Allow(), id="Allow"),
    pytest.param(lambda: c.Ask(reviewers=_reviewers(), reason="writes to the CRM"), id="Ask"),
    pytest.param(lambda: c.Deny(reason="outside the run's scope"), id="Deny"),
    pytest.param(_approval, id="Approval"),
    pytest.param(_outcome, id="ToolOutcome"),
    pytest.param(lambda: c.Cost(amount=1_500, currency="USD"), id="Cost"),
]


@pytest.mark.parametrize("build", RECORDS)
def test_tool_path_records_are_frozen_and_reject_unknown_fields(build):
    """Spec 01 §4.1: Pydantic v2 models, frozen, `extra='forbid'`. An unknown key is refused, never
    dropped (Hermes `tui_gateway/contracts/base.py:Params`), and no field can be reassigned after
    construction. That the mappings inside cannot change either is
    `test_digested_mappings_are_immutable`'s."""
    record = build()
    first = next(iter(type(record).model_fields))
    with pytest.raises(ValidationError):
        setattr(record, first, getattr(record, first))
    with pytest.raises(ValidationError):
        type(record).model_validate({**dict(record), "unexpected": 1})


NOBODY = [
    pytest.param({"roles": frozenset(), "count": 1}, id="no-roles"),
    pytest.param({"roles": frozenset({"approver"}), "count": 0}, id="zero-reviewers"),
    pytest.param({"roles": frozenset({"approver"}), "count": -1}, id="negative-reviewers"),
]


@pytest.mark.parametrize("rule", NOBODY)
def test_an_ask_names_reviewers_who_can_decide(rule):
    """Spec 01 §4.1: `Ask(reviewers: ReviewerRule(roles, count), reason)`. An ask with no reviewer
    rule, no role or fewer than one reviewer names nobody who may decide (design §7.4), so its
    approval could only wait for its expiry: each is refused when the decision is built."""
    with pytest.raises(ValidationError):
        c.ReviewerRule(**rule)
    with pytest.raises(ValidationError):
        TypeAdapter(c.Decision).validate_python({"kind": "ask", "reviewers": rule, "reason": "writes to the CRM"})
    with pytest.raises(ValidationError):
        c.Ask(reason="writes to the CRM")


# The digest inputs a `PreparedAction` carries, by field name; client and principal come from the
# run's identity (spec 01 §4.1; design §5 L434).
PREPARED_DIGEST_FIELDS = ["tool", "tool_version", "args", "resource_key", "preconditions"]


@pytest.mark.parametrize("field", [*PREPARED_DIGEST_FIELDS, "digest"])
def test_a_prepared_action_cannot_leave_out_a_digest_input(field):
    """Spec 01 §4.1, `DIGEST_INPUTS`: every input a prepared action carries is required, and so is
    the digest. `resource_key` is `None` for a read, but it is given: no input drops out of the
    digest by being left out."""
    with pytest.raises(ValidationError):
        c.PreparedAction(**{name: value for name, value in PREPARED.items() if name != field})


BAD_DIGESTS = [
    pytest.param("", id="empty"),
    pytest.param("sha256:" + DIGEST, id="prefixed"),
    pytest.param(DIGEST.upper(), id="upper-case"),
    pytest.param(DIGEST[:-1], id="63-chars"),
    pytest.param(DIGEST + "0", id="65-chars"),
    pytest.param(DIGEST + "\n", id="trailing-newline"),
    pytest.param("z" * 64, id="not-hex"),
]


@pytest.mark.parametrize("digest", BAD_DIGESTS)
def test_digests_are_sha256_hex(digest):
    """Design §7.4: the digest is a sha256 over the digest inputs, and an approval admits an action
    only when the two match. An empty or malformed digest on both would still match, binding the
    approval to nothing, so each is refused. The form is hashlib's `hexdigest()`, as in Hermes
    `agent/tool_guardrails.py:_sha256`: 64 lowercase hex characters."""
    with pytest.raises(ValidationError):
        _prepared(digest=digest)
    with pytest.raises(ValidationError):
        _approval(digest=digest)


BUILD_WITH = {
    "ToolSpec": _tool_spec,
    "ToolCost": lambda **field: c.ToolCost(**field),
    "Cost": lambda **field: c.Cost(currency="USD", **field),
    "AuthorizedAction": _authorized,
    "Approval": _approval,
    "ReviewerRule": lambda **field: c.ReviewerRule(roles=frozenset({"approver"}), **field),
    "RunIdentity": lambda **field: c.RunIdentity(**{**IDENTITY, **field}),
}

# 01.02's `RunIdentity`, whose fencing generation and policy revision bind authority like
# `AuthorizedAction.generation` and `Approval.policy_revision` (review 01.03 M-7).
IDENTITY = dict(
    principal=c.Principal(client_id="acme", tenant_id="acme", subject_id="user-1", kind="user", scopes={"crm.read"}),
    acting_as=None, session_id="session-1", run_id="run-1", segment_id="segment-1", root_run_id="run-1",
    parent_run_id=None, policy_revision=1, generation=0,
)

# Each case: a record's number set to a value it must refuse. Money is integer micro-units (design
# §9.1 L919), so a price in decimal USD is refused; counters, revisions and the fencing token are
# strict non-negative ints; the timeout is a strict, finite, positive float.
BAD_NUMBERS = [
    *(pytest.param("ToolSpec", "timeout_s", value, id=f"ToolSpec.timeout_s-{value!r}")
      for value in (0, -1.0, float("inf"), float("nan"), "30", True)),
    *(pytest.param("ToolSpec", "max_result_tokens", value, id=f"ToolSpec.max_result_tokens-{value!r}")
      for value in (0, -1, 10_000.0, "10000", True)),
    *(pytest.param(record, field, value, id=f"{record}.{field}-{value!r}")
      for record, field in (("ToolCost", "per_call"), ("Cost", "amount"), ("AuthorizedAction", "generation"),
                            ("Approval", "policy_revision"), ("Approval", "revision"),
                            ("RunIdentity", "generation"), ("RunIdentity", "policy_revision"))
      for value in (-1, 2.0, "1", True)),
    *(pytest.param("ReviewerRule", "count", value, id=f"ReviewerRule.count-{value!r}") for value in (1.0, "1", True)),
]


@pytest.mark.parametrize(("record", "field", "value"), BAD_NUMBERS)
def test_tool_path_numbers_are_strict_and_in_range(record, field, value):
    """Spec 01 §4.1 and `timeout_s` and `max_result_tokens` bound every call. A zero,
    negative, infinite or NaN timeout would end every write `uncertain` or never end it (design
    §7.3 step 6), and a result limit under one token would spill everything. Prices and usage are
    integer micro-units, like `Limits.spend` (review 01.02 M-1: lax Pydantic reads a price of 2.00
    USD as 2 micro-units). The fencing generation and the approval revisions bind authority (I9, design
    §7.4), so a float, a string or a bool is refused there too."""
    with pytest.raises(ValidationError):
        BUILD_WITH[record](**{field: value})


def test_an_authorized_action_carries_an_idempotency_key():
    """Spec 03 §4.3: the idempotency key comes from `op_id`, or the tool's `domain_key`, and reaches
    the connector only inside `AuthorizedAction`. An empty key would be shared by every operation
    that got one, so a destination honouring keys would take a second write for a re-send of the
    first and drop it (design §8.3, WRITE_IDEMPOTENT)."""
    assert _authorized().idempotency_key == "op-1"
    with pytest.raises(ValidationError):
        _authorized(idempotency_key="")


NOT_JSON = [
    pytest.param({"asset_id": {"42"}}, id="a-set"),
    pytest.param({"due": dt.date(2026, 10, 15)}, id="a-date"),
    pytest.param({"asset": object()}, id="an-object"),
    pytest.param({1: "42"}, id="an-int-key"),
    pytest.param(["asset_id", "42"], id="a-list-not-a-mapping"),
    # Review 01.03 I-2: JSON has no NaN or infinity, and a lone surrogate is not UTF-8 text.
    pytest.param({"reading": float("nan")}, id="nan"),
    pytest.param({"reading": float("inf")}, id="inf"),
    pytest.param({"lines": [1, {"reading": float("-inf")}]}, id="nested-minus-inf"),
    pytest.param({"note": "\ud800"}, id="lone-surrogate"),
    pytest.param({"\ud800": "note"}, id="lone-surrogate-key"),
]


@pytest.mark.parametrize("value", NOT_JSON)
def test_digested_and_stored_mappings_hold_json_values_only(value):
    """Design §7.3 step 2 and spec 01 §5 row 01.03: the digest is a sha256 of canonical JSON over
    the digest inputs, and args, preconditions and receipts are stored with the operation. A value
    JSON has no form for would need a fallback, and Hermes's (`agent/tool_guardrails.py:
    _canonical_json`, `default=str`) gives a date and its string one digest, as JSON gives the int
    key 1 and the key "1". So these mappings hold JSON values only, and each case is refused; like
    Hermes `canonical_tool_args`, a value that is not a mapping is refused too."""
    builds = [
        lambda: _prepared(args=value),
        lambda: _prepared(preconditions=value),
        lambda: _outcome(receipt=value),
        lambda: c.LookupFound(receipt=value),
    ]
    for build in builds:
        with pytest.raises(ValidationError):
            build()


NOT_CODE = [
    pytest.param({"input_model": dict}, id="input_model-not-a-model"),
    pytest.param({"input_model": CreateWorkOrder(asset_id="42", summary="s", priority="low")},
                 id="input_model-an-instance"),
    pytest.param({"resolve_resource": "acme:asset:42"}, id="resolve_resource-a-fixed-key"),
    pytest.param({"describe": "Create a work order"}, id="describe-a-fixed-text"),
    pytest.param({"lookup_outcome": {"kind": "absent"}}, id="lookup_outcome-a-fixed-answer"),
    pytest.param({"approval": {"kind": "when", "predicate": True}}, id="approval-when-a-fixed-answer"),
]


@pytest.mark.parametrize("changes", NOT_CODE)
def test_toolspec_declares_code_not_data(changes):
    """Design §5 L387–401 and §8.3 L843: a tool is classified in reviewed code. `input_model` is a
    Pydantic model class, and the resource, description, lookup and approval hooks are callables.
    Contracts only type them, with no SDK type and no behaviour (spec 01 §4.1); data where code
    belongs, such as a fixed resource key or a canned lookup answer, is refused."""
    with pytest.raises(ValidationError):
        _tool_spec(**changes)


def test_stored_tool_path_records_round_trip_json():
    """The records dispatch and policy store or send parse back equal from their JSON (operations
    and approvals, spec 03 §4.1): `call_key` comes back a tuple, the expiry an aware datetime and
    each union its own variant. `ToolSpec` and `ApprovalWhen` hold code, so, like `RunDeps`, they
    are never stored or serialized."""
    usage = c.Cost(amount=1_500, currency="USD")
    for record in (_prepared(), _authorized(), _approval(), _outcome(usage=usage), c.ToolCost(per_call=1_500)):
        assert type(record).model_validate_json(record.model_dump_json()) == record
    variants = [
        (c.Decision, c.Ask(reviewers=_reviewers(), reason="writes to the CRM")),
        (c.Decision, c.Deny(reason="outside the run's scope")),
        (c.ApprovalRule, c.ApprovalAlways()),
        (c.Lookup, c.LookupFound(receipt={"id": "wo-7", "lines": [1, 2]})),
        (c.Lookup, c.LookupIndeterminate(reason="status unreadable")),
    ]
    for union, record in variants:
        adapter = TypeAdapter(union)
        assert adapter.validate_json(adapter.dump_json(record)) == record


NESTED = {"asset_id": "42", "lines": [1, 2], "site": {"id": "s-1"}}

# Each case: a record that holds a digested or stored mapping, and how to reach that mapping.
DIGESTED_MAPPINGS = [
    pytest.param(lambda: _prepared(args=NESTED).args, id="PreparedAction.args"),
    pytest.param(lambda: _prepared(preconditions=NESTED).preconditions, id="PreparedAction.preconditions"),
    pytest.param(lambda: _authorized(prepared=_prepared(args=NESTED)).prepared.args, id="AuthorizedAction.prepared.args"),
    pytest.param(lambda: c.LookupFound(receipt=NESTED).receipt, id="LookupFound.receipt"),
    pytest.param(lambda: _outcome(receipt=NESTED).receipt, id="ToolOutcome.receipt"),
]

# Each change: a write at the top level, into a nested list, into a nested object.
CHANGES = [
    pytest.param(lambda mapping: operator.setitem(mapping, "asset_id", "99"), id="top-level-set"),
    pytest.param(lambda mapping: mapping["lines"].append(3), id="nested-list-append"),
    pytest.param(lambda mapping: operator.setitem(mapping["site"], "id", "s-2"), id="nested-object-set"),
]


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("mapping", DIGESTED_MAPPINGS)
def test_digested_mappings_are_immutable(mapping, change):
    """Design §5 L430 and §7.3 step 2 (review 01.03 I-1): args are immutable once prepared. A
    frozen record alone stops only reassignment; its dict could still change in place, so a hook
    that normalized the args after the digest (an `ApprovalWhen` predicate, say) would send the
    connector other args than the operation's digest covers. The digested and stored mappings are
    read-only all the way down, and still equal what was given."""
    held = mapping()
    with pytest.raises((TypeError, AttributeError)):
        change(held)
    assert held == {"asset_id": "42", "lines": (1, 2), "site": {"id": "s-1"}}


def test_a_stored_record_with_a_nan_literal_does_not_parse():
    """Review 01.03 I-2: Pydantic's JSON reader takes the NaN literal, and `model_dump_json` writes
    NaN and infinity as `null`, so a stored action would no longer equal the one digested. Like a
    NaN given in Python, the literal is refused."""
    stored = _prepared().model_dump_json()
    assert '"priority":"high"' in stored
    with pytest.raises(ValidationError):
        c.PreparedAction.model_validate_json(stored.replace('"priority":"high"', '"priority":NaN'))


def test_a_reviewer_rule_can_exclude_the_requester():
    """Design §7.4 L682 (reviewers: "role, separation of duties") and the agent.yaml example
    (§12.2 L1201: `reviewers: { role: supervisor, not_requester: true }`); leaves it off for
    the brain's build, so it is a setting, off by default. It survives storage, and it is a strict
    bool: "yes" or 1 is refused, never read as true. Spec 03's `decide` enforces it."""
    assert _reviewers().not_requester is False
    rule = c.ReviewerRule(roles=frozenset({"supervisor"}), count=1, not_requester=True)
    ask = c.Ask(reviewers=rule, reason="writes to the CRM")
    adapter = TypeAdapter(c.Decision)
    assert adapter.validate_json(adapter.dump_json(ask)) == ask
    assert adapter.validate_json(adapter.dump_json(ask)).reviewers.not_requester is True
    for value in ("yes", 1):
        with pytest.raises(ValidationError):
            c.ReviewerRule(roles=frozenset({"supervisor"}), count=1, not_requester=value)


READ_AUDIT = dict(run_id="run-1", tool_call_id="call-2", tool="crm.get_contact", digest=DIGEST,
                  outcome=c.OutcomeKind.SUCCESS, artifact_ref="art-3")


def _read_audit(**changes: object) -> c.ReadAudit:
    return c.ReadAudit(**{**READ_AUDIT, **changes})


def test_a_read_audit_records_one_read_call():
    """Spec 02 dispatch-policy.md §4 (review 01.03 M-6): `ReadAudit(run_id, tool_call_id, tool,
    digest, outcome, artifact_ref)` is a contracts type. A batched audit carries the read's outcome
    and, when the result was spilled, its artifact (design §7.3 steps 7–8). With `audit:
    before_call` it commits before the call (§7.3 L644), so it has no outcome yet. It round-trips;
    an outcome outside `OutcomeKind`, a malformed digest or a missing field is refused."""
    after = _read_audit()
    before_call = _read_audit(outcome=None, artifact_ref=None)
    for audit in (after, before_call):
        assert c.ReadAudit.model_validate_json(audit.model_dump_json()) == audit
    for bad in ({"outcome": "unknown"}, {"outcome": "succeeded"}, {"digest": ""}):
        with pytest.raises(ValidationError):
            _read_audit(**bad)
    for field in READ_AUDIT:
        with pytest.raises(ValidationError):
            c.ReadAudit(**{name: value for name, value in READ_AUDIT.items() if name != field})
    with pytest.raises(ValidationError):
        setattr(after, "outcome", None)
    with pytest.raises(ValidationError):
        c.ReadAudit(**READ_AUDIT, unexpected=1)


# Each case: a record, the name it holds and a value that names nothing (review 01.03 M-1).
EMPTY_NAMES = [
    pytest.param(_prepared, "resource_key", "", id="PreparedAction.resource_key-empty"),
    pytest.param(_prepared, "resource_key", " ", id="PreparedAction.resource_key-blank"),
    pytest.param(lambda **field: c.ReviewerRule(count=1, **field), "roles", frozenset({""}), id="ReviewerRule.roles-empty-role"),
    pytest.param(_tool_spec, "version", "", id="ToolSpec.version-empty"),
    pytest.param(_tool_spec, "name", "", id="ToolSpec.name-empty"),
    pytest.param(_authorized, "idempotency_key", "", id="AuthorizedAction.idempotency_key-empty"),
    pytest.param(_authorized, "idempotency_key", " ", id="AuthorizedAction.idempotency_key-blank"),
    pytest.param(_prepared, "op_id", "", id="PreparedAction.op_id-empty"),
    pytest.param(_prepared, "tool", "", id="PreparedAction.tool-empty"),
    pytest.param(_prepared, "tool_version", "\t", id="PreparedAction.tool_version-blank"),
    pytest.param(_prepared, "call_key", ("run-1", ""), id="PreparedAction.call_key-empty-tool_call_id"),
    pytest.param(_approval, "op_id", "", id="Approval.op_id-empty"),
    pytest.param(_approval, "tool_version", "", id="Approval.tool_version-empty"),
    pytest.param(_read_audit, "tool", "", id="ReadAudit.tool-empty"),
]


@pytest.mark.parametrize(("build", "field", "value"), EMPTY_NAMES)
def test_an_empty_name_names_nothing(build, field, value):
    """Review 01.03 M-1: an empty or blank string names nothing. A write's resource key would let
    every such write share one empty resource (design §8.3: "admission denies an empty key"); an
    empty role would name no reviewer; an empty version would bind approvals to no version; a blank
    idempotency key would be shared like an empty one. The names that identify an operation, a call
    or a tool are refused too. `None` stays a read's resource key."""
    with pytest.raises(ValidationError):
        build(**{field: value})
    assert _prepared(resource_key=None).resource_key is None


@pytest.mark.parametrize("value", ["yes", 1, "true"])
def test_polling_is_a_strict_bool(value):
    """Review 01.03 M-2: `polling` switches off the no-progress guard for a tool, so only a
    real bool turns it on; "yes", "true" or 1 is refused, never read as true."""
    assert _tool_spec(polling=True).polling is True
    with pytest.raises(ValidationError):
        _tool_spec(polling=value)


@pytest.mark.parametrize("value", ["true", 1, "True", None])
def test_untrusted_is_a_strict_bool(value):
    """Review 02.99 M-2: `untrusted` labels a tool's results as data on every request (layer 7),
    and it is declared in reviewed code as `polling` is, so only a real bool sets it; "true", "True", 1
    or None is refused, never read as true or as false."""
    assert _tool_spec(untrusted=True).untrusted is True
    assert _tool_spec(untrusted=False).untrusted is False
    with pytest.raises(ValidationError):
        _tool_spec(untrusted=value)
