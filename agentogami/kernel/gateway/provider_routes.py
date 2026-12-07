"""phase 2 (docs/refactor/specs/model-route.md §2, §3 item 4, §8): the quirks of the two direct model routes, here only (rule 8:
provider quirks live in the gateway; the Go live deployer's config checks import them from here).

A direct route is the anthropic wire on the pinned SDK's own client, and which one is decided by the deploy row's `base_url` host
alone, so no field is added to `ProviderSpec` or `DeployModelSpec` (the contracts stay 9.1.0):

- **Amazon Bedrock**, through its Mantle endpoint (`anthropic==0.117.0` `lib/bedrock/_mantle.py` L150:
  `https://bedrock-mantle.<region>.api.aws/anthropic`), the region read from the hostname, so the region a call goes to is the one
  the URL names (scope `region`);
- **Microsoft Foundry** (`lib/foundry.py` L171: `https://<resource>.services.ai.azure.com/anthropic/`), whose URL shows no region: the
  operator states it (scope `stated`).

A host that looks like either (the legacy Bedrock InvokeModel host, a Foundry host off `/anthropic`, a legacy Azure OpenAI host) but is
not that exact shape is refused, never sent to with the gateway's client. Every other host (the anthropic gateway, a local server, the
vendor) is no direct route and is built as before.

Model ids: a Bedrock id starts with `anthropic.`; a cross-region inference profile prefix (deepagents' table) is refused, `global.`
always (it names no region) and the others until the account card allows them, when the scope is `geo`.

Benchmark: hermes-agent@0a374d16 agent/anthropic_endpoints.py:_is_azure_anthropic_endpoint (L148-159) detects Azure by hostname; taken
as an exact host rule (its legacy `*.openai.azure.*` hosts are refused here). opencode@aec0b9a amazon-bedrock.ts:resolveModelID prefixes
ids silently and defaults to us-east-1: rejected, an id is used as written or refused.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, TypeAlias
from urllib.parse import urlsplit

__all__ = [
    "AZURE_REGION", "BEDROCK_MODEL_PREFIX", "BEDROCK_REGION", "GEO_PREFIXES", "DirectRoute", "Kind", "RefusedRule", "RouteRefused", "Scope",
    "azure_region", "bedrock_region", "direct_route", "foundry_base_url", "mantle_base_url", "model_scope", "provider_words",
]

Kind: TypeAlias = Literal["bedrock", "azure_foundry"]
Scope: TypeAlias = Literal["region", "geo", "stated"]

# NET-NEW (REFERENCE-PARAMETERS "Model routes"): the providers' own code shapes (`eu-central-1`, `us-gov-west-1`; `swedencentral`,
# `eastus2`, or an Azure data zone).
BEDROCK_REGION = re.compile(r"^[a-z]{2}(-gov)?-[a-z]+-[0-9]$")
AZURE_REGION = re.compile(r"^(?:[a-z]+[0-9]?|datazone:(?:eu|us))$")
# OBSERVED: deepagents@4394bcd libs/deepagents/deepagents/_models.py:_BEDROCK_REGIONAL_PREFIXES (L31).
GEO_PREFIXES = ("apac.", "amer.", "au.", "eu.", "global.", "jp.", "sa.", "us.", "us-gov.")
BEDROCK_MODEL_PREFIX = "anthropic."
ROUTE_PATH = "/anthropic"
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_RESOURCE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
_MANTLE_HOST = re.compile(r"^bedrock-mantle\.(?P<region>[^.]+)\.api\.aws$")
_FOUNDRY_SUFFIX = ".services.ai.azure.com"

_WORDS = {"bedrock": "Amazon Bedrock", "azure_foundry": "Microsoft Foundry"}


RefusedRule: TypeAlias = Literal["region", "resource", "host", "model_id", "global", "geo", "not_bedrock_id", "bedrock_id"]


class RouteRefused(ValueError):
    """A direct route or a model id this gateway does not send to. The message names the rule and the id or host (neither is a secret);
    `rule` names the rule alone, so a caller that must log no value (the Go live deployer) words it from the structure, not the text."""

    def __init__(self, message: str, rule: RefusedRule) -> None:
        super().__init__(message)
        self.rule = rule


@dataclass(frozen=True)
class DirectRoute:
    """The route a deploy row's `base_url` names: its kind, the URL without a trailing slash, and for Bedrock the hostname's region."""

    kind: Kind
    base_url: str
    region: str | None


def bedrock_region(region: str) -> str:
    if not isinstance(region, str) or not BEDROCK_REGION.fullmatch(region):
        raise RouteRefused("a Bedrock region is a code such as eu-central-1", "region")
    return region


def azure_region(region: str) -> str:
    if not isinstance(region, str) or not AZURE_REGION.fullmatch(region):
        raise RouteRefused("an Azure region is a code such as swedencentral, or datazone:eu", "region")
    return region


def mantle_base_url(region: str) -> str:
    """The Mantle endpoint of `region` (the SDK's own template, `_mantle.py` L150)."""
    return f"https://bedrock-mantle.{bedrock_region(region)}.api.aws{ROUTE_PATH}"


def foundry_base_url(resource: str) -> str:
    """The Foundry endpoint of `resource` (the SDK's own template, `foundry.py` L171)."""
    if not isinstance(resource, str) or not _RESOURCE.fullmatch(resource):
        raise RouteRefused("a Foundry resource is a lowercase name such as acme-eu", "resource")
    return f"https://{resource}{_FOUNDRY_SUFFIX}{ROUTE_PATH}"


def _looks_direct(host: str) -> bool:
    labels = host.split(".")
    aws = host.endswith((".api.aws", ".amazonaws.com")) and labels[0].startswith("bedrock")
    return aws or host.endswith(_FOUNDRY_SUFFIX) or host.endswith(".openai.azure.com")


def direct_route(base_url: str) -> DirectRoute | None:
    """The direct route `base_url` names, None for any other host, or `RouteRefused` for a host that looks like a direct route but
    is not exactly its shape (https, the default port, no credentials, query or fragment, the path `/anthropic`)."""
    parts = urlsplit(base_url.strip())
    host = (parts.hostname or "").lower()
    if host.endswith(".") and _looks_direct(host.rstrip(".")):
        # the same host written with its root dot would otherwise read as no direct route and go out on the gateway's shared client
        raise RouteRefused(f"{host} ends with a dot; write the endpoint's host as https://<host>/anthropic", "host")
    if not _looks_direct(host):
        return None
    shaped = (parts.scheme == "https" and parts.port is None and parts.username is None and not parts.query
              and not parts.fragment and parts.path.rstrip("/") == ROUTE_PATH)
    found = _MANTLE_HOST.fullmatch(host)
    if found is not None and shaped:
        region = bedrock_region(found["region"])
        return DirectRoute("bedrock", mantle_base_url(region), region)
    if host.endswith(_FOUNDRY_SUFFIX) and shaped:
        return DirectRoute("azure_foundry", foundry_base_url(host[: -len(_FOUNDRY_SUFFIX)]), None)
    raise RouteRefused(f"{host} is not a Bedrock Mantle or a Microsoft Foundry endpoint at https://<host>/anthropic", "host")


def model_scope(kind: Kind, model_id: str, *, geo_allowed: bool = False) -> Scope:
    """The scope a call to `model_id` on a `kind` route has, or `RouteRefused`: `region` (Bedrock, one region), `geo` (a Bedrock
    cross-region profile the account card allowed) or `stated` (Foundry, the operator's region)."""
    if not isinstance(model_id, str) or not _MODEL_ID.fullmatch(model_id):
        raise RouteRefused(f"{model_id!r} is not a model id", "model_id")
    prefix = next((item for item in GEO_PREFIXES if model_id.startswith(item)), None)
    if prefix == "global.":
        raise RouteRefused(f"{model_id} is a global profile, which names no region", "global")
    if prefix is not None and (kind != "bedrock" or not geo_allowed):
        raise RouteRefused(f"{model_id} is a geo profile ({prefix}), which the account card has not allowed", "geo")
    rest = model_id[len(prefix or ""):]
    if kind == "bedrock":
        if not rest.startswith(BEDROCK_MODEL_PREFIX) or len(rest) == len(BEDROCK_MODEL_PREFIX):
            raise RouteRefused(f"{model_id} is not a Bedrock Anthropic model id (anthropic.<model>)", "not_bedrock_id")
        return "geo" if prefix else "region"
    if rest.startswith(BEDROCK_MODEL_PREFIX):
        raise RouteRefused(f"{model_id} is a Bedrock id, not a Foundry deployment name", "bedrock_id")
    return "stated"


def provider_words(kind: Kind) -> str:
    """The provider's name as the route line shows it (spec §5: "Amazon Bedrock · eu-central-1 (one region)")."""
    return _WORDS[kind]
