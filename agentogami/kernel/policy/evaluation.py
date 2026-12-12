"""`policy.evaluate`: may this call run? (design §4.3 L315, §5 L403-444, §7.3 step 3, §7.6 L727-729;
spec 02 dispatch-policy §4 `policy.evaluate` row, §5 row 02.80, §10 "Stage-2 restriction").

A pure function over records: it reads no clock, store or global and keeps nothing between calls,
so one call and its replay get one decision. Each rule gives a decision and the strictest wins,
Deny over Ask over Allow, whatever the rules' order (spec 02 §9 "Rule evaluation").

Fail closed (design §4.1 L229, §2 rule 3): any `Exception` while evaluating, an `ApprovalWhen`
predicate's included, is a Deny. A `BaseException` such as `asyncio.CancelledError` is not a policy
error, and propagates.

The model reads a Deny's `reason` as the tool result (§7.6 L727-729), so each reason is one fixed
sentence. None names a scope, role, tool or rule, the run's tool list or an exception.

03.28 returns `Ask` for every unknown legacy effect with a configured reviewer rule.
A mandatory approval without a configured reviewer remains `APPROVAL_NOT_ADMITTED`:
the requester is never made a reviewer by a fallback. Decisions/routes and admission
remain 03.04-03.06.

Roles to scopes (`scopes_for`, a ceiling: ) and the policy revisions are 02.81's, in `scopes.py`,
`content.py` and `revisions.py`; `max_policy_denials` is part of the policy's content there, and its
default is 02.92's. The root scope (`root_scope`, `exposed`: `scoping.py`; the runtime port: `root.py`) is 02.82's,
and a call to a tool outside it, or whose scopes the principal lacks, is denied here (checked twice, design §5
L420-423); tenancy (02.83) and Chat mode (02.84) are other items. This module imports `agentogami.contracts` and the
standard library only: policy sits below dispatch and runtime in the kernel layers (design §4.5).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from agentogami.contracts import (
    Allow,
    ApprovalAlways,
    ApprovalNever,
    ApprovalRule,
    ApprovalWhen,
    Ask,
    Decision,
    Deny,
    EffectClass,
    PolicySpec,
    PreparedAction,
    RunIdentity,
    RunScope,
    ReviewerRule,
    ToolSpec,
)

_log = logging.getLogger(__name__)

_ALLOW = Allow()

# The reasons the model can read. Fixed sentences: nothing from the inputs goes into them.
# A tool outside the run's list (dispatch refuses an EXECUTE one with no backend with this sentence too, counted as here)
NOT_IN_RUN = "This tool is not available in this run."
_NOT_AVAILABLE = Deny(reason=NOT_IN_RUN)
# A tool whose scopes the principal lacks: the person's account is not allowed it. Names no scope, role or other account, and
# says what the person can do (dispatch refuses the same call before preparation with this sentence: `missing_scopes`)
NOT_PERMITTED = ("This account is not allowed to use this tool. "
                 "Ask the account owner or the operator for access if it is needed.")
_NOT_ALLOWED = Deny(reason=NOT_PERMITTED)
_NOT_AUTHORIZED = Deny(reason="This call could not be authorized.")
_PAUSED = Deny(reason="This call is paused by policy.")

# Stage 2 admits no `Ask` (spec 02 §10): a call that needs an approval is denied with this one
# decision. Dispatch (02.73) compares a decision with it to leave the call out of the denial
# count, since an ask denied in stage 2 does not count toward `denials`. Spec 03 replaces it with
# `Ask(reviewers, reason)` and `_strictness` loses its special case.
APPROVAL_NOT_ADMITTED = Deny(reason="This call needs an approval, which this assistant cannot ask for.")

_STRICTNESS = {"allow": 0, "ask": 1, "deny": 2}


def _strictness(decision: Decision) -> int:
    # The stage-2 approval constant is a Deny in form and an Ask in meaning: a plain Deny beats it.
    if decision == APPROVAL_NOT_ADMITTED:
        return _STRICTNESS["ask"]
    return _STRICTNESS[decision.kind]


# Ported from codex@a956835 codex-rs/execpolicy/src/policy.rs:Evaluation::from_matches (L402-411),
# with changes: Codex's `Decision` derives `Ord` (Allow < Prompt < Forbidden) and takes the `max()`
# of the matched rules' decisions; here a decision is a record, so `_strictness` ranks it. `max`
# keeps the first of equal decisions, so the reason is the same on every call. Codex keeps the
# matched rules beside the decision to explain it; we keep none, because a reason shows no rule.
def _strictest(decisions: Iterable[Decision]) -> Decision:
    """The strictest of the rules' decisions. The caller passes at least one."""
    return max(decisions, key=_strictness)


def _when(applies: bool, decision: Decision) -> Decision:
    """A rule's decision if it applies, else Allow (the rule has nothing to say)."""
    return decision if applies else _ALLOW


def _rule_asks(rule: ApprovalRule, prepared: PreparedAction) -> bool:
    """Does the tool's own approval rule ask about this call (design §5 L393)? An unknown rule
    or a predicate that is not a bool fails closed: a predicate that forgot its `return` gives
    `None`, which read as "no" would skip the approval."""
    if isinstance(rule, ApprovalNever):
        return False
    if isinstance(rule, ApprovalAlways):
        return True
    if isinstance(rule, ApprovalWhen):
        asks = rule.predicate(prepared)
        if not isinstance(asks, bool):
            raise TypeError("an approval predicate must return a bool")
        return asks
    raise TypeError("unknown approval rule")


def single_use(tool: ToolSpec, prepared: PreparedAction, exact_tools: frozenset[str]) -> bool:
    """Whether this call is approved only by its own exact card, never by a session grant: a tool the composed kernel
    names in `exact_tools` (`Admission.exact_approval_tools`: a task, a schedule, a connector write, a case retirement, ...)
    whose own rule asks about this call. Admission uses no grant for it, and a card for it offers and issues none."""
    return tool.name in exact_tools and _rule_asks(tool.approval, prepared)


# Pattern from hermes-agent@0a374d167 tools/registry.py:_run_check_fn_uncached (L294-323): a gate
# that raises answers "closed", and the operator sees the class in the log; it catches `Exception`
# only. Rejected: Hermes's write gates fail open (`tools/memory_tool.py:_gate_or_stage` L84,
# `tools/skill_manager_tool.py:_run_write_gate` L618-640: `except Exception: return None  # fail
# open`; spec 03 §9 "Gates that fail open").
# Pattern from hermes-agent@0a374d167 tools/approval.py:_floor_block (L1052): a floor comes before
# every allow path. Here a Deny cannot be outvoted, whatever the other rules say.
def evaluate(
    identity: RunIdentity,
    prepared: PreparedAction,
    *,
    scope: RunScope,
    tool: ToolSpec,
    policy: PolicySpec | None = None,
) -> Decision:
    """Public policy evaluation; no implicit reviewer authority."""
    return _evaluate(identity, prepared, scope=scope, tool=tool, policy=policy)


def _evaluate(identity, prepared, *, scope, tool, policy=None, conditional_default=None):
    """Allow or Deny `prepared`, a call by `identity` to `tool` within `scope` (design §4.3 L315).

    `scope` and `tool` are context: `PreparedAction` carries neither the run's scope nor the
    scopes the tool requires. `policy` is the AgentSpec's `policy:` section; only its `approvals`
    are read here.
    """
    try:
        configured = None if policy is None else policy.approvals.get(tool.name)
        # 04.41: only a trusted host may supply a conditional reviewer default.
        # Explicit policy entries remain unconditional ceilings, unchanged.
        selected = configured
        if selected is None and isinstance(tool.approval, ApprovalWhen):
            selected = conditional_default
        approval: Decision = APPROVAL_NOT_ADMITTED if selected is None else Ask(
            reviewers=ReviewerRule(roles={selected.reviewers.role}, count=1,
                                   not_requester=selected.reviewers.not_requester),
            reason="This call requires approval.",
        )
        tool_asks = _rule_asks(tool.approval, prepared)
        if selected is None and (tool.effect is EffectClass.UNKNOWN or tool_asks):
            _log.warning("required approval has no configured reviewer policy")
        return _strictest([
            # Ported from hermes-agent@0a374d167 agent/estop.py:is_engaged (52-61), with changes:
            # any applicable engagement closes the gate. With changes: uncached
            # durable revisions arrive from admission; READ remains possible and
            # selectors only narrow this authenticated client's deployment (03.09,
            # design section 7.4 L704-709). Neither mode overrides another rule.
            _when(policy is not None and tool.effect is not EffectClass.READ and any(
                (control.tenant_id is None or control.tenant_id == identity.principal.tenant_id)
                and (control.tool is None or control.tool == prepared.tool)
                for control in policy.controls
            ), _PAUSED),
            # Authority: the run's scope, then the tool the call was prepared for, then the scopes.
            _when(prepared.tool not in scope.allowed_tools, _NOT_AVAILABLE),
            # Dispatch never evaluates one tool's call against another tool's declaration.
            _when(
                (prepared.tool, prepared.tool_version, prepared.effect) != (tool.name, tool.version, tool.effect),
                _NOT_AUTHORIZED,
            ),
            
            # the principal must hold every required key (AND). reference then lets `is_super_admin`
            # skip the check; that bypass is left out on purpose: no scope, however named, and no
            # kind of principal stands for another scope (design §5 L420-423, I4). The error there
            # names the missing keys; the reason here must not (§7.6).
            _when(not tool.scopes <= identity.principal.scopes, _NOT_ALLOWED),
            # Approvals, each its own rule, so a failing predicate is seen whatever else asks.
            _when(tool.effect is EffectClass.UNKNOWN, approval),  # asked on every call
            _when(tool_asks, approval),
            # Policy may add approvals, never remove one the tool requires (design §10.3).
            _when(configured is not None, approval),
        ])
    except Exception as exc:  # noqa: BLE001 - fail closed; a BaseException is not a policy error
        # The class only: the text may hold the call's arguments.
        _log.warning("policy.evaluate failed closed: %s", type(exc).__name__)
        return _NOT_AUTHORIZED


def missing_scopes(tool: ToolSpec, identity: RunIdentity) -> tuple[str, ...]:
    """The scopes `tool` requires that the run's principal does not hold, sorted; empty when it holds them all (the same
    rule as `evaluate`'s, design section 5 L420-423: every required key, and no scope stands for another)."""
    return tuple(sorted(set(tool.scopes) - set(identity.principal.scopes)))
