"""The model-path probe (work item 01.11; spec 01 §5 row 01.11, §6 row 1; design §4.6 L360, §7.2, I2).

`ModelProbe` stands where the gateway's `GovernedModel` will: a PydanticAI `WrapperModel` around
the provider model (`models/wrapper.py:69`). It records each request in the shared log before it
delegates, so a request the provider then fails is recorded too. Specs 02 and 03 swap it for the
real `GovernedModel` as the seam tests' second parametrization (spec 01 §6).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering, WrapModelRequestHandler
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models import Model, ModelRequestContext, ModelRequestParameters
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.settings import ModelSettings

from agentogami.contracts import GovernanceBypass
from agentogami.testing.fakes.model import RecordedRequest, RequestRecorder
from agentogami.testing.seams.ledger import DispatchLedger, Kept, response_json
from agentogami.testing.seams.recorder import ModelRefusal, ResponseRefusal, SeamRecorder


class ModelProbe(RequestRecorder, WrapperModel):
    """A `WrapperModel` that records every request, streamed or not, before delegating.

    00.6's `RequestRecorder` does the recording (`request` and `request_stream`, the two paths a
    request reaches a provider by on 1.107.1: `_agent_graph.py:801` and `:651`); each record also
    goes to the shared log. `count_tokens` and `compact_messages` delegate unrecorded: compose
    enables neither (00.6's fakes raise `NotImplementedError` for both, so a run that tries one
    fails).
    """

    def __init__(self, wrapped: Model, recorder: SeamRecorder) -> None:
        super().__init__(wrapped)
        self.requests: list[RecordedRequest] = []
        self.recorder = recorder

    def _record(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        parameters: ModelRequestParameters,
        *,
        streamed: bool,
    ) -> None:
        super()._record(messages, model_settings, parameters, streamed=streamed)
        self.recorder.record(self.requests[-1])


@dataclass
class ModelGuardProbe(AbstractCapability[Any]):
    """The P01-2 model guard's stand-in (spec 01 App. A G1): the innermost
    `before_model_request` and `wrap_model_request`, which refuse a request bound for any model but
    the one compose built, by identity: another `ModelProbe` is refused too. That model is `model`,
    the `ModelProbe` it guards; made without one, it takes the agent's own (`ctx.agent.model`).
    Never `ctx.model`: `run(model=...)` sets that for the run, on every driver
    (`agent/__init__.py:_get_model`), and the agent's model stays (01.12 review, finding 2).

    A capability can swap `request_context.model` in `before_model_request` or in its own
    `wrap_model_request`; the model guard sees the model the request will really reach, so it
    raises `GovernanceBypass`, records a `ModelRefusal`, and the swapped-in model gets nothing.
    The `before_model_request` check runs last of them (they run in order, `combined.py:349–357`)
    and before the request's `count_tokens` (`_agent_graph.py:_prepare_request`), so a swapped
    model, or one given for the run, is not asked to count the request either.

    A refusal goes to the ledger it shares with the dispatch probe, whose `after_model_request`
    raises it again if a capability swallows it (G10); and its own `before_model_request` refuses
    any later request of a run that had a refusal, before that request reaches a model.

    Its handler is the SDK's call to the run's model (`_agent_graph.py:798–806`, and `:646–661`
    when streamed), so the response its handler returns is the model's own. It keeps that response
    in the ledger with its JSON then (`ledger.Kept`), and the dispatch probe's `after_model_request`
    refuses any other, or that one changed in place (G11, 01.12): a rewrite by an inner
    `wrap_model_request` or an `after_model_request`, an answer an inner `wrap_model_request` made
    up or got past the model probe, and one replayed from an earlier request. A response with no
    JSON form cannot be kept to compare: it refuses it (`ResponseRefusal`), fail closed. Made on a
    ledger, it marks the ledger `model_guarded`, so the dispatch probe compares with the model's
    response, not its own `wrap_model_request`'s.

    Innermost by an edge from every other capability, not by position alone: an `innermost`
    position ties with any other innermost capability, and the list order then decides (a swap
    listed after the guard would run inside it). A rival that also claims to be wrapped by every
    capability makes a cycle, and composing the agent fails with `UserError`
    (`capabilities/_ordering.py:_add_relative_edges`).
    """

    recorder: SeamRecorder
    ledger: DispatchLedger
    model: Model | None = None

    def __post_init__(self) -> None:
        self.ledger.model_guarded = True

    def get_ordering(self) -> CapabilityOrdering:
        return CapabilityOrdering(position="innermost", wrapped_by=(AbstractCapability,))

    async def before_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        self.ledger.check(ctx.run_id)
        self._refuse_another_model(ctx, request_context.model)
        return request_context

    async def wrap_model_request(
        self,
        ctx: RunContext[Any],
        *,
        request_context: ModelRequestContext,
        handler: WrapModelRequestHandler,
    ) -> ModelResponse:
        self._refuse_another_model(ctx, request_context.model)
        response = await handler(request_context)
        snapshot = response_json(response, ctx)
        if snapshot is None:
            refusal = GovernanceBypass(
                f"the response in run {ctx.run_id} cannot be recorded: it has no JSON form"
            )
            self.recorder.record(ResponseRefusal(ctx.run_id, str(refusal)))
            self.ledger.refuse(ctx.run_id, refusal)
            raise refusal
        self.ledger.keep_response(ctx.run_id, Kept(response, snapshot))
        return response

    def _refuse_another_model(self, ctx: RunContext[Any], model: Model) -> None:
        built = self.model
        if built is None and ctx.agent is not None:
            built = ctx.agent.model  # a `Model` by now: the run inferred it (`agent/__init__.py:_get_model`)
        if model is not built:
            refusal = GovernanceBypass(
                f"a model request would reach {model.model_name!r}, not the run's model"
            )
            self.recorder.record(ModelRefusal(ctx.run_id, model.model_name))
            self.ledger.refuse(ctx.run_id, refusal)
            raise refusal
