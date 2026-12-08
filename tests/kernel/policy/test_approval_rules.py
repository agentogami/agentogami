"""Approval by rule, the rule's shape and how code matches a call against it (no database).

A rule names one tool by its exact name and conditions on the call's own canonical arguments from a closed set (equals,
one-of, number at most N, absent). Matching is strict: no pattern, no prefix, no type coercion (a string "40" is not the
number 40, `true` is not 1), so a value the model copied from a visitor matches only when it is exactly what staff allowed.
Every rule has a daily count limit ("must have a limit"); an amount limit names one numeric argument and its daily sum.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from agentogami.kernel.policy.approval_rules import (
    MAX_RULE_CALLS_PER_DAY, MAX_RULE_CHOICES, MAX_RULE_CONDITIONS, RULE_ACTOR_PREFIX, RULE_WINDOW_S, RuleDraft,
    amount_of, has_room, matches, rule_actor,
)

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)


def draft(**fields):
    return RuleDraft.model_validate({"max_per_day": 5, **fields})


def test_the_defaults_have_their_parameter_rows():
    # docs/REFERENCE-PARAMETERS.md, "Approval by rule": a rolling day, at most 200 automatic approvals a rule a day
    assert (RULE_WINDOW_S, MAX_RULE_CALLS_PER_DAY, MAX_RULE_CONDITIONS, MAX_RULE_CHOICES) == (86_400, 200, 10, 20)
    assert RULE_ACTOR_PREFIX == "rule:" and rule_actor("r1") == "rule:r1"


@pytest.mark.parametrize("fields", [
    {"max_per_day": None},                                  # no count limit: every rule must have one
    {"max_per_day": 0},
    {"max_per_day": MAX_RULE_CALLS_PER_DAY + 1},
    {"amount_arg": "amount"},                               # an amount argument without its daily sum
    {"max_amount_per_day": 50},                             # a daily sum without its argument
    {"amount_arg": "amount", "max_amount_per_day": 0},
    {"amount_arg": "amount", "max_amount_per_day": float("inf")},
    {"conditions": [{"arg": "slot", "op": "like", "value": "free*"}]},      # no patterns
    {"conditions": [{"arg": "a.b", "op": "equals", "value": 1}]},           # top-level arguments only
    {"conditions": [{"arg": "slot", "op": "equals"}]},                       # equals needs its value
    {"conditions": [{"arg": "slot", "op": "equals", "value": ["a"]}]},
    {"conditions": [{"arg": "slot", "op": "one_of", "value": []}]},
    {"conditions": [{"arg": "slot", "op": "one_of", "value": [str(i) for i in range(MAX_RULE_CHOICES + 1)]}]},
    {"conditions": [{"arg": "amount", "op": "at_most", "value": "50"}]},     # a number, not a string
    {"conditions": [{"arg": "amount", "op": "at_most", "value": True}]},
    {"conditions": [{"arg": "note", "op": "absent", "value": "x"}]},
    {"conditions": [{"arg": f"a{i}", "op": "absent"} for i in range(MAX_RULE_CONDITIONS + 1)]},
    {"conditions": [{"arg": "slot", "op": "equals", "value": "x"}, {"arg": "slot", "op": "equals", "value": "y"}]},
    {"expires_at": "2026-11-21T00:00:00"},                  # a time without its zone
    {"extra": 1},
])
def test_a_rule_without_its_limits_or_with_an_open_condition_is_refused(fields):
    with pytest.raises(ValidationError):
        draft(**fields)


def test_equals_is_exact_and_typed():
    rule = draft(conditions=[{"arg": "slot", "op": "equals", "value": "free"}, {"arg": "people", "op": "equals", "value": 2}])
    assert matches(rule, {"slot": "free", "people": 2})
    assert matches(rule, {"slot": "free", "people": 2.0}), "a number equals the same number"
    assert not matches(rule, {"slot": "Free", "people": 2}), "no case folding"
    assert not matches(rule, {"slot": "free ", "people": 2}), "no trimming"
    assert not matches(rule, {"slot": "free-and-more", "people": 2}), "no prefix"
    assert not matches(rule, {"slot": "free", "people": "2"}), "a string is not a number"
    assert not matches(rule, {"slot": "free", "people": True}), "a bool is not a number"
    assert not matches(rule, {"slot": "free"}), "a missing argument never matches equals"
    assert not matches(rule, {"slot": ["free"], "people": 2})


def test_one_of_at_most_and_absent():
    rule = draft(conditions=[{"arg": "kind", "op": "one_of", "value": ["haircut", "beard"]},
                             {"arg": "amount", "op": "at_most", "value": 50},
                             {"arg": "discount", "op": "absent"}])
    assert matches(rule, {"kind": "beard", "amount": 49.99})
    assert matches(rule, {"kind": "haircut", "amount": 50, "discount": None}), "absent: missing or null"
    assert not matches(rule, {"kind": "colour", "amount": 10})
    assert not matches(rule, {"kind": "beard", "amount": 50.01})
    assert not matches(rule, {"kind": "beard", "amount": "10"}), "a string amount never passes at_most"
    assert not matches(rule, {"kind": "beard", "amount": float("nan")})
    assert not matches(rule, {"kind": "beard"}), "a missing amount never passes at_most"
    assert not matches(rule, {"kind": "beard", "amount": 10, "discount": 0})


def test_a_rule_with_no_condition_matches_every_call_and_still_has_its_count_limit():
    rule = draft()
    assert matches(rule, {"anything": "at all"})
    assert has_room(rule, used_count=4, used_amount=Decimal(0), amount=None)
    assert not has_room(rule, used_count=5, used_amount=Decimal(0), amount=None)


def test_the_amount_limit_counts_the_named_argument_and_refuses_what_it_cannot_count():
    rule = draft(amount_arg="amount", max_amount_per_day=100)
    assert amount_of(rule, {"amount": 40}) == Decimal(40) and amount_of(rule, {"amount": 0.1}) == Decimal("0.1")
    for unreadable in ({}, {"amount": None}, {"amount": "40"}, {"amount": True}, {"amount": -5}, {"amount": float("inf")}):
        assert amount_of(rule, unreadable) is None, unreadable
        assert not matches(rule, unreadable), "an amount the rule cannot count is never approved by it"
    assert has_room(rule, used_count=1, used_amount=Decimal(60), amount=Decimal(40))
    assert not has_room(rule, used_count=1, used_amount=Decimal(60), amount=Decimal("40.01"))


def test_expiry_and_state_are_part_of_being_current():
    from agentogami.kernel.policy.approval_rules import ApprovalRule, current
    stored = ApprovalRule.model_validate({
        "rule_id": "r1", "tool": "book_slot", "tool_version": "1", "max_per_day": 3, "set_by": "staff1",
        "staff_subject": "staff", "state": "on", "revision": 0, "created_at": NOW, "updated_at": NOW,
        "expires_at": NOW + timedelta(hours=1)})
    assert current(stored, NOW, tool="book_slot", tool_version="1")
    assert not current(stored, NOW + timedelta(hours=1), tool="book_slot", tool_version="1"), "expired at its time"
    assert not current(stored, NOW, tool="book_slot_x", tool_version="1"), "the exact tool name"
    assert not current(stored, NOW, tool="book_slot", tool_version="2"), "a changed tool needs a new rule"
    assert not current(stored.model_copy(update={"state": "off"}), NOW, tool="book_slot", tool_version="1")
