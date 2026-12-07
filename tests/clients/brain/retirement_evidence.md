# 02.02f owned retirement evidence

Assigned lane: lane-1, branch item/02.02f. Base fd0e3bbca3374dc2daaf912dd27bd4dc30dd251a.
Option b is accepted: clients/brain uses the existing authenticated ASGI kernel host.
No second brain engine, fallback JSONL memory, automatic conversion, UI restoration,
new host API extraction, model registry, secret resolution during checking or live calls.

This evidence accompanies a materially revised combined retirement/port patch.
The original removal-only patch was rejected by automatic approval review and was not applied:
“This removes a broad set of legacy-related and mixed regression tests across 16 files,
including admission, usage-ledger, restart, G7 replay, and research coverage, without
replacement proofs; that substantially weakens safeguards and exceeds the narrowly
scoped retirement authorization.”
The revised patch proposed preserving/porting the mixed controls below. It was also
rejected and NOT applied: "This materially deletes or weakens dozens of legacy,
admission, usage-ledger, restart, replay, and research tests across 24 files,
including the explicitly pending J2 subprocess regression, creating a broad
safeguard-removal blast radius that general development authorization does not
specifically cover." The held artifact is
C:/Users/armof/AppData/Local/Temp/b0202f/revised-retirement.patch.
It will not be split, replayed or indirectly executed. The following mapping
describes that held proposal, not changes already applied. A distinct safer
name-preserving proposal is in retirement_proposal.md. No whole-file or
whole-suite skips are authorized or introduced.

Current update: the safer proposal's18 original behavioral names are now ported
or retained and passing (name-preserving-ports-1.log10passed21.58s,
name-preserving-ports-2.log8passed21.80s). The original cards_pack fixture is
retained by the actual three-open ADR port; automatic old brain retry-thread
behavior is private implementation with no invented later-stage requirement.
Exact20 private/dead invariant mappings and58 passing unchanged controls are
in retirement_proposal.md (private-invariants-proof.log58passed16.64s).
The historical mapping below still records the held artifact; the safer proposal
governs the current ports. The exact fresh14file/648line disposition was subsequently manager reviewed, accepted by normal automatic review and applied once. Both rejected artifacts remain untouched.
All remaining mixed ports are now passing. The accepted fresh disposition is
recorded at the end of retirement_proposal.md with its exact artifact/hash, counts,
passing mixed test identities and paths. Neither rejected artifact was changed.

## Actual proof paths and logs

All Python uses the assigned absolute .venv/Scripts/python.exe, -B -m pytest -q
-p no:cacheprovider, PYTHONUTF8=1, AGENTOGAMI_REQUIRE_POSTGRES=1 and
AGENTOGAMI_TEST_DATABASE_URL pointing to the existing local test Postgres at 127.0.0.1:55432.
No installation/container change occurs. Actual interpreter: Python 3.11.9.
Temporary log directory: C:/Users/armof/AppData/Local/Temp/b0202f.

| Key | Concrete proof | Persisted result |
| --- | --- | --- |
| A | tests/clients/brain/test_asgi_brain.py::test_asgi_brain_reopens_canonical_notes_without_reading_or_creating_jsonl; ::test_documented_brain_host_main_loads_temporary_client_and_serves_a_real_run; ::test_brain_legacy_host_module_and_export_are_retired | settlement-proof.log: 1 passed; replacement-proof.log: 138 passed |
| B | same ASGI file ::test_asgi_brain_guessed_workspace_session_grants_no_other_subject_or_tenant_history; ::test_asgi_brain_busy_names_existing_run_and_cancel_uses_the_runtime | replacement-proof.log |
| C | tests/clients/brain/test_legacy_retirement.py: actual legacy HTTP routes, authentication/ownership first, admin route, poisoned JSONL/files/model tripwires, closed brain_smoke/user_test_personas/G7 entry points | replacement-proof.log |
| D | tests/clients/test_brain_client.py::test_brain_tools_read_only; ::test_static_and_turn_parts_join_to_the_p9_prompt; ::test_brain_research_read_finds_the_platform_store; ::test_brain_turn_context_reaches_layer_7; ::test_brain_research_rule_follows_the_active_pack; tests/clients/brain/test_records.py::test_p10_kernel_prompt_is_conversation_only_and_keeps_p9_default | retained final checks; existing p10 notes/research guard suite stays |
| E | tests/kernel/runtime/test_runtime_stop.py::test_completed_requires_nothing_pending; ::test_terminal_transition_calls_reject_pending; ::test_budget_trip_preserves_partial; ::test_end_waits_for_the_kernel_after_run; ::test_a_failed_end_leaves_the_run_running; ::test_state_unavailable_in_the_end_writes_nothing | replacement-proof.log |
| F | tests/kernel/budget/test_holds.py::test_unknown_usage_holds_bound; ::test_lease_expiry_never_releases_hold; ::test_stale_worker_settles_own_attempt_once; ::test_errored_response_keeps_hold_unless_verified_unbilled; test_time_fence.py::test_admit_refused_after_deadline; ::test_admit_refused_after_active_time; test_scopes.py::test_settle_of_a_three_key_reservation_settles_each_row_once; ::test_a_principal_row_is_never_reached_from_another_tenant; ::test_lock_order_no_deadlock | replacement-proof.log |
| G | tests/ring1/test_cassette_replay.py unchanged; tests/ring1/test_g7_r1_replay.py preserves frozen metadata and exact response fidelity; tests/test_g7_runner.py preserves actual metering, pricing, retries, reader, paired tool/result, topic-ID, historical recheck and judge controls | replacement-proof.log (generic cassette); final affected suite (mixed G7 ports) |
| H | tests/clients/brain/test_check_spec.py: actual main provider/model/output-cap plus same deployment; draft/CLI equality; sanitized missing main/provider/model; parse-only invalid JSON/shape before host; no writes/build/secret resolution | replacement-proof.log: full 29 tests included |
| OR2 | tests/test_fr_or2_restart_keeps_checks.py: all five original named scenarios ported to actual governed SDK canonical serialization; actual research READ and design/ADR replay guards; orphan SDK call fails closed before a model request | replacement-proof.log |
| J2 replacement | tests/clients/brain/test_journeys_stage2.py::test_j2_kill_mid_answer_resumes: distinct authorized 02.04 J2 subpart on the actual brain | j2-red.log; j2-and-a6-proof.log4passed; j2-final-1/2/3.log1passed each; plant-j2-skipped-kill.log1failed as intended; shared-harness-compatibility.log11passed/1existing strictxfail |

The full replacement-proof.log command ran the four brain/OR2 files and whole unchanged
runtime-stop, budget-holds, time-fence, scopes and generic ring1 cassette files: 138 passed
in 86.00s. settlement-proof.log separately records the strengthened two-turn ASGI test.
That test uses existing model_census and test_wiring.fetch helpers, verifies two nonempty
attempts per actual run, four unique wire/reservation IDs, exactly one settlement event
per ID, correct client/t1/u1, settled320/held0/model_requests2 per run and
principal settled640/held0/model_requests4 across the reopen. Distinct subject/tenant
history tests and busy/cancel tests use actual authenticated requests.
Additional final logs and mutation results are appended after verification.

## Explicit per-test retirement/replacement mapping

Pure prompt/version/rendering, compiler/design/research, generic restart/ID/cassette,
client execution, admission, usage, vault and tenancy assertions remain unless
a named retirement below addresses exclusively the removed private brain engine.

| Exact old test/helper | Fate and retained invariant | Actual proof / approved carry |
| --- | --- | --- |
| `tests/test_brain_p8.py::test_the_brain_host_at_p8_renders_from_the_tools_it_sends` | retire constructor-only rendering assertion | D |
| `tests/test_brain_p9.py::test_the_brain_host_defaults_to_p9_and_renders_from_the_tools_it_sends` | retire constructor-only defaults/rendering assertion | D |
| `tests/test_honesty_p7.py::test_the_brain_host_wires_p7_into_the_tools` | retire constructor-only tool wiring assertion | D |
| `tests/test_pass4_fixes.py::TestRunOutcomeOnTheWire.test_the_brain_result_carries_the_same_facts` | retire old BrainHost outcome wire or prompt selector; retain client commit/outcome and pure prompts | A, D, E |
| `tests/test_pass4_fixes.py::TestPromptP6.test_the_brain_host_selects_and_reports_the_prompt_version` | retire old BrainHost outcome wire or prompt selector; retain client commit/outcome and pure prompts | A, D, E |
| `tests/test_ext_brain_versions.py::test_brainhost_defaults_to_v0` | retire obsolete constructor/env selectors; retain pure version packs and tool contracts | D |
| `tests/test_ext_brain_versions.py::test_brainhost_env_override_and_unknown_rejected` | retire obsolete constructor/env selectors; retain pure version packs and tool contracts | D |
| `tests/test_ext_research.py::TestBrainWiring.test_host_detects_the_active_pack_and_adds_rule_and_tools` | retire BrainHost research auto-detection; actual client READ store and rule remain tested | D |
| `tests/test_fr_restart.py::test_the_designer_remembers_the_conversation_after_a_restart` | retire private-engine conversation/pending-tool mechanics; canonical ASGI and governed SDK replay cover applicable invariants | A, OR2 |
| `tests/test_fr_restart.py::test_a_design_call_left_pending_reads_as_interrupted` | retire private-engine conversation/pending-tool mechanics; canonical ASGI and governed SDK replay cover applicable invariants | A, OR2 |
| `tests/test_fr_run_wait.py::_brain` | retire private event-loop waits/cache semantics; actual running ASGI busy/cancel and kernel timing/end rules cover invariants | B, E, F |
| `tests/test_fr_run_wait.py::test_the_brain_waits_above_its_wall_clock` | retire private event-loop waits/cache semantics; actual running ASGI busy/cancel and kernel timing/end rules cover invariants | B, E, F |
| `tests/test_fr_run_wait.py::test_an_overdue_brain_turn_is_stopped` | retire private event-loop waits/cache semantics; actual running ASGI busy/cancel and kernel timing/end rules cover invariants | B, E, F |
| `tests/test_fr_run_wait.py::test_a_brain_turn_still_stopping_keeps_its_lane` | retire private event-loop waits/cache semantics; actual running ASGI busy/cancel and kernel timing/end rules cover invariants | B, E, F |
| `tests/test_fr_run_wait.py::test_brain_busy_is_409_and_cancel_stops_the_turn` | retire private event-loop waits/cache semantics; actual running ASGI busy/cancel and kernel timing/end rules cover invariants | B, E, F |
| `tests/test_fr_run_wait.py::test_a_local_brain_turn_is_recorded` | retire private event-loop waits/cache semantics; actual running ASGI busy/cancel and kernel timing/end rules cover invariants | B, E, F |
| `tests/test_fr_run_wait.py::test_the_g7_runner_waits_longer_than_the_brain` | retire private event-loop waits/cache semantics; actual running ASGI busy/cancel and kernel timing/end rules cover invariants | B, E, F |
| `tests/test_fr_unknown_prices.py::test_the_brain_run_summary_says_estimate` | retire legacy brain cost-estimate wire; keep provider/client/account pricing tests and actual kernel pricing validation | H, F |
| `tests/test_p3_admission.py::test_brain_timeout_holds_admission_until_usage_settles` | retire BrainHost-specific callback/thread hooks; kernel transactional admission/hold/settle governs the active path | E, F |
| `tests/test_p3_admission.py::test_admitted_brain_requires_begin_and_abort_before_side_effects` | retire BrainHost-specific callback/thread hooks; kernel transactional admission/hold/settle governs the active path | E, F |
| `tests/test_p3_admission.py::test_brain_callback_retry_retains_admission_lease` | retire BrainHost-specific callback/thread hooks; kernel transactional admission/hold/settle governs the active path | E, F |
| `tests/test_p3_admission.py::test_brain_verify_nested_client_run_does_not_deadlock_at_cap_one` | retire legacy nested Verify WRITE engine protocol; stage 2 READ-only; actual Build/Verify integration carries to 05.16/05.22 | D, carry05 |
| `tests/test_p3_usage_ledger.py::test_brain_begin_ack_loss_aborts_only_unscheduled_intent` | retire BrainHost-specific callback/cache/thread protocol; kernel reservations and settlement replace the active protocol | E, F |
| `tests/test_p3_usage_ledger.py::test_brain_usage_callback_recovers_without_a_second_turn` | retire BrainHost-specific callback/cache/thread protocol; kernel reservations and settlement replace the active protocol | E, F |
| `tests/test_p3_usage_ledger.py::test_brain_settlement_handoff_failure_releases_lane` | retire BrainHost-specific callback/cache/thread protocol; kernel reservations and settlement replace the active protocol | E, F |
| `tests/test_p3_usage_ledger.py::test_brain_ack_lost_retry_is_idempotent` | retire BrainHost-specific callback/cache/thread protocol; kernel reservations and settlement replace the active protocol | E, F |
| `tests/test_p3_usage_ledger.py::test_brain_setup_failure_releases_lane_before_provider_work` | retire BrainHost-specific callback/cache/thread protocol; kernel reservations and settlement replace the active protocol | E, F |
| `tests/test_p3_usage_ledger.py::test_brain_cold_ensure_builds_one_resident_instance` | retire BrainHost-specific callback/cache/thread protocol; kernel reservations and settlement replace the active protocol | E, F |
| `tests/test_p3_usage_ledger.py::test_timed_out_brain_stays_busy_and_eventually_persists_usage` | retire BrainHost-specific callback/cache/thread protocol; kernel reservations and settlement replace the active protocol | E, F |
| `tests/test_p3_usage_ledger.py::test_timed_out_brain_retries_failed_settlement` | retire BrainHost-specific callback/cache/thread protocol; kernel reservations and settlement replace the active protocol | E, F |
| `tests/test_p3_usage_ledger.py::test_brain_host_records_each_completed_turn` | port completed-turn accounting to actual two-turn ASGI census: every wire request has one scoped reservation/settlement and no double charge | A (4 requests/4 attempts/4 settlements; two distinct run totals and principal total) |
| `tests/test_p3_phase5_judge.py::test_brain_eval_runner_is_rebound_to_the_same_judge_path` | retire old BrainHost eval-runner rebinding; stage 2 exposes READ only; Verify/Build wiring is 05.16/05.22 carry | D, carry05 |
| `tests/test_g7_fixes.py::test_brain_smoke_prints_the_interview_total` | retire old brain_smoke result printing; script now refuses before env/model/files | C |
| `tests/test_fr_or3_ids_after_restart.py::TestAProcessRestart.test_the_designer_keeps_every_earlier_message` | retire legacy JSONL brain restart mechanics; keep generic ID counter/transcript reservation tests | A, OR2 |
| `tests/test_fr_or3_ids_after_restart.py::cards_pack` | retire legacy JSONL brain restart mechanics; keep generic ID counter/transcript reservation tests | A, OR2 |
| `tests/test_fr_or3_ids_after_restart.py::_replies` | retire legacy JSONL brain restart mechanics; keep generic ID counter/transcript reservation tests | A, OR2 |
| `tests/test_fr_or3_ids_after_restart.py::test_two_restarts_keep_the_adr_and_the_same_check_answer` | retire legacy JSONL brain restart mechanics; keep generic ID counter/transcript reservation tests | A, OR2 |
| `tests/test_fr_or3_ids_after_restart.py::test_a_real_process_restart_keeps_the_earlier_messages` | original held deletion is superseded by a proposed name-preserving kernel port; actual J2 is now proven, no deletion authorized | J2 replacement (distinct 02.04 subpart); retain original test name in safer proposal |
| `tests/test_g7_runner.py::test_offline_r1_passes_every_runner_check_and_records_everything` | retire old BrainHost case/replay execution; keep all pure meter, paired records, IDs, synthetic checks, reader/scoring/recheck controls | G, carry05 |
| `tests/test_g7_runner.py::test_a_brain_call_at_the_reply_cap_is_reported` | retire old BrainHost case/replay execution; keep all pure meter, paired records, IDs, synthetic checks, reader/scoring/recheck controls | G, carry05 |
| `tests/test_g7_runner.py::test_the_brain_reply_cap_is_the_engine_default_until_a_stop` | retire old BrainHost case/replay execution; keep all pure meter, paired records, IDs, synthetic checks, reader/scoring/recheck controls | G, carry05 |
| `tests/test_g7_runner.py::test_the_raised_cap_is_what_the_brain_sends` | retire old BrainHost case/replay execution; keep all pure meter, paired records, IDs, synthetic checks, reader/scoring/recheck controls | G, carry05 |
| `tests/test_g7_runner.py::test_a_case_cap_stops_the_case_mid_way_and_leaves_it_ungraded` | retire old BrainHost case/replay execution; keep all pure meter, paired records, IDs, synthetic checks, reader/scoring/recheck controls | G, carry05 |
| `tests/test_g7_runner.py::test_the_run_cap_stops_the_run_and_later_cases_never_start` | retire old BrainHost case/replay execution; keep all pure meter, paired records, IDs, synthetic checks, reader/scoring/recheck controls | G, carry05 |
| `tests/test_g7_runner.py::test_a_case_already_run_is_refused_without_a_call` | retire old BrainHost case/replay execution; keep all pure meter, paired records, IDs, synthetic checks, reader/scoring/recheck controls | G, carry05 |
| `tests/test_g7_runner.py::test_research_that_is_not_the_expected_snapshot_is_refused_before_any_call` | retire old BrainHost case/replay execution; keep all pure meter, paired records, IDs, synthetic checks, reader/scoring/recheck controls | G, carry05 |
| `tests/test_g7_runner.py::test_the_recording_replays_with_the_real_research` | retire old BrainHost case/replay execution; keep all pure meter, paired records, IDs, synthetic checks, reader/scoring/recheck controls | G, carry05 |
| `tests/test_g7_runner.py::test_the_recording_replays_without_the_pack` | retire old BrainHost case/replay execution; keep all pure meter, paired records, IDs, synthetic checks, reader/scoring/recheck controls | G, carry05 |
| `tests/test_g7_runner.py::test_a_replay_of_a_changed_turn_misses` | retire old BrainHost case/replay execution; keep all pure meter, paired records, IDs, synthetic checks, reader/scoring/recheck controls | G, carry05 |
| `tests/test_g7_runner.py::test_a_replay_under_another_engine_commit_misses` | retire old BrainHost case/replay execution; keep all pure meter, paired records, IDs, synthetic checks, reader/scoring/recheck controls | G, carry05 |
| `tests/test_g7_runner.py::test_the_replay_restores_the_engine_and_the_research_tools` | retire old BrainHost case/replay execution; keep all pure meter, paired records, IDs, synthetic checks, reader/scoring/recheck controls | G, carry05 |
| `tests/ring1/test_g7_r1_replay.py::test_r1_replays_offline_from_its_recording` | retire replay through removed private brain; preserve frozen recording metadata/response fidelity and generic cassette semantics | G, carry05 |
| `tests/ring1/test_g7_r1_replay.py::test_a_changed_turn_misses` | retire replay through removed private brain; preserve frozen recording metadata/response fidelity and generic cassette semantics | G, carry05 |
| `tests/ring1/test_g7_r1_replay.py::test_r1_replays_against_the_real_b14_research` | retire replay through removed private brain; preserve frozen recording metadata/response fidelity and generic cassette semantics | G, carry05 |

## Mixed suites: exact protected ports

| File and exact cases | Port / preserved assertions |
| --- | --- |
| tests/test_p3_admission.py::test_brain_client_and_other_tenant_share_correct_run_buckets | keep atomic queued/admitted run buckets and other-tenant progress using a real confirmed workspace client plus standalone client; brain410 consumes no queue/lane |
| same ::test_daily_quota_covers_workspace_brain_and_standalone_routes | preserve before-provider429 for workspace client, standalone and eval and zero pending usage; separate brain410 consumes no daily refusal/usage |
| same ::test_sse_cap_refuses_before_headers_and_revocation_releases | keep workspace/global SSE429 before headers, account revocation releases both leases and guessed client ID404; bind stream to actual confirmed workspace client |
| tests/test_p3_usage_ledger.py::test_server_records_brain_and_client_without_rebuild_double_charge | brain410 produces no usage; preserve actual client run, rebuild/rollback unchanged totals, latest-run telemetry bytes and account route controls |
| same ::test_account_usage_includes_standalone_and_excludes_other_tenants | retain workspace/standalone accounting, pending0, account/tenant exclusion and identical cross-tenant/missing404; brain410 has no charge |
| same ::test_brain_host_records_each_completed_turn | active-path equivalent lives in A, including four matched requests/reservations/settlements and exact scoped totals; not a zero-row or only-history assertion |
| tests/test_admin_safe_transcript.py::test_admin_brain_transcript_withholds_before_http; ::test_admin_malformed_durable_brain_transcript_fails_closed; ::test_admin_transcript_get_is_stable_and_has_no_mutation; ::test_admin_brain_nonresident_read_does_not_create_brain | poisoned private brain file remains unchanged and moved410 carries no content; retain actual client transcript redaction, malformed-client fail closed, operator auth/unknown-route404, exact binding and stable mtimes |
| tests/test_ext_brain.py::TestBrainV0.test_full_v0_flow | interview410; explicit proposal fixture preserves real confirmation hash, compiled gates, built agent and actual client run; old canvas interview events carry05 |
| same ::test_interview_transcript_persists_and_serves | moved410/noJSONL; actual canonical recording A; every pure tool/store authority/compiler/refusal assertion in file stays |
| tests/test_fr_e2e_script.py::test_the_e2e_interview_ends_with_a_proposal_to_confirm; ::test_the_e2e_proposal_can_be_confirmed_and_built | moved410/noJSONL/no proposal; explicit product proposal fixture retains actual confirm/build endpoint |
| tests/test_vault_canary.py::test_v1_canary_audit_full_surface | brain410, explicit proposal fixture; all real store/resolve/reject401/confirm/client/eval/SSE wire/DB/audit/file canary controls remain; other vault tests unchanged |
| tests/test_fr_or1_cancel_in_budget_stop.py::test_a_cancel_in_the_wrap_up_is_recorded_and_leaves_nothing_pending | retain client parameter and exact paid partial0.9375/pending0; only removed engine brain parameter retires; ASGI cancel B plus kernel stop/holds E/F covers active brain |
| tests/test_fr_cap1_brain_reply_cap.py::test_the_platform_designer_gets_the_raised_cap | actual ClientFiles main8192; legacy client default4096 stays; A checks configured8192 reaches all four actual wire requests |
| tests/test_pass4_fixes.py::TestAnthropic.test_the_offline_demo_says_why_the_pick_cannot_run | preserve unknown/stale model refusal and fake-key nonexposure through existing ModelAdmin; no removed platform helper/fallback |
| tests/test_g7_runner.py::test_without_live_the_plan_is_printed_and_no_call_is_made | offline frozen plan cannot call model; no claim --live can execute old brain |
| same ::test_no_key_no_call; ::test_the_key_reaches_the_sdk_client_and_no_output | actual retained reader path preserves absent-key refusal, key reaches fake SDK and no key in output/files |
| same remaining reader/recheck/score tests, ::test_recorded_tool_results_pair_each_call_with_its_result; ::test_g7_p8_the_recording_keeps_the_pack_s_topic_ids | explicit SYNTHETIC historical run fixture replaces interview execution setup; actual product reader/recheck/score/meter and original assertions run; no claimed current brain trajectory |
| tests/test_fr_or3_ids_after_restart.py::TestTheCount (four tests); ::TestAProcessRestart.test_loading_a_transcript_reserves_its_message_and_part_ids | untouched generic IDs, concurrent uniqueness and transcript ID reservation |

## Complete product consumer / export / script / later-stage fate

| Consumer | Fate |
| --- | --- |
| agentogami/ext/brain/host.py | delete BrainHost/build/agent.run/private-loop/cache/callback turn path |
| agentogami/ext/brain/__init__.py | remove BrainHost export/import; pure packs/prompts/tools remain through05.48/05.49 |
| agentogami/ext/server.py brain GET/messages/cancel/transcript and admin transcript | existing authentication/workspace projection first, then410 with brain:workspace session and existing kernel run endpoint; no instantiation/JSONL/workspace write |
| same unrelated AgentHost/workspace/client/usage/eval/vault/SSE routes | preserve; inert brains keyword remains a narrow constructor compatibility seam, never used |
| clients/brain + agentogami/hosts existing loader/start/status/stream/cancel/main | active destination; actual temporary-client module invocation test A; READ-only p10 history/notes/research guards unchanged |
| agentogami/ext/brain/draft_check.py | M-5: load ClientFiles once/check, actual main model/output cap and deployment; missing/unresolved config sanitized; parse-only errors before loading; no registry/build/secrets |
| scripts/serve_platform.py; tests_e2e/serve_offline.py | retain client/workspace/vault/eval/admin services; remove brain construction; announce moved host truthfully |
| scripts/brain_smoke.py; scripts/user_test_personas.py | entry refuses before env/model/files; independent persona/scoring helpers retained |
| scripts/g7_run.py spin_platform/run_case/replay_case/execute brain cases/main live brain cases | refuse before provider/files; frozen offline planning and existing reader/recheck/scoring/meter/cassette helpers retained |
| tests/clients/brain/test_records.py legacy constructor rejection | explicit BrainHost export absence; keep PROMPT_VERSIONS/default/p9 byte compatibility and kernel-onlyp10 safeguards |
| tests_e2e/test_ring2_api.py | 05.22 moved it to the one host on `/api` (11 tests). The interview, proposal, confirm/build and stale-confirmation flows are carried by the native browser journeys `tests_e2e/test_native_studio_browser.py` and `test_native_studio_approval_browser.py` (plus `test_native_designer_browser.py`, `test_native_reconnect_browser.py`, `test_native_fresh_mode_browser.py`); the retired `/v1` brain-model dropdown and 410 stub tests are not carried (see the 05.22 review) |
| ui/e2e/studio.spec.ts | 05.22 ported its 5 designer-open specs to the one host (default `playwright.config.ts`); Build/Start/Stop/queue restoration is carried by `native-studio.spec.ts`, `native-studio-host.spec.ts`, `native-studio-approval.spec.ts` and `designer-native.spec.ts` (run by `test_native_studio_browser.py`, `test_native_studio_approval_browser.py`, `test_native_designer_browser.py`); the two F7 stop-state tests are retired with `/v1` |
| ui/e2e/operate.spec.ts | deleted by 05.22 (Operate tabs redirect to the Agent page); carried by `agent-page-native.spec.ts`, `operator-area-native.spec.ts`, `credential-*.spec.ts`, `feedback-staff.spec.ts` and `quality-tab.spec.ts` (`test_native_agent_page_browser.py`, `test_operator_area_browser.py`, `test_credential_helper_browser.py`); the proposed-case approve screen has no twin (removed by the quality loop, to ) |
| ui/e2e/admin.spec.ts | interview setup and brain transcript viewer are carried by the native browser journeys `test_native_studio_browser.py` and `test_native_studio_approval_browser.py` (05.16/05.22 done) |
| scripts/score_smoke.py old live hint; comments in legacy brain/kernel tools, test_buildspec_compile/test_brain_client/tests_e2e/conftest | no actual BrainHost execution; retain independent functionality, correct only touched misleading script comments |
| broad agentogami.api extraction / brain tool relocation | explicit05.48/05.49 carry; not begun here |
| exact real brain subprocess test | actual J2 replacement proven as a distinct02.04 subpart; original-name port applied and passing in name-preserving-ports-2.log |

## Benchmark provenance / precautions

Read-only Hermes FIRST: hermes-agent@0a374d167424cdc730ce9761368b62255b551e58,
gateway/session_transcript.py:SessionTranscriptMixin.load_transcript539-560.
Reuse the existing kernel's durable ordered messages and fail-closed read behavior;
do not copy Hermes's file/empty-memory fallback. ASGI poison, corruption, unavailable
database and kernel reopen tests assert those precautions.
reference@bc909070aa959375b356a85c6294c65e767029ee:
backend/app/api/v1/chat.py:_assert_conversation_owner384-390 and
repositories/message_repo.py:get_by_conversation18-25.
Reuse existing client/tenant/subject authentication and ownership-before-history.
Guessed subject/tenant sessions, run visibility and busy-ID nonexposure tests assert it.
No new runtime algorithm was copied; existing kernel seams are reused. No clone
was run, built, installed or modified; no other repository/web/live provider used.
