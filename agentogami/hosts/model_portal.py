"""The agent appliance's model screen (Docker feature step 4; the module review's findings F8 and F9
proposed): the owner picks a provider and a model for a role, sets the provider's key, and tests it.

On only with owner access and the appliance's sealed provider keys (`AGENTOGAMI_OWNER_ACCESS`, `AGENTOGAMI_PROVIDER_KEYS`)
and its model overlay (`AGENTOGAMI_MODEL_OVERLAY`, the supervisor's `/data/config/model-overlay.json`). Every route is the
owner's: a session cookie, and a same-host `Origin` for a change (`owner_access.py`).

- `GET /api/owner/models`: the providers the screen offers (`PROVIDERS`), the roles of the agent and the provider:model
  each names now, the providers served, and for each of the screen's providers whether a key is set (its last four
  characters and its address, never the key); and the change the supervisor set aside, if the agent refused to start
  with it.
- `PUT /api/owner/models/keys/{provider}` and `DELETE`: the key, sealed (`provider_keys.py`) and bound to the one
  address it may be sent to: a provider's own address (Anthropic, OpenAI, Gemini, OpenRouter, which cannot be changed),
  or the one the owner gives for a compatible or local server. A key a served provider uses cannot be removed (the
  agent would not start again). The gateway reads a key at each request, so a new key works without a restart.
- `POST /api/owner/models/test`: the three-step check (`kernel/gateway/probe.py`): the address answers, the key lists
  models (and the model when one is named), and, only when asked, one live request for one short answer, which the
  owner's provider may charge a fraction of a cent for, sent as a run of the named `role` sends it (that role's
  thinking level and output limit) and timed (the first word, the whole answer, a stream or one burst). With no key in the body, the stored key is used, and only at its own
  address: a session cannot read a key back by naming another address.
- `PUT /api/owner/models/roles/{role}`: the role's provider and model, served as the screen's own provider (`owner-`
  and the provider's id, so a provider of the agent's own deploy file is never replaced). The facts the deploy file
  requires are filled, never invented: the context window and prices from the pinned genai-prices data (0.0.71,
  bundled) for a model it names exactly, the window capped at what the gateway serves (`WINDOW_LIMITS`), or else the
  owner's own numbers; the output limit is the owner's or the role's own `max_output_tokens`. The whole candidate (the
  agent file and the deploy file with the change) is checked with the host's own start checks
  (`start_checks.py:check_start`), and the provider's stored key must be bound to the address and open, before
  anything is written (a server that needs no key gets the sealed placeholder `no-key-required`, since the host
  resolves every provider's key at start). Then the overlay is written whole, with the one before it kept, the answer
  is 202, and the host stops gracefully with `EXIT_RESTART` so the supervisor starts it on the new settings; another
  change waits for that start (409). If the host refuses to start, the supervisor sets the overlay aside and goes back
  to the previous one (`appliance.py`). The embedding role moves only to the model it embeds with now, by the same
  name, on the service the agent's own route is when that is OpenRouter or OpenAI, or the owner's own
  OpenAI-compatible server, never counted as tested: the knowledge store's index records the model by that name
  (`knowledge_load.py`), so nothing needs embedding again; its facts are the ones the agent already has for that model,
  and the supervisor tries a knowledge load that failed for want of a key at the restart. Another embedding model, or
  the same one under another provider's name for it, would need the knowledge embedded again, and is not offered.

A model the agent was not tested with is allowed (the owner's answer to the design doc's Q4); the answer says so, and the
console shows it. The agent's own deploy file is trusted: a key it references by the same name as a screen key resolves
to the screen's key (`ChainedSecrets`), and the supervisor serves that provider only when the key was sealed for its
address (`appliance.py:_close_keyless_providers`). A provider of the agent's own with no key on the appliance is
closed in each start's copy, and `GET` names it (`keyless`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

import yaml
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.exceptions import HTTPException

from agentogami.contracts import SecretRef, SecretUnavailable
from agentogami.hosts.owner_access import OwnerAccess, _UNSAFE, _write_whole, same_origin
from agentogami.hosts.provider_keys import ProviderKeys
from agentogami.kernel.compose.validation import MINIMUM_CONTEXT_LENGTH

__all__ = ["PROVIDERS", "EXIT_RESTART", "MODEL_OVERLAY_VAR", "model_router", "request_restart", "restart_requested",
           "served_name"]

logger = logging.getLogger(__name__)

MODEL_OVERLAY_VAR = "AGENTOGAMI_MODEL_OVERLAY"
EXIT_RESTART = 75  # the host stopped on purpose so the supervisor starts it on new settings (EX_TEMPFAIL)
# The agent's own providers the appliance holds no key for, closed in this start's copy (`appliance.py`
# KEYLESS_VAR, a test keeps the two equal): the screen says so, since their calls are refused inside the container.
KEYLESS_VAR = "AGENTOGAMI_APPLIANCE_KEYLESS"
# docs/REFERENCE-PARAMETERS.md, "Agent appliance".
DEFAULT_MAX_OUTPUT = 8192  # the exports' own role output limit (agent.yaml models.main.max_output_tokens)
RESTART_DELAY_S = 0.5  # the 202 goes out before the stop begins
PRICE_SOURCE = "genai-prices 0.0.71 bundled data, read by the model screen"
_RESTART = threading.Event()


def restart_requested() -> bool:
    return _RESTART.is_set()


def request_restart() -> None:
    """Ask for this host's clean exit to be `EXIT_RESTART`, so the supervisor starts it again instead of counting the
    exit as a crash. The console's restore asks for it too (step 8): the supervisor puts the backup back in between,
    with the agent not running."""
    _RESTART.set()


@dataclass(frozen=True)
class Choice:
    label: str
    wire: str
    base_url: str | None  # None: the owner gives it
    prices_id: str | None  # genai-prices' provider id; None: the owner gives the numbers
    server: str = "gateway"
    needs_key: bool = True
    fixed: bool = False  # the address is the provider's own and cannot be changed


PROVIDERS: dict[str, Choice] = {
    "anthropic": Choice("Anthropic (Claude)", "anthropic", "https://api.anthropic.com", "anthropic", fixed=True),
    "openai": Choice("OpenAI", "openai", "https://api.openai.com/v1", "openai", fixed=True),
    "gemini": Choice("Google Gemini", "openai", "https://generativelanguage.googleapis.com/v1beta/openai", "google",
                     fixed=True),
    "openrouter": Choice("OpenRouter", "openai", "https://openrouter.ai/api/v1", "openrouter", fixed=True),
    "compatible": Choice("Another OpenAI-compatible API", "openai", None, None),
    "local": Choice("A local model (Ollama)", "openai", "http://host.docker.internal:11434/v1", None, server="ollama",
                    needs_key=False),
}
SERVED_PREFIX = "owner-"  # the screen's providers in the deploy file: never a name of the agent's own
# A window the price data gives that the gateway cannot serve: Claude Sonnet 4.5's 1M context is a beta behind a header
# the gateway never sends (the current Claude models serve 1M by default; the claude-api reference, 2026-10-06).
# docs/REFERENCE-PARAMETERS.md, "Agent appliance".
WINDOW_LIMITS = {("anthropic", "claude-sonnet-4-5"): 200_000}


def key_name(provider: str) -> str:
    return f"{provider}_key"


def served_name(provider: str) -> str:
    return SERVED_PREFIX + provider


# A key goes into an HTTP header, which holds printable ASCII alone: a key pasted from a PDF or a rich-text editor with
# a look-alike, an invisible character or a line break is refused, never changed (hermes-agent@0a374d16
# hermes_cli/config.py:_check_non_ascii_credential strips them and warns; a silently changed key is a wrong key).
_Key = Annotated[str, StringConstraints(strip_whitespace=True, min_length=8, max_length=4096, pattern=r"^[!-~]+$")]
NO_KEY = "no-key-required"  # a keyless server's placeholder (hermes-agent tui_gateway/server.py:_probe_credentials)
_Url = Annotated[str, StringConstraints(pattern=r"^https?://[^\s/@?#]+(/[^\s?#]*)?$", max_length=512)]
# The deploy file's model-name rule (`kernel/compose/deploy.py` _Name), extended to accept `:tag` wire IDs
# (such as Ollama's `qwen3:14b` or `nomic-embed-text:latest`), which map to a clean logical slug in `deploy/<env>.yaml`
# plus a wire-ID entry in `deploy/<env>.route.yaml` when served on a local server.
_Model = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}$")]


class _KeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    key: _Key
    base_url: _Url | None = None


class _TestBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    provider: str
    base_url: _Url | None = None
    key: _Key | None = None
    model: _Model | None = None
    live: bool = False
    role: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]+$", max_length=64)] | None = None  


class _Prices(BaseModel):
    """The owner's own numbers, in the currency's units per million tokens, for a model the price data does not name."""
    model_config = ConfigDict(extra="forbid")
    input: Annotated[Decimal, Field(ge=0, le=10_000, decimal_places=6)]
    output: Annotated[Decimal, Field(ge=0, le=10_000, decimal_places=6)]


class _RoleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str
    model: _Model
    base_url: _Url | None = None
    window: Annotated[int, Field(ge=MINIMUM_CONTEXT_LENGTH, le=10_000_000)] | None = None
    max_output: Annotated[int, Field(ge=1, le=1_000_000)] | None = None
    prices: _Prices | None = None


def _micro(amount: Decimal) -> int:
    return int((amount * 1_000_000).to_integral_value())


def _highest(price: Any) -> Decimal | None:
    """A flat price, or the highest tier of a tiered one: the budget never counts a request as cheaper than it is."""
    if price is None:
        return None
    tiers = getattr(price, "tiers", None)
    if tiers is not None:
        return max([Decimal(price.base), *(Decimal(t.price) for t in tiers)])
    return Decimal(price)


def model_facts(choice: Choice, model: str, *, window: int | None, prices: _Prices | None, max_output: int,
                today: date | None = None) -> dict:
    """The deploy file's facts for `model` (the module docstring). Raises ValueError with the owner's fix."""
    today = today or datetime.now(timezone.utc).date()
    named = None
    if choice.prices_id is not None:
        from genai_prices import data_snapshot

        try:
            _, info = data_snapshot.get_snapshot().find_provider_model(model, None, choice.prices_id, None)
        except LookupError:
            info = None
        if info is not None and info.id != model:  # matched by a prefix: another model's numbers, never this one's
            named, info = info.id, None
        if info is not None:
            price = info.get_prices(datetime.now(timezone.utc))
            input_, output = _highest(price.input_mtok), _highest(price.output_mtok)
            if input_ is None or output is None:
                raise ValueError(f"the price data for {model} is incomplete: choose another model")
            if not info.context_window and window is None:
                raise ValueError(f"the price data has no context window for {model}: give it (window)")
            served = min(w for w in (info.context_window, WINDOW_LIMITS.get((choice.wire, model)), window) if w)
            cache_read = _highest(price.cache_read_mtok)
            cache_write = _highest(price.cache_write_mtok)
            return {"window": served, "max_output": max_output,
                    "prices": {"currency": "USD", "input": _micro(input_), "output": _micro(output),
                               # without a cache price, its input price: never counted as cheaper than it is
                               "cache_read": _micro(cache_read if cache_read is not None else input_),
                               "cache_write": _micro(cache_write if cache_write is not None else input_)},
                    "price_source": PRICE_SOURCE, "price_date": today.isoformat()}
    if window is None or prices is None:
        hint = f"the price data names it {named}; use that name, or " if named else ""
        raise ValueError(f"no price data for {model}: {hint}give its context window and its prices per million tokens")
    window = min(window, WINDOW_LIMITS.get((choice.wire, model), window))
    return {"window": window, "max_output": max_output,
            "prices": {"currency": "USD", "input": _micro(prices.input), "output": _micro(prices.output),
                       "cache_read": _micro(prices.input), "cache_write": _micro(prices.input)},
            "price_source": f"entered by the owner on {today.isoformat()}", "price_date": today.isoformat()}


def embedding_named_by(service: str | None) -> str | None:
    """The screen's provider that calls the knowledge search's model by its name: the service the route the
    agent was shipped with is, when it is OpenRouter or OpenAI. Any other route names its models its own way, so only
    the owner's own server may take its model, and untested. The rule trusts the deploy file's provider names, as the
    keys do."""
    return service if service in ("openrouter", "openai") else None


def shipped_route(deploy: dict, served: str, name: str) -> str:
    """The route the agent was shipped with for the model `name`: the role's own when it has not moved, else the one of
    the agent's own providers (still in the copy, closed or not) that lists it, so a move to the owner's own server
    can still go back to it."""
    if not served.startswith(SERVED_PREFIX):
        return served
    own = sorted(provider for provider, value in (deploy.get("providers") or {}).items()
                 if not provider.startswith(SERVED_PREFIX) and name in ((value or {}).get("models") or {}))
    return own[0] if own else served.removeprefix(SERVED_PREFIX)


def embedding_facts(spec: dict, deploy: dict, provider: str, model: str) -> tuple[dict, bool]:
    """The facts for a move of the embedding role, and whether the agent was tested with it there: only
    the model it embeds with now, by the same name, since the knowledge store's index records the model by that name
    and refuses a vector of another (`knowledge_load.py`, the store's `_checked_vector`); only on the provider that
    calls it so, or the owner's own OpenAI-compatible server (never counted as tested: it may answer the name with
    another model); and the facts the agent already has for that model, never new ones. Raises ValueError. The
    provider must be OpenAI-compatible as well, which the host's own checks refuse otherwise
    (`kernel/compose/validation.py`, "embedding requires an OpenAI-compatible provider")."""
    served, _, name = str(((spec.get("models") or {}).get("embedding") or {}).get("model") or "").partition(":")
    if not name or model != name:
        raise ValueError(f"the knowledge search moves only to the model it uses now, {name}: another model needs the "
                         "knowledge embedded again")
    named_by = embedding_named_by(shipped_route(deploy, served, name))
    if provider not in (named_by, "compatible"):
        where = f"{PROVIDERS[named_by].label}, or to another" if named_by else "another"
        raise ValueError(f"{PROVIDERS[provider].label} does not call the knowledge search's model {name}: move it to "
                         f"{where} OpenAI-compatible API that does")
    known = (((deploy.get("providers") or {}).get(served) or {}).get("models") or {}).get(name)
    if not isinstance(known, dict):
        raise ValueError(f"the agent has no facts for {name}")
    if provider == "compatible":   # the owner's own server: the agent's numbers, said to be the agent's
        return {**known, "price_source": f"the agent's own facts for {name}, copied for the owner's server"}, False
    return dict(known), True


def apply_overlay(spec: dict, deploy: dict, overlay: dict) -> None:
    """The overlay's providers into the deploy file and its roles into the agent file (the supervisor does the same)."""
    providers = deploy.setdefault("providers", {})
    for name, provider in (overlay.get("providers") or {}).items():
        providers[name] = provider
    models = spec.setdefault("models", {})
    for role, target in (overlay.get("roles") or {}).items():
        models.setdefault(role, {})["model"] = target


def check_candidate(settings: Any, root: Path, env: str, spec: dict, deploy: dict, secrets: Any,
                    route_models: dict | None = None) -> None:
    """The host's own start checks (`start_checks.check_start`) on a copy of the client with `spec` and `deploy`; raises
    what a start would refuse with, so a stored overlay is one the next start accepts. The client's tool modules are
    already on the path (the overlay changes models and providers alone)."""
    from agentogami.hosts.client import load_client
    from agentogami.hosts.start_checks import check_start

    with tempfile.TemporaryDirectory(prefix="model-candidate-") as folder:
        copy = Path(folder) / "client"
        shutil.copytree(root, copy)
        (copy / "agent.yaml").write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
        (copy / "deploy" / f"{env}.yaml").write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
        if route_models:
            route_path = copy / "deploy" / f"{env}.route.yaml"
            existing_routes = (yaml.safe_load(route_path.read_text(encoding="utf-8")) or {}).get("models") or {} if route_path.is_file() else {}
            merged_routes = {**existing_routes, **route_models}
            route_path.write_text(yaml.safe_dump({"models": merged_routes}, sort_keys=False), encoding="utf-8")
        check_start(settings, load_client(copy, env), None, secrets)


def model_router(owner: OwnerAccess, keys: ProviderKeys, secrets: Any, *, settings: Any, client_root: Path, env: str,
                 overlay_path: Path, stop: asyncio.Event | None, environ: Any = None) -> APIRouter:
    environ = os.environ if environ is None else environ
    router = APIRouter(prefix="/api/owner/models")
    write_lock = asyncio.Lock()
    previous_path = overlay_path.with_name(overlay_path.stem + ".previous.json")
    refused_path = overlay_path.with_name(overlay_path.stem + ".refused.json")

    def require_owner(request: Request) -> None:
        if request.method in _UNSAFE and not same_origin(request):
            raise HTTPException(403, "cross-site request refused")
        if not owner.owner_signed_in(request):
            raise HTTPException(401, "sign in as the owner first")

    def choice_of(provider: str) -> Choice:
        choice = PROVIDERS.get(provider)
        if choice is None:
            raise HTTPException(404, "no such provider")
        return choice

    def address_of(choice: Choice, base_url: str | None) -> str:
        """The one address a provider's key may be sent to (the module docstring)."""
        if choice.fixed:
            if base_url is not None and base_url.rstrip("/") != choice.base_url:
                raise HTTPException(422, f"{choice.label} is served at its own address, which cannot be changed")
            return choice.base_url
        address = (base_url or choice.base_url or "").rstrip("/")
        if not address:
            raise HTTPException(422, "give the provider's address (base_url)")
        return address

    def current() -> tuple[dict, dict]:
        spec = yaml.safe_load((client_root / "agent.yaml").read_text(encoding="utf-8")) or {}
        deploy = yaml.safe_load((client_root / "deploy" / f"{env}.yaml").read_text(encoding="utf-8")) or {}
        return spec, deploy

    def stored_overlay() -> dict:
        overlay = json.loads(overlay_path.read_text(encoding="utf-8")) if overlay_path.exists() else {}
        base = {"version": 1, "providers": dict(overlay.get("providers") or {}), "roles": dict(overlay.get("roles") or {})}
        if overlay.get("route_models"):
            base["route_models"] = dict(overlay["route_models"])
        return base

    def in_use(name: str) -> bool:
        """Whether a provider served now, or after the pending restart, sends the key `name`."""
        providers = [*((current()[1].get("providers") or {}).values()), *stored_overlay()["providers"].values()]
        return any(((provider or {}).get("api_key") or {}).get("secret") == name for provider in providers)

    @router.get("")
    async def state(request: Request) -> JSONResponse:
        require_owner(request)
        spec, deploy = current()
        stored = {item["name"]: item for item in keys.names()}
        providers = []
        for name, provider in (deploy.get("providers") or {}).items():
            ref = (provider.get("api_key") or {}).get("secret", "")
            providers.append({"name": name, "wire": provider.get("wire"), "base_url": provider.get("base_url"),
                              "models": sorted((provider.get("models") or {}).keys()), "screen": name.startswith(SERVED_PREFIX),
                              "key_set": ref in stored, "key_hint": stored.get(ref, {}).get("hint")})
        roles = {role: (value or {}).get("model") for role, value in (spec.get("models") or {}).items()}
        set_aside = None
        if refused_path.exists():
            try:
                set_aside = json.loads(refused_path.read_text(encoding="utf-8")).get("roles")
            except (OSError, ValueError, AttributeError):
                set_aside = None
        return JSONResponse({
            "catalog": [{"id": key, "label": c.label, "wire": c.wire, "base_url": c.base_url, "fixed_address": c.fixed,
                         "needs_key": c.needs_key, "key_set": keys.has(key_name(key)),
                         "key_hint": stored.get(key_name(key), {}).get("hint"), "key_address": keys.address(key_name(key))}
                        for key, c in PROVIDERS.items()],
            "roles": roles, "changeable_roles": sorted(roles),
            "providers": providers, "set_aside": set_aside, "restarting": _RESTART.is_set(),
            # closed: a provider of the agent's own with no key on this appliance, which answers nothing
            "keyless": sorted(name for name in (environ.get(KEYLESS_VAR) or "").split(",") if name)},
            headers={"Cache-Control": "no-store"})

    @router.put("/keys/{provider}")
    async def set_key(provider: str, request: Request, body: _KeyBody) -> Response:
        require_owner(request)
        address = address_of(choice_of(provider), body.base_url)
        await keys.set(key_name(provider), body.key, address)
        return Response(status_code=204)

    @router.delete("/keys/{provider}")
    async def delete_key(provider: str, request: Request) -> Response:
        require_owner(request)
        choice_of(provider)
        if in_use(key_name(provider)):
            raise HTTPException(409, "the agent uses this key: move its roles to another provider first")
        if not await keys.delete(key_name(provider)):
            raise HTTPException(404, "no key set for this provider")
        return Response(status_code=204)

    async def stored_key(provider: str, choice: Choice, address: str) -> str | None:
        """The stored key, only at its own address; None for a keyless server without one for this address (a token
        set for its old address is never sent to a new one)."""
        name = key_name(provider)
        if keys.has(name) and (keys.address(name) == address or choice.needs_key):
            if keys.address(name) != address:
                raise HTTPException(422, "the stored key was set for another address: paste the key, or set it for "
                                         "this address")
            try:
                return (await keys.resolve(SecretRef(secret=name))).reveal()
            except SecretUnavailable:
                raise HTTPException(422, "the stored key does not open: set it again") from None
        if choice.needs_key:
            raise HTTPException(422, "no key: paste one, or set the provider's key first")
        return None

    def sent_as(role: str | None) -> dict[str, Any]:
        """The live check is sent as a run of `role` would be: the deployment's thinking level for it
        (`thinking_levels.py`; none set: the provider's default) and its output limit. No role: the exports' limit."""
        spec, deploy = current()
        if role is None:
            return {"thinking": None, "max_output_tokens": DEFAULT_MAX_OUTPUT}
        if role not in (spec.get("models") or {}):
            raise HTTPException(404, "the agent has no such role")
        from agentogami.hosts.thinking_levels import ThinkingLevelsRefused, load_thinking_levels

        try:
            level = load_thinking_levels(client_root, env, deploy).get(role)
        except ThinkingLevelsRefused as refused:
            raise HTTPException(422, str(refused)) from None
        return {"thinking": level,
                "max_output_tokens": (spec["models"][role] or {}).get("max_output_tokens") or DEFAULT_MAX_OUTPUT}

    @router.post("/test")
    async def test(request: Request, body: _TestBody) -> JSONResponse:
        require_owner(request)
        choice = choice_of(body.provider)
        address = address_of(choice, body.base_url)
        key = body.key if body.key is not None else await stored_key(body.provider, choice, address)
        from agentogami.kernel.gateway.probe import probe_provider

        # A local Ollama model is checked against the floor every model of this screen has: Ollama is not told a window
        # (its OpenAI-compatible endpoint takes none from a request), so what it gives the model is read and compared.
        required = {"window": MINIMUM_CONTEXT_LENGTH} if choice.server == "ollama" else {}
        steps = await probe_provider(choice.wire, address, key, model=body.model, live=body.live,
                                     server=choice.server, **required, **sent_as(body.role))
        logger.info("model screen check of %s: %s", body.provider, ", ".join(f"{s.step} {s.outcome}" for s in steps))
        return JSONResponse({"ok": all(s.ok for s in steps), "steps": [s.as_json() for s in steps]},
                            headers={"Cache-Control": "no-store"})

    @router.put("/roles/{role}")
    async def set_role(role: str, request: Request, body: _RoleBody) -> JSONResponse:
        require_owner(request)
        choice = choice_of(body.provider)
        spec, deploy = current()
        if role not in (spec.get("models") or {}):
            raise HTTPException(404, "the agent has no such role")
        address = address_of(choice, body.base_url)
        if ":" in body.model and choice.server not in ("ollama", "vllm"):
            raise HTTPException(422, "colon-tagged model names (such as qwen3:14b) are supported on local Ollama/vLLM servers only")
        from agentogami.kernel.gateway.catalog import logical_model_slug

        logical_name = logical_model_slug(body.model) if ":" in body.model else body.model
        requested = (spec["models"][role] or {}).get("max_output_tokens")
        try:
            facts, tested = (embedding_facts(spec, deploy, body.provider, body.model) if role == "embedding" else
                             (model_facts(choice, body.model, window=body.window, prices=body.prices,
                                          max_output=body.max_output or requested or DEFAULT_MAX_OUTPUT), False))
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        placeholder = await stored_key(body.provider, choice, address) is None  # a keyless server without a key
        async with write_lock:
            if _RESTART.is_set():
                raise HTTPException(409, "the agent is restarting on the last change: try again in a moment")
            overlay = stored_overlay()
            for name in overlay["providers"]:  # this start's copy holds them: the candidate is the bundle's plus the new
                (deploy.get("providers") or {}).pop(name, None)
            served = served_name(body.provider)
            existing = overlay["providers"].get(served)
            models = dict(existing.get("models") or {}) if existing and existing.get("base_url") == address else {}
            models[logical_name] = facts
            overlay["providers"][served] = {
                "wire": choice.wire, "base_url": address, "api_key": {"secret": key_name(body.provider)},
                "models": models, **({"server": choice.server} if choice.server != "gateway" else {})}
            # W11a: a designed agent's summarizer (its compaction) is on the main model unless the owner set it
            # apart; moving `main` moves it too, or the host would still want the first provider's key.
            models_now = spec.get("models") or {}
            follows = role == "main" and "summarizer" in models_now and (
                overlay["roles"].get("summarizer") or (models_now["summarizer"] or {}).get("model")) == (
                overlay["roles"].get("main") or (models_now.get("main") or {}).get("model"))
            overlay["roles"][role] = f"{served}:{logical_name}"
            if follows:
                overlay["roles"]["summarizer"] = overlay["roles"][role]
            used = {target.partition(":")[0] for target in overlay["roles"].values()}
            overlay["providers"] = {name: value for name, value in overlay["providers"].items() if name in used}
            route_map = dict(overlay.get("route_models") or {})
            if ":" in body.model:
                prov_routes = dict(route_map.get(served) or {})
                prov_routes[logical_name] = body.model
                route_map[served] = prov_routes
            elif served in route_map and logical_name in (route_map.get(served) or {}):
                prov_routes = dict(route_map[served])
                prov_routes.pop(logical_name, None)
                if prov_routes:
                    route_map[served] = prov_routes
                else:
                    route_map.pop(served, None)
            route_map = {k: v for k, v in route_map.items() if k in used and v}
            if route_map:
                overlay["route_models"] = route_map
            else:
                overlay.pop("route_models", None)
            apply_overlay(spec, deploy, overlay)
            try:
                if route_map:
                    await asyncio.to_thread(check_candidate, settings, client_root, env, spec, deploy, secrets, route_map)
                else:
                    await asyncio.to_thread(check_candidate, settings, client_root, env, spec, deploy, secrets)
            except Exception as error:  # noqa: BLE001 - the host's own refusal, one line, never a value
                from agentogami.contracts import SpecRejected
                from agentogami.hosts.refusals import REFUSED, refusal_for

                if isinstance(error, SpecRejected):  # the first reason: names and rules only (a deploy file holds refs)
                    refusals = (error.args[0] if error.args and isinstance(error.args[0], dict) else {}).get("refusals") or []
                    first = refusals[0] if refusals else None
                    reason = (first.get("message") if isinstance(first, dict) else first) or "the agent's checks refused it"
                    raise HTTPException(422, f"the agent would not start with it: {str(reason)[:300]}") from None
                if isinstance(error, REFUSED):
                    raise HTTPException(422, f"the agent would not start with it: {refusal_for(error, None).why}") from None
                raise
            if placeholder:  # the host resolves every provider's key at start, and the OpenAI client sends one
                await keys.set(key_name(body.provider), NO_KEY, address)
            if overlay_path.exists():  # the way back if the host refuses to start on the new one (appliance.py)
                await asyncio.to_thread(shutil.copyfile, overlay_path, previous_path)
            else:
                previous_path.unlink(missing_ok=True)
            await asyncio.to_thread(_write_whole, overlay_path, json.dumps(overlay, indent=1, sort_keys=True) + "\n")
            refused_path.unlink(missing_ok=True)  # the owner has moved on from a change that was set aside
            request_restart()
        logger.warning("model screen: role %s now uses %s:%s; restarting the agent", role, served, body.model)
        if stop is not None:
            asyncio.get_running_loop().call_later(RESTART_DELAY_S, stop.set)
        return JSONResponse({"role": role, "model": f"{served}:{body.model}", "restarting": True,
                             "tested_with_agent": tested}, status_code=202)

    return router
