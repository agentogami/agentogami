"""I7: a resend's denial is distinct from the original write's unknown effect."""
import pytest

from agentogami.contracts import ToolOutcome
from agentogami.kernel.dispatch.followup import _resend_outcome


@pytest.mark.parametrize("original_absent", [False, True])
@pytest.mark.parametrize("resent_kind", ["success", "no_effect_failure", "uncertain"])
def test_resend_outcome_requires_verified_absence_to_discard_prior_uncertainty(original_absent, resent_kind):
    original = ToolOutcome.uncertain(model_result="Original acknowledgement unavailable")
    resent = getattr(ToolOutcome, resent_kind)(model_result="Resend result", receipt={"attempt": "resend"})
    result = _resend_outcome(original, resent, original_absent=original_absent)
    expected = original if resent_kind == "no_effect_failure" and not original_absent else resent
    assert result is expected
    assert original.kind.value == "uncertain" and original.model_result == "Original acknowledgement unavailable"
    assert resent.kind.value == resent_kind and resent.receipt == {"attempt": "resend"}
