"""A4 limits and cancellation (design §13.2 L1367; proves I8 (brake), I12; 02.01b reference acceptance).

Each limit stops the run with its reason and partial output. Cancel stops new admissions and holds
in-flight usage. Database down blocks admission; exporter down changes nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from agentogami.contracts import PrincipalKind
from agentogami.testing.red_board import LIMIT_REASONS, reference_kernel
from agentogami.testing.conformance.assistant import check_limit, check_cancel, check_database_outage, check_exporter

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema

@pytest.mark.parametrize("reason", LIMIT_REASONS)
def test_limit_stops_with_reason_and_partial(
    pg_schema: PgSchema, reason: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Original six allowances plus the built denial and no-progress brakes (02.73 / ).
    kernel = reference_kernel(pg_schema)
    principal = kernel.principal
    if reason == "no_progress":
        original = kernel.run_transport

        def automatic(*args, **kwargs):
            # This acceptance proves the terminal automatic-run branch;
            # runtime/test_runtime_ask.py separately proves the human Ask branch.
            assert kernel.principal.kind is PrincipalKind.SERVICE
            return original(*args, **kwargs)

        monkeypatch.setattr(kernel, "run_transport", automatic)
    check_limit(kernel, reason)
    assert kernel.principal is principal


def test_cancel_holds_inflight_model_usage(pg_schema: PgSchema) -> None:
    check_cancel(reference_kernel(pg_schema), "model_stream")


def test_db_down_blocks_model_admission(pg_schema: PgSchema) -> None:
    check_database_outage(reference_kernel(pg_schema), "model")


def test_a4_cancel_stops_new_admissions(pg_schema: PgSchema) -> None:
    for during in ("model_stream", "read"):
        check_cancel(reference_kernel(pg_schema), during)


def test_a4_db_down_blocks_run_start_and_tool_calls(pg_schema: PgSchema) -> None:
    for at in ("start", "pre_frontier", "read", "interrupted_read"):
        check_database_outage(reference_kernel(pg_schema), at)


def test_a4_exporter_down_changes_nothing(pg_schema: PgSchema) -> None:
    check_exporter(reference_kernel(pg_schema))
