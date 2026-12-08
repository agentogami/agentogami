"""04.63 typed inputs; only a trusted host may bind the kernel delegate."""
from agentogami.contracts import CapabilityParts
from .config import DelegationConfig


class DelegationDescriptor:
    id = 'delegation'
    version = '1.0.0'
    provides = frozenset({'delegation'})
    requires = frozenset()
    config_model = DelegationConfig
    kernel_compat = '>=0.1.0,<2.0.0'

    def build(self, ctx):
        from agentogami.capabilities.guidance import DELEGATION_GUIDANCE, stable
        return CapabilityParts(instructions=stable(DELEGATION_GUIDANCE))  # The delegate tool is the host's


descriptor = DelegationDescriptor()
