"""B7 migrations (design §13.3 L1394; proves §12.6; 03.27).

Approvals and operations written by release N resume on N+1.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentogami.testing.conformance.migrations import check_release_n_work_resumes_on_n_plus_1

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema

def test_b7_release_n_work_resumes_on_n_plus_1(pg_schema: PgSchema) -> None:
    # T03.27: load a release-N snapshot, apply HEAD's migrations plus a test-only expand migration,
    # then resume; an incompatible release refuses.
    check_release_n_work_resumes_on_n_plus_1(pg_schema)
