"""A5 dedupe and fencing (design §13.2 L1368; proves I9, I10; 02.01b reference acceptance).

A duplicate start returns the same run. A stale worker cannot admit or transition.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentogami.testing.red_board import reference_kernel
from agentogami.testing.conformance.assistant import check_changed_body, check_duplicate_start, check_stale_holder

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema


def test_a5_duplicate_start_returns_same_run(pg_schema: PgSchema) -> None:
    check_duplicate_start(reference_kernel(pg_schema))


def test_a5_changed_body_same_key_is_conflict(pg_schema: PgSchema) -> None:
    check_changed_body(reference_kernel(pg_schema))


def test_a5_stale_worker_cannot_admit_or_transition(pg_schema: PgSchema) -> None:
    check_stale_holder(reference_kernel(pg_schema))
