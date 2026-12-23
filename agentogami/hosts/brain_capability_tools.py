"""P95 (golden S3 run 2): what a capability gives the agent, said to the designer when it selects the capability.

The S3 brain read the shop connector as read-only and designed a helper that cannot change anything ("I haven't found a way to
give it a cancel action that waits for your approval"), though the connector carries `update_order_status`, a write that asks a
person's approval on every call. Nothing it could read said so: the catalog names a capability by id and status, the check
report lists only the tools of `tools.modules`, and a capability's own tools exist only once a trusted host binds a shop.

This reads the capability's real `ToolSpec`s (the `make_parts` the build uses, bound to no shop: no address, no key, nothing
sent) and turns them into the facts `propose_agent_ops` returns for a batch that adds the capability: each tool's name, effect
class and approval rule, whether the draft's profile admits it, and what is decided where. It adds no write path and no approval
rule, and it says only what the platform already does (design §12.2: the write's approval is the kernel's, the status it may set
is not). A capability with no reader here adds nothing to the result.

Host code: product code (`brain.designer_destination`) never imports it; the destination reaches it as the injected engine's
`capability_tools`, as it reaches `apply_ops`.
"""
from __future__ import annotations

from agentogami.contracts import AgentSpec, EffectClass
from agentogami.kernel.compose.profiles import load_profile

# The profile names the client reads on the build card (hosts/blueprint.py: assist is "Read and suggest").
_CLIENT_PROFILE = {'assist': 'Read and suggest', 'act': 'Act with approvals'}


def _woocommerce(config, *, customer_facing):
    """(ToolSpec, ...) of the shop connector for this config, exactly as the build makes them (`capabilities/woocommerce/adapter.py`),
    from a shop-less stand-in host (the test world binds the same parts to its own stand-in: hosts/test_world._WorldWoo)."""
    # The descriptor's own reader, the one compose's validate and the export read too
    from agentogami.capabilities.woocommerce.descriptor import descriptor
    return descriptor.declared_tools(config, customer_facing=customer_facing)


def _woocommerce_who(name):
    """When the platform offers the tool: the shop's customer-scoped tools only to a signed-in shop customer (the capability's own
    filter, `WooCustomerFilter`), and the order tools only on that customer's own orders (the adapter's ownership check)."""
    from agentogami.capabilities.woocommerce.adapter import CUSTOMER_TOOLS
    return 'only for a signed-in shop customer, on that customer\'s own orders' if name in CUSTOMER_TOOLS else None


# capability id -> (reader of its ToolSpecs, who may call each tool). Only capabilities whose tools the designer cannot see
# elsewhere need an entry.
_READERS = {'woocommerce': (_woocommerce, _woocommerce_who)}


def _asks(spec):
    return spec.effect is not EffectClass.READ or spec.approval.kind != 'never'


def capability_tools(spec: AgentSpec, capabilities) -> dict:
    """{capability id: {tools, ...}} for each of `capabilities` that the draft `spec` selects and that has a reader; {} when none.

    `tools`: every tool the capability adds for this draft's audience: name, effect class, `approval` ('never', 'always' or
    'when') and, where the capability limits it, `offered`. `asks_a_person`: the tools whose every call waits for a person's
    decision. `profile_admits_all`: whether the draft's current profile admits all of them; when it does not, `note` says that the
    build card comes prepared as "Act with approvals" (the profile and the audience are the client's choices, made by approving
    that card, never the designer's)."""
    found = {}
    profile = load_profile(spec.profile)
    for capability in dict.fromkeys(capabilities):
        if capability not in spec.capabilities or capability not in _READERS:
            continue
        read, who = _READERS[capability]
        specs = read(spec.capabilities[capability], customer_facing=spec.audience != 'internal')
        tools = [{'name': item.name, 'effect': item.effect.value, 'approval': item.approval.kind,
                  **({'offered': who(item.name)} if who(item.name) else {})} for item in specs]
        asking = [item.name for item in specs if _asks(item)]
        admitted = all(item.effect in profile.effects or item.effect is EffectClass.READ for item in specs) and (
            profile.approvals or not any(item.approval.kind != 'never' for item in specs))
        entry = {'tools': tools, 'asks_a_person': asking, 'profile_admits_all': admitted}
        if asking:
            plural = len(asking) > 1
            entry['note'] = (
                f"{', '.join(asking)} {'change' if plural else 'changes'} something in the client's system, and the platform asks "
                'a person to approve every call before anything changes: that approval is the platform\'s, so you add no approval '
                'rule and the instructions need not promise one. What a call may set is not limited by the platform (for the shop, '
                'the order and the status it is given): say it in the instructions and test it with cases. '
                + ('' if admitted else
                   f"The draft's profile ({_CLIENT_PROFILE.get(spec.profile.value, spec.profile.value)}) does not admit "
                   f"{'tools' if plural else 'a tool'} that ask{'' if plural else 's'}, so the build card comes prepared as "
                   f"\"{_CLIENT_PROFILE['act']}\" and the client's approval of that card is the choice: send them to no setting. ")
                + ('The person who approves is the client\'s reviewer, never the customer who asked.'
                   if spec.audience != 'internal' else 'The approvers are the client\'s staff.'))
        found[capability] = entry
    return found
