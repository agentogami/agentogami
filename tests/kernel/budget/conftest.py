"""Fixtures of the budget tests (T02.60); the harness behind them is `budget_harness.py`."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from budget_harness import BudgetDb, RecordingEmit, make_budget, migrated_budget_db

from agentogami.kernel.budget import Budget
from agentogami.testing.db import PgSchema


@pytest.fixture(scope="module")
def budget_db(pg_schema: PgSchema) -> Iterator[BudgetDb]:
    """A schema of its own for this test module, migrated to head. Tests share it by using new ids."""
    yield from migrated_budget_db(pg_schema)


@pytest.fixture
def recorder() -> RecordingEmit:
    return RecordingEmit()


@pytest.fixture
def budget(recorder: RecordingEmit) -> Budget:
    return make_budget(recorder)
