"""04.65: the catalog default is inert until a trusted host binds folders."""
from pydantic import BaseModel, ConfigDict

from agentogami.contracts import CapabilityParts, GuardViolation
from .ports import MemoryHostPort


class MemoryConfig(BaseModel):
    """`agent_notes` adds the agent-wide folder (staff write it, each write with approval, so it needs the act
    profile). Off by default: a built agent keeps each signed-in person's own memory and nothing shared."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    agent_notes: bool = False


class MemoryDescriptor:
    id = "memory"
    version = "1.0.0"
    provides = frozenset({"memory"})
    requires = frozenset()
    config_model = MemoryConfig
    kernel_compat = ">=0.1.0,<2.0.0"

    def __init__(self, *, port: MemoryHostPort | None = None):
        self._port = port

    def build(self, ctx) -> CapabilityParts:
        config = MemoryConfig.model_validate(ctx.config)
        if self._port is None:
            raise GuardViolation("memory requires trusted host folder bindings")
        from agentogami.capabilities.guidance import memory_guidance, stable
        from .adapter import make_parts
        parts = make_parts(self._port, agent_notes=config.agent_notes)
        # The memory block, in the stable part of the prompt (the snapshot stays volatile, at layer 7)
        return parts.model_copy(update={"instructions": stable(memory_guidance(agent_notes=config.agent_notes))})


descriptor = MemoryDescriptor()
