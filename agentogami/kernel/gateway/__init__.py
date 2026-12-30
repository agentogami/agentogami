"""The gateway: the only path to a provider (work items 02.50-02.57; spec 02 gateway-budget.md; design
section 4.3 L313, section 4.5 L351, section 7.2 L589-603, I2 L523).

- `build_model(role, provider, ..., fallbacks=...) -> GovernedModel` (`build.py`): the provider model on
  a anthropic wire, its SDK client built with `max_retries=0`, and the role's fallbacks (`Fallback`),
  each built the same way, wrapped in `GovernedModel`. Compose calls it (02.90, 02.52).
- `GovernedModel` (`model.py`): every model request finds its run, is fitted in its model's window and
  bounded from one estimate of the request (a request that cannot fit stops with `LimitReached(CONTEXT)`
  before admission, 02.53), is admitted by the budget in a unit of work committed before the send, carries its attempt ID (`ATTEMPT_HEADER`), and is settled from
  the usage it reports in a new unit of work. A streamed request is admitted before the stream opens
  and settled from its final usage once it finished (read to its end, with a finish reason and a
  usage, even if the task is cancelled before its context ends); a cut, dropped, abandoned,
  cancelled-before-the-end or no-usage stream keeps its whole hold (02.51). A provider's error is typed
  (`classify`): `Fatal` and a context overflow (`LimitReached(CONTEXT)`) are raised at once, never retried
  or failed over (P8; out of credit and a fallback's rejected request go on down the chain, `model.py`
  step 6); a `Transient` is retried, or the role's chain switches to its next model, each a
  new attempt (`retry.py`); a response cut at its output limit inside a tool call is settled and
  dropped, and sent again on the same model with Hermes's boosted output limit, up to the model's
  `max_output` and the window's room, at most 4 times, each a new attempt admitted `retry`; then refused
  with `IncompleteToolCall` (02.52b). A chat role's response cut with no answer written (its thinking
  filled the limit) is the same retry, and when the retries are spent it ends with a platform note as its answer, not
  a failed run (P87). An answer cut at its output limit WITH text is continued ((b), `continuation.py`): asked for again, each
  part a request of its own that the run's limits count, up to 4 parts, and merged into one answer with the overlap at each seam
  trimmed, the live stream showing the continued text as deltas; the platform note ends it only when its last part is cut too.
  The tool-call IDs of the response it hands on are unique
  within the logical run (02.54, `call_ids.py`): a missing ID gets Hermes's deterministic one, an ID the
  run's index already holds gets `<id>_d<n>`, one read of the index per response with tool calls.
- `ModelGuard` (`guard.py`): the innermost model guard. It refuses any model but the `GovernedModel`
  compose built (G1), keeps the model's own response for dispatch (G11), and sets the run its handler
  serves, which `GovernedModel` reads.
- `Transient`, `Fatal` (`errors.py`): the typed provider errors runtime (02.33) ends a run `failed` on.
- `provider_type` (`provider_types.py`, 02.57): a provider model's type, decided at build from its wire,
  its model's name, its provider's `server` and `base_url` host, and its `reasoning_echo` opt-in,
  decides the thinking it gets back. A model on an Ollama server gets its window from Ollama's own
  settings, never from a request (`ollama_context.py`).

02.50 builds the walking skeleton, 02.51 the stream, 02.52 the typed errors, retries and fallback, 02.53 the
fit and bound (the estimate is `kernel/events/estimate.py`, shared with dispatch; the bound's prices are
`pricing.request_bound`), and 02.54 the tool-call ID normalization. The provider config is the deploy file's
(02.55: the shipped `deploy/dev.yaml`, which compose checks and builds each role's `ProviderModel` from, its
window included).
"""

from agentogami.kernel.gateway.build import Fallback, ProviderModel, Wire, build_model
from agentogami.kernel.gateway.errors import Fatal, FatalKind, GatewayError, Transient, TransientKind, classify
from agentogami.kernel.gateway.guard import Kept, ModelGuard, ModelGuardObserver, ModelLedger, response_json
from agentogami.kernel.gateway.model import ATTEMPT_HEADER, KEY_ABSENT, KEY_MISSING, BoundFn, CostFn, GovernedModel, NoProgress, ProgressClock
from agentogami.kernel.gateway.provider_types import (
    THINKING_LEVELS, ProviderType, Server, ThinkingLevel, ThinkingRefused, provider_type, thinking_settings,
)

from agentogami.kernel.gateway.embeddings import EmbeddingRefused, EmbeddingVector, GovernedEmbedder, build_embedder

__all__ = [
    "EmbeddingRefused", "EmbeddingVector", "GovernedEmbedder", "build_embedder",
    "ATTEMPT_HEADER",
    "KEY_ABSENT",
    "KEY_MISSING",
    "BoundFn",
    "CostFn",
    "Fallback",
    "Fatal",
    "FatalKind",
    "GatewayError",
    "GovernedModel",
    "Kept",
    "ModelGuard",
    "ModelGuardObserver",
    "ModelLedger",
    "NoProgress",
    "ProgressClock",
    "ProviderModel",
    "ProviderType",
    "Server",
    "THINKING_LEVELS",
    "ThinkingLevel",
    "ThinkingRefused",
    "Transient",
    "TransientKind",
    "Wire",
    "build_model",
    "classify",
    "provider_type",
    "response_json",
    "thinking_settings",
]
