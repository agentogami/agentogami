"""The seam probes (work item 01.11; spec 01 §5 row 01.11, §6; design §4.6, §7.3).

The smallest stand-ins for the gateway's `GovernedModel` and dispatch's kernel capability and
guard toolset, which the six seam tests (01.12–01.17) run against before those exist. Specs 02
and 03 add the real ones as the tests' second parametrization (spec 01 §6).

- `ModelProbe` (`model.py`): a `WrapperModel` that records every request, streamed or not, before
  it delegates. `ModelGuardProbe`, from `DispatchProbe.model_guard(model)`: the innermost
  capability, whose `before_model_request` and `wrap_model_request` refuse a request bound for any
  model but the `ModelProbe` compose built (by identity; without one, the agent's own, never a model
  given for the run) with `GovernanceBypass` (P01-2, G1).
- `DispatchProbe` (`tools.py`): the outermost `wrap_tool_execute`. It runs `admit`, records the
  call and mints a single-use token in the `DispatchLedger` (`ledger.py`), under
  `(run_id, tool_call_id)` and bound to the call's `ToolCallSignature`, its tool and arguments.
  `GuardProbe`, from `DispatchProbe.guard(toolset)`: a `WrapperToolset` whose `call_tool` redeems
  that token, or refuses with `GuardViolation` and runs nothing.
- Both guards keep a refusal in the ledger for its run. `DispatchProbe`'s `after_tool_execute`,
  `after_model_request` and `after_run`, which run last, raise it again when a capability
  swallowed it, even when the run ends with no further step (G10); `after_tool_execute` refuses a
  result other than the one its `wrap_tool_execute` returned, and `after_model_request` a response
  other than the one the run's model returned, which the model guard keeps in the ledger (G11;
  01.12: an inner `wrap_model_request` cannot rewrite, make up or replay it). Each is kept with its
  JSON then, so the same object changed in place is refused too; one with no JSON form is refused.
- `SeamRecorder` (`recorder.py`): the one ordered log every probe writes to.
- `model_census`, `tool_census` (`census.py`): the mismatches, in words; an empty list is clean.
- `check_composition`, `scan_file`, `scan_tree` (`construction.py`, work item 01.17): what an
  assembled agent, or a source file, holds that would bypass the kernel (App. A.2); an empty list
  is clean.
"""

from agentogami.testing.seams.census import model_census, tool_census
from agentogami.testing.seams.construction import check_composition, scan_file, scan_tree
from agentogami.testing.seams.ledger import CallKey, DispatchLedger, ToolCallSignature
from agentogami.testing.seams.model import ModelGuardProbe, ModelProbe
from agentogami.testing.seams.recorder import (
    CallableRun,
    GuardPass,
    GuardRefusal,
    HookPass,
    HookRefusal,
    ModelRefusal,
    ResponseRefusal,
    SeamRecorder,
)
from agentogami.testing.seams.tools import DispatchProbe, GuardProbe

__all__ = [
    "CallKey",
    "CallableRun",
    "DispatchLedger",
    "DispatchProbe",
    "GuardPass",
    "GuardProbe",
    "GuardRefusal",
    "HookPass",
    "HookRefusal",
    "ModelGuardProbe",
    "ModelProbe",
    "ModelRefusal",
    "ResponseRefusal",
    "SeamRecorder",
    "ToolCallSignature",
    "check_composition",
    "model_census",
    "scan_file",
    "scan_tree",
    "tool_census",
]
