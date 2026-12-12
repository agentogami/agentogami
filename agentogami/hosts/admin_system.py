"""The admin panel's read-only Models and System cards: `GET /api/admin/models` and `GET /api/admin/system` ((4) and (5)).

**Models** shows, for each role the deployment's agent uses (`main`, `summarizer`, `embedding`, whatever the spec names, then the
deployment's `judge`), the provider and the model, the price per million tokens (input, output, cache read, cache write), the
context window and the output limit, all read from the composed config: the spec's `models` roles and the deploy file's provider
rows. Prices are integer micro-units in the file (`PricesSpec`) and USD per million tokens here (divided by 1,000,000); a model
priced in another currency shows `null` prices, never a wrong number. The judge is the deploy file's `roles.judge`, else the
agent's `main` role (`quality_judge.deployment_judge`). Nothing here is editable: the prices drive the cost records, so changing
one is a deploy (editing them live is a later decision).

Each row carries `fallback`: 0 for a role's own model, and `n` for the n-th model of its fallback chain (02.52, the gateway
tries them in that order when the role's model fails), each with the same fields from its own deploy row, right after its role's
row. The brain's chat roles name one since the owner's order of 2026-11-18. The judge has none (`Composer.evaluation_judge`).

**System** shows the build: the engine's short commit and its date (`a5db631c · 2026-11-04`) when the host knows them
(`AGENTOGAMI_ENGINE_COMMIT`, the 40-hex stamp a hosted build sets and `clients/brain/.../research.py:engine_commit` reads, and
`AGENTOGAMI_ENGINE_COMMIT_DATE`, `YYYY-MM-DD`), else the package version (a local checkout). The package version alone is never shown
next to a commit: it is not bumped per release and read as the release in production (owner, 2026-11-04). Then the contracts version, whether the host is
healthy (the same check as `GET /api/healthz`), and whether Google sign-in, web search and knowledge embeddings are CONFIGURED.
Those three are yes or no, decided by whether their secrets resolve to a usable value (the resolver's not-configured answer,
`SecretUnavailable`, or a placeholder, is no). Web search needs its API key only: the base URL falls back to the default when it
is not configured, and is no only when it is set but unusable. A secret's value is read to test it and dropped: the response carries no value, no
length and no prefix, and a failure's cause stays out of it.
"""
import datetime
import logging
import os
import re
import sys
from typing import TYPE_CHECKING, Any, Final

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from agentogami import __version__
from agentogami.contracts import CONTRACTS_VERSION, SecretErrorKind, SecretRef, SecretUnavailable

if TYPE_CHECKING:
    from agentogami.hosts.auth import Authenticator
    from agentogami.hosts.wiring import Kernel

__all__ = ["mount_system"]

logger = logging.getLogger(__name__)

_MICRO: Final = 1_000_000
_COMMIT = re.compile(r"[0-9a-f]{40}")
_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
SHORT_COMMIT: Final = 8   # NET-NEW (docs/REFERENCE-PARAMETERS.md, "Admin panel"): the digits of the commit the card shows


def _date(raw: str) -> str | None:
    """`YYYY-MM-DD` when it is a real calendar date (anything else, a time or a timezone included, is not shown)."""
    match = _DATE.fullmatch(raw.strip())
    if match is None:
        return None
    try:
        return datetime.date(*map(int, match.groups())).isoformat()
    except ValueError:
        return None


def version_text(environ: dict[str, str] | None = None) -> str:
    """The build the card shows: `<short commit> · <date>`, the commit alone without a valid date, else the package version."""
    env = os.environ if environ is None else environ
    commit = env.get("AGENTOGAMI_ENGINE_COMMIT", "").strip().lower()
    if not _COMMIT.fullmatch(commit):
        return __version__
    day = _date(env.get("AGENTOGAMI_ENGINE_COMMIT_DATE", ""))
    return f"{commit[:SHORT_COMMIT]} · {day}" if day else commit[:SHORT_COMMIT]


def _per_mtok(price: int, currency: str) -> float | None:
    return price / _MICRO if currency == "USD" else None


def _effective(spec: Any) -> Any:
    """`spec` with the operator's model route applied (`hosts/operator_routes.py`). Only the brain host's wiring loads and attaches a
    route; any other host (a served agent's) never imports the module for this read, and its spec is shown as it is."""
    routes = sys.modules.get("agentogami.hosts.operator_routes")
    return spec if routes is None else routes.effective(spec)


def model_rows(kernel: "Kernel") -> list[dict[str, Any]]:
    """One row per role, then one per model of its fallback chain, in order (the module docstring)."""
    deploy, spec = kernel.client.deploy, _effective(kernel.spec)
    refs = {role: (record.model, *record.fallback) for role, record in spec.models.items()}
    refs["judge"] = (deploy.roles.get("judge") or spec.models["main"].model,)
    rows = []
    for role, chain in refs.items():
        for position, ref in enumerate(chain):
            rows.append(_model_row(deploy, role, position, ref))
    return rows


def _model_row(deploy: Any, role: str, fallback: int, ref: str) -> dict[str, Any]:
    """The row of the model `ref` (`provider:model`), the role's own (`fallback` 0) or its `fallback`-th fallback."""
    provider, _, model = ref.partition(":")
    record = deploy.providers.get(provider)
    served = None if record is None else record.models.get(model)
    prices = None if served is None else served.prices
    return {
        "role": role, "fallback": fallback, "provider": provider, "model": model,
        "input_usd_per_mtok": None if prices is None else _per_mtok(prices.input, prices.currency),
        "output_usd_per_mtok": None if prices is None else _per_mtok(prices.output, prices.currency),
        "cache_read_usd_per_mtok": None if prices is None else _per_mtok(prices.cache_read, prices.currency),
        "cache_write_usd_per_mtok": None if prices is None else _per_mtok(prices.cache_write, prices.currency),
        "window": None if served is None else served.window,
        "max_output": None if served is None else served.max_output,
    }


async def configured(kernel: "Kernel", *refs: SecretRef, optional: tuple[SecretRef, ...] = ()) -> bool:
    """Whether every secret reference in `refs` resolves to a usable value (not unavailable, not empty, not a placeholder), and
    every one in `optional` is either not configured at all (`SecretErrorKind.NOT_CONFIGURED`: the feature has a default for it)
    or usable: an optional secret that IS set but unusable (a placeholder, a resolver failure other than not-configured) is no.
    The value is read to test it and never kept, returned or logged; a failure's cause is not logged either."""
    from agentogami.hosts.auth import has_usable_secret

    if not refs:
        return False
    for ref, must_exist in ((*(( r, True) for r in refs), *((r, False) for r in optional))):
        try:
            value = (await kernel.host.secrets.resolve(ref)).reveal()
        except SecretUnavailable as unavailable:
            if not must_exist and unavailable.kind is SecretErrorKind.NOT_CONFIGURED:
                continue
            return False
        except Exception:   # noqa: BLE001 - any resolver failure is "not configured"; its text may hold a name, not a value
            logger.warning("admin system: a secret reference could not be checked (%s)", type(ref).__name__)
            return False
        if not has_usable_secret(value):
            return False
    return True


async def system_view(kernel: "Kernel", authenticator: "Authenticator", request: Request) -> dict[str, Any]:
    from agentogami.hosts.api import host_is_healthy
    from agentogami.kernel.compose.deploy import WebDeploySpec

    deploy, spec = kernel.client.deploy, kernel.spec
    # Web search is on when the agent's spec selects the `web` capability (the brain's `'web': {}`) or the deploy file binds it. With no
    # binding the capability reads the default references (`WebDeploySpec()`, the same defaults `capabilities/web/descriptor.py` uses).
    web = deploy.capabilities.get("web")
    web_on = "web" in spec.capabilities or web is not None
    if not isinstance(web, WebDeploySpec):
        web = WebDeploySpec()
    embedding = spec.models.get("embedding")
    provider = None if embedding is None else deploy.providers.get(embedding.model.partition(":")[0])
    embeds = provider is not None and embedding.model.partition(":")[2] in provider.models
    return {
        "version": version_text(), "contracts_version": CONTRACTS_VERSION,
        "healthy": await host_is_healthy(request, kernel),
        "google_signin": authenticator.google is not None,
        # The key must be usable. The base URL is optional: unset, `WaterCrawlProvider._open` uses the accepted default origin;
        # set but unusable, the provider cannot open it, so that is no.
        "web_search": web_on and await configured(kernel, web.api_key, optional=(web.base_url,)),
        "knowledge_embeddings": embeds and await configured(kernel, provider.api_key),
        # SK-A3: whether this host has the Brain skills page (only the brain host does), so the console shows the section without
        # asking a route that answers 404 elsewhere
        "brain_skills": getattr(kernel, "_brain_skills", None) is not None,
        # The Models and keys page: how many key references a role uses have no usable key (Studio's Home and the Overview show the
        # operator one line while there is one). Only with the Studio product layer, where the page exists; else None.
        "keys_missing": await _keys_missing(kernel) if _products(request) is not None else None,
    }


def _products(request: Request) -> Any:
    state = getattr(getattr(request, "app", None), "state", None)
    return getattr(state, "products", None)


async def _keys_missing(kernel: "Kernel") -> int:
    from agentogami.hosts.admin_keys import keys_missing

    return await keys_missing(kernel)


def mount_system(router: APIRouter, kernel: "Kernel", authenticator: "Authenticator", owner: Any) -> None:
    @router.get("/models")
    async def models(principal: owner) -> JSONResponse:
        return JSONResponse({"source": "deploy file", "models": model_rows(kernel)})

    @router.get("/system")
    async def system(principal: owner, request: Request) -> JSONResponse:
        return JSONResponse(await system_view(kernel, authenticator, request), headers={"Cache-Control": "no-store"})
