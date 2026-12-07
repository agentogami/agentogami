"""04.53 inert execution capability; the host must supply an isolated binding."""
from pydantic import BaseModel, ConfigDict, Field


class ExecConfig(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    timeout_s: float = Field(gt=0, allow_inf_nan=False)


class ExecDescriptor:
    id = 'exec'
    version = '1.0.0'
    provides = frozenset({'exec'})
    requires = frozenset({'tasks'})
    config_model = ExecConfig
    kernel_compat = '>=0.1.0,<2.0.0'

    def build(self, ctx):
        from agentogami.contracts import CapabilityParts
        from .runner import make_tool, make_code_tool
        tools = (make_tool(timeout_s=ctx.config.timeout_s),
                 make_code_tool(timeout_s=ctx.config.timeout_s))
        if ctx._pr is not None:
            from .pr import make_tool as make_pr
            tools += (make_pr(ctx._pr, timeout_s=ctx.config.timeout_s),)
        if getattr(ctx, '_skills', None) is not None:
            from agentogami.capabilities.skills.tools import make_tool as make_proposal
            tools += (make_proposal(ctx._skills, timeout_s=ctx.config.timeout_s,
                idempotency_window_s=ctx._skills.idempotency_window_s),)
        if getattr(ctx, '_installer', False):
            from .packages import make_tool as make_installer
            tools += (make_installer(timeout_s=ctx.config.timeout_s),)
        if getattr(ctx, '_scaffold', False):
            from .scaffold import make_tool as make_scaffold
            tools += (make_scaffold(timeout_s=ctx.config.timeout_s),)
        return CapabilityParts(tools=tools)


descriptor = ExecDescriptor()
