"""Fault injection for kernel tests (spec 00 §4 `agentogami/testing/faults/`; row 00.8 as amended by
): the crash harness and the database outage. The crash harness's subprocess kill arrived with work item
02.12, its first user (the kill test); the `pg_outage` proxy (`PgOutage`) arrived with 02.14 (a TCP proxy
between a test's engine and Postgres that drops connections on command, also during COMMIT). The named crash
points F1-F6 (design §8.4) come with the items that use them.
"""

from agentogami.testing.faults.harness import (
    CHILD_DEADLINE,
    KILLED,
    kill_and_reap,
    kill_at_barrier,
    park,
    spawn_child,
    wait_for,
)
from agentogami.testing.faults.pg_outage import PgOutage

__all__ = [
    "CHILD_DEADLINE", "KILLED", "PgOutage", "kill_and_reap", "kill_at_barrier", "park", "spawn_child", "wait_for",
]
