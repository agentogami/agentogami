"""Fixtures of the runtime tests (T02.30); the harness behind them is `runtime_harness.py`."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from runtime_harness import Ports, RuntimeDb, migrated_runtime_db

from agentogami.testing.db import PgSchema


@pytest.fixture(scope="module")
def runtime_db(pg_schema: PgSchema) -> Iterator[RuntimeDb]:
    """A schema of its own for this test module, migrated to head. Tests share it by using new ids."""
    yield from migrated_runtime_db(pg_schema)


@pytest.fixture
def ports() -> Ports:
    return Ports()
