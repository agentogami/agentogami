"""B1 durable approval (design §13.3 L1388; proves I5). Red until 03.07 (spec 03 §6 T03.07).

Pause, kill the process, restart, approve: exactly one execution. The open seam (§13.1): approved
deferred calls re-enter dispatch.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from agentogami.testing.red_board import reference_kernel
from agentogami.testing.conformance.approvals import check_approval_survives_kill

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema

@pytest.mark.slow
def test_b1_pause_kill_restart_approve_executes_once(pg_schema: PgSchema) -> None:
    check_approval_survives_kill(reference_kernel(pg_schema, profile="act"))
