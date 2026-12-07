"""`policy.evaluate`, stage 2's Allow-or-Deny (work item 02.80, skeleton; spec 02 dispatch-policy §4
`policy.evaluate` row, §5 row 02.80, §6 T02.80, §9 "Rule evaluation", §10 "Stage-2 restriction";
design §4.1 L229 and L233, §4.3 L315, §5 L403-444, §7.3 step 3, §7.6 L727-729).

The records are the real contract types. The expected values are literals from the spec, never
recomputed the way `evaluate` computes them. Distinctive names (`secret.scope.x`) let the tests
assert that a Deny's reason, which the model reads as the tool result, leaks none of them.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging

import pytest
from pydantic import BaseModel

from agentogami import contracts as c
from agentogami.kernel.policy import APPROVAL_NOT_ADMITTED, evaluate
from agentogami.kernel.policy.evaluation import _strictest

# sha256 of the empty string: a well-formed digest (64 lowercase hex characters).
DIGEST = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
DEADLINE = dt.datetime(2026, 10, 15, 12, 0, tzinfo=dt.timezone.utc)

SECRET_TOOL = "secret.tool.x"
SECRET_OTHER_TOOL = "secret.other.tool"
SECRET_SCOPE_X = "secret.scope.x"
SECRET_SCOPE_Y = "secret.scope.y"
SECRET_ROLE = "secret-role-x"
SECRET_ERROR = "secret exception text"


class Args(BaseModel):
    ticket: str


def _principal(**changes: object) -> c.Principal:
    fields = dict(
        client_id="acme", tenant_id="acme", subject_id="user-1", kind="user",
        scopes=frozenset({"tickets.read", "tickets.write"}),
    )
    return c.Principal(**{**fields, **changes})


def _identity(**principal_changes: object) -> c.RunIdentity:
    return c.RunIdentity(
        principal=_principal(**principal_changes), acting_as=None, session_id="session-1", run_id="run-1",
        segment_id="segment-1", root_run_id="run-1", parent_run_id=None, policy_revision=1, generation=0,
    )


def _limits() -> c.Limits:
    return c.Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=2_000_000)


def _scope(allowed_tools: frozenset[str]) -> c.RunScope:
    return c.RunScope(allowed_tools=allowed_tools, limits=_limits(), depth=0, deadline=DEADLINE)


def _tool(**changes: object) -> c.ToolSpec:
    """A READ tool that needs `tickets.read` and is never asked about, unless a test says otherwise."""
    fields = dict(
        name="tickets.search", version="1", input_model=Args, effect=c.EffectClass.READ,
        scopes=frozenset({"tickets.read"}), approval=c.ApprovalNever(),
    )
    return c.ToolSpec(**{**fields, **changes})


def _prepared(spec: c.ToolSpec, /, **changes: object) -> c.PreparedAction:
    """The call to `spec`, as dispatch's step 2 prepares it."""
    fields = dict(
        op_id="op-1", call_key=("run-1", "call-1"), tool=spec.name, tool_version=spec.version, effect=spec.effect,
        args={"ticket": "T-42"}, resource_key=None, preconditions={}, description="Find ticket T-42", digest=DIGEST,
    )
    return c.PreparedAction(**{**fields, **changes})


def _call(
    *, tool: dict | None = None, prepared: dict | None = None, allowed: frozenset[str] | None = None,
    principal: dict | None = None, policy: c.PolicySpec | None = None,
) -> c.Decision:
    """`evaluate` on a consistent call: the prepared action and the run's scope follow the tool."""
    spec = _tool(**(tool or {}))
    return evaluate(
        _identity(**(principal or {})), _prepared(spec, **(prepared or {})),
        scope=_scope(frozenset({spec.name}) if allowed is None else allowed), tool=spec, policy=policy,
    )


def _raises(exc: BaseException):
    def predicate(prepared: c.PreparedAction) -> bool:
        raise exc

    return c.ApprovalWhen(predicate=predicate)


def _approvals_for(*names: str) -> c.PolicySpec:
    rule = c.PolicyApprovalSpec(reviewers=c.ReviewersSpec(role="supervisor"))
    return c.PolicySpec(approvals={name: rule for name in names})


# --- Allow ---------------------------------------------------------------------------------------


def test_allow_in_scope():
    """T02.80: a READ tool in the run's scope, every scope held, approval never: Allow."""
    assert _call() == c.Allow()


def test_a_tool_that_needs_no_scope_is_allowed_to_any_principal():
    """Every required scope must be held (AND); with none required, nothing is missing. The run's
    scope still has to name the tool."""
    assert _call(tool=dict(scopes=frozenset()), principal=dict(scopes=frozenset())) == c.Allow()


# --- Deny: authority -----------------------------------------------------------------------------


def test_tool_outside_the_run_scope_is_denied_even_with_every_scope_held():
    decision = _call(allowed=frozenset({"tickets.update"}), principal=dict(scopes=frozenset({"tickets.read"})))
    assert decision.kind == "deny"


def test_a_run_with_no_tools_denies_every_call():
    assert _call(allowed=frozenset()).kind == "deny"


@pytest.mark.parametrize(
    ("required", "held"),
    [
        pytest.param({"tickets.read"}, set(), id="holds-nothing"),
        pytest.param({"tickets.read"}, {"tickets.write"}, id="holds-another-scope"),
        pytest.param({SECRET_SCOPE_X, SECRET_SCOPE_Y}, {SECRET_SCOPE_X}, id="holds-one-of-two-required"),
        pytest.param(
            {SECRET_SCOPE_X, SECRET_SCOPE_Y}, {SECRET_SCOPE_X, "tickets.read", "tickets.write", "crm.read"},
            id="holds-every-scope-but-one-of-two-required",
        ),
    ],
)
def test_deny_missing_scope(required: set[str], held: set[str]):
    """T02.80: the tool's scopes are all required."""
    decision = _call(tool=dict(scopes=frozenset(required)), principal=dict(scopes=frozenset(held)))
    assert decision.kind == "deny"


@pytest.mark.parametrize("bypass", ["admin", "super_admin", "*", "root", "tickets.*", "system"])
def test_no_scope_name_bypasses_the_requirement(bypass: str):
    """reference's `require_permission` lets `is_super_admin` skip the check; here no scope, however named,
    stands for another one."""
    decision = _call(tool=dict(scopes=frozenset({SECRET_SCOPE_X})), principal=dict(scopes=frozenset({bypass})))
    assert decision.kind == "deny"


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param(dict(tool="tickets.update"), id="another-tool-name"),
        pytest.param(dict(tool_version="2"), id="another-version"),
        pytest.param(dict(effect=c.EffectClass.EXECUTE), id="another-effect"),
    ],
)
def test_a_call_prepared_for_another_tool_is_denied(changes: dict):
    """Dispatch must never evaluate one tool's call against another tool's declaration."""
    decision = _call(prepared=changes, allowed=frozenset({"tickets.search", "tickets.update"}))
    assert decision.kind == "deny"


# --- Deny: approvals stage 2 cannot ask for --------------------------------------------------------


def test_the_approval_constant_is_a_deny_for_dispatch_to_compare_with():
    """Dispatch (02.73) leaves a decision equal to it out of the denial count (spec 02 §10); spec 03
    replaces it with `Ask`."""
    assert isinstance(APPROVAL_NOT_ADMITTED, c.Deny)


def test_unknown_effect_is_asked_on_every_call_so_stage_2_denies_it():
    """An unclassified tool is asked on every call, even when its own rule says never."""
    decision = _call(tool=dict(effect=c.EffectClass.UNKNOWN, approval=c.ApprovalNever()))
    assert decision is APPROVAL_NOT_ADMITTED


def test_p6_unknown_effect_requires_configured_review_on_each_evaluation():
    """Even NEVER cannot suppress review of an unclassified effect."""
    for _ in range(2):
        assert _call(tool=dict(effect=c.EffectClass.UNKNOWN, approval=c.ApprovalNever()),
                     policy=_approvals_for("tickets.search")) == c.Ask(
            reviewers=c.ReviewerRule(roles=frozenset({"supervisor"}), count=1),
            reason="This call requires approval.",
        )


def test_p6_missing_reviewer_fails_closed_with_configuration_diagnostic(caplog):
    decision = _call(tool=dict(effect=c.EffectClass.UNKNOWN, approval=c.ApprovalNever()),
                     policy=c.PolicySpec())
    assert decision is APPROVAL_NOT_ADMITTED
    assert "required approval has no configured reviewer policy" in caplog.text


def test_approval_always_needs_an_approval():
    assert _call(tool=dict(approval=c.ApprovalAlways())) is APPROVAL_NOT_ADMITTED


def test_approval_when_true_needs_an_approval_and_the_predicate_gets_the_prepared_action():
    seen: list[c.PreparedAction] = []

    def predicate(prepared: c.PreparedAction) -> bool:
        seen.append(prepared)
        return True

    spec = _tool(approval=c.ApprovalWhen(predicate=predicate))
    prepared = _prepared(spec)
    decision = evaluate(_identity(), prepared, scope=_scope(frozenset({spec.name})), tool=spec)
    assert decision is APPROVAL_NOT_ADMITTED
    assert seen == [prepared]


def test_approval_when_false_is_allowed():
    assert _call(tool=dict(approval=c.ApprovalWhen(predicate=lambda prepared: False))) == c.Allow()


def test_a_policy_approval_entry_for_the_tool_needs_an_approval():
    """The AgentSpec's `policy.approvals` adds an approval to a tool that never asks (design §10.3)."""
    assert _call(policy=_approvals_for("tickets.search")) == c.Ask(
        reviewers=c.ReviewerRule(roles=frozenset({"supervisor"}), count=1),
        reason="This call requires approval.",
    )


def test_a_policy_approval_entry_for_another_tool_changes_nothing():
    assert _call(policy=_approvals_for("tickets.update")) == c.Allow()
    assert _call(policy=c.PolicySpec()) == c.Allow()


def test_policy_never_removes_an_approval_the_tool_requires():
    """Design §10.3: policy may add approvals, never remove them."""
    decision = _call(tool=dict(approval=c.ApprovalAlways()), policy=_approvals_for("tickets.update"))
    assert decision is APPROVAL_NOT_ADMITTED


# --- The strictest decision wins -------------------------------------------------------------------


@pytest.mark.parametrize(
    "deny",
    [
        pytest.param(dict(allowed=frozenset({"other.tool"})), id="out-of-scope"),
        pytest.param(dict(prepared=dict(tool_version="2")), id="another-version"),
        pytest.param(dict(principal=dict(scopes=frozenset())), id="missing-scope"),
    ],
)
def test_a_denial_beats_every_approval_rule(deny: dict):
    """Spec 02 §9 "Rule evaluation": Deny wins. A call that is refused outright is a plain Deny, which
    dispatch counts, never the approval constant, which it does not."""
    decision = _call(
        tool=dict(effect=c.EffectClass.UNKNOWN, approval=c.ApprovalAlways()),
        policy=_approvals_for("tickets.search"), **deny,
    )
    assert decision.kind == "deny"
    assert decision != APPROVAL_NOT_ADMITTED


def test_strictest_orders_deny_over_ask_over_allow():
    """Codex `Evaluation::from_matches`: the decision is the maximum over the matched rules, whatever
    their order. Stage 2 makes no `Ask`; spec 03 will, through this helper."""
    ask = c.Ask(reviewers=c.ReviewerRule(roles=frozenset({"supervisor"}), count=1), reason="needs a supervisor")
    deny = c.Deny(reason="no")
    assert _strictest([c.Allow(), ask, deny]) == deny
    assert _strictest([deny, ask, c.Allow()]) == deny
    assert _strictest([c.Allow(), ask]) == ask
    assert _strictest([ask, c.Allow()]) == ask
    assert _strictest([c.Allow(), c.Allow()]) == c.Allow()


def test_strictest_ranks_the_stage_2_approval_constant_as_an_ask():
    plain = c.Deny(reason="no")
    assert _strictest([APPROVAL_NOT_ADMITTED, plain]) == plain
    assert _strictest([plain, APPROVAL_NOT_ADMITTED]) == plain
    assert _strictest([c.Allow(), APPROVAL_NOT_ADMITTED]) is APPROVAL_NOT_ADMITTED


# --- Fail closed -----------------------------------------------------------------------------------


def test_policy_error_denies():
    """T02.80: an `ApprovalWhen` predicate that raises is a Deny, and not the approval constant."""
    decision = _call(tool=dict(approval=_raises(RuntimeError(SECRET_ERROR))))
    assert decision.kind == "deny"
    assert decision != APPROVAL_NOT_ADMITTED


def test_a_failing_predicate_denies_even_when_another_rule_asks_for_approval():
    """The error is a policy error and counts as a denial, not as an ask the assistant cannot make."""
    decision = _call(tool=dict(effect=c.EffectClass.UNKNOWN, approval=_raises(RuntimeError(SECRET_ERROR))))
    assert decision.kind == "deny"
    assert decision != APPROVAL_NOT_ADMITTED


@pytest.mark.parametrize("exc", [asyncio.CancelledError(), KeyboardInterrupt(), SystemExit(1)])
def test_a_base_exception_from_a_predicate_propagates(exc: BaseException):
    """T02.80: only `Exception` fails closed. A cancellation or an interrupt must reach the caller."""
    with pytest.raises(type(exc)):
        _call(tool=dict(approval=_raises(exc)))


@pytest.mark.parametrize("result", [None, 1, "yes", ()], ids=["none", "int", "str", "tuple"])
def test_a_predicate_that_does_not_return_a_bool_denies(result: object):
    """A predicate that forgot its `return` gives `None`: read as "no approval needed" it would fail open."""
    decision = _call(tool=dict(approval=c.ApprovalWhen(predicate=lambda prepared: result)))
    assert decision.kind == "deny"


def test_an_unknown_approval_rule_denies():
    spec = _tool().model_copy(update={"approval": "sometimes"})  # model_copy skips validation
    decision = evaluate(_identity(), _prepared(_tool()), scope=_scope(frozenset({spec.name})), tool=spec)
    assert decision.kind == "deny"


@pytest.mark.parametrize("missing", ["identity", "prepared", "scope", "tool"])
def test_malformed_input_denies(missing: str):
    spec = _tool()
    args = dict(identity=_identity(), prepared=_prepared(spec), scope=_scope(frozenset({spec.name})), tool=spec)
    args[missing] = None
    decision = evaluate(args["identity"], args["prepared"], scope=args["scope"], tool=args["tool"])
    assert decision.kind == "deny"


def test_a_policy_error_is_logged_by_class_and_never_with_its_text(caplog: pytest.LogCaptureFixture):
    """The operator sees that policy failed closed; neither the exception text nor the arguments are logged."""
    with caplog.at_level(logging.WARNING, logger="agentogami.kernel.policy.evaluation"):
        _call(tool=dict(approval=_raises(RuntimeError(SECRET_ERROR))))
    assert "RuntimeError" in caplog.text
    assert SECRET_ERROR not in caplog.text
    assert "T-42" not in caplog.text


# --- The model reads the reason --------------------------------------------------------------------


def _out_of_scope() -> c.Decision:
    return _call(
        tool=dict(name=SECRET_TOOL, scopes=frozenset({SECRET_SCOPE_X})),
        allowed=frozenset({SECRET_OTHER_TOOL}), principal=dict(scopes=frozenset({SECRET_SCOPE_X})),
    )


def _another_tool() -> c.Decision:
    spec = _tool(name=SECRET_TOOL, scopes=frozenset({SECRET_SCOPE_X}))
    prepared = _prepared(spec, tool=SECRET_OTHER_TOOL)
    return evaluate(
        _identity(scopes=frozenset({SECRET_SCOPE_X})), prepared,
        scope=_scope(frozenset({SECRET_TOOL, SECRET_OTHER_TOOL})), tool=spec,
    )


def _scope_missing() -> c.Decision:
    return _call(
        tool=dict(name=SECRET_TOOL, scopes=frozenset({SECRET_SCOPE_X, SECRET_SCOPE_Y})),
        principal=dict(scopes=frozenset({SECRET_SCOPE_X})),
    )


def _predicate_raises() -> c.Decision:
    return _call(tool=dict(name=SECRET_TOOL, approval=_raises(RuntimeError(SECRET_ERROR))))


def _malformed() -> c.Decision:
    spec = _tool(name=SECRET_TOOL)
    return evaluate(_identity(), _prepared(spec), scope=None, tool=spec)  # type: ignore[arg-type]


def _needs_approval() -> c.Decision:
    policy = c.PolicySpec(
        roles={SECRET_ROLE: (SECRET_SCOPE_X,)},
        approvals={SECRET_TOOL: c.PolicyApprovalSpec(reviewers=c.ReviewersSpec(role=SECRET_ROLE))},
    )
    return _call(tool=dict(name=SECRET_TOOL, scopes=frozenset({SECRET_SCOPE_X})),
                 principal=dict(scopes=frozenset({SECRET_SCOPE_X})), policy=policy)


@pytest.mark.parametrize(
    "build",
    [_out_of_scope, _another_tool, _scope_missing, _predicate_raises, _malformed, _needs_approval],
    ids=lambda build: build.__name__.strip("_"),
)
def test_a_denial_reason_names_no_policy_internals(build):
    """Design §7.6 L727-729: the model sees the reason as the tool result, with no scope, role, tool or
    rule detail and no exception text."""
    decision = build()
    assert decision.kind == ("ask" if build is _needs_approval else "deny")
    for internal in (SECRET_TOOL, SECRET_OTHER_TOOL, SECRET_SCOPE_X, SECRET_SCOPE_Y, SECRET_ROLE, SECRET_ERROR,
                     "secret", "tickets", "RuntimeError"):
        assert internal not in decision.reason


# --- Purity -----------------------------------------------------------------------------------------


def test_evaluate_is_pure_over_its_records():
    """The same inputs give equal decisions, and the inputs are unchanged."""
    spec = _tool(approval=c.ApprovalWhen(predicate=lambda prepared: prepared.args["ticket"] == "T-42"))
    identity, prepared, scope = _identity(), _prepared(spec), _scope(frozenset({spec.name}))
    policy = _approvals_for("tickets.update")
    before = [record.model_dump() for record in (identity, prepared, scope, spec, policy)]

    first = evaluate(identity, prepared, scope=scope, tool=spec, policy=policy)
    second = evaluate(identity, prepared, scope=scope, tool=spec, policy=policy)

    assert first == second == APPROVAL_NOT_ADMITTED
    assert before == [record.model_dump() for record in (identity, prepared, scope, spec, policy)]
