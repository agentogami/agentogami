"""B5 commit before present (design §13.3 L1392; proves I6). Built by 03.19 (spec 03 §6 T03.19).

A formatting or offload failure after a write causes no re-execution.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentogami.testing.red_board import reference_kernel
from agentogami.testing.conformance.presentation import check_presentation_failure

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema

def test_b5_present_failure_never_reexecutes(pg_schema: PgSchema) -> None:
    for failure in ("formatter_raises", "artifact_store_down_at_spill", "omitted_result", "known_failure"):
        check_presentation_failure(reference_kernel(pg_schema, profile="act"), failure)
