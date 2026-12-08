"""Fixtures of the gateway tests (T02.50); the harness behind them is `gateway_harness.py`."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from gateway_harness import BudgetDb, migrated_budget_db

from agentogami.testing.db import PgSchema


@pytest.fixture(scope="module")
def gateway_db(pg_schema: PgSchema) -> Iterator[BudgetDb]:
    """A schema of its own for this test module, migrated to head. Tests share it by using new runs."""
    yield from migrated_budget_db(pg_schema)
