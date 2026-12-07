"""Bind context's summarizer through BuildContext.models (04.70; design 4.4, 10.1).

Compose crosses the context/gateway sibling boundary; context only receives an
async summary port. The ordinary ModelGuard binds the genuine run task-locally.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.messages import ModelRequest, TextPart, ThinkingPart, UserPromptPart
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters

from agentogami.contracts import BuildContext, GovernanceBypass
from agentogami.kernel.context.compaction import Compaction, Summary
from agentogami.kernel.context.projections import ProjectionStore
from agentogami.kernel.context.summary_validation import summary_instructions
from agentogami.kernel.dispatch.ledger import TokenLedger
from agentogami.kernel.gateway import GovernedModel, ModelGuard
from agentogami.kernel.gateway.errors import GatewayError
from agentogami.kernel.state import SqlUnitOfWorkFactory


def build_compaction(ctx: BuildContext, *, units: SqlUnitOfWorkFactory, window: int,
                     clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> Compaction:
    """Construct an owned processor; building it does not enable compaction in any client."""
    return _bind_compaction(ctx.models("summarizer"), units=units, window=window, clock=clock)


def _bind_compaction(model, *, units, window, clock, before_summary=None, output_limit=None) -> Compaction:
    """Private compose seam: the already governed role, never a client callback. `output_limit` is the summarizer role's
    effective output limit (the row caps its request), which the summary's target stays under (W11a review)."""
    if not isinstance(model, GovernedModel) or model.role != "summarizer":
        raise GovernanceBypass("compaction requires the governed summarizer role")

    async def summarize(run: RunContext[Any], transcript: str) -> Summary:
        # 04.71: the summary is itself a provider request. Check current task
        # authority before its admission, not only in the later request tail.
        if before_summary is not None:
            await before_summary(run.deps)
        # Isolated ledger: this tools-off call never replaces the main request's kept response.
        guard = ModelGuard(TokenLedger(), model=model)
        request = ModelRequestContext(model=model, messages=[ModelRequest(parts=[UserPromptPart(transcript)],
            instructions=summary_instructions(transcript, output_limit))],
            model_settings=None, model_request_parameters=ModelRequestParameters())

        async def send(prepared: ModelRequestContext):
            return await model.request(prepared.messages, prepared.model_settings, prepared.model_request_parameters)

        try:
            response = await guard.wrap_model_request(run, request_context=request, handler=send)
        except GatewayError:
            # Ported from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
            # agent/context_compressor.py:ContextCompressor._abort_on_summary_failure,
            # with changes (04.74; brain-growth 4.5): always abandon the candidate;
            # the ordinary gateway fit check decides if unchanged history fits.
            # The gateway already recorded retries and retained uncertain usage.
            # Kernel stops, ownership/provenance errors and cancellation propagate.
            return Summary(text="", attempt_id="")
        identity = run.deps.identity
        stamp = (response.metadata or {}).get("agentogami_summarizer_attempt")
        expected = {"client_id": identity.principal.client_id, "tenant_id": identity.principal.tenant_id,
                    "subject_id": identity.principal.subject_id, "run_id": identity.run_id,
                    "segment_id": identity.segment_id, "generation": identity.generation, "role": "summarizer"}
        if not isinstance(stamp, dict) or any(stamp.get(k) != v for k, v in expected.items()) or not stamp.get("attempt_id"):
            raise GovernanceBypass("summary has no successful bound gateway attempt")
        if any(not isinstance(part, (TextPart, ThinkingPart)) for part in response.parts):
            raise GovernanceBypass("a summary must be text only")
        # WindowContextManager._render_prefix_for_summary also excludes reasoning;
        # a thinking model's hidden blocks never become projected summary prose.
        return Summary(text="".join(p.content for p in response.parts if isinstance(p, TextPart)),
                       attempt_id=stamp["attempt_id"])

    return Compaction(summarize=summarize, store=ProjectionStore(units, clock=clock), window=window, clock=clock)
