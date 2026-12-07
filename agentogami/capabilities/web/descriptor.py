"""04.49 installed READ capability (brain-growth4.8)."""
from __future__ import annotations

import os
from collections import OrderedDict

from pydantic import BaseModel, ConfigDict

from agentogami.contracts import CapabilityParts, SecretRef, ToolsetBinding


class WebConfig(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")


SEARCH_COST_VARIABLE = "AGENTOGAMI_WEB_SEARCH_COST_MICRO"


def search_cost_micro(environ=None):
    """The host's price of one web search in micro-units of the budget currency, or None (not metered). It is the
    host's own setting (the platform's deployer or stack), never the spec's config and never the model's: a client's export
    carries none, because the client pays WaterCrawl directly. A value that is not a whole number refuses the build."""
    raw = (os.environ if environ is None else environ).get(SEARCH_COST_VARIABLE, "").strip()
    if not raw:
        return None
    if not (raw.isascii() and raw.isdigit()):
        raise ValueError(f"{SEARCH_COST_VARIABLE} is not a whole number of micro-units")
    return int(raw)


class WebDescriptor:
    id = "web"
    version = "1.0.0"
    provides = frozenset({"web"})
    requires: frozenset[str] = frozenset()
    config_model = WebConfig
    kernel_compat = ">=0.1.0,<2.0.0"

    def __init__(self, *, client_factory=None):
        self._client_factory = client_factory
        self._counts = OrderedDict()  # root run id -> paid calls; shared by every backend this descriptor builds

    def build(self, ctx) -> CapabilityParts:
        WebConfig.model_validate(ctx.config)
        from agentogami.adapters.http.web import create_web_client
        from .adapter import WebBackend, make_web_tools
        from .http import WebToolset
        binding = ctx.binding
        backend = WebBackend(secret=ctx.secret, env=ctx.env,
            api_key=SecretRef.model_validate(binding.get("api_key", {"secret": "WATERCRAWL_API_KEY"})),
            base_url=SecretRef.model_validate(binding.get("base_url", {"secret": "WATERCRAWL_BASE_URL"})),
            timeout_s=binding.get("timeout_s", 30.0), max_redirects=binding.get("max_redirects", 5),
            search_cost_micro=search_cost_micro(), counts=self._counts)
        parts = make_web_tools(backend)
        [tools] = parts.toolsets
        factory = self._client_factory or create_web_client
        managed = WebToolset(tuple(tools.toolset.tools.values()), backend=backend,
            client_factory=lambda: factory(max_response_bytes=binding.get("max_response_bytes", 1_048_576)))
        from agentogami.capabilities.guidance import WEB_GUIDANCE, stable
        return parts.model_copy(update={"toolsets": (ToolsetBinding(toolset=managed, specs=tools.specs),),
                                        "instructions": stable(WEB_GUIDANCE)})  


descriptor = WebDescriptor()
