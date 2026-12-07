"""B6 ceiling concurrency (design §13.3 L1393; proves I8 for ceiling mode). Deferred, not red.

Ceiling mode is not built in v1: the validator rejects it until a client needs a hard cap, and B6
is then its release test (design §13.3 L1384, row 33). The cases skip, so B6 never blocks the board
(spec 00 §4). On real Postgres, when ceiling ships: admissions never exceed the allowance, and a
duplicate settlement is harmless.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from agentogami.testing.red_board import B6_DEFERRED, reference_kernel

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema

DEFERRED = pytest.mark.skip(reason=B6_DEFERRED)


@DEFERRED
def test_b6_concurrent_admissions_never_exceed_the_allowance(pg_schema: PgSchema) -> None:
    kernel = reference_kernel(pg_schema, budget_mode="ceiling", allowance=10)

    admitted = kernel.admit_concurrently(cost=1, workers=50)

    assert sum(admitted) == 10
    assert kernel.reserved_total() <= 10


@DEFERRED
def test_b6_duplicate_settlement_is_harmless(pg_schema: PgSchema) -> None:
    kernel = reference_kernel(pg_schema, budget_mode="ceiling", allowance=10)
    attempt = kernel.admit(cost=3)

    kernel.settle(attempt, actual=2)
    kernel.settle(attempt, actual=2)

    assert kernel.settled_total() == 2
    assert kernel.reserved_total() == 0
