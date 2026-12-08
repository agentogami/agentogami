"""RF-53: the hand-off capability. One tool, `hand_off_to_person`, whose call is a card on the client's staff desk.

A hand-off is the approval kind of card on a READ tool (design 7.4; conformance B9, an approved read): the visitor's run
waits on it, as on any card ("Waiting for the team to confirm this" on the chat page), the client's staff take it
(approve) or close it (deny) in the Studio's Inbox, and the run goes on with that answer as the tool's result. Nothing is
written: the card itself (the operation and its approval row, dispatch's and policy's own) is the record, so the model
can never mark a hand-off taken, and an expired card ends as every card does (the scanner, design 7.4). Who may take it
is the agent's policy rule for the tool (`policy.approvals.hand_off_to_person`); with no rule policy denies the call and
nothing waits (fail closed). It needs the act profile, which admits approvals.

Hermes's clarify tool (hermes-agent@0a374d16 tools/clarify_gateway.py: a pending entry a person resolves, or a timeout
that answers "no response") is the same shape; its guards carried over: a bounded reason and summary, a plain answer on
every outcome. No live chat between staff and the visitor, and no notification.
"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agentogami.contracts import ApprovalAlways, CapabilityParts, EffectClass, ToolBinding, ToolOutcome, ToolSpec

__all__ = ["HANDOFF_TOOL", "HANDOFF_SCOPE", "HandOffInput", "HandoffConfig", "HandoffDescriptor", "SUMMARY_CHARS", "descriptor"]

HANDOFF_TOOL = "hand_off_to_person"
HANDOFF_SCOPE = "handoff.ask"
SUMMARY_CHARS = 300      # NET-NEW: a person reads it on a card; the conversation itself is one click away

TAKEN = ("A person on the client's team took this conversation. Tell the visitor, in their language, that the team has "
         "their request and will follow up with them; do not promise a reply in this chat.")


class HandoffConfig(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")


class HandOffInput(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    reason: Literal["visitor_asked", "client_rule", "cannot_help"] = Field(
        description="visitor_asked: they asked for a person; client_rule: the client's rules send this case to a person; "
                    "cannot_help: you cannot help with it")
    summary: str = Field(min_length=1, max_length=SUMMARY_CHARS,
                         description="What the person taking over needs to know, in one or two sentences")


# The client's staff are emailed when a hand-off or any live card starts
# waiting, by the platform that serves the agent (hosts/live_notices.py), which reads the staff desk's new cards; nothing runs
# here, since this callback runs only after a person took the hand-off.
async def hand_off_to_person(action, context):
    """Hand this conversation to a person on the client's team, when the visitor asks for one, when the client's rules
    send the case to a person, or when you cannot help. The conversation waits until the team takes or closes it."""
    return ToolOutcome.success(model_result=TAKEN)
hand_off_to_person._agentogami_handoff = True   # A self-test's test world decides this card (quality_starter._self_test_eligible)


def make_parts() -> CapabilityParts:
    spec = ToolSpec(name=HANDOFF_TOOL, version="1", input_model=HandOffInput, effect=EffectClass.READ,
                    scopes={HANDOFF_SCOPE}, approval=ApprovalAlways())
    return CapabilityParts(tools=(ToolBinding(spec=spec, fn=hand_off_to_person),))


class HandoffDescriptor:
    id = "handoff"
    version = "1.0.0"
    provides = frozenset({"handoff"})
    requires = frozenset()
    config_model = HandoffConfig
    kernel_compat = ">=0.1.0,<2.0.0"

    def build(self, ctx) -> CapabilityParts:
        HandoffConfig.model_validate(ctx.config)
        from agentogami.capabilities.guidance import HANDOFF_GUIDANCE, stable
        return make_parts().model_copy(update={"instructions": stable(HANDOFF_GUIDANCE)})

    def declared_tools(self, config, *, customer_facing: bool):
        """The ToolSpecs `build` gives (one approved read), so the export knows the built agent's own tools."""
        return tuple(binding.spec for binding in make_parts().tools)


descriptor = HandoffDescriptor()
