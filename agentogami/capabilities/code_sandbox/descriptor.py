"""S1 / the code sandbox capability (internal built agents; never beside `exec`, the brain's own).

Its EXECUTE tools run only through the host's trusted execution binding (I14), which also satisfies the `operator`
profile's `execution-backend` requirement; its reads go through the host port compose hands it (`_code_sandbox`).
"""
from pydantic import BaseModel, ConfigDict


class CodeSandboxConfig(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)


class CodeSandboxDescriptor:
    id = 'code_sandbox'
    version = '1.0.0'
    provides = frozenset({'code_sandbox'})
    requires: frozenset[str] = frozenset()
    config_model = CodeSandboxConfig
    kernel_compat = '>=0.1.0,<2.0.0'

    def build(self, ctx):
        from agentogami.capabilities.guidance import code_sandbox_guidance, stable
        from agentogami.contracts import CapabilityParts
        from . import tools as sandbox_tools
        tools = sandbox_tools.make_tools(getattr(ctx, '_code_sandbox', None))
        # The sandbox block names only the tools this build has (offer_file arrives with S2)
        return CapabilityParts(tools=tools, instructions=stable(code_sandbox_guidance(
            (t.spec.name for t in tools), web=getattr(ctx, '_with_web', False))))


descriptor = CodeSandboxDescriptor()
