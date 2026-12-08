"""03.09: the scoped non-READ floor beats allows and asks, without leaking selectors."""

import pytest

from agentogami.contracts import Allow, Deny, EffectClass, PolicySpec
from agentogami.kernel.policy import APPROVAL_NOT_ADMITTED
from test_evaluate import _call


@pytest.mark.parametrize("mode", ["emergency_stop", "read_only"])
@pytest.mark.parametrize("effect", list(EffectClass))
@pytest.mark.parametrize("selectors,matched", [
    ({}, True), ({"tenant_id": "acme"}, True), ({"tool": "tickets.search"}, True),
    ({"tenant_id": "acme", "tool": "tickets.search"}, True),
    ({"tenant_id": "other"}, False), ({"tool": "other.tool"}, False),
    ({"tenant_id": "other", "tool": "tickets.search"}, False),
])
def test_pause_controls_match_only_their_nonread_scope(mode, effect, selectors, matched):
    policy = PolicySpec(controls=({"mode": mode, **selectors},))
    decision = _call(policy=policy, tool={"effect": effect})
    if matched and effect is not EffectClass.READ:
        assert decision == Deny(reason="This call is paused by policy.")
    elif effect is EffectClass.UNKNOWN:
        assert decision == APPROVAL_NOT_ADMITTED
    else:
        assert decision == Allow()
