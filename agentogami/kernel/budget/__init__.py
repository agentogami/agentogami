"""budget (design section 4.3 L316; spec 02 gateway-budget.md): limits, reservations and settlement
across scopes. 02.60 builds the brake on the root-run scope: `Budget.admit`, `Budget.settle` and
`Budget.count_tool_calls`, and `open_root_scope`, which runtime calls when it admits a run (02.30).
02.63 adds the time fence to `admit` (the deadline and the active time) and `Budget.remaining`, a
lock-free read of what a run has left (`Remaining`). 02.61 adds the deployment and principal day scopes:
`PeriodAllowances` (their day allowances, given to `Budget`), `Budget.scope_keys` (the keys of a run, in
lock order) and the day rows `admit` makes on first use; and `check_spend`, the pure spend check compose's
`validate` calls (02.91: `mode: ceiling` refused, finite amounts outside `dev`). 02.62 adds the
no-progress guard (`progress.py`): `Budget.check_progress`, `Budget.record_results` and
`Budget.reset_progress` on the root-run row's history, with the records they take and return
(`ProgressCall`, `ProgressResult`, `ProgressOk`, `ProgressNotice`, `ProgressStop`) and the synthetic result
of a stopped call (`synthetic_result`). 02.64 adds holds and overruns; H1-07 adds `Budget.release_hold`, the operator's release of a hold of unknown usage (design
9.3), and A2-07 `operator.OperatorAttempts`, the admitted, recorded model requests of an operator step that is not a run. 02.99 adds `Budget.progress_notice`, the
lock-free read of the notice line that context's layer 8 shows while a no-progress streak lasts. 02.65 adds the
step-limit summary (`summary.py`): `summary_due`, whether a run's next model request is its summary, and
the kernel's seam that marks that one request (`summary_request`, read with `summarizing`) for the tool exposure,
the request tail (`STEP_LIMIT_SUMMARY`) and the gateway.

budget writes `budget_scopes` and `reservations` (the single-writer map, state-events.md section 4) through
the unit of work's session. In `.importlinter`'s `kernel-layers`, events is the layer below budget, so
budget may import `emit`; it takes `emit` as an injected port so its tests can record the drafts. Runtime's
fence is a port because runtime is above budget.
"""

from agentogami.kernel.budget.brake import (
    CANCELLED,
    MODEL_PURPOSES,
    Admitted,
    Budget,
    Counted,
    Emit,
    Refused,
    Remaining,
    RunFenceCheck,
)
from agentogami.kernel.budget.cache_usage import CacheUsage, cache_usage, log_run_cache_usage
from agentogami.kernel.budget.progress import (
    HISTORY,
    MAX_CYCLE_PERIOD,
    NOTICE_AT,
    PENDING,
    STOP_AT,
    ProgressCall,
    ProgressNotice,
    ProgressOk,
    ProgressResult,
    ProgressStop,
    call_fingerprint,
    result_fingerprint,
    synthetic_result,
)
from agentogami.kernel.budget.scopes import RUN_PERIOD, PeriodAllowances, open_root_scope, period_for
from agentogami.kernel.budget.spend import check_spend
from agentogami.kernel.budget.summary import STEP_LIMIT_SUMMARY, summarizing, summary_due, summary_request

__all__ = [
    "CANCELLED",
    "HISTORY",
    "MAX_CYCLE_PERIOD",
    "MODEL_PURPOSES",
    "NOTICE_AT",
    "PENDING",
    "RUN_PERIOD",
    "STEP_LIMIT_SUMMARY",
    "STOP_AT",
    "Admitted",
    "Budget",
    "CacheUsage",
    "Counted",
    "Emit",
    "PeriodAllowances",
    "ProgressCall",
    "ProgressNotice",
    "ProgressOk",
    "ProgressResult",
    "ProgressStop",
    "Refused",
    "Remaining",
    "RunFenceCheck",
    "cache_usage",
    "call_fingerprint",
    "check_spend",
    "log_run_cache_usage",
    "open_root_scope",
    "period_for",
    "result_fingerprint",
    "summarizing",
    "summary_due",
    "summary_request",
    "synthetic_result",
]
