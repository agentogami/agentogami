"""A built agent is told today's date, in the volatile tier only.

Hermes renders a timestamp line last in its volatile tier (hermes-agent@89a6e05d agent/system_prompt.py:_timestamp_line,
build_system_prompt_parts), so the stable prefix stays reusable; OpenCode puts "Today's date" in its env block
(opencode@aec0b9a packages/opencode/src/session/system.ts:environment). Ours: one line in layer 7, after the history, on a
copy of each request (context/tail.py), never in the instructions, so a new day moves only layer 7.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agentogami.contracts import AgentSpec
from agentogami.kernel.context.today import applies_to, today_line


def test_the_line_names_the_date_and_says_utc_when_no_zone_is_configured():
    assert today_line(datetime(2026, 10, 29, 23, 59, tzinfo=timezone.utc)) == "Today is 2026-10-29 (UTC)."
    # an aware time in another offset is read in UTC, the zone the line names
    assert today_line(datetime(2026, 10, 30, 1, 0, tzinfo=timezone(timedelta(hours=3)))) == "Today is 2026-10-29 (UTC)."


def _spec(**changes):
    raw = {"spec_version": 1, "name": "dated", "version": "1.0.0", "profile": "assist",
           "models": {"main": {"model": "test:offline", "max_output_tokens": 1000}},
           "instructions": "Answer.", "budget": {"currency": "USD", "per_run": "0.5"}}
    raw.update(changes)
    return AgentSpec.model_validate(raw)


def test_built_agents_get_the_date_and_the_brain_does_not():
    """Built agents are assist or act, or operator only with the code sandbox; the brain is operator with exec."""
    assert applies_to(_spec()) and applies_to(_spec(profile="act"))
    assert applies_to(_spec(profile="operator", audience="internal", capabilities={"code_sandbox": {}}))
    assert not applies_to(_spec(profile="operator", audience="internal", capabilities={"exec": {"timeout_s": 60.0},
                                                                                       "tasks": {}}))
