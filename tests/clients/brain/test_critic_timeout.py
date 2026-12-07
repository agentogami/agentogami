"""P52: `ask_critic` runs one critic model run through a worker, and the 30 s ToolSpec
default cancelled it every time. Its composed bound must be 300 s.

Compose gathers the brain module's `ToolBinding`s (`agentogami/kernel/compose/tools.py:collect_bindings`) and registers each `spec`
unchanged (`agentogami/kernel/compose/composer.py`, the module-binding loop). Dispatch then admits the call with
`min(spec.timeout_s, time_left)` (`agentogami/kernel/dispatch/capability.py`), so the registry's spec is the bound that counts.
"""
from agentogami.kernel.compose.tools import collect_bindings
from agentogami.kernel.dispatch.registry import ToolRegistry
from brain.kernel import MODULE

CRITIC_BOUND_S = 300.0


def test_the_composed_ask_critic_bound_is_300_seconds_not_the_30_second_default():
    [binding] = [found for found in collect_bindings((MODULE,)) if found.spec.name == "ask_critic"]
    registry = ToolRegistry()
    registry.register(binding.spec, binding.fn)
    assert registry.resolve("ask_critic").timeout_s == CRITIC_BOUND_S
