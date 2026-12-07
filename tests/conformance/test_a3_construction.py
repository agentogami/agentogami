"""A3 construction (design §13.2 L1366; proves I1; 02.01b reference acceptance).

Only the factory builds runs; the kernel capability is outermost; client import rules hold.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentogami.testing.red_board import reference_kernel
from agentogami.testing.conformance.assistant import check_construction

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema


def test_a3_construction(pg_schema: PgSchema) -> None:
    # A hand-built Agent handed to the runtime; a client capability that asks to go first; a client
    # module importing pydantic_ai.models or patching agentogami.* (compose-context §6).
    check_construction(reference_kernel(pg_schema, client_capability_first=True))
