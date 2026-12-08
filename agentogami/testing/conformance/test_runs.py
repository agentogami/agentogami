"""02.05c: A1-A7/I13 on the selected client's actual host composition (design 13.2).

Reuse the repository's acceptance checks; each parameter gets a fresh kernel.
No later-stage red-board case is part of the shipped assistant gate.
"""

from __future__ import annotations

import pytest

from agentogami.testing.conformance import assistant, runs


SCENARIOS = (
    "A1-model-census", "A2-tool-census", "A3-construction",
    *(f"A4-limit-{reason}" for reason in (
        "budget", "model_requests", "tool_calls", "active_time", "deadline", "context", "denials", "no_progress")),
    "A4-cancel-model_stream", "A4-cancel-read", "A4-database-start", "A4-database-model", "A4-database-read",
    "A4-database-pre_frontier", "A4-database-interrupted_read",
    "A4-exporter", "A5-duplicate-start", "A5-changed-body", "A5-stale-holder",
    "A6-kill-resume", "A6-frontier", "A6-audit-before-result",
    "A7-tenant-isolation", "A7-scope", "A7-server-history", "I13-context-integrity",
)


# The scenarios that drive the CLIENT's own READ tool: for an agent with no client code they are NOT APPLICABLE
# (reported, never counted as passed; the plugin checks the claim). Every other scenario runs for every agent.
NEEDS_CLIENT_READ = frozenset({"A1-model-census", "A2-tool-census", "A4-exporter",
                               "A6-kill-resume", "A6-frontier", "A6-audit-before-result"})


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_client_assistant_acceptance(scenario, assistant_kernel, client_read_call):
    kernel, read_call = assistant_kernel, client_read_call
    if read_call is None and scenario in NEEDS_CLIENT_READ:
        pytest.skip("NOT APPLICABLE: this agent has no client code, so it has no READ tool of its own to drive")
    if scenario == "A1-model-census":
        assistant.check_model_census(kernel, read_call=read_call)
    elif scenario == "A2-tool-census":
        runs.check_tool_census(kernel, read_call=read_call)
    elif scenario == "A3-construction":
        assistant.check_construction(kernel)
    elif scenario.startswith("A4-limit-"):
        assistant.check_limit(kernel, scenario.removeprefix("A4-limit-"))
    elif scenario.startswith("A4-cancel-"):
        assistant.check_cancel(kernel, scenario.removeprefix("A4-cancel-"))
    elif scenario.startswith("A4-database-"):
        assistant.check_database_outage(kernel, scenario.removeprefix("A4-database-"))
    elif scenario == "A4-exporter":
        assistant.check_exporter(kernel, read_call=read_call)
    elif scenario == "A5-duplicate-start":
        assistant.check_duplicate_start(kernel)
    elif scenario == "A5-changed-body":
        assistant.check_changed_body(kernel)
    elif scenario == "A5-stale-holder":
        assistant.check_stale_holder(kernel)
    elif scenario in ("A6-kill-resume", "A6-frontier"):
        check = runs.check_kill_and_resume if scenario == "A6-kill-resume" else runs.check_frontier_survives_kill
        check(kernel, "read the reviewed record", script=[read_call], read_call=read_call)
        assert kernel.effects() == 1, "the selected READ body must complete exactly once after resume"
    elif scenario == "A6-audit-before-result":
        runs.check_no_read_result_before_its_audit(kernel, "read the reviewed record", script=[read_call])
        assert kernel.effects() == 1
    elif scenario == "A7-tenant-isolation":
        assistant.check_tenant_isolation(kernel)
    elif scenario == "A7-scope":
        assistant.check_scope_attack(kernel)
    elif scenario == "A7-server-history":
        assistant.check_server_owned_history(kernel)
    elif scenario == "I13-context-integrity":
        assistant.check_context_integrity(kernel)
    else:
        pytest.fail(f"no executable assistant scenario: {scenario}")
