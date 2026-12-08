"""The reference kernel's order desk (work item 02.01): what `lookup_order` tells when it answers a read, and the file
that counts the reads' effects across processes.

`ReferenceDesk` is the `OrderDesk` the harness sets in `orders.ORDER_DESK` (in its own process, and in the worker it
kills). Its `lookup` is the connector boundary of the one READ tool:

1. in a worker the harness kills (`barrier` given), `park(barrier)`: the kill point of A6 (design section 13.2 L1369),
   after the frontier's commit and before the read's effect;
2. the effect, one JSON line appended to `effects` and flushed to disk (`fsync`) before the body answers, so a count
   read by another process after this one is killed is exact;
3. the tool census's `ran`, with the authorized action (02.70), when a census is given (the harness's process only).

`count_effects(path)` is the number of completed reads: the lines of the file (none when there is no file).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from agentogami.contracts import AuthorizedAction
from agentogami.testing.census import ToolCensus
from agentogami.testing.faults import park
from agentogami.testing.reference.client.orders import LOOKUP

__all__ = ["ReferenceDesk", "count_effects"]


class ReferenceDesk:
    """The desk `lookup_order` tells (module docstring)."""

    def __init__(self, effects: Path, *, barrier: Path | None = None, census: ToolCensus | None = None) -> None:
        self.effects = effects
        self.barrier = barrier
        self.census = census
        self.engine = None

    async def refund(self, action: AuthorizedAction) -> None:
        """Independent connection observes committed intent before the durable effect."""
        from sqlalchemy import select
        from agentogami.kernel.state import tables
        from agentogami.kernel.dispatch.guard import _LOAN

        assert self.engine is not None
        loan = _LOAN.get()
        assert loan is not None and loan.taker is not None and loan.passed_on
        assert loan.key[1] == action.prepared.call_key[1]
        async with self.engine.connect() as conn:
            op = (await conn.execute(select(tables.operations).where(
                tables.operations.c.op_id == action.prepared.op_id))).mappings().one()
            approval = (await conn.execute(select(tables.approvals).where(
                tables.approvals.c.approval_id == action.approval_id))).mappings().one()
            events = (await conn.execute(select(tables.outbox_events.c.type).where(
                tables.outbox_events.c.op_id == op["op_id"]))).scalars().all()
        assert op["status"] == "admitted" and approval["status"] == "consumed"
        assert events.count("operation.admitted") == events.count("operation.attempt") == 1
        _journal(self.effects, {"tool": "refund_order", "pid": os.getpid(),
            "op_id": op["op_id"], "run_id": op["run_id"], "both_guards": True,
            "admission_observed": True})

    def lookup(self, action: AuthorizedAction) -> None:
        if self.barrier is not None:
            park(self.barrier)  # blocks until the harness kills this process (faults.park)
        run_id, tool_call_id = action.prepared.call_key
        _journal(self.effects, {"pid": os.getpid(), "run_id": run_id, "tool_call_id": tool_call_id,
                               "tool": LOOKUP, "op_id": action.prepared.op_id})
        if self.census is not None:
            self.census.ran(LOOKUP, action)


# Ported from hermes-agent@0a374d167 tests/conformance/persistence/test_cell5_delivery_outbox_exactly_once.py:
# journal_send (L107-115: "accepted == durable in the journal BEFORE send returns"), with changes: the path and the
# entry are arguments (Hermes reads them from module globals).
def _journal(path: Path, entry: dict[str, object]) -> None:
    line = (json.dumps(entry) + "\n").encode()
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


# Ported from hermes-agent@0a374d167 tests/conformance/persistence/test_cell5_delivery_outbox_exactly_once.py:
# _Cell5.journal_entries (L330-335), with changes: it counts the entries.
def count_effects(path: Path) -> int:
    """The completed reads recorded in `path` (module docstring)."""
    if not path.exists():
        return 0
    return len([json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()])
