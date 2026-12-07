"""Pure profile limit records (design 9.1/12.2; 05.48).

Moved verbatim from kernel/compose/profiles.py; that module re-exports the
same objects. Profile loading and resolution remain with compose.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["RunLimitNumbers"]


_Count = Annotated[int, Field(ge=0, strict=True)]
_Seconds = Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True)]


class _Record(BaseModel):
    """Every record here: frozen, an unknown key refused, and no input in an error."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class RunLimitNumbers(_Record):
    """The numbers of a root run's limits, spend aside (design section 9.1 L915-919, section 12.2 L1203-1205):
    what `ResolvedProfile.defaults` holds, and what `run_limits` returns for a spec. `deadline_s` is the
    absolute deadline counted from admission, in seconds (the spec writes it as a duration)."""

    model_requests: _Count
    tool_calls: _Count
    active_time_s: _Seconds
    deadline_s: _Count
    max_policy_denials: _Count
    max_depth: _Count
