"""Fixtures of the regression tests (gateway-budget.md section 6 "Regression tests"): each file pins one
lesson from a reference, on the harness of the folder whose rule it guards.

The gateway's regressions drive the gateway tests' harness (`tests/kernel/gateway/gateway_harness.py`),
imported from its folder: pytest puts a test folder on `sys.path` only while it collects that folder, so
this module puts the gateway folder there itself, as the gateway harness does for the budget folder.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

_GATEWAY_TESTS = str(Path(__file__).resolve().parents[1] / "kernel" / "gateway")
if _GATEWAY_TESTS not in sys.path:
    sys.path.insert(0, _GATEWAY_TESTS)

from gateway_harness import BudgetDb, migrated_budget_db  # noqa: E402

from agentogami.testing.db import PgSchema  # noqa: E402


@pytest.fixture(scope="module")
def regression_db(pg_schema: PgSchema) -> Iterator[BudgetDb]:
    """A schema of its own for this test module, migrated to head. Tests share it by using new runs."""
    yield from migrated_budget_db(pg_schema)
