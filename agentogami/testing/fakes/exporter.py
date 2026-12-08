"""The fault exporter: an `Exporter` that can be told to fail (work item 02.23; state-events.md section 6, the A4
row "an exporter that raises and one that hangs"; design section 13.2 A4).

`FaultExporter(*script)` answers its calls by a script of modes, one per call, in order. The LAST mode repeats, so
`FaultExporter("raise")` is down until `recover()`, and `FaultExporter("raise", "hang")` raises once and then hangs
on every call after, until `recover()`. With no script it delivers every batch.

- `ok`: the batch is delivered (recorded in `received`);
- `raise`: raises `ExporterDown`; nothing is delivered;
- `hang`: never answers; only the caller's timeout (the relay's `asyncio.wait_for`) or a cancel ends the call, and
  nothing is delivered.

It records every call in `attempts` (the mode it answered with and the batch it was given), and only a delivered
batch in `received`, so a test counts what an exporter really got: the ground truth of "at least once, in seq
order", never the relay's own counters. It holds no loop-bound object (a `hang` makes its own future inside the
call), so one instance can live across the several loops a test makes.

02.01's `reference_kernel(exporter=("raise", "hang"))` and `recover_exporter()` build on it (state-events.md A4).
This is a test double, not a kernel contract: the contract is `agentogami.contracts.Exporter`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Literal

from agentogami.contracts import Event

__all__ = ["ExporterDown", "ExporterMode", "FaultExporter"]

ExporterMode = Literal["ok", "raise", "hang"]
"""What one `export` call does."""

_MODES: tuple[ExporterMode, ...] = ("ok", "raise", "hang")


class ExporterDown(ConnectionError):
    """The exporter's destination is down: this call delivered nothing (the relay logs it and backs off)."""


class FaultExporter:
    """A scripted `Exporter` that records what it was given and what it delivered."""

    def __init__(self, *script: ExporterMode) -> None:
        for mode in script:
            if mode not in _MODES:
                raise ValueError(f"unknown exporter mode {mode!r}; the modes are {', '.join(_MODES)}")
        self._script: list[ExporterMode] = list(script)
        self._hanging = 0
        self.attempts: list[tuple[ExporterMode, tuple[Event, ...]]] = []
        """Every call, in order: the mode it answered with and the batch it was given (delivered or not)."""
        self.received: list[tuple[Event, ...]] = []
        """The batches that were delivered (mode `ok`), in order."""

    @property
    def delivered(self) -> list[Event]:
        """Every event of every delivered batch, flat, in delivery order (a re-sent event appears again)."""
        return [event for batch in self.received for event in batch]

    def delivered_for(self, run_id: str) -> list[Event]:
        """The delivered events of one run, in delivery order."""
        return [event for event in self.delivered if event.run_id == run_id]

    @property
    def hanging(self) -> bool:
        """True while at least one call is waiting in `hang` (a timeout or a cancel ends it)."""
        return self._hanging > 0

    def recover(self) -> None:
        """The destination is back: every later call delivers."""
        self._script = []

    def _next_mode(self) -> ExporterMode:
        if not self._script:
            return "ok"
        return self._script.pop(0) if len(self._script) > 1 else self._script[0]

    async def export(self, batch: Sequence[Event]) -> None:
        mode = self._next_mode()
        events = tuple(batch)
        self.attempts.append((mode, events))
        if mode == "raise":
            raise ExporterDown("the fault exporter is down")
        if mode == "hang":
            self._hanging += 1
            try:
                await asyncio.get_running_loop().create_future()  # never resolved: only a cancel ends it
            finally:
                self._hanging -= 1
            return
        self.received.append(events)
