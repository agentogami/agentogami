"""Outside review of 9360127, finding 1 (2026-10-06): a cancel during the budget stop returns the INTERRUPTED partial and its usage is
recorded (card: stopping; budgets).

The legacy loop's two waits inside `except BudgetExceeded` (the wrap-up call, the stuck-loop question) and the `AgentHost` that
recorded their usage are deleted with the loop layer (05.73). What stays here is the brain case, a native ASGI run: a cancel keeps
the partial and the paid calls are accounted for and nothing is left pending. The loop-level cases retire with these twins:
`tests/kernel/budget/test_a4_limits.py::test_a4_cancel_holds_inflight_model_usage` (the wrap-up cancel and the recorded,
nothing-pending client case); the stuck-loop question no longer exists (no wrap-up call, no question to the user)."""
from __future__ import annotations

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401  (fixtures)


def test_a_cancel_in_the_wrap_up_is_recorded_and_leaves_nothing_pending(tmp_path, brain_api_db, brain_client):
    from clients.brain.test_asgi_brain import assert_cancel_keeps_partial_and_accounting
    assert_cancel_keeps_partial_and_accounting(brain_api_db, brain_client, tmp_path)
