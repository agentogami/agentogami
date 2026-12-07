"""I13 context integrity (design §6 I13; spec 02 compose-context §6; 02.01b reference acceptance).

No request splits a tool call from its result; an unfittable request stops with
``limit_reached(context)``, partial output and no HTTP request; spilled excerpts keep their pairs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentogami.testing.red_board import reference_kernel
from agentogami.testing.conformance.assistant import check_context_integrity

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema


def test_i13_context_integrity(pg_schema: PgSchema) -> None:
    check_context_integrity(reference_kernel(pg_schema))
