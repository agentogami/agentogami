"""T02.66: the legacy budget and price tests, case by case (work item 02.66 parts 1 and 2; gateway-budget.md section 5 row 02.66,
section 6 T02.66 and section 8; design sections 9.1-9.3).

The legacy files test the legacy core (`BudgetGovernor`, `agentogami/llm.py` and `providers/` with their price tables and
wire mappers, the loop, the product scripts). They stay, untouched and green, until spec 05 retires that core. Each case
is here either ported (the same behaviour on the kernel's own settlement: `gateway/pricing.py`'s `usage_cost`, the brake,
the run's `usage`, `Runtime.inspect`) or retired with its reason. 85 cases (a test function is one case, parametrized or
not): 23 ported (19 in part 1; part 2 ported the OpenAI wire's cache-write count, three cases, and GC2's turns case) and
62 retired. None is left open.

How the ports run. A price port sends one request through the real gateway (`build_model`, the brake and the settlement
on Postgres: `gateway_harness.gateway`), priced at the shipped `deploy/dev.yaml` row, on a census transport that answers
with the usage the provider reports (`CachedUsage`: the census's own replies script input and output counts only), and
reads the settled reservation and the usage the SDK read. A run port is `execute_harness.Rig` (the composer, runtime,
budget, gateway and the census). The runtime streams every request; a stream's usage is priced by the same `usage_cost`
(`test_streaming.py` holds the stream's settlement), so the price ports use the plain reply.
Patterns: hermes-agent@0a374d167 agent/usage_pricing.py:normalize_usage (L588-660, cache reads and writes kept apart from
the fresh input) and estimate_usage_cost (L666-740), and its tests/agent/test_usage_pricing.py (L261: a cached session is
priced, not unknown; L513: no cache fields read as none; L688: an inconsistent cache total clamps the fresh input at 0).

What the ports found (each seen red before it was fixed or marked):
- A cache count below zero made the settlement fail (a write of -5: `Cost` refuses a negative amount) or refund (a read
  of -5 took 0.2 micro-units off). Fixed in `gateway/pricing.py:usage_cost`: each cache count is priced at no less than
  zero, and the fresh input is what the provider's own total leaves, as before. The red lines are the `write_negative`
  and `read_negative` cases of `test_a_negative_or_missing_count_adds_nothing`.
- The OpenAI wire's cache-write count was not read: pydantic_ai 1.107.1's `OpenAIChatModel._map_usage` and its stream's
  never read one, so a call that wrote 2,000 tokens to the cache settled those at the fresh input rate (8,400
  micro-units where the Anthropic wire's same call is 10,000). Fixed in part 2 (`gateway/provider_types.py`: a model
  and a stream class every OpenAI-wire class extends read it, Hermes's four field names in its order and the legacy
  gateway's last; `tests/kernel/gateway/test_provider_types.py` holds the reading class by class, on a response and on
  a stream). The red lines are the five `test_the_openai_wire_reads_the_write_count_under_each_field_name` cases
  (`('settled', 8400) == ('settled', 10000)`) and `test_an_openai_write_is_taken_off_the_prompt_count_not_added_to_it`
  (`('settled', 6400) == ('settled', 8000)`).

`tests/test_budget_pass2.py` (28):

| Legacy case | Here |
|---|---|
| GC1 `test_the_hard_token_cap_has_no_default` | retired: the kernel has no token limit (`max_tokens_hard` is report-only) |
| GC1 `test_the_hard_cap_trips_the_token_axis_with_limit_and_observed` | retired: |
| GC1 `test_the_context_window_override_never_trips_the_token_axis` | retired: the window is the fit, not a budget axis: `test_runtime_stop.py::test_unfittable_history_ends_run_limit_reached_context`, `test_a4_limits.py::test_a4_limit_stops_with_reason_and_partial[context]` |
| GC1 `test_the_compiler_passes_the_dial_and_sets_nothing_itself` | retired: the legacy BuildSpec compiler's dial (reported "not used") |
| GC1 `test_a_hard_token_dial_that_is_not_a_positive_whole_number_is_refused` | retired: the same dial |
| GC1 `test_a_child_spends_tokens_only_from_the_parent_hard_cap` | retired: a child's share of its parent's allowance is spec 04 |
| GC2 `test_cost_trip_names_limit_and_observed` | ported: `test_the_run_result_carries_the_tripped_reason_and_the_observed_spend` (the reason, the allowance and the settled spend); the brake's refusal alone: `test_brake.py::test_admit_refuses_once_settled_usage_reaches_the_allowance` |
| GC2 `test_wall_clock_trip_names_limit_and_observed` | retired: covered by `test_a4_limits.py::test_a4_limit_stops_with_reason_and_partial[active_time, deadline]` and `test_time_fence.py::test_admit_refused_after_deadline`, `::test_admit_refused_after_active_time` |
| GC2 `test_turns_trip_names_limit_and_observed` | ported: `test_the_run_result_names_the_model_request_limit_and_the_requests_observed` (the reason, the allowance and the count observed); the brake's refusal alone: `test_brake.py::test_admit_refuses_at_allowance_with_reason` (`model_requests`); the A4 case: `test_a4_limits.py::test_a4_limit_stops_with_reason_and_partial[model_requests, tool_calls]` |
| GC2 `test_the_run_result_carries_the_tripped_axis` | ported: `test_the_run_result_carries_the_tripped_reason_and_the_observed_spend` |
| GC2 `test_a_clean_run_carries_no_budget_facts` | ported: `test_a_completed_run_carries_no_limit_reason` |
| GC3 `test_the_reserve_default_is_labelled_and_a_tenth` | retired: no wrap-up reserve (withdrew ) |
| GC3 `test_the_main_loop_trips_at_cap_minus_reserve` | retired: the brake runs to the whole allowance (settled + held < allowance, section 9.2) |
| GC3 `test_the_wrap_up_spends_only_the_reserve_and_the_total_never_passes_the_cap` | retired: and (money and time stop with no wrap-up); the brake is not a strict ceiling, an admitted attempt may overshoot: `test_brake.py::test_admit_refuses_once_settled_usage_reaches_the_allowance[overrun_past_allowance]` |
| GC3 `test_no_reserve_means_the_saved_work_comes_back_without_another_paid_call` | retired: the kernel's only mode; a stop returns the persisted partial and sends no request: `test_a4_limits.py::test_a4_limit_stops_with_reason_and_partial[budget]` |
| GC3 `test_the_wrap_up_is_skipped_when_the_last_call_would_overspend_the_reserve` | retired: no reserve |
| GC3 `test_a_trip_before_any_work_still_returns_a_typed_explained_partial` | retired: the typed stop is the run's `RunResult` (status, `limit_reason`, partial): `test_a4_limit_stops_with_reason_and_partial`; a stop at the first request: `test_runtime_stop.py::test_unfittable_history_ends_run_limit_reached_context` |
| GC3 `test_a_failed_wrap_up_is_reported_as_failed_and_the_partial_survives` | retired: no wrap-up request; the step-limit summary is a normal admission that may be refused, with 02.65's own tests |
| GC4 `test_the_guard_is_on_by_default_notice_3_trip_5` | retired: covered by `test_no_progress.py::test_progress_guard_has_no_switch` and `::test_doom_loop_notice_at_3_trips_at_5` |
| GC4 `test_identical_calls_notice_at_the_third_and_trip_at_the_fifth` | retired: covered by `test_no_progress.py::test_doom_loop_notice_at_3_trips_at_5` |
| GC4 `test_an_ab_cycle_across_turns_is_a_repeat_too` | retired: covered by `test_no_progress.py::test_ab_cycle_across_turns_trips_too`, `::test_progress_ab_cycle_notices_on_the_third_lap_only` |
| GC4 `test_a_broken_streak_re_arms_the_notice` | retired: covered by `test_no_progress.py::test_progress_notice_once_per_streak_and_a_broken_streak_re_arms_it` |
| GC4 `test_different_args_never_trip` | retired: covered by `test_no_progress.py::test_progress_different_args_never_notice_or_stop` |
| GC4 `test_an_oscillation_spread_over_single_call_turns_trips_through_the_loop` | retired: covered by `test_runtime_execute.py::test_progress_stop_sets_the_stop_and_sends_no_request` and `test_no_progress.py::test_a_cycle_with_a_repeat_inside_trips_on_its_fifth_lap` |
| GC4 `test_nobody_connected_halts_typed_with_the_wrap_up_from_the_reserve` | retired: the stop is typed `limit_reached(no_progress)` with no wrap-up: `test_runtime_execute.py::test_progress_stop_sets_the_stop_and_sends_no_request` |
| GC4 `test_the_connected_user_is_asked_and_may_continue_or_stop` | retired: the question to the person who started the run is spec 03.03's; until then the guard stops directly |
| GC4 `test_an_unanswerable_ask_halts_typed_fail_closed` | retired: the same question (spec 03.03) |
| GC4 `test_reset_clears_the_run_history` | retired: covered by `test_no_progress.py::test_reset_progress_clears_the_run_history` |

`tests/test_he_fix_prices.py` (11):

| Legacy case | Here |
|---|---|
| `TestOneCallCostsTheSameOnBothWires::test_anthropic_wire_prices_the_acceptance_call` | ported: `test_the_acceptance_call_settles_at_the_files_prices` |
| `TestOneCallCostsTheSameOnBothWires::test_openai_wire_prices_the_same_call_the_same` | ported: the read leg `test_one_cached_call_settles_the_same_on_both_wires[openai]`; the write leg (2,000 tokens written, 10,000 as on the Anthropic wire) `test_the_openai_wire_reads_the_write_count_under_each_field_name[gateway_cache_creation_input_tokens]` |
| `TestOneCallCostsTheSameOnBothWires::test_openai_wire_reads_the_plain_write_field_too` | ported: `test_the_openai_wire_reads_the_write_count_under_each_field_name[cache_creation_input_tokens]` (and Hermes's other three field names) |
| `TestOneCallCostsTheSameOnBothWires::test_openai_wire_without_write_fields_is_unchanged` | ported: `test_one_cached_call_settles_the_same_on_both_wires[openai]` |
| `TestOneCallCostsTheSameOnBothWires::test_a_bad_write_count_is_not_read` | ported: `test_a_write_count_that_is_not_a_whole_number_is_not_read_on_the_openai_wire` (a response; a stream: `test_provider_types.py::test_a_streamed_write_count_that_is_not_a_whole_number_is_not_read`); the Anthropic wire's counterpart: `test_a_negative_or_missing_count_adds_nothing` |
| `TestOneCallCostsTheSameOnBothWires::test_the_gateway_rows_come_from_one_price_table` | ported: `test_both_wires_take_their_prices_from_one_price_table` |
| `TestNoSilentFallback::test_a_gateway_model_without_a_price_row_is_refused` | retired: covered by `test_provider_config.py::test_unpriced_model_refused_in_prod` (a model with no prices does not load) and `::test_a_model_the_shipped_file_does_not_list_is_refused` |
| `TestNoSilentFallback::test_an_unknown_model_is_flagged_not_silently_priced` | retired: the kernel has no fallback price to flag; an unlisted model is refused (`test_a_model_the_shipped_file_does_not_list_is_refused`); there is no Gemini wire (`test_a_wrong_wire_is_refused`) |
| `TestNoSilentFallback::test_a_priced_model_is_not_flagged` | retired: no flag exists; the shipped roles validate in every environment: `test_provider_config.py::test_the_shipped_roles_validate_in_every_environment` |
| `TestNoSilentFallback::test_fake_model_is_unchanged` | retired: the legacy `FakeModel`'s fallback price; the kernel's fake provider is the census, priced at the file's row (`test_provider_config.py::test_the_shipped_roles_build_and_reach_anthropic_on_the_census`) |
| `TestEveryFallbackHasARow::test_the_row_names_the_value_the_code_uses` | retired: the legacy `_FALLBACK_PRICE` tables and their REFERENCE-PARAMETERS rows; the kernel has no fallback price |

`tests/test_fr_cached_tokens.py` (5):

| Legacy case | Here |
|---|---|
| `test_one_cached_call_reads_the_same_size_on_every_wire` | ported: `test_one_cached_call_settles_the_same_on_both_wires` (anthropic, openai); the Gemini leg is retired: no Gemini wire (`test_a_wrong_wire_is_refused`) |
| `test_he_example_does_not_compact` | retired: the legacy `WindowContextManager` trigger over reported `Usage`; the kernel's fit counts the request's own estimate (`test_fit.py`), so a cache count cannot inflate it |
| `test_the_cost_is_unchanged` | ported: `test_one_cached_call_settles_the_same_on_both_wires` (the openai leg's settled cost); the Gemini leg is retired with its wire |
| `test_an_openai_write_comes_off_the_prompt_count_too` | ported: `test_an_openai_write_is_taken_off_the_prompt_count_not_added_to_it` |
| `test_a_recording_keeps_the_wires_meaning` | retired: the legacy cassette codec; the kernel records no wire format of its own (events and the census) |

`tests/test_honesty_meter.py` (15):

| Legacy case | Here |
|---|---|
| `TestTheCostLegs::test_a_one_hour_write_is_priced_at_twice_input` | ported: `test_a_write_is_priced_at_the_cache_write_rate[reader_call_one_hour]`, `test_a_cache_write_costs_a_quarter_more_than_the_input` (the gateway's 1.25x since the cache audit's gap 5, 2026-10-18) |
| `TestTheCostLegs::test_a_five_minute_write_is_priced_at_one_and_a_quarter` | retired: the gateway charges one write rate, 1.25x input, for any TTL (cache audit gap 5): `test_a_reported_split_never_changes_the_write_rate[five_minutes]` holds that a split does not change the price |
| `TestTheCostLegs::test_cache_reads_are_not_subtracted_from_input` | ported: `test_cache_reads_are_not_subtracted_from_the_fresh_input` |
| `TestTheCostLegs::test_a_write_the_reply_does_not_split_counts_as_one_hour` | ported: `test_a_write_is_priced_at_the_cache_write_rate[unsplit_write]` |
| `TestTheCostLegs::test_a_malformed_split_never_prices_lower_than_one_hour` | ported: `test_a_reported_split_never_changes_the_write_rate` (the five split values) |
| `TestTheCostLegs::test_a_negative_or_missing_write_count_adds_nothing` | ported: `test_a_negative_or_missing_count_adds_nothing` (with the fix in `usage_cost`) |
| `TestTheCostLegs::test_the_factors_are_the_runner_s` | retired: the legacy constants and the `scripts/g7_run.py` runner; the kernel's one rate is the file's `cache_write` (`test_a_cache_write_costs_twice_the_input`) |
| `TestTheCostLegs::test_the_engine_meter_and_the_runner_give_one_number` | retired: it compares two legacy meters; the kernel has one price source, `usage_cost` over the file (exact values in the price ports above) |
| `TestTheField::test_the_cache_write_field_is_additive_and_defaulted` | retired: the legacy `types.Usage` dataclass; the kernel reports money, `UsageSummary(settled, held)` (`test_a4_limits.py::test_a4_cancel_holds_inflight_model_usage`) |
| `TestTheField::test_add_sums_it_and_total_tokens_keeps_its_meaning` | retired: legacy `Usage.add` |
| `TestTheField::test_the_governor_folds_it_and_reset_clears_it` | retired: legacy `BudgetGovernor` (deleted with the legacy loop, section 8) |
| `TestTheField::test_the_fake_model_is_unchanged` | retired: legacy `FakeModel` |
| `TestTheLedgerAcceptsIt::test_a_run_s_usage_with_the_new_field_is_recorded` | retired: the legacy `WorkspaceStore.record_usage_delta` ledger (spec 05); the kernel's ledger is the `reservations` and `budget_scopes` rows |
| `TestTheLedgerAcceptsIt::test_a_malformed_write_count_is_refused` | retired: the same legacy ledger |
| `TestTheLedgerAcceptsIt::test_other_unknown_fields_are_still_refused` | retired: the same legacy ledger |

`tests/test_pass5_fixes.py` (23):

| Legacy case | Here |
|---|---|
| `TestCodePriceRows::test_the_rows_are_the_owners_prices` | retired: covered by `test_provider_config.py::test_the_shipped_dev_file_holds_the_anthropic_provider_config` (the exact prices) |
| `TestCodePriceRows::test_a_cached_read_costs_a_tenth_of_the_input` | ported: `test_the_files_cache_read_is_a_tenth_of_its_input` |
| `TestCodePriceRows::test_a_million_in_and_out_costs_the_row_not_the_fallback` | ported: `test_a_million_in_and_out_costs_the_files_row` |
| `TestCodePriceRows::test_each_row_carries_its_date_and_source` | retired: covered by the same shipped-file test (source and date) |
| `TestCodePriceRows::test_every_code_row_has_a_source` | retired: covered by `test_provider_config.py::test_unpriced_model_refused_in_prod` (a model with no source or date does not load) |
| `TestCodePriceRows::test_the_adapter_costs_a_code_call_at_its_row` | ported: `test_a_code_call_settles_at_its_models_row` |
| `TestCodePriceRows::test_a_near_miss_slug_still_falls_back_high` | retired: the kernel has no fallback price; an unlisted slug is refused: `test_provider_config.py::test_a_model_the_shipped_file_does_not_list_is_refused` |
| `TestCodePriceRows::test_the_older_rows_are_unchanged` | retired: the legacy `ANTHROPIC_PRICES_PER_MTOKEN` rows; the shipped file lists the two `code/` models only |
| `TestRing4Explorer::test_the_default_model_is_sonnet_5_5` | retired: the product script `tests_e2e/agentic/explorer.py` (spec 05), not the kernel |
| `TestRing4Explorer::test_it_speaks_the_anthropic_wire_through_the_engine_client` | retired: the explorer script |
| `TestRing4Explorer::test_an_explicit_model_is_honoured` | retired: the explorer script |
| `TestRing4Explorer::test_a_base_url_override_keeps_the_anthropic_path` | retired: the explorer script; the kernel's addresses are the deploy file's (`test_provider_config.py::test_the_base_urls_are_the_deploy_files_and_no_env_moves_them`) |
| `TestRing4Explorer::test_a_call_reaches_the_sdk_with_no_sdk_retries` | retired: the explorer script; the gateway's zero-retry clients: `test_governed_model.py::test_clients_built_with_zero_retries` |
| `TestRing4Explorer::test_the_old_key_name_still_works` | retired: the explorer script; the key is one reference (`test_provider_config.py::test_an_unresolvable_key_is_refused_and_never_swapped`) |
| `TestRing4Explorer::test_the_spend_is_the_price_row` | retired: the explorer script; the price ports above hold the kernel's |
| `TestRing4Explorer::test_a_429_is_sent_three_times_in_all` | retired: the explorer script; the gateway's retry: `test_retry_fallback.py::test_three_transient_failures_with_no_fallback_raise_the_last` |
| `TestRing4Explorer::test_a_refusal_is_sent_once` | retired: the explorer script; `test_retry_fallback.py::test_fatal_never_retried_or_failed_over` |
| `TestRing4Explorer::test_a_hung_call_is_bounded_and_retried` | retired: the explorer script; `test_retry_fallback.py::test_an_attempt_cut_by_its_timeout_is_a_transient_timeout` |
| `TestRing4Explorer::test_the_key_never_reaches_the_reply_or_the_console` | retired: the explorer script; `test_retry_fallback.py::test_a_typed_error_carries_no_body_and_no_key` |
| `TestRing4Explorer::test_no_key_refuses_before_any_call` | retired: the explorer script; `test_provider_config.py::test_an_unresolvable_key_is_refused_and_never_swapped` |
| `TestRing4Explorer::test_the_system_prompt_and_goal_ride_every_call` | retired: the explorer script's own window |
| `TestRing4Explorer::test_an_empty_reply_is_not_sent_back_as_an_empty_block` | retired: the explorer script |
| `TestRing4Explorer::test_the_retired_wire_and_the_open_marker_are_gone` | retired: a source scan of the explorer script |

`tests/test_fr_or1_cancel_in_budget_stop.py` (3), ported into `test_a4_limits.py::test_a4_cancel_holds_inflight_model_usage`:

| Legacy case | Here |
|---|---|
| `TestTheLoop::test_a_cancel_during_the_wrap_up_returns_the_interrupted_partial` | ported: the cut stream is held, the finished calls settled, the run `cancelled` with its partial (no wrap-up request exists, the call that is cut is a work request) |
| `TestTheLoop::test_a_cancel_while_the_user_is_asked_returns_the_interrupted_partial` | retired: the question to the user is spec 03.03's; the cancel-count restore is (the kernel never swallows a `CancelledError`) |
| `test_a_cancel_in_the_wrap_up_is_recorded_and_leaves_nothing_pending` | ported: the run is recorded `cancelled`, `reject_pending` ran in the cancel's unit and the session starts its next run |
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

_TESTS = Path(__file__).resolve().parents[1]
for _folder in (_TESTS / "gateway", _TESTS / "runtime"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import gateway_harness  # noqa: E402
import runtime_probe_tools  # noqa: E402,F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import LIMITS, LOOK, Call, Rig, Turn  # noqa: E402
from gateway_harness import BudgetDb, gateway, run_deps  # noqa: E402
from pydantic_ai.messages import ModelResponse, TextPart  # noqa: E402
from pydantic_ai.usage import RequestUsage, RunUsage  # noqa: E402
from runtime_harness import Ports, RuntimeDb, make_runtime, migrated_runtime_db, principal  # noqa: E402
from test_a4_limits import COMPLETED_COST, census_of  # noqa: E402

from agentogami.contracts import Cost, LimitReason, RunStatus, UsageSummary  # noqa: E402
from agentogami.kernel.compose import load_deploy  # noqa: E402
from agentogami.kernel.gateway import Wire  # noqa: E402
from agentogami.kernel.gateway.pricing import Prices, request_bound, usage_cost  # noqa: E402
from agentogami.kernel.runtime import OPERATOR_SCOPE  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWorkFactory  # noqa: E402
from agentogami.testing.census.models import CensusTransport, Text  # noqa: E402
from agentogami.testing.db import PgSchema  # noqa: E402

DEV_DEPLOY = Path(__file__).resolve().parents[3] / "deploy" / "dev.yaml"
OPUS = "claude-opus-4-6"
SONNET = "claude-sonnet-4-6"


def file_prices(model: str) -> Prices:
    """A model's prices as the shipped deploy file holds them (compose hands `build_model` these, `composer.py`)."""
    return Prices(**load_deploy(DEV_DEPLOY).providers["anthropic"].models[model].prices.model_dump())


class CachedUsage(CensusTransport):
    """The census transport whose non-streamed answers carry `usage` exactly as the provider reports it: the census's
    own replies (`Text`) script the input and output counts only, never a cache count."""

    def __init__(self, wire: Wire, replies: Any, usage: dict[str, Any]) -> None:
        super().__init__(wire, replies)
        self.usage = usage

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle_async_request(request)
        body = json.loads(await response.aread())
        body["usage"] = self.usage
        return httpx.Response(200, json=body, request=request)


def settled_call(
    budget_db: BudgetDb, monkeypatch: pytest.MonkeyPatch, wire: Wire, model: str, usage: dict[str, Any]
) -> tuple[dict[str, Any], RunUsage]:
    """One model request through the real gateway on `wire`, answered with `usage`, priced at the shipped file's row
    for `model` and settled on Postgres: the attempt's reservation row, and the usage the SDK read off the reply."""
    monkeypatch.setattr(gateway_harness, "CensusTransport", lambda w, replies: CachedUsage(w, replies, usage))
    prices = file_prices(model)
    run = budget_db.seed_run()

    async def go(engine: Any) -> Any:
        gw = gateway(
            wire, [Text("ok")], SqlUnitOfWorkFactory(engine), model_name=model, cost=usage_cost(prices),
            bound_fn=request_bound(prices, 8192),
        )
        return await gw.agent.run("hi", deps=run_deps(run))

    result = budget_db.run(go)
    [reservation] = budget_db.reservations(run)
    return reservation, result.usage


def anthropic(input_tokens: int, output_tokens: int, **cache: Any) -> dict[str, Any]:
    """The Anthropic wire's usage: `input_tokens` EXCLUDES the cached tokens, which come in their own fields."""
    return {"input_tokens": input_tokens, "output_tokens": output_tokens, **cache}


def openai(prompt_tokens: int, completion_tokens: int, cached: int = 0) -> dict[str, Any]:
    """The OpenAI wire's usage: `prompt_tokens` INCLUDES the cached tokens."""
    return {
        "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens, "prompt_tokens_details": {"cached_tokens": cached},
    }


WRITE_FIELDS: dict[str, tuple[str, ...]] = {
    "details_cache_write_tokens": ("prompt_tokens_details", "cache_write_tokens"),
    "details_cache_creation_input_tokens": ("prompt_tokens_details", "cache_creation_input_tokens"),
    "cache_creation_input_tokens": ("cache_creation_input_tokens",),
    "cache_write_tokens": ("cache_write_tokens",),
    "gateway_cache_creation_input_tokens": ("_cache_creation_input_tokens",),
}
"""Where a provider on the OpenAI wire puts the cache-write count: Hermes's four paths in its order
(`agent/usage_pricing.py:_CHAT_USAGE_SHAPE` L600-603), then the field the legacy gateway read (`_cache_creation_input_tokens`,
`agentogami/providers/openai_compat.py:_cache_write_tokens`: a gateway fronting an Anthropic model reports it beside the counts)."""


def with_write(usage: dict[str, Any], path: tuple[str, ...], count: Any) -> dict[str, Any]:
    """`usage` with a cache-write `count` at `path` (`WRITE_FIELDS`), under `prompt_tokens_details` or at the top."""
    node = usage
    for hop in path[:-1]:
        node = node.setdefault(hop, {})
    node[path[-1]] = count
    return usage


@pytest.fixture(scope="module")
def runtime_db(pg_schema: PgSchema) -> Iterator[RuntimeDb]:
    """A schema of its own for this test module, migrated to head (the runtime tests' fixture,
    `tests/kernel/runtime/conftest.py`: that conftest serves only its folder)."""
    yield from migrated_runtime_db(pg_schema)


# --------------------------------------------------------------------------------------------
# Prices: one call costs the same on both wires, and cache tokens have their own rates
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_the_acceptance_call_settles_at_the_files_prices(budget_db: BudgetDb, monkeypatch: pytest.MonkeyPatch) -> None:
    """HE's acceptance call: 1,000 new input tokens, 50,000 read from the cache, 2,000 written to it and 500 out, on
    the gateway's Opus 5.5, is $0.0088 (the write at 1.25 times the input, the gateway's charge: cache audit gap 5).
    The Anthropic wire reports `input_tokens` WITHOUT the cached tokens and pydantic_ai counts them in (53,000); the
    call settles at 8,800 micro-units of USD: 800 + 4,000 + 2,000 + 2,000, the shipped file's row."""
    
    # Pattern from hermes-agent@0a374d167 tests/agent/test_usage_pricing.py:test_bedrock_claude_cached_session_estimates_cost_not_unknown
    # (L261: a session with cache reads and writes gets an estimate, the counts kept apart by `normalize_usage`).
    usage = anthropic(1_000, 500, cache_read_input_tokens=50_000, cache_creation_input_tokens=2_000)
    reservation, read = settled_call(budget_db, monkeypatch, "anthropic", OPUS, usage)
    assert (read.input_tokens, read.cache_read_tokens, read.cache_write_tokens, read.output_tokens) == (
        53_000, 50_000, 2_000, 500,
    )
    assert (reservation["status"], reservation["actual"]) == ("settled", 55_000)  # $0.0088
    assert reservation["actual"] <= reservation["bound"]  # the bound the gateway held covered it: no overrun


@pytest.mark.postgres
@pytest.mark.parametrize("wire", ["anthropic", "openai"])
def test_one_cached_call_settles_the_same_on_both_wires(
    budget_db: BudgetDb, monkeypatch: pytest.MonkeyPatch, wire: Wire
) -> None:
    """One request of 90,000 tokens in, 80,000 of them read from the cache, and 400 out. The Anthropic wire reports
    10,000 `input_tokens` and 80,000 `cache_read_input_tokens`; the OpenAI wire reports a `prompt_tokens` of 90,000
    that already holds the 80,000 `cached_tokens`. Both read as the same call (90,000 in, 80,000 of them cached) and
    settle at the same 8,000 micro-units (sonnet: 4,000 + 3,200 + 800), the cache read at its own rate."""
    
    
    
    
    if wire == "anthropic":
        usage = anthropic(10_000, 400, cache_read_input_tokens=80_000)
    else:
        usage = openai(90_000, 400, cached=80_000)
    reservation, read = settled_call(budget_db, monkeypatch, wire, SONNET, usage)
    assert (read.input_tokens, read.cache_read_tokens, read.cache_write_tokens, read.output_tokens) == (
        90_000, 80_000, 0, 400,
    )
    assert (reservation["status"], reservation["actual"]) == ("settled", 60_000)


@pytest.mark.postgres
@pytest.mark.parametrize("wire", ["anthropic", "openai"])
def test_cache_reads_are_not_subtracted_from_the_fresh_input(
    budget_db: BudgetDb, monkeypatch: pytest.MonkeyPatch, wire: Wire
) -> None:
    """100 fresh input tokens and 1,000 read from the cache are charged 100 at the input rate AND 1,000 at the read
    rate (80 micro-units on sonnet: 40 + 40), not `max(0, 100 - 1,000) = 0` fresh tokens as the legacy meter once
    did. On the OpenAI wire the same call reports a `prompt_tokens` of 1,100."""
    
    usage = anthropic(100, 0, cache_read_input_tokens=1_000) if wire == "anthropic" else openai(1_100, 0, cached=1_000)
    reservation, read = settled_call(budget_db, monkeypatch, wire, SONNET, usage)
    assert (read.input_tokens, read.cache_read_tokens) == (1_100, 1_000)
    assert (reservation["status"], reservation["actual"]) == ("settled", 600)


@pytest.mark.postgres
@pytest.mark.parametrize("path", list(WRITE_FIELDS.values()), ids=list(WRITE_FIELDS))
def test_the_openai_wire_reads_the_write_count_under_each_field_name(
    budget_db: BudgetDb, monkeypatch: pytest.MonkeyPatch, path: tuple[str, ...]
) -> None:
    """HE's acceptance call (1,000 new input tokens, 50,000 read from the cache, 2,000 written to it, 500 out, on
    Opus 5.5) on the OpenAI wire, the 2,000 written tokens named by each field a provider on that wire puts them in:
    the same 8,800 micro-units the Anthropic wire's call settles at (`test_the_acceptance_call_settles_at_the_files_
    prices`). pydantic_ai 1.107.1 maps `prompt_tokens`, `cached_tokens` and `completion_tokens` only, so before
    02.66 part 2 the write stayed in the fresh input and the call settled at 8,400 (2,000 at 0.8 where the file's
    write rate is 1.0). The gateway's reader takes the first field that holds a count, in Hermes's order, and the
    legacy gateway's own field last (`test_the_first_write_field_that_holds_a_count_wins`)."""
    
    
    usage = with_write(openai(53_000, 500, cached=50_000), path, 2_000)
    reservation, read = settled_call(budget_db, monkeypatch, "openai", OPUS, usage)
    assert (reservation["status"], reservation["actual"]) == ("settled", 55_000)  # $0.0088: 800 + 4,000 + 2,000 + 2,000
    assert (read.input_tokens, read.cache_read_tokens, read.cache_write_tokens, read.output_tokens) == (
        53_000, 50_000, 2_000, 500,
    )


@pytest.mark.postgres
def test_an_openai_write_is_taken_off_the_prompt_count_not_added_to_it(
    budget_db: BudgetDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The OpenAI wire's `prompt_tokens` holds the cached reads AND the writes. 53,000 prompt tokens, 50,000 of them
    read and 2,000 written, leave 1,000 fresh: 800 + 4,000 + 2,000 = 6,800 micro-units on Opus, with no output. The
    SDK's `input_tokens` stays the provider's own 53,000 (the reader sets the write count and never touches it), and
    `usage_cost` takes both cache counts off it. A write left unread costs 6,400 (3,000 fresh and no write), one
    read but not taken off the prompt 8,400 (3,000 fresh and 2,000 written), and one taken off twice 6,000."""
    
    usage = with_write(openai(53_000, 0, cached=50_000), ("prompt_tokens_details", "cache_write_tokens"), 2_000)
    reservation, read = settled_call(budget_db, monkeypatch, "openai", OPUS, usage)
    assert (reservation["status"], reservation["actual"]) == ("settled", 42_500)
    assert (read.input_tokens, read.cache_read_tokens, read.cache_write_tokens) == (53_000, 50_000, 2_000)


@pytest.mark.postgres
@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(True, id="a_bool"),
        pytest.param(-5, id="negative"),
        pytest.param("2000", id="a_text"),
        pytest.param(None, id="null"),
        pytest.param(2000.5, id="a_fraction"),
    ],
)
@pytest.mark.parametrize(
    "path", [WRITE_FIELDS["details_cache_creation_input_tokens"], WRITE_FIELDS["gateway_cache_creation_input_tokens"]],
    ids=["details_field", "gateway_field"],
)
def test_a_write_count_that_is_not_a_whole_number_is_not_read_on_the_openai_wire(
    budget_db: BudgetDb, monkeypatch: pytest.MonkeyPatch, path: tuple[str, ...], bad: Any
) -> None:
    """A bool, a negative number, a text, a null or a fraction in the write field is not a token count: it is not read,
    and the 1,000 prompt tokens settle as fresh input (400 micro-units on sonnet), as a reply with no write field does.
    A bool is not a count: `True` is not a write of 1 token. The legacy reader's rule
    (`agentogami/providers/openai_compat.py:_cache_write_tokens`), here in a nested field and in the legacy gateway's own
    top-level one. Not in `prompt_tokens_details.cache_write_tokens`: openai 2.45.0 declares that field as an
    `int | None`, and its client turns `true` into 1 and `"2000"` into 2000 when it builds the model (`_models.py:
    construct_type`), before the usage hook sees either, and pydantic_ai fails a non-streamed response on a fraction
    there (`models/openai.py:_validate_completion` L1042-1047): `test_provider_types.py::test_a_streamed_write_count_
    that_is_not_a_whole_number_is_not_read` holds what can still reach the reader on that field. The Anthropic wire's
    counterpart is `test_a_negative_or_missing_count_adds_nothing`."""
    
    usage = with_write(openai(1_000, 0), path, bad)
    reservation, read = settled_call(budget_db, monkeypatch, "openai", SONNET, usage)
    assert read.cache_write_tokens == 0
    assert (reservation["status"], reservation["actual"]) == ("settled", 3_000)


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        # 2 fresh tokens at 0.4, 16,700 written at 0.5 and 900 out at 2.0 micro-units a token: 0.8 + 8,350 + 1,800,
        # rounded up. A reader call as the gateway billed it on 2026-10-04: written to the one-hour cache although the
        # request carried no cache mark.
        pytest.param(
            anthropic(2, 900, cache_creation_input_tokens=16_700, cache_read_input_tokens=0,
                      cache_creation={"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 16_700}),
            76_131, id="reader_call_one_hour",
        ),
        # A write the reply does not split is priced the same: 500 tokens at 0.5.
        pytest.param(anthropic(0, 0, cache_creation_input_tokens=500), 1_875, id="unsplit_write"),
    ],
)
def test_a_write_is_priced_at_the_cache_write_rate(
    budget_db: BudgetDb, monkeypatch: pytest.MonkeyPatch, usage: dict[str, Any], expected: int
) -> None:
    """A cache write costs the file's `cache_write` rate (1.25 times the input: what the gateway charges for every
    write, whatever its TTL; cache audit gap 5), whatever the reply says of its duration; the uncached input is what
    is left after the write."""
    
    
    reservation, read = settled_call(budget_db, monkeypatch, "anthropic", SONNET, usage)
    assert read.cache_write_tokens == usage["cache_creation_input_tokens"]
    assert (reservation["status"], reservation["actual"]) == ("settled", expected)


@pytest.mark.postgres
@pytest.mark.parametrize(
    "split",
    [
        pytest.param({"ephemeral_5m_input_tokens": 500, "ephemeral_1h_input_tokens": 0}, id="five_minutes"),
        pytest.param({"ephemeral_1h_input_tokens": 600}, id="more_than_the_total"),
        pytest.param({"ephemeral_1h_input_tokens": -1}, id="negative"),
        pytest.param({"ephemeral_1h_input_tokens": True}, id="a_bool"),
        pytest.param({"ephemeral_1h_input_tokens": "500"}, id="a_text"),
        pytest.param("not a dict", id="not_a_mapping"),
    ],
)
def test_a_reported_split_never_changes_the_write_rate(
    budget_db: BudgetDb, monkeypatch: pytest.MonkeyPatch, split: Any
) -> None:
    """The legacy meter priced a five-minute write at 1.25 times the input and fell back to the one-hour rate when
    the split was malformed. The kernel has one rate (one TTL; the gateway's 1.25x for any TTL, cache audit
    gap 5) and reads no split at all, so a 500-token write is 250 micro-units (at 0.5) whatever split the reply
    carries: a five-minute one, a split that does not add up, or garbage."""
    
    usage = anthropic(0, 0, cache_creation_input_tokens=500, cache_creation=split)
    reservation, read = settled_call(budget_db, monkeypatch, "anthropic", SONNET, usage)
    assert read.cache_write_tokens == 500
    assert (reservation["status"], reservation["actual"]) == ("settled", 1_875)


@pytest.mark.postgres
@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({}, id="write_missing"),
        pytest.param({"cache_creation_input_tokens": None}, id="write_none"),
        pytest.param({"cache_creation_input_tokens": -5}, id="write_negative"),
        pytest.param({"cache_read_input_tokens": -5}, id="read_negative"),
    ],
)
def test_a_negative_or_missing_count_adds_nothing(
    budget_db: BudgetDb, monkeypatch: pytest.MonkeyPatch, extra: dict[str, Any]
) -> None:
    """A cache count that is missing, null or below zero is no cache tokens: the call is its 3 fresh input tokens and
    nothing else (3 at 0.4 micro-units, rounded up to 2). A malformed count never refunds (a negative one is not
    taken off the cost) and never makes the settlement fail (a `Cost` is never below zero)."""
    
    reservation, _ = settled_call(budget_db, monkeypatch, "anthropic", SONNET, anthropic(3, 0, **extra))
    assert (reservation["status"], reservation["actual"]) == ("settled", 9)


@pytest.mark.parametrize("model", [OPUS, SONNET])
def test_the_files_cache_read_is_a_tenth_of_its_input(model: str) -> None:
    """The owner's rule for the anthropic prices (HE `tools/server/runs.py` `prices_view`): a cached read is 10 % of
    the input price, on both models of the shipped file."""
    
    prices = file_prices(model)
    assert prices.cache_read * 10 == prices.input


@pytest.mark.parametrize("model", [OPUS, SONNET])
def test_a_cache_write_costs_a_quarter_more_than_the_input(model: str) -> None:
    """The gateway charges every cache write of a Claude model at the input times 1.25, whatever its TTL (cache audit
    2026-10-18, gap 5: reference-app@bc909070 backend/app/services/pricing_engine.py L193-215 and migration
    c9d4e6f81a2b_backfill_cache_pricing_claude_only_write), so the file's `cache_write` is that, on both models; the
    legacy `CACHE_WRITE_1H_FACTOR` 2.0 overstated every write by 60%."""
    
    prices = file_prices(model)
    assert 4 * prices.cache_write == 5 * prices.input


@pytest.mark.parametrize(("model", "dollars"), [(SONNET, 18.00), (OPUS, 30.00)])
def test_a_million_in_and_out_costs_the_files_row(model: str, dollars: float) -> None:
    """A million tokens in and a million out cost the model's row, $2.40 on sonnet and $4.80 on opus, and nothing like
    the legacy $5 / $25 fallback ($30)."""
    
    usage = RequestUsage(input_tokens=1_000_000, output_tokens=1_000_000)
    cost = usage_cost(file_prices(model))(ModelResponse(parts=[TextPart("ok")], usage=usage))
    assert cost == Cost(amount=round(dollars * 1_000_000), currency="USD")


@pytest.mark.postgres
def test_a_code_call_settles_at_its_models_row(budget_db: BudgetDb, monkeypatch: pytest.MonkeyPatch) -> None:
    """A call of 1,000 input and 100 output tokens on sonnet settles at its row: 400 + 200 micro-units."""
    
    reservation, _ = settled_call(budget_db, monkeypatch, "anthropic", SONNET, anthropic(1_000, 100))
    assert (reservation["status"], reservation["actual"]) == ("settled", 4_500)


def test_both_wires_take_their_prices_from_one_price_table() -> None:
    """The owner's gateway prices are per model, not per wire: the shipped file's two providers (one on each wire)
    list the same models with the same prices, source and date (one anchor in the file)."""
    
    providers = load_deploy(DEV_DEPLOY).providers
    assert (providers["anthropic"].wire, providers["openai"].wire) == ("anthropic", "openai")
    assert set(providers["anthropic"].models) == {OPUS, SONNET}
    assert set(providers["openai"].models) == {"gpt-5.4", "gpt-5.4-mini"}


# --------------------------------------------------------------------------------------------
# The typed trip: what a run that hit a limit, and a run that did not, report
# --------------------------------------------------------------------------------------------


def inspected_usage(runtime_db: RuntimeDb, rig: Rig, run_id: str) -> UsageSummary:
    """The run's usage as an operator's `inspect` reads it (02.99's read, the same rows as `result`)."""
    operator = principal("ops-1", client_id=rig.client_id, scopes=frozenset({OPERATOR_SCOPE}))
    inspected = runtime_db.run(
        lambda engine: make_runtime(engine, Ports(), client_id=rig.client_id).inspect(run_id, operator)
    )
    return inspected.usage


def usd(amount: int) -> Cost:
    return Cost(amount=amount, currency="USD")


@pytest.mark.postgres
def test_the_run_result_carries_the_tripped_reason_and_the_observed_spend(runtime_db: RuntimeDb) -> None:
    """Design section 9.2 (brake mode: admitted while settled + held < allowance), section 7.1 (a limit ends the
    segment `limit_reached(reason)` with the partial output) and section 5 (`RunResult.usage`). A run spends its whole
    allowance, 800 micro-units: ten model requests, each settled at 80 (100 in and 20 out on sonnet), each followed by
    a read. The eleventh request is refused, and the run ends `limit_reached(budget)`. The result names the reason,
    carries the work so far as its partial output (the last answer), and its usage is the spend observed: `settled`
    equal to the allowance, nothing `held`. `inspect` reads the same usage, the root-run row says the allowance and what
    was settled, and the census matches ten requests to ten attempts (no request after the stop)."""
    
    
    allowance = 10 * COMPLETED_COST
    script = [Turn(text=f"step {n}", calls=(Call(LOOK, {"key": f"o-{n}"}),)) for n in range(1, 11)]
    script.append(Turn(text="an eleventh step nobody asked for"))
    rig = Rig(runtime_db, script, limits=LIMITS.model_copy(update={"spend": allowance}))
    outcome = rig.execute("look at ten things")

    run_id = outcome.lease.run_id
    assert outcome.error is None
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["limit_reason"]) == ("limit_reached", "budget")
    result = rig.result(run_id)
    assert (result.status, result.limit_reason) == (RunStatus.LIMIT_REACHED, LimitReason.BUDGET)
    assert result.partial == result.output == "step 10"  # the work so far: the last answer the model wrote
    expected = UsageSummary(settled=usd(allowance), held=usd(0))
    assert result.usage == expected
    assert inspected_usage(runtime_db, rig, run_id) == expected
    [root] = runtime_db.budget_rows(run_id)
    assert (root["allowance"], root["settled"], root["held"], root["model_requests"]) == (allowance, allowance, 0, 10)
    assert len(rig.census.requests) == 10 and len(rig.census._turns) == 1  # the eleventh answer was never asked for
    census = census_of(rig, run_id)
    assert (len(census.http_requests), len(census.attempts), census.mismatches()) == (10, 10, [])


@pytest.mark.postgres
def test_the_run_result_names_the_model_request_limit_and_the_requests_observed(runtime_db: RuntimeDb) -> None:
    """Design section 9.2 (a run's counted limits are on its root-run row), section 7.1 (a limit ends the segment
    `limit_reached(reason)`; at the model-request limit the last allowed request is the summary) and section 5
    (`RunResult`). A run with 2 model requests allowed asks for both: the first reads a key, and the second is the
    summary (tools off). The run ends `limit_reached(model_requests)`; the result names the reason and carries the
    summary as its output and its partial output. The root-run row says the allowance (`max_model_requests` 2) and the
    count observed (`model_requests` 2), and the run's usage is the two requests settled, nothing held; `inspect`
    reads the same usage. The third answer the script holds is never asked for: the census matches two requests to two
    attempts. The A4 table case for the same reason is `test_a4_limits.py::test_a4_limit_stops_with_reason_and_partial`."""
    
    # (legacy: `max_turns=2`, two `add`s, then `check` raises with the reason TURNS, the limit 2 and the observed 2).
    summary = "Maximum steps reached. Done: looked one key up. Left: nothing."
    script = [
        Turn(text="step 1", calls=(Call(LOOK, {"key": "o-1"}),)),
        Turn(text=summary),
        Turn(text="a third request nobody asked for"),
    ]
    rig = Rig(runtime_db, script, limits=LIMITS.model_copy(update={"model_requests": 2}))
    outcome = rig.execute("look at one thing")

    run_id = outcome.lease.run_id
    assert outcome.error is None
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["limit_reason"]) == ("limit_reached", "model_requests")
    result = rig.result(run_id)
    assert (result.status, result.limit_reason) == (RunStatus.LIMIT_REACHED, LimitReason.MODEL_REQUESTS)
    assert result.partial == result.output == summary
    expected = UsageSummary(settled=usd(2 * COMPLETED_COST), held=usd(0))
    assert result.usage == expected
    assert inspected_usage(runtime_db, rig, run_id) == expected
    [root] = runtime_db.budget_rows(run_id)
    assert (root["max_model_requests"], root["model_requests"]) == (2, 2)  # the allowance, and the count observed
    assert (root["max_tool_calls"], root["tool_calls"]) == (LIMITS.tool_calls, 1)  # the other count is not the trip
    assert len(rig.census.requests) == 2 and len(rig.census._turns) == 1  # the third answer was never asked for
    census = census_of(rig, run_id)
    assert (len(census.http_requests), len(census.attempts), census.mismatches()) == (2, 2, [])


@pytest.mark.postgres
def test_a_completed_run_carries_no_limit_reason(runtime_db: RuntimeDb) -> None:
    """A run that finishes within its limits carries no limit: status `completed`, no `limit_reason` (on the run's
    row and on its result), its answer as the output, and a usage of what it settled (one request, 80 micro-units) with
    nothing held."""
    
    rig = Rig(runtime_db, [Turn(text="all done")])
    outcome = rig.execute("say it")

    run_id = outcome.lease.run_id
    assert outcome.error is None
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["limit_reason"], run["result"]) == ("completed", None, "all done")
    result = rig.result(run_id)
    assert (result.status, result.limit_reason, result.output) == (RunStatus.COMPLETED, None, "all done")
    expected = UsageSummary(settled=usd(COMPLETED_COST), held=usd(0))
    assert result.usage == expected
    assert inspected_usage(runtime_db, rig, run_id) == expected
    census = census_of(rig, run_id)
    assert (len(census.http_requests), len(census.attempts), census.mismatches()) == (1, 1, [])
