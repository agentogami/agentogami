"""N2 (live run int155d-uc22-sonnet, turn 5, call 26443): after one self-test (16 cases) and one critic call, eval_run on the
candidate was refused with "the testing budget on the build card has USD 5.55 left ... the designer's own fixing is over for this
build (budget used up). Tell the client the result so far; a new build card brings a new budget." The brain built v2 at once. The
refusal now says the numbers (what is left of which cap, what a self-test of these cases needs), what is used up, what is still
possible and what is not.

The arithmetic (USD at list): the card's cap was the USD 8.00 floor (no approved set exists when a first build's card is
made); the self-test spent about USD 2.25 and the critic USD 0.20, leaving USD 5.55; an eval_run with no limits of its own must
give every case run at least the cheapest case run measured (CASE_RUN_COST_LIGHT, USD 0.1778) for two runs of each case, so 16
cases need USD 5.69.
"""
from __future__ import annotations

import json

# -- the refusal -------------------------------------------------------------------------------------------------------------------------

def test_the_window_budget_refusal_says_what_is_used_up_the_numbers_and_what_is_and_is_not_possible():
    from agentogami.hosts import autopilot
    from agentogami.hosts.self_test_estimate import CASE_RUN_COST_LIGHT, RERUNS
    text = autopilot.short_window_text({"amount": 8_000_000, "currency": "USD"}, 5_550_000, 16)
    need = RERUNS * 16 * CASE_RUN_COST_LIGHT
    assert f"USD {need / 1_000_000:.2f}" == "USD 5.69"
    # kept: the words the Quality tab's own test pins
    assert "the testing budget on the build card has USD 5.55 left" in text and "budget used up" in text
    assert "of USD 8.00" in text and "16 cases" in text and "needs USD 5.69" in text, text
    assert "Nothing was started" in text
    for possible in ("tell the client the result so far", "new build card", "accept"):
        assert possible in text, (possible, text)
    assert "Not possible: another retest under this card" in text, text
    assert len(text) <= 900, len(text)
    json.dumps(text)


# -- meets (W1): the message names what the admission's own rule needs -------------------------------------------------------

def _measured_floor():
    """The live run's committed build: its first self-test of 16 cases settled USD 2.25 (`self_test_estimate.retest_floor`)."""
    from agentogami.hosts.self_test_estimate import retest_floor
    ref = {"name": "ws", "version": "v1"}
    report = {"incomplete": False, "pins": {"set_sha256": "s" * 64}, "usage": {"settled": {"currency": "USD", "amount": 2_250_000}},
              "cases": [{"id": str(n)} for n in range(16)], "completed_at": "2026-11-20T10:00:00Z"}
    return retest_floor([(ref, report)], ref, "s" * 64)


def test_the_window_text_names_the_retest_floor_the_admission_uses():
    """With the measured floor, a retest of the 16 cases needs 2 x 16 x the floor (USD 2.81 with the live numbers, not the fixed
    floor's USD 5.69), and the admission's rule (`shortfall` with that floor) refuses exactly when what is left is below it."""
    from agentogami.hosts import autopilot
    from agentogami.hosts.self_test_estimate import RERUNS, shortfall
    floor = _measured_floor()
    need = RERUNS * 16 * floor
    assert f"{need / 1_000_000:.2f}" == "2.81", need
    cap = {"amount": 8_000_000, "currency": "USD"}
    text = autopilot.short_window_text(cap, 2_500_000, 16, floor=floor)
    assert "needs USD 2.81" in text and "needs USD 5.69" not in text, text
    assert "budget used up" in text and len(text) <= 900, len(text)
    # the message and the rule agree: refused below the figure the message names, admitted at it (the live 5.55 left fits)
    assert shortfall(2_500_000, 16, "USD", floor=floor) is not None
    assert shortfall(need, 16, "USD", floor=floor) is None and shortfall(5_550_000, 16, "USD", floor=floor) is None
    # without a measured floor (any other self-test) the fixed one, as before
    assert "needs USD 5.69" in autopilot.short_window_text(cap, 5_550_000, 16)
