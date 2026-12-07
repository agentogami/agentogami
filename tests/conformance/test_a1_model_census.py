"""A1 model census (design §13.2 L1364; proves I2; 02.01b reference acceptance).

Every provider request is admitted by the gateway and matches exactly one attempt record: the main
model, output-validation retries, gateway retries, fallbacks and streams. An abandoned stream holds
its bound. Equal totals do not count; the match is by attempt ID (§12.5 L1295).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentogami.testing.red_board import reference_kernel
from agentogami.testing.conformance.assistant import check_model_census

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema


def test_a1_model_census(pg_schema: PgSchema) -> None:
    # The census transport scripts a 529, a malformed output (the SDK's output retry), a fallback,
    # a stream cut after 2 deltas and a viewer disconnect (gateway-budget §6).
    check_model_census(reference_kernel(pg_schema))
