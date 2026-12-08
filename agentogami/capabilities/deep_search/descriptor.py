"""04.64 / explicit fixed web-child configuration; grants no authority."""
from pydantic import model_validator

from agentogami.capabilities.delegation.config import DelegationConfig
from agentogami.contracts import CapabilityParts


class DeepSearchConfig(DelegationConfig):
    @model_validator(mode="after")
    def _fixed_leaf(self):
        if not self.allowed_specs and not self.helpers and all(value is None for value in (
                self.max_concurrent, self.sublimit, self.timeout_s)):
            return self  # Explicit empty catalog configuration remains disabled.
        if len(self.allowed_specs) != 1 or self.max_concurrent != 1 or self.helpers:
            raise ValueError("deep search requires one pinned child, concurrency one and no helpers")
        return self


class DeepSearchDescriptor:
    id = "deep_search"
    version = "1.0.0"
    provides = frozenset({"deep_search"})
    requires = frozenset({"web"})
    config_model = DeepSearchConfig
    kernel_compat = ">=0.1.0,<2.0.0"

    def build(self, ctx):
        return CapabilityParts()


descriptor = DeepSearchDescriptor()
