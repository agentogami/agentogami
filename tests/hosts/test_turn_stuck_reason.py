"""Issue #419: a turn the model got stuck on says the same reason live and after a reload.

The live event names the class (`UnexpectedModelBehavior`), which Studio reads as "stuck". A page opened after the run ended reads
the saved result's `failure_reason`, which must carry the same fixed code (`turn_stuck`), never the error's text."""
from agentogami.hosts.quality_evidence import AGENT_CAUSED
from agentogami.hosts.run_refusal import STUCK_CLASSES, shown_reason_of
from agentogami.kernel.events.registry import TURN_STUCK


def test_a_stuck_turn_keeps_its_reason_after_a_reload():
    assert shown_reason_of({"error": "UnexpectedModelBehavior", "generation": 1, "segment_id": "s"}) == TURN_STUCK == "turn_stuck"


def test_every_agent_caused_class_is_a_stuck_turn_and_a_service_class_is_not():
    assert STUCK_CLASSES == set(AGENT_CAUSED)
    for name in AGENT_CAUSED:
        assert shown_reason_of({"error": name}) == "turn_stuck", name
    assert shown_reason_of({"error": "APIConnectionError"}) is None


def test_a_fixed_reason_code_wins_and_nothing_is_shown_for_an_unknown_failure():
    assert shown_reason_of({"error": "UnexpectedModelBehavior", "reason": "provider_auth"}) == "provider_auth"
    assert shown_reason_of({"error": "ValueError", "reason": "provider_policy"}) is None
    assert shown_reason_of(None) is None
