"""04.80 / brain-growth4.6 / design10.2: inert triggers descriptor."""
from pydantic import BaseModel, ConfigDict, Field


# W11b: a bare `add_capability trg` takes this, so the designer needs no value it cannot know.
# NET-NEW, docs/REFERENCE-PARAMETERS.md section 16, row "Schedules write window": reuses the shop connector's 600 s.
DEFAULT_IDEMPOTENCY_WINDOW_S = 600.0


class TriggersConfig(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    idempotency_window_s: float = Field(default=DEFAULT_IDEMPOTENCY_WINDOW_S, gt=0, allow_inf_nan=False)


class TriggersDescriptor:
    id = 'trg'
    version = '1.0.0'
    provides = frozenset({'triggers'})
    requires = frozenset()
    config_model = TriggersConfig
    kernel_compat = '>=0.1.0,<2.0.0'

    def build(self, ctx):
        from agentogami.capabilities.guidance import SCHEDULES_GUIDANCE, stable
        from .tools import make_tools
        parts = make_tools(ctx.store, idempotency_window_s=ctx.config.idempotency_window_s)
        return parts.model_copy(update={"instructions": stable(SCHEDULES_GUIDANCE)})  

    def declared_tools(self, config, *, customer_facing: bool):
        """The ToolSpecs `build` gives, from `make_tools` itself on an inert stand-in for the store (the callbacks that read it
        are never called), so compose's validate checks `create_schedule`'s reviewer rule before the host binds the store."""
        from types import SimpleNamespace
        from .tools import make_tools
        checked = TriggersConfig.model_validate(config if isinstance(config, TriggersConfig) else dict(config))
        return tuple(binding.spec for binding in make_tools(SimpleNamespace(), idempotency_window_s=checked.idempotency_window_s).tools)


descriptor = TriggersDescriptor()
