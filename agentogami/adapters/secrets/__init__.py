"""Secrets: the implementations of `agentogami.contracts.SecretResolver` (work item 02.49; design section 4.4
L330, section 12.1 L1123, section 12.2 L1212-1223). `EnvSecretResolver` reads `AGENTOGAMI_SECRET_<NAME>`
(dev and CI); `VaultSecretResolver` resolves from `brain.ext.vault.Vault`, keeping its custody rules.
"""

from agentogami.adapters.secrets.env import EnvSecretResolver, variable_for
__all__ = ["EnvSecretResolver", "VaultSecretResolver", "variable_for"]


def __getattr__(name: str):
    # PEP 562 (05.49): the vault backend is the brain package's module (`brain.ext.vault`) until it moves down into the
    # core, so the resolver loads on first use and `agentogami.adapters.secrets` imports without that package.
    if name == "VaultSecretResolver":
        from agentogami.adapters.secrets.vault import VaultSecretResolver

        return VaultSecretResolver
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
