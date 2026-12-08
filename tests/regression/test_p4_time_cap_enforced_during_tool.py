"""P4 (spec 02 dispatch-policy §6, work items 02.74 and 02.33): the run's time cap holds while a tool runs, and
the run ends `limit_reached(active_time)` with its partial output.

With 2.0 s of active time left, the READ tool `slow.read`, which reads for 10 s, is cut within 6 s:
dispatch bounds a read by min(`ToolSpec.timeout_s`, the run's `time_left_s`). The cut read is a failed read,
the run goes on to its next model request, and budget's fence refuses that request's admission: the gateway
raises `LimitReached(active_time)`, the kernel stop (design §7.6), and runtime (02.33) ends the segment at that
step boundary: the run is `limit_reached(active_time)`, its partial output the text the model wrote with the
call, and no further request is sent.

The run is a real one: started, claimed and executed by runtime (`tests/kernel/runtime/execute_harness.Rig`),
with the agent compose assembles (02.90), whose `GovernedModel` and kernel capability share the real brake and
the unit-of-work factory, so the bound is the one compose wires. Runtime's and the brake's clock is the runtime
tests' `NOW` advanced by the wall clock, and the claimed run has used 598 s of its 600 s.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import p4_slow_read
import pytest

_RUNTIME_TESTS = str(Path(__file__).resolve().parents[1] / "kernel" / "runtime")  # the runtime harnesses' folder
if _RUNTIME_TESTS not in sys.path:
    sys.path.insert(0, _RUNTIME_TESTS)

from execute_harness import Call, Rig, Turn  # noqa: E402
from runtime_harness import NOW, Clock, RuntimeDb, migrated_runtime_db  # noqa: E402
from sqlalchemy import update  # noqa: E402

from agentogami.contracts import LimitReason, RunStatus  # noqa: E402
from agentogami.kernel.runtime import RunLease  # noqa: E402
from agentogami.kernel.state import tables  # noqa: E402
from agentogami.testing.db import PgSchema  # noqa: E402

LEFT_S = 2.0
# Well under the read's 10 s, so it still proves the cut, with room for a loaded machine: with 0.5 s left and a 2.0 s
# read, the cut margin (0.7, then 1.5 s) or the setup before the first admission failed under load with several
# agents running (the 02.98 and 02.56 merges, the 02.42a review).
CUT_WITHIN_S = 6.0
SAID = "Reading it now."


class WallClock(Clock):
    """`NOW` advanced by the wall clock since the clock was made: runtime's and the brake's clock, so the time
    the read takes is the run's active time."""

    def __init__(self) -> None:
        super().__init__()
        self._began = time.perf_counter()

    def __call__(self) -> datetime:
        return self.now + timedelta(seconds=time.perf_counter() - self._began)


@pytest.fixture(scope="module")
def p4_db(pg_schema: PgSchema) -> Iterator[RuntimeDb]:
    """A schema of its own for this module, migrated to head."""
    yield from migrated_runtime_db(pg_schema)


@pytest.mark.postgres
def test_p4_time_cap_enforced_during_tool(p4_db: RuntimeDb) -> None:
    p4_slow_read.CUT.clear()
    rig = Rig(
        p4_db,
        [
            Turn(text=SAID, calls=(Call("slow.read"),)),
            # Were the next request admitted (its fence reads the clock a moment after the cut, and the loop's
            # timer may fire a clock tick early), the model would call the tool again, and the read would find
            # no time left: dispatch then sets the stop with `active_time` (the deadline is a year away).
            Turn(calls=(Call("slow.read"),)),
            Turn(text="never asked"),
        ],
        allowed_tools=frozenset({"slow.read"}), tools=("p4_slow_read",), scopes=frozenset({"slow.read"}),
        deadline=NOW + timedelta(days=365), clock=WallClock(),
    )

    async def used_all_but_left(lease: RunLease) -> None:
        assert rig.probe.engine is not None
        runs = tables.runs
        async with rig.probe.engine.begin() as conn:
            await conn.execute(
                update(runs).where(runs.c.run_id == lease.run_id).values(
                    active_time_s=600 - LEFT_S, active_since=rig.clock(),
                )
            )

    outcome = rig.execute(before_execute=used_all_but_left)

    run_id = outcome.lease.run_id
    run = p4_db.run_row(run_id)
    assert (run["status"], run["limit_reason"], run["result"]) == ("limit_reached", "active_time", SAID)
    assert outcome.error is None
    result = rig.result(run_id)
    assert (result.status, result.limit_reason) == (RunStatus.LIMIT_REACHED, LimitReason.ACTIVE_TIME)
    assert result.partial == result.output == SAID
    assert p4_slow_read.CUT, "the 2.0 s read was never cut"
    first = p4_slow_read.CUT[0]
    assert first < CUT_WITHIN_S, f"the {p4_slow_read.READS_FOR_S} s read ran {first:.2f}s on a {LEFT_S} s cap"
    # Each request the model answered was admitted and settled; the refused one holds nothing.
    reservations = p4_db.rows("reservations", "run_id = :r", {"r": run_id})
    assert len(reservations) == len(rig.census.requests) >= 1
    assert all(row["purpose"] == "main" and row["status"] == "settled" for row in reservations)
