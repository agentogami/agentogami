"""B9 approved read (design §13.3 L1396; proves I5, I7), 03.21 / T03.21.

An approved read's operation ends ``succeeded`` or ``failed``. After a crash mid-read, the scanner
closes it as ``failed``, the run resumes, and a repeat needs a new approval.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from agentogami.testing.conformance.approved_reads import check_approved_read_recovery
from agentogami.testing.conformance._approved_reads_fixture import RESULT, ApprovedReadCase

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema

@pytest.mark.slow
def test_b9_approved_read_closes(pg_schema: PgSchema) -> None:
    proof = check_approved_read_recovery(ApprovedReadCase(pg_schema), successful_result=RESULT)
    print("B9 proof: " + json.dumps(proof, sort_keys=True))
