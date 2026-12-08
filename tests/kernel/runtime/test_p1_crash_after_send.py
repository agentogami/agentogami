"""03.18 P1: physical send survives hard death; no invented interrupted result."""
import pytest
from agentogami.testing.conformance.crashes import check_crash_cell


@pytest.mark.slow
@pytest.mark.parametrize("effect", ["WRITE_UNSAFE", "WRITE_IDEMPOTENT"])
def test_p1_crash_after_send_never_sends_twice(pg_schema, tmp_path, effect):
    proof = check_crash_cell(pg_schema, tmp_path, "F3", effect)
    assert len(proof["effects"]) == 1
    assert len(proof["calls"]) == (1 if effect == "WRITE_UNSAFE" else 2)
