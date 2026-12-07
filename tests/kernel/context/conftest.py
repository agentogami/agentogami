"""Fixtures of the context tests (T02.95); the harness behind them is `context_harness.py`."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from context_harness import EXAMPLE, BudgetDb, migrated_budget_db, tools_on_path

from agentogami.testing.db import PgSchema


@pytest.fixture(scope="module")
def context_db(pg_schema: PgSchema) -> Iterator[BudgetDb]:
    """A schema of its own for this test module, migrated to head. Tests share it by using new runs
    and their own spec content."""
    yield from migrated_budget_db(pg_schema)


@pytest.fixture
def example_tools() -> Iterator[None]:
    """The assist example's folder on `sys.path`, so its `tools` module imports, for one test."""
    with tools_on_path(EXAMPLE, "tools"):
        yield
