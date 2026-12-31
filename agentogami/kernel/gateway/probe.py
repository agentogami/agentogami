"""The provider key check of the agent appliance's model screen (Docker feature step 4; design §7.2: the gateway is the
one place that talks to a provider). An operator step, not a run, like `embeddings.OperatorEmbedder`.

Three steps (a fourth on an Ollama server), each stopping the check when it fails:

1. **reach**: the base URL answers HTTP at all (any status: a server is there);
2. **key**: the provider's free model list (`GET /v1/models?limit=1000` on the anthropic wire, whose list is paged, 20
   to a page by default; `GET /models` on the openai wire) accepts the key, and names the model when one is asked for (a
   list that does not name it is reported, not refused: some compatible servers list few models; a page that says more
   follow names nothing either way; a 2xx that is not a model list, such as a captive portal's page, checked no key);
3. **live** (only when asked; it may cost the owner a fraction of a cent): one short answer (`PROBE_PROMPT`), sent the
   way a run sends its request (part 3): the model is built by the run path's own builder
   (`build._provider_model`: the same SDK client with no retries, the role's output limit and its thinking level, as
   `gateway.thinking_settings` sends it), and the answer is streamed and measured on the gateway's progress clock with
   part 1's measure (`model._Timing`): `first_word_ms` (the first text, never thinking), `total_ms` (the provider's last
   event), `delivery` (`burst` when the first word came in the last tenth of the time, `delivery_of`, else
   `stream`), and the level sent (`thinking`) with `thinking_outcome`: `accepted` when the provider
   answered it, `refused` when the gateway's own rule refuses it for this model (`ThinkingRefused`, which a run's compose
   raises too), and then nothing is sent. The whole answer gets `PROBE_TIMEOUT_S`, on a local server `LOCAL_PROBE_TIMEOUT_S` (`timed_out`). pilot_client's lesson
  : a probe on another client than production's hid a provider default
   that cost seconds per answer. It is the one accepted exception to "every model request is admitted and recorded before
   it is sent" (design I2; (4), accepted by the owner in (9)): an operator step outside any run, with no
   reservation, and so it is logged, one line for each, before it is sent. No cache marker is sent (a one-line request
   has nothing to cache).

4. **context** (only on an Ollama server, for a named model and the window the role declares): Ollama's OpenAI-compatible
   endpoint takes no context setting from a request, so the model runs with the server's own, which can be far below the
   window the engine fits its requests in (Ollama shortens a longer prompt without an error). The step reads the context
   the server gives the model (`ollama_context.py`; after the live step the model is loaded, so it is the figure the
   live request got) and refuses (`context_too_small`, with `context_tokens` and `required_tokens`) when it is below the
   window. A server that does not say (a model not loaded under the default context, or an old server) is not refused
   but not passed either: `context_unknown`, ok, so the check says it did not verify.

Each step's outcome is classified by its HTTP status, never by the text of a body (CLAUDE.md rule 8): 401 and 403
are `key_refused`, 402 `billing`, 404 `not_found`, 429 `rate_limited` (the key works), other 4xx `refused`, 5xx
`provider_error`, a 3xx `redirected`, a 2xx that is not a model list `unexpected_answer` (no redirect is followed, so a key never goes to another address: a wrong scheme or
address), no answer `unreachable`; on the live step the SDK's typed errors are read the same way (`ModelHTTPError`'s status, any
other `ModelAPIError` `unreachable`, an answer the SDK cannot read `unexpected_answer`). A result names the step, its outcome and the status; it never holds a
response body, which can echo the key, or the key itself. A key never goes into a URL, a log line or an error.
"""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass

import httpx
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError, UnexpectedModelBehavior
from pydantic_ai.messages import ModelRequest
from pydantic_ai.models import ModelRequestParameters

from agentogami.contracts import Secret
from agentogami.kernel.gateway.build import ProviderModel, _provider_model
from agentogami.kernel.gateway.model import NoProgress, ProgressClock, _LoopClock, _Timing
from agentogami.kernel.gateway.ollama_context import ollama_context
from agentogami.kernel.gateway.provider_types import Server, ThinkingLevel, ThinkingRefused

__all__ = ["PROBE_PROMPT", "PROBE_TIMEOUT_S", "ProbeStep", "probe_provider"]

_log = logging.getLogger(__name__)

ANTHROPIC_VERSION = "2023-06-01"  # the Messages API version header the Anthropic SDK sends (anthropic 0.117.0)
PROBE_TIMEOUT_S = 15.0
LOCAL_PROBE_TIMEOUT_S = 60.0   # a local server loads its model first, or finishes reading another request's long prompt
PROBE_PROMPT = "Count from 1 to 30, separated by spaces."  # an answer long enough to show a stream from a burst
PROBE_MAX_OUTPUT = 8192  # the exports' own role output limit, when no role's is given (model_portal.DEFAULT_MAX_OUTPUT)
BURST_SHARE = 0.9  # the first word in the last tenth of the whole answer's time: one burst (live check ra2)
NO_KEY = "no-key-required"  # a keyless server's placeholder, the one the host sends it (model_portal.NO_KEY)
_OUTCOMES = {401: "key_refused", 403: "key_refused", 402: "billing", 404: "not_found", 429: "rate_limited"}


@dataclass(frozen=True)
class ProbeStep:
    step: str  # reach, key, live, context
    ok: bool
    outcome: str  # ok, unreachable, key_refused, billing, not_found, rate_limited, refused, provider_error, redirected,
    # unexpected_answer, not_listed; the live step also timed_out, thinking_refused; the context step context_too_small,
    # context_unknown
    status: int | None = None
    # the live step's measurement, None on the other steps and where nothing was measured
    first_word_ms: int | None = None
    total_ms: int | None = None
    delivery: str | None = None  # stream, burst
    thinking: str | None = None  # the level sent; None: no level set, the provider's default
    thinking_outcome: str | None = None  # accepted, refused
    # the context step's figures: what the Ollama server gives the model (None: it did not say) and what the role declares
    context_tokens: int | None = None
    required_tokens: int | None = None

    def as_json(self) -> dict:
        """The step's fields; a measurement field only when it holds a value (the reach and key steps keep their shape)."""
        measured = ("first_word_ms", "total_ms", "delivery", "thinking", "thinking_outcome", "context_tokens", "required_tokens")
        return {name: value for name, value in asdict(self).items() if value is not None or name not in measured}


def _outcome(status: int) -> str:
    if status < 300:
        return "ok"
    if status < 400:
        return "redirected"
    if status in _OUTCOMES:
        return _OUTCOMES[status]
    return "refused" if status < 500 else "provider_error"


def _root(wire: str, base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    if wire == "anthropic":
        return re.sub(r"/v1$", "", base) + "/v1"
    if wire == "gemini":
        cleaned = re.sub(r"/v1beta(?:/openai)?$", "", base)
        return (cleaned or "https://generativelanguage.googleapis.com") + "/v1beta"
    return base


def _headers(wire: str, key: str | None) -> dict[str, str]:
    if wire == "anthropic":
        return {"anthropic-version": ANTHROPIC_VERSION, **({"x-api-key": key} if key else {})}
    if wire == "gemini":
        return {"x-goog-api-key": key} if key else {}
    return {"Authorization": f"Bearer {key}"} if key else {}


def _answer_time(server: Server) -> float:
    return PROBE_TIMEOUT_S if server == "gateway" else LOCAL_PROBE_TIMEOUT_S


async def probe_provider(wire: str, base_url: str, key: str | None, *, model: str | None = None, live: bool = False,
                         http_client: httpx.AsyncClient | None = None, server: Server = "gateway",
                         thinking: ThinkingLevel | None = None, max_output_tokens: int = PROBE_MAX_OUTPUT,
                         window: int | None = None, progress_clock: ProgressClock | None = None) -> list[ProbeStep]:
    """The steps run, in order (the module docstring). `key` None is a keyless local server. The live step is sent as the
    role's run sends it: `server`, `thinking` and `max_output_tokens` are the role's; `progress_clock` is the gateway's clock
    (tests give a virtual one). `window` is the context the role declares: on an Ollama server the context step
    compares it with what the server gives the model; elsewhere it is not used."""
    if wire not in ("anthropic", "openai", "gemini"):
        raise ValueError("the wire is anthropic, openai or gemini")
    client = http_client or httpx.AsyncClient(timeout=_answer_time(server), follow_redirects=False)
    root, headers = _root(wire, base_url), _headers(wire, key)
    steps: list[ProbeStep] = []
    try:
        try:
            await client.get(base_url.strip())
        except httpx.HTTPError:
            return [ProbeStep("reach", False, "unreachable")]
        steps.append(ProbeStep("reach", True, "ok"))
        try:
            # Ported from hermes-agent@0a374d16 hermes_cli/models.py:_anthropic_models_url (the largest page), with
            # changes: one page; a page that says more follow is not read further (the check needs no full list).
            params = {"limit": "1000"} if wire == "anthropic" else None
            listed = await client.get(f"{root}/models", headers=headers, params=params)
        except httpx.HTTPError:
            return [*steps, ProbeStep("key", False, "unreachable")]
        outcome = _outcome(listed.status_code)
        if outcome not in ("ok", "rate_limited"):
            return [*steps, ProbeStep("key", False, outcome, listed.status_code)]
        names = None
        if outcome == "ok":
            is_list, names = _model_ids(listed)
            if not is_list:
                return [*steps, ProbeStep("key", False, "unexpected_answer", listed.status_code)]
        if model is not None and names is not None and model not in names:
            steps.append(ProbeStep("key", True, "not_listed", listed.status_code))
        else:
            steps.append(ProbeStep("key", True, outcome, listed.status_code))
        if model is not None and live:
            steps.append(await _live(wire, base_url, key, model, client, server, thinking, max_output_tokens, window,
                                     progress_clock or _LoopClock()))
            if not steps[-1].ok:
                return steps
        if model is not None and server == "ollama" and window is not None:
            steps.append(await _context(base_url, key, model, window, client))
        return steps
    finally:
        if http_client is None:
            await client.aclose()


async def _live(wire: str, base_url: str, key: str | None, model: str, client: httpx.AsyncClient, server: Server,
                thinking: ThinkingLevel | None, max_output_tokens: int, window: int | None, clock: ProgressClock) -> ProbeStep:
    """The live step (the module docstring): the run path's model for this role, one streamed answer, measured."""
    provider = ProviderModel(wire=wire, base_url=base_url.strip(), model_name=model,  # type: ignore[arg-type]
                             api_key=Secret(key if key is not None else NO_KEY), max_output_tokens=max_output_tokens,
                             server=server, window=window, thinking=thinking)
    try:
        built, _timeout = _provider_model(provider, client)
    except ThinkingRefused:
        return ProbeStep("live", False, "thinking_refused", thinking=thinking, thinking_outcome="refused")
    except ValueError:   # a model the run path does not build here (a direct route needs its own client): nothing sent
        return ProbeStep("live", False, "refused", thinking=thinking)
    _log.info("provider key check, one live request (no attempt record): wire=%s model=%s thinking=%s",
              wire, model, thinking or "provider default")
    timing = _Timing(clock, clock.now())   # from the send, as a run's attempt

    async def answer() -> None:
        async with built.request_stream([ModelRequest.user_text_prompt(PROBE_PROMPT)], None,
                                        ModelRequestParameters()) as streamed:
            async for event in streamed:
                timing.saw(event)
        timing.end()

    measured = {"thinking": thinking}
    try:
        await clock.within(answer(), _answer_time(server))
    except NoProgress:
        times = timing.record()
        return ProbeStep("live", False, "timed_out", first_word_ms=times.get("first_word_ms"),
                         total_ms=times.get("total_ms"), **measured)
    except ModelHTTPError as error:
        return ProbeStep("live", False, _outcome(error.status_code), error.status_code, **measured)
    except (ModelAPIError, httpx.HTTPError):
        return ProbeStep("live", False, "unreachable", **measured)
    except UnexpectedModelBehavior:
        return ProbeStep("live", False, "unexpected_answer", 200, **measured)
    times = timing.record()
    first, total = times.get("first_word_ms"), times["total_ms"]
    delivery = None if first is None else delivery_of(first, total)
    return ProbeStep("live", True, "ok", 200, first_word_ms=first, total_ms=total, delivery=delivery,
                     thinking_outcome=None if thinking is None else "accepted", **measured)


def delivery_of(first_word_ms: int, total_ms: int) -> str:
    """`burst` when the first word came in the last tenth of the whole answer's time (`BURST_SHARE`): a person waited for nearly
    all of it and then got the words at once, whatever held them (a proxy that sends a stream whole, or thinking before a short
    answer); else `stream`. a fixed gap split the live check's bursts (49 ms and 101 ms before the end of 11 to 14 s)."""
    return "burst" if first_word_ms >= BURST_SHARE * total_ms else "stream"


def _model_ids(response: httpx.Response) -> tuple[bool, set[str] | None]:
    """Whether the answer is a model list (`{"data": [...]}` on anthropic/openai or `{"models": [...]}` on gemini),
    and its ids, or None when it is paged/incomplete."""
    try:
        page = response.json()
    except ValueError:
        return False, None
    if not isinstance(page, dict):
        return False, None
    if isinstance(page.get("data"), list):
        if page.get("has_more") is True:
            return True, None
        return True, {str(item["id"]) for item in page["data"] if isinstance(item, dict) and "id" in item}
    if isinstance(page.get("models"), list):
        if page.get("nextPageToken"):
            return True, None
        ids: set[str] = set()
        for item in page["models"]:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                raw_name = item["name"]
                ids.add(raw_name)
                if raw_name.startswith("models/"):
                    ids.add(raw_name.removeprefix("models/"))
        return True, ids
    return False, None


async def _context(base_url: str, key: str | None, model: str, required: int, client: httpx.AsyncClient) -> ProbeStep:
    """The context step (the module docstring): what the Ollama server gives `model`, against the window `required`."""
    tokens = await ollama_context(base_url, model, client, _headers("openai", key))
    if tokens is None:
        return ProbeStep("context", True, "context_unknown", required_tokens=required)
    if tokens < required:
        return ProbeStep("context", False, "context_too_small", context_tokens=tokens, required_tokens=required)
    return ProbeStep("context", True, "ok", context_tokens=tokens, required_tokens=required)
