"""The structured-log exporter (work item 02.23; design section 7.8 L751-759, "Exporters (OTel, logs, webhooks) read
the outbox asynchronously"; state-events.md section 5 row 02.23). OTel and webhook exporters are out of scope
(state-events.md section 10).

`LogExporter(logger).export(batch)` writes one compact JSON line per event, in batch order: the `Event` envelope as
the relay read it from the outbox, `payload` included. The outbox holds the redacted payload only (`outbox.emit`
redacts before it queues, 02.20), so this exporter has no source for an unredacted one and does not look for one: the
line is the event it was given, nothing added and nothing re-read. There is no queue and no thread: the call writes the
lines and returns.

The `logger` decides where the lines go and whether `level` (INFO by default) passes: the host configures it, as for
any logger. It does not swallow its own errors. A failing sink raises out of `export`; the relay logs that, marks nothing and
sends the batch again (a line may then appear twice: delivery is at least once, `event_id` identifies a repeat).

Pattern from hermes-agent@0a374d167 agent/monitoring/emitter.py:MonitoringEmitter._dispatch (L91-97): a subscriber is
called with the batch; with changes: Hermes catches a failing subscriber and logs it at debug level (L94-97) so one
subscriber cannot hurt the rest, and has a queue and a dispatcher thread (L20-30). Here the relay owns failure
(retry and backoff), so the exporter raises, and there is neither queue nor thread.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from agentogami.contracts import Event

__all__ = ["LogExporter"]


class LogExporter:
    """An `Exporter` that writes each event of a batch to `logger` as one compact JSON line, at `level`."""

    def __init__(self, logger: logging.Logger, *, level: int = logging.INFO) -> None:
        if not isinstance(logger, logging.Logger):
            raise TypeError(f"logger is a logging.Logger, not {type(logger).__name__}")
        self._logger = logger
        self._level = level

    async def export(self, batch: Sequence[Event]) -> None:
        for event in batch:
            self._logger.log(self._level, "%s", event.model_dump_json())
