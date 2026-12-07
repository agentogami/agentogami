"""The innermost model guard (work item 02.50; spec 01 App. A.2 G1, G10, G11; design section 4.6 L360,
section 7.2; P01-2).

`ModelGuard` is `agentogami/testing/seams/model.py:ModelGuardProbe` moved to production, unchanged in
behaviour: the innermost `before_model_request` and `wrap_model_request` of every governed agent.

- G1: it refuses a request bound for any model but the `GovernedModel` compose built, by identity,
  never `ctx.model` (`run(model=...)` sets that on every driver, `agent/__init__.py:_get_model`). Made
  without one, it takes the agent's own (`ctx.agent.model`), which must be a `GovernedModel`: an agent
  on a raw provider model is refused, since the guard would then trust the very model it exists to
  keep out. Its `before_model_request` runs last of them and before the request's `count_tokens`
  (`_agent_graph.py:_prepare_request`), so a swapped model is not asked to count either.
- G10: a refusal goes to the ledger it shares with dispatch, whose hooks raise it again if a capability
  swallows it; its own `before_model_request` raises it again before any later request of that run.
- G11: its handler is the SDK's call to the run's model (`_agent_graph.py:798-806`, and `:646-661`
  streamed), so the response the handler returns is the model's own. It keeps that response in the
  ledger with its JSON then (`Kept`), and dispatch's `after_model_request` refuses any other, or that
  one changed in place. A response with no JSON form cannot be kept: it refuses it, fail closed. Made
  on a ledger, it marks the ledger `model_guarded`.
- Innermost by an edge from every other capability, not by position alone: a rival that also claims
  every capability as its wrapper makes a cycle, and composing the agent fails
  (`capabilities/_ordering.py:_add_relative_edges`).

New here: the run. `Model.request` gets no `RunContext`, and the gateway must find the run's deps (the
identity and scope runtime built) to admit the request (design section 7.2 step 2). The guard sets its
own context variable to the run's `RunContext` around `handler(...)`, the one place the request reaches
the model, and `GovernedModel` reads it with `guarded_run()`. A request that did not pass a guard's
handler finds no run and is refused. This is ours rather than the SDK's `get_current_run_context()`,
which lives in the private module `pydantic_ai._run_context` (the SDK sets it around the same call,
`_agent_graph.py:650` and `:800`): no private SDK name, and only a request the guard checked is served.

Layer rule (`.importlinter` block 5): gateway and dispatch are siblings and import nothing of each
other. The guard types dispatch's ledger with `ModelLedger`, the members it calls; compose (02.90)
passes the same ledger to both. `Kept` and `response_json` are ported from dispatch's ledger, so the
JSON the guard keeps is the JSON dispatch compares with.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, NoReturn, Protocol

from pydantic_ai import ModelMessagesTypeAdapter, RunContext
from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering, WrapModelRequestHandler
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models import Model, ModelRequestContext

from agentogami.contracts import GovernanceBypass

# The run whose request is in the guard's handler now: set around `handler(...)` and nowhere else.
_GUARDED_RUN: ContextVar[RunContext[Any] | None] = ContextVar("agentogami_gateway_guarded_run", default=None)


def guarded_run() -> RunContext[Any] | None:
    """The `RunContext` of the run whose request a model guard's handler is sending, else None."""
    return _GUARDED_RUN.get()


@dataclass
class _EmbeddingRun:
    ctx: RunContext[Any]
    active: bool = True


_EMBEDDING_RUN: ContextVar[_EmbeddingRun | None] = ContextVar("agentogami_embedding_run", default=None)


def embedding_run() -> _EmbeddingRun | None:
    """04.83: owned call lifetime; a copied context cannot survive its handler."""
    binding = _EMBEDDING_RUN.get()
    return binding if binding is not None and binding.active else None


@contextmanager
def _embedding_guarding(ctx: RunContext[Any]) -> Iterator[None]:
    binding = _EmbeddingRun(ctx)
    token = _EMBEDDING_RUN.set(binding)
    try:
        yield
    finally:
        binding.active = False
        _EMBEDDING_RUN.reset(token)


@contextmanager
def _guarding(ctx: RunContext[Any]) -> Iterator[None]:
    token = _GUARDED_RUN.set(ctx)
    try:
        with _embedding_guarding(ctx):
            yield
    finally:
        _GUARDED_RUN.reset(token)



# testing/seams/ledger.py:Kept (01.12); a pattern from hermes-agent@0a374d167
# hermes_cli/middleware.py:apply_tool_request_middleware (L102-130).
@dataclass(frozen=True)
class Kept:
    """A value kept to compare later, and its JSON when kept."""

    value: Any
    json: bytes

    def holds(self, value: Any, json: bytes | None) -> bool:
        """Whether `value` is the kept object and `json`, its JSON now, is unchanged (None, no
        JSON form any more, is a change)."""
        return value is self.value and json == self.json



def response_json(response: ModelResponse, ctx: RunContext[Any]) -> bytes | None:
    """The response as a durable record holds it (`ModelMessagesTypeAdapter`), or None when it has
    no JSON form. The run's IDs are filled in where unset, as the SDK fills them before
    `after_model_request` and before it stores a response (`_agent_graph.py:_finish_handling`,
    `_append_response`; `_utils.py:fill_run_metadata`), so that filling is no change."""
    filled = replace(
        response,
        run_id=response.run_id or ctx.run_id,
        conversation_id=response.conversation_id or ctx.conversation_id,
    )
    try:
        return ModelMessagesTypeAdapter.dump_json([filled])
    except Exception:  # no JSON form (`PydanticSerializationError`, a cycle): the caller refuses
        return None


class ModelLedger(Protocol):
    """The part of dispatch's `TokenLedger` (`agentogami/kernel/dispatch/ledger.py`) the guard uses.
    `keep_response` takes this module's `Kept`, which has dispatch's `value`, `json` and `holds`."""

    model_guarded: bool

    def check(self, run_id: str | None) -> None: ...

    def refuse(self, run_id: str | None, refusal: Exception) -> None: ...

    def keep_response(self, run_id: str | None, response: Any) -> None: ...


class ModelGuardObserver(Protocol):
    """What the guard tells an observer (the model census of a test; production leaves it unset).
    Called on the event loop, inside a hook; must not block."""

    def refused_model(self, run_id: str | None, model_name: str) -> None:
        """The guard refused a request bound for `model_name`, not the run's model (G1)."""

    def refused_response(self, run_id: str | None, reason: str) -> None:
        """The guard refused a response it cannot record (G11)."""


@dataclass
class ModelGuard(AbstractCapability[Any]):
    """The innermost model guard (see the module docstring). `model` is the `GovernedModel` compose
    built; without one, the agent's own, which must be a `GovernedModel` too. `observer` hears each
    refusal."""

    
    # recorder is an optional observer, the ledger is typed by `ModelLedger`, and the handler runs with
    # the run set for `GovernedModel` (`guarded_run`).
    ledger: ModelLedger
    model: Model | None = None
    observer: ModelGuardObserver | None = None

    def __post_init__(self) -> None:
        self.ledger.model_guarded = True

    def get_ordering(self) -> CapabilityOrdering:
        return CapabilityOrdering(position="innermost", wrapped_by=(AbstractCapability,))

    async def wrap_tool_execute(self, ctx: RunContext[Any], *, call, tool_def, args, handler):
        """Bind embeddings inside the already-dispatched handler, reset on all exits.

        This deliberately does not bind guarded_run: a tool still cannot make a
        chat request outside wrap_model_request or bypass its response ledger.
        """
        self.ledger.check(ctx.run_id)
        self._refuse_another_model(ctx, ctx.model)
        with _embedding_guarding(ctx):
            return await handler(args)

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
        with _guarding(ctx):
            response = await handler(request_context)
        snapshot = response_json(response, ctx)
        if snapshot is None:
            refusal = GovernanceBypass(f"the response in run {ctx.run_id} cannot be recorded: it has no JSON form")
            if self.observer is not None:
                self.observer.refused_response(ctx.run_id, str(refusal))
            self.ledger.refuse(ctx.run_id, refusal)
            raise refusal
        self.ledger.keep_response(ctx.run_id, Kept(response, snapshot))
        return response

    def _refuse_another_model(self, ctx: RunContext[Any], model: Model) -> None:
        built = self.model
        if built is None and ctx.agent is not None:
            built = ctx.agent.model  # a `Model` by now: the run inferred it (`agent/__init__.py:_get_model`)
            # `model.py` imports this module (`guarded_run`), so the class is imported here, on the
            # fallback path only.
            from agentogami.kernel.gateway.model import GovernedModel

            if not isinstance(built, GovernedModel):
                self._refuse(
                    ctx,
                    model,
                    "a model guard made without `model=` trusts the agent's own model, which is "
                    f"{type(built).__name__}, not a GovernedModel",
                )
        if model is not built:
            self._refuse(ctx, model, f"a model request would reach {model.model_name!r}, not the run's model")

    def _refuse(self, ctx: RunContext[Any], model: Model, message: str) -> NoReturn:
        refusal = GovernanceBypass(message)
        if self.observer is not None:
            self.observer.refused_model(ctx.run_id, model.model_name)
        self.ledger.refuse(ctx.run_id, refusal)
        raise refusal
