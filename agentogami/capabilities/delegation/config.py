"""04.61 / immutable delegation inputs, compiler helper shape unchanged.

Design10.4 governs spawning. This module grants nothing and reads no environment.
The existing compiler's capabilities.delegation.helpers rows retain their exact
fields; pinned child snapshots and allocation limits belong to later assembly.
"""
from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agentogami.contracts import Limits, SpecRef

# Spec04 brain-growth4.3: the root ledger must retain at least this reserve.
# This constant is not a balance observation or an admission authorization.
PARENT_RESERVE_PERCENT = 10


class HelperConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, revalidate_instances="always")

    name: str = Field(min_length=1)
    description: str = ""
    system_prompt: str = ""
    tools: tuple[str, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def _mapping(cls, value):
        return dict(value) if isinstance(value, Mapping) else value

    @field_validator("tools", mode="before")
    @classmethod
    def _tools(cls, value):
        # AgentSpec's JSON/compiler rows use lists; detach them before freezing.
        return tuple(value) if isinstance(value, (list, tuple)) else value


# Ported from hermes-agent@0a374d167 tools/delegate_tool_config.py:
# _get_max_concurrent_children (93-108), _get_child_timeout (139-149), with
# changes: immutable assembly inputs, strict refusal rather than mutable config,
# environment fallback or a fresh/unbounded child allowance. No invented caps.
class DelegationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, revalidate_instances="always")

    helpers: tuple[HelperConfig, ...] = ()
    allowed_specs: tuple[SpecRef, ...] = ()
    max_concurrent: int | None = Field(default=None, gt=0)
    sublimit: Limits | None = None
    timeout_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def _mapping(cls, value):
        # AgentSpec stores capability config as nested read-only mappings.
        return dict(value) if isinstance(value, Mapping) else value

    @field_validator("helpers", "allowed_specs", mode="before")
    @classmethod
    def _rows(cls, value):
        return tuple(value) if isinstance(value, (list, tuple)) else value

    @model_validator(mode="after")
    def _closed(self):
        if self.allowed_specs and (self.max_concurrent is None or self.sublimit is None):
            raise ValueError("enabled delegation requires explicit concurrency and sublimit")
        pins = [(ref.client_id, ref.name, ref.version) for ref in self.allowed_specs]
        if len(set(pins)) != len(pins):
            raise ValueError("a child version has one exact pinned snapshot")
        names = [helper.name for helper in self.helpers]
        if len(set(names)) != len(names):
            raise ValueError("each helper name is unique")
        return self
