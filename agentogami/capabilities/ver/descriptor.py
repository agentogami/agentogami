"""04.90 / brain-growth 4.7: inert deterministic verification capability."""
from pydantic import BaseModel, ConfigDict, Field


class VerificationConfig(BaseModel):
    model_config = ConfigDict(extra='forbid',frozen=True,strict=True)
    idempotency_window_s: float = Field(gt=0,allow_inf_nan=False)


class VerificationDescriptor:
    id = 'ver'
    version = '1.0.0'
    provides = frozenset({'ver'})
    requires = frozenset({'tasks'})
    config_model = VerificationConfig
    kernel_compat = '>=0.1.0,<2.0.0'

    def build(self,ctx):
        from agentogami.contracts import CapabilityParts, SpecRejected
        from .tool import make_tool
        if ctx._verification is None or ctx.store is None:
            raise ValueError('verification requires the registered host reader and store')
        try:
            judge = ctx.models('judge')
        except SpecRejected:
            judge = None  # No judge role configured: retain deterministic verification.
        return CapabilityParts(tools=(make_tool(ctx._verification.store(ctx.store,judge=judge),
            idempotency_window_s=ctx.config.idempotency_window_s),),
                               verifier=ctx._verification)


descriptor = VerificationDescriptor()
