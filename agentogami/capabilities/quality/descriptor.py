"""04.95: opt-in protected evaluation authoring."""
from pydantic import BaseModel, ConfigDict, Field


class QualityConfig(BaseModel):
    model_config = ConfigDict(extra='forbid',frozen=True,strict=True)
    idempotency_window_s: float = Field(gt=0,allow_inf_nan=False)
    # Whether the self-test admission is also offered under its older name, run_agent_test (the same tool as
    # eval_run). The brain at prompt p13 turns it off; every other spec keeps it (the default), so its tool list is unchanged.
    older_evaluation_name: bool = True
    # Whether eval_run publishes the unchanged set and test world it names for a new build by itself (the
    # build approval covers a build's first versions), instead of refusing them as an earlier build's. The brain at prompt p13
    # switches it on; off by default, so every other spec, and p12, refuses as before.
    carry_unchanged_for_build: bool = False


class QualityDescriptor:
    id = 'quality'
    version = '1.0.0'
    provides = frozenset({'quality'})
    requires = frozenset()
    config_model = QualityConfig
    kernel_compat = '>=0.1.0,<2.0.0'

    def build(self,ctx):
        from agentogami.contracts import CapabilityParts
        from .service import QualityService
        from .tools import make_tools
        from .generation_tools import make_generation_tool
        if ctx._quality is None or ctx.store is None:
            raise ValueError('quality requires its trusted publication fence')
        # Only a store built with the carry on lets eval_run reach a publication write (hosts/quality.publication_tools)
        service = QualityService(ctx._quality.store(ctx.store, carry=True) if ctx.config.carry_unchanged_for_build
                                 else ctx._quality.store(ctx.store))
        tools=make_tools(service,idempotency_window_s=ctx.config.idempotency_window_s,
            publication=ctx._quality)
        tools+=(make_generation_tool(service,idempotency_window_s=ctx.config.idempotency_window_s,publication=ctx._quality),)
        if ctx._quality.feedback_available():
            from .feedback_tools import make_feedback_tools
            tools+=make_feedback_tools(ctx._quality)
        evaluation=ctx._quality.evaluation()
        if evaluation is not None:
            from .evaluation import make_evaluation_tools
            carry=service.carry_for_build if ctx.config.carry_unchanged_for_build else None
            tools+=tuple(binding for binding in make_evaluation_tools(evaluation,ctx._quality,carry=carry)
                         if ctx.config.older_evaluation_name or binding.spec.name!='run_agent_test')
        if ctx._quality.candidates_available():
            from .candidate_tools import make_candidate_tool
            tools+=(make_candidate_tool(ctx._quality,idempotency_window_s=ctx.config.idempotency_window_s),)
        return CapabilityParts(tools=tools)


descriptor = QualityDescriptor()
