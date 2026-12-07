"""A6 L1 interruption (design §13.2 L1369; proves I6 for reads, §4.6). Green since 02.01, which runs A6
as written (spec 02 README; runtime-hosts §6).

Kill the worker mid-run; the scanner marks the run interrupted; resume completes it. Each response
is persisted, and its tool calls counted, before its tools run; the count survives the kill. No read
result reaches the provider before its audit event commits. The open seam: node-level iteration.

The checks live in `agentogami/testing/conformance/runs.py` (red-board step 4), so a client's CI runs
them on its own composition; these cases run them on the reference kernel.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from agentogami.testing.conformance.runs import (
    check_frontier_survives_kill,
    check_kill_and_resume,
    check_no_read_result_before_its_audit,
)
from agentogami.testing.red_board import reference_kernel

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema

# The two kill cases start a worker host in a subprocess and kill it: 11 s to 13 s each in the
# conformance run's --durations, so `slow` (3 s or more). The audit case runs in-process (1 s).


@pytest.mark.slow
def test_a6_kill_mid_run_interrupted_then_resumed(pg_schema: PgSchema) -> None:
    check_kill_and_resume(reference_kernel(pg_schema))


@pytest.mark.slow
def test_a6_frontier_and_count_before_tools_survive_kill(pg_schema: PgSchema) -> None:
    check_frontier_survives_kill(reference_kernel(pg_schema))


def test_a6_no_read_result_before_its_audit_commits(pg_schema: PgSchema) -> None:
    check_no_read_result_before_its_audit(reference_kernel(pg_schema))
