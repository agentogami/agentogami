"""phase 2 (docs/refactor/specs/model-route.md §2): the model ids of a served agent's direct route.

The Go live deployer rewrites a routed agent's provider rows to the route's endpoint (`golive_deployer._route_rows`) and writes the
route's own model ids beside the deploy file, in `deploy/<env>.route.yaml`:

    models:                      # provider row -> the spec's model name -> the id this route's provider serves it as
      anthropic: {claude-sonnet-4-6: anthropic.claude-sonnet-4-6}

so the spec's roles keep naming `provider:model` (the spec and its hash are what was built and tested) and the deploy file's schema is
unchanged (CONTRACTS stays 9.1.0); only the id a request carries is the route's. The composer sends it (`Composer(_model_ids=...)`).

An agent that runs on its owner's own provider key gets the same file for its chat rows, which point at the platform's egress
proxy (`.../internal/byok-egress/<workspace>/<provider>`): their models are sent as the owner's chosen model id.

Checked at start, against the deploy file, each refusal one line naming the place: a row or a model the deploy file does not have, a
row that is no direct route (nor the egress proxy) (`kernel/gateway/provider_routes.direct_route`), an id the route's provider would refuse (`model_scope`), and
a direct row's model with no id here whose own name is no valid id either. A phase-1 image ignores the file; its gateway client then
reaches a direct endpoint with the wrong header and model name and is refused there: fail closed, never the gateway.
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Annotated, Any

import yaml
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from agentogami.hosts.client import DeployFileRefused
from agentogami.kernel.gateway import provider_routes

__all__ = ['RouteModelsRefused', 'load_route_models', 'route_models_file']

_Id = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=200)]
_LOCAL_WIRE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}$")
# A served agent that runs on its owner's own key: its chat rows point at the platform's egress proxy (`byok_egress.py`), and its
# models are sent as the owner's chosen model id (`golive_deployer._byok_rows`).
_BYOK_EGRESS = re.compile(r"^https?://[^\s/@?#]+(/[^\s?#]*)?/internal/byok-egress/ws_[0-9a-f]{12}/[a-z0-9_-]{1,64}$")


class _RouteModelsFile(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, hide_input_in_errors=True)
    models: dict[str, dict[str, _Id]] = {}


class RouteModelsRefused(DeployFileRefused):
    """The route file does not fit the deploy file: where, and why (names of rows and models, never a key; the host's start
    line and `agentogami check` both say it)."""

    rule = 'route-models'


def route_models_file(root: Path, env: str) -> Path:
    return Path(root) / 'deploy' / f'{env}.route.yaml'


def load_route_models(root: Path | None, env: str, deploy: Any, spec: Any = None) -> dict[str, dict[str, str]]:
    """`{provider: {model: route id}}` for `deploy`'s direct rows, or `RouteModelsRefused`. No file and no direct row is `{}`. With
    `spec`, its `embedding` role on a direct row is refused too (spec section 9 Q3: Mantle and Foundry serve no embeddings)."""
    where = f'deploy/{env}.route.yaml'
    mapping: dict[str, dict[str, str]] = {}
    path = None if root is None else route_models_file(root, env)
    if path is not None and path.is_file():
        try:
            raw = yaml.safe_load(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            raise RouteModelsRefused(where, 'is not readable YAML') from None
        if not isinstance(raw, dict):
            raise RouteModelsRefused(where, 'must be a mapping')
        try:
            mapping = {name: dict(models) for name, models in _RouteModelsFile.model_validate(raw).models.items()}
        except ValidationError as refused:
            first = refused.errors(include_url=False, include_input=False, include_context=False)[0]
            raise RouteModelsRefused(f'{where}:{".".join(str(part) for part in first["loc"]) or "(file)"}',
                                     f'is refused: {first["msg"]}') from None
    for name, models in mapping.items():
        provider = deploy.providers.get(name)
        if provider is None:
            raise RouteModelsRefused(f'{where}:models.{name}', 'names a provider the deploy file does not have')
        route = _route(f'{where}:models.{name}', provider.base_url)
        is_local = getattr(provider, 'server', 'gateway') in ('ollama', 'vllm')
        is_egress = _BYOK_EGRESS.fullmatch(provider.base_url) is not None
        if route is None and not is_local and not is_egress:
            raise RouteModelsRefused(f'{where}:models.{name}', 'is not a direct route or the owner\'s own key in the deploy file')
        for model, model_id in models.items():
            if model not in provider.models:
                raise RouteModelsRefused(f'{where}:models.{name}.{model}', 'names a model the deploy file does not have')
            if route is not None:
                _scope(f'{where}:models.{name}.{model}', route, model_id)
            elif not _LOCAL_WIRE_ID.fullmatch(model_id):
                raise RouteModelsRefused(
                    f'{where}:models.{name}.{model}',
                    'wire model id must be printable ASCII without spaces or control characters',
                )
    for name, provider in deploy.providers.items():
        route = _route(f'deploy/{env}.yaml:providers.{name}', provider.base_url)
        if route is None:
            continue
        for model in provider.models:
            if model not in mapping.get(name, {}):
                try:
                    provider_routes.model_scope(route.kind, model, geo_allowed=True)
                except provider_routes.RouteRefused:
                    raise RouteModelsRefused(f'deploy/{env}.yaml:providers.{name}.models.{model}',
                                             f'is on a direct route and has no route model id ({where})') from None
    embedding = None if spec is None else (getattr(spec, 'models', None) or {}).get('embedding')
    for model in () if embedding is None else (embedding.model, *(embedding.fallback or ())):
        name = str(model).partition(':')[0]
        provider = deploy.providers.get(name)
        if provider is not None and _route(f'deploy/{env}.yaml:providers.{name}', provider.base_url) is not None:
            raise RouteModelsRefused('agent.yaml:models.embedding', 'is on a direct route, which serves no embeddings')
    return mapping


def _route(where: str, base_url: str) -> provider_routes.DirectRoute | None:
    try:
        return provider_routes.direct_route(base_url)
    except provider_routes.RouteRefused as refused:
        raise RouteModelsRefused(where, str(refused)) from None


def _scope(where: str, route: provider_routes.DirectRoute, model_id: str) -> None:
    try:
        provider_routes.model_scope(route.kind, model_id, geo_allowed=True)
    except provider_routes.RouteRefused as refused:
        raise RouteModelsRefused(where, str(refused)) from None
