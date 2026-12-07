"""Approval by rule. The rule's shape, and the code that matches one call against it (pure: no clock, store or global).

A live agent's write waits on a card for the client's staff. A rule, set once by the client's staff in the Studio (the one
route handling a signed-in staff member's own request, through the deployer: `hosts/live_inbox.py`, `hosts/staff_desk.py`),
lets dispatch approve matching calls itself, by code, inside the admission transaction (`policy/by_rule.py`). The model
never decides: nothing it says or a tool returns reaches a rule, and a call a rule does not cover gets the ordinary card.

| Part | What it is |
|---|---|
| `tool`, `tool_version` | the exact name and version of the tool, taken from a card staff were shown; a changed tool needs a new rule |
| `conditions` | on the call's own top-level canonical arguments: `equals`, `one_of`, `at_most` (a number), `absent` |
| `max_per_day` | required for every rule: at most this many automatic approvals in the last `RULE_WINDOW_S` |
| `amount_arg`, `max_amount_per_day` | optional, together: the sum of that numeric argument over the same window |
| `expires_at` | optional: until switched off when none |

Matching is strict on purpose. Pattern from hermes-agent@0a374d16 tools/approval_floors.py:
_command_matches_permanent_allowlist (an allowlist entry matches the exact command text; a compound command never matches),
with changes: there is no glob at all here, values are typed (a string "40" is not the number 40, `true` is not 1), strings are
compared as given (no case folding, trimming or prefix), and only a top-level argument can be named, so nothing in a nested
value can be smuggled past a condition. An argument a condition does not name is free: the tool's declared input model, which
dispatch validated before this, bounds what a call can carry, and the Studio's help says exact values and amount limits are
what make a rule safe. An amount the rule cannot count (missing, not a number, negative, not finite) never passes.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StringConstraints, model_validator

__all__ = ["ApprovalRule", "RuleAdd", "MAX_RULES", "MAX_RULE_CALLS_PER_DAY", "MAX_RULE_CHOICES", "MAX_RULE_CONDITIONS",
           "MAX_RULE_VALUE_CHARS", "RECENT_RULE_APPROVALS", "RULE_ACTOR_PREFIX", "RULE_WINDOW_S", "RuleCondition", "RuleDraft",
           "amount_of", "current", "has_room", "matches", "rule_actor"]

RULE_ACTOR_PREFIX = "rule:"      # an approval decided by a rule records `rule:<rule_id>` as its decider, never a person's id
RULE_WINDOW_S = 86_400           # PROPOSED: "daily" is the last 24 hours, rolling (no time zone, no midnight burst)
MAX_RULE_CALLS_PER_DAY = 200     # NET-NEW: the largest count limit a rule may have
MAX_RULE_CONDITIONS = 10         # NET-NEW
MAX_RULE_CHOICES = 20            # NET-NEW: values of one `one_of`
MAX_RULE_VALUE_CHARS = 200       # NET-NEW: one string value of a condition
MAX_RULES = 50                   # NET-NEW: rules a live agent keeps (switched off ones included)
RECENT_RULE_APPROVALS = 10       # NET-NEW: automatic approvals the Studio shows per rule

_Arg = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")]
_Text = Annotated[str, StringConstraints(strict=True, max_length=MAX_RULE_VALUE_CHARS)]
_Number = StrictInt | StrictFloat
_Scalar = _Text | StrictInt | StrictFloat | StrictBool


def rule_actor(rule_id: str) -> str:
    return RULE_ACTOR_PREFIX + rule_id


def _finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class RuleCondition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    arg: _Arg
    op: Literal["equals", "one_of", "at_most", "absent"]
    value: _Scalar | list[_Scalar] | None = None

    @model_validator(mode="after")
    def _shape(self) -> "RuleCondition":
        value = self.value
        if self.op == "absent":
            if value is not None:
                raise ValueError("absent takes no value")
        elif self.op == "one_of":
            if not isinstance(value, list) or not 1 <= len(value) <= MAX_RULE_CHOICES:
                raise ValueError(f"one_of takes 1 to {MAX_RULE_CHOICES} values")
            if any(isinstance(item, float) and not math.isfinite(item) for item in value):
                raise ValueError("a number is finite")
        elif self.op == "at_most":
            if not _finite_number(value):
                raise ValueError("at_most takes a finite number")
        elif value is None or isinstance(value, list) or (isinstance(value, float) and not math.isfinite(value)):
            raise ValueError("equals takes one value")
        return self


class RuleDraft(BaseModel):
    """What the client's staff set (the Studio's form). Every rule has a count limit: the platform cannot tell which tools move
    money or send messages, so none is left without one."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    conditions: tuple[RuleCondition, ...] = Field(default=(), max_length=MAX_RULE_CONDITIONS)
    max_per_day: Annotated[StrictInt, Field(ge=1, le=MAX_RULE_CALLS_PER_DAY)]
    amount_arg: _Arg | None = None
    max_amount_per_day: _Number | None = None
    expires_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _limits(self) -> "RuleDraft":
        if (self.amount_arg is None) != (self.max_amount_per_day is None):
            raise ValueError("an amount limit names its argument and its daily sum together")
        if self.max_amount_per_day is not None and not (math.isfinite(self.max_amount_per_day) and self.max_amount_per_day > 0):
            raise ValueError("an amount limit is a finite number above 0")
        pairs = [(condition.arg, condition.op) for condition in self.conditions]
        if len(set(pairs)) != len(pairs):
            raise ValueError("one condition of a kind per argument")
        return self


class RuleAdd(RuleDraft):
    """A new rule as the staff route takes it: the card it is made from (`from_approval`, whose operation gives the tool, its
    version and the arguments a condition may name), the Studio member who sets it, and the draft."""
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    from_approval: Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    set_by: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$")]

    def draft(self) -> RuleDraft:
        return RuleDraft.model_validate(self.model_dump(exclude={"from_approval", "set_by"}))


class ApprovalRule(RuleDraft):
    """A stored rule (`approval_rules`, written only by `policy/approval_rule_rows.py`)."""
    rule_id: str
    tool: str
    tool_version: str
    set_by: str              # the Studio member who set it (the record), as the decision's note names them
    staff_subject: str       # the served deployment's staff identity that wrote it; its current authority is re-checked
    state: Literal["on", "off"]
    revision: int
    created_at: datetime
    updated_at: datetime


def _same(value: Any, wanted: Any) -> bool:
    if isinstance(wanted, bool) or isinstance(value, bool):
        return isinstance(value, bool) and isinstance(wanted, bool) and value is wanted
    if isinstance(wanted, (int, float)):
        return _finite_number(value) and value == wanted
    return type(value) is str and value == wanted


def _holds(condition: RuleCondition, args: Mapping[str, Any]) -> bool:
    value = args.get(condition.arg)
    if condition.op == "absent":
        return value is None
    if condition.arg not in args:
        return False
    if condition.op == "equals":
        return _same(value, condition.value)
    if condition.op == "one_of":
        return any(_same(value, wanted) for wanted in condition.value)
    return _finite_number(value) and value <= condition.value      # at_most


def amount_of(rule: RuleDraft, args: Mapping[str, Any]) -> Decimal | None:
    """The call's amount for the rule's amount limit, or None when it cannot be counted (then the rule never approves it)."""
    if rule.amount_arg is None:
        return None
    value = args.get(rule.amount_arg)
    if not _finite_number(value) or value < 0:
        return None
    return Decimal(str(value))


def matches(rule: RuleDraft, args: Mapping[str, Any]) -> bool:
    """Every condition holds for these arguments, and a rule with an amount limit can count this call's amount."""
    if not isinstance(args, Mapping):
        return False
    if rule.amount_arg is not None and amount_of(rule, args) is None:
        return False
    return all(_holds(condition, args) for condition in rule.conditions)


def has_room(rule: RuleDraft, *, used_count: int, used_amount: Decimal, amount: Decimal | None) -> bool:
    """One more approval fits in the rule's limits, given what it approved in the window."""
    if used_count + 1 > rule.max_per_day:
        return False
    if rule.max_amount_per_day is not None:
        if amount is None:
            return False
        return used_amount + amount <= Decimal(str(rule.max_amount_per_day))
    return True


def current(rule: ApprovalRule, now: datetime, *, tool: str, tool_version: str) -> bool:
    """The rule is switched on, not expired, and names exactly this tool and version."""
    return (rule.state == "on" and rule.tool == tool and rule.tool_version == tool_version
            and (rule.expires_at is None or now < rule.expires_at))
