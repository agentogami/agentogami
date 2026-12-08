"""B2 binding (03.10; design 7.4/13.3, I5), real host/runtime/Postgres.

Seven cases count actual durable destination effects. Revocation is exercised
before a decision and again after approval; resume races use two OS processes.
"""

import pytest

from agentogami.testing.conformance.approvals import check_approval_binding
from agentogami.testing.red_board import B2_BINDINGS, reference_kernel


@pytest.mark.parametrize("binding", B2_BINDINGS)
def test_b2_binding(pg_schema, binding):
    check_approval_binding(reference_kernel(pg_schema, profile="act"), binding)
