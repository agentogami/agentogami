"""Today's date for a built agent, in layer 7 (design 10.1: volatile state after the history, never in layers 1-5).

Hermes ends its volatile tier with a timestamp line (hermes-agent@89a6e05d agent/system_prompt.py:_timestamp_line, placed by
build_system_prompt_parts after the skills index and memory), so the stable prefix stays reusable across days. Ours is one
line that the request tail (context/tail.py) joins after the client's layer-7 text and the reply-language line, on a copy
of each request; it is never stored and never in the instructions. Only the date: a time of day would change the bytes on
every request, and nothing a built agent does needs it (a schedule's absolute times come from the date and the person's
timezone, capabilities/guidance.py).

Which agents: built ones. They are assist or act (`reply_language.applies_to`), or operator only with the code sandbox
(derived, never chosen). The brain is operator with exec and states dates from its own tools.
"""
from __future__ import annotations

from datetime import datetime, timezone

from agentogami.contracts import AgentSpec
from agentogami.kernel.context.reply_language import applies_to as _built_profile

__all__ = ["applies_to", "today_line"]


def today_line(now: datetime) -> str:
    """The layer-7 line for `now` (an aware time).

    # DECISION-NEEDED: no deployment configures a timezone today (no deploy, host or Go live setting holds one), so the
    # date is UTC and the line says so; when one exists, render the date in it and name it - see and design 10.1.
    """
    return f"Today is {now.astimezone(timezone.utc).date().isoformat()} (UTC)."


def applies_to(spec: AgentSpec) -> bool:
    """Whether `spec` is a built agent, which `Composer.assemble` gives the date (see the module docstring)."""
    return _built_profile(spec) or "code_sandbox" in spec.capabilities
