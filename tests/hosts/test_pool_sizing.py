"""H1-06 (review 2026-10-26): the process's connection pool is sized for the work the host puts on it.

The pool is shared by the API, the worker's claimed runs (each renews its lease and checkpoints through it), the scanner
and every tool call of every run. SQLAlchemy's default (5 connections, 10 more on demand) did not know any of that: it
was the same for a host that holds 8 runs and for one that holds 256, and a response of 40 parallel reads could take all
of it (the per-response cap, `MAX_PARALLEL_TOOL_CALLS`, is in `tests/kernel/dispatch/test_parallel_call_cap.py`).

`bootstrap` gives the process engine one connection for each run the worker may hold (`claim_limit`) plus one response's
widest batch, at most `MAX_POOL_SIZE`, and one batch's worth more on demand. No database is reached here; `test_bootstrap.py` checks that bootstrap
builds its engine with these sizes.
"""

from __future__ import annotations

import pytest
from sqlalchemy.pool import QueuePool

from agentogami.hosts.bootstrap import MAX_POOL_SIZE, pool_for
from agentogami.hosts.settings import CLAIM_LIMIT
from agentogami.kernel.dispatch.capability import MAX_PARALLEL_TOOL_CALLS
from agentogami.kernel.state import make_engine

URL = "postgresql+psycopg://agentogami:pw@127.0.0.1:1/agentogami_test"  # never connected to


def test_make_engine_takes_the_pool_size() -> None:
    engine = make_engine(URL, pool_size=7, max_overflow=3)
    pool = engine.sync_engine.pool
    assert isinstance(pool, QueuePool)
    assert (pool.size(), pool._max_overflow) == (7, 3)
    default = make_engine(URL).sync_engine.pool
    assert (default.size(), default._max_overflow) == (5, 10)  # SQLAlchemy's, when a caller says nothing


@pytest.mark.parametrize("claim_limit", [1, CLAIM_LIMIT, 32])
def test_the_pool_has_a_connection_per_claimed_run_and_one_batch_over(claim_limit: int) -> None:
    size, overflow = pool_for(claim_limit)
    assert size == claim_limit + MAX_PARALLEL_TOOL_CALLS
    assert overflow == MAX_PARALLEL_TOOL_CALLS
    assert pool_for(CLAIM_LIMIT) == (16, 8)  # the default host: 8 runs, 8 at a time


@pytest.mark.parametrize("claim_limit", [33, 64, 256])
def test_a_large_claim_limit_does_not_ask_postgres_for_more_connections_than_it_has(claim_limit: int) -> None:
    """The pool is capped (`MAX_POOL_SIZE`, 40): a claim limit of 256 would have been 264 connections plus the batch, above
    Postgres's default 100. Beyond the cap the claimed runs share connections (a checkout waits for one). The process's two
    engines at their maximum, plus the second engine's SQLAlchemy 5 and 10, stay under the default less its 3 reserved."""
    size, overflow = pool_for(claim_limit)
    assert (size, overflow) == (MAX_POOL_SIZE, MAX_PARALLEL_TOOL_CALLS) == (40, 8)
    second_engine = 5 + 10
    assert size + overflow + second_engine <= 100 - 3
