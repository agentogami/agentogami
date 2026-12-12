"""Optional client services: the seam between the core host and a client's trusted host-side code (release.md row 05.49;
design 12.1, 4.5; the review's A1-01 and A1-02).

A client may bring services the core cannot know: its own store, its routes, the destinations its tools write through.
They are trusted host code (they take the host's ports). The distribution that brings them declares them as entry points in
the group `agentogami.services`: the brain's from the core (`agentogami.hosts.brain`), a client's own from its own package,
which still imports only `agentogami.api`. The entry's NAME is the tools module it serves, the one `agent.yaml` lists under
`tools.modules`; its VALUE is `module:callable`, the deps factory:

    [project.entry-points."agentogami.services"]
    "brain.kernel" = "agentogami.hosts.brain:host_brain_deps"
    "acme_agent.write_tools" = "acme_agent.services:host_deps"

The factory is `async def (settings, client, secrets, *, products=None)`. What it returns is the client's `ctx.deps` (a
`ClientServices` object also carries the product layer). `secrets` is a narrowed resolver, not the host's: it resolves
only the references the factory's module declares in `SECRETS = (SecretRef(secret="acme_token"), ...)` (`DeclaredSecrets`),
and refuses any other with `SecretUnavailable`. That guards a factory against resolving a reference by mistake. It is not a
security boundary: the factory is trusted code in the host's own process and could reach the host's resolver if it looked
for it ('s rule: no new security machinery). The factory should keep `secrets` and resolve at use, so a rotated secret
needs no restart.

The core finds entries with `importlib.metadata`, so an installed distribution declares them by its metadata, and a checkout
by the `*.dist-info` folder beside its sources. It names no client and imports nothing from one until an entry is
requested: a client whose agent file lists no served module gets no service, and the module imports nothing of a client or of
the brain. An entry of another client changes nothing for this one.

A host plugin is the other kind of entry in the same group: its NAME starts with `host:` (a module name cannot hold a colon, so
it never serves a tools module and no client requests it), and its VALUE is `module:callable`, a mount function the host calls
once, after its own routes, as `mount(app, kernel=..., authenticator=..., billing=...)`. It adds routes for every person of the
deployment (an operator's own trusted extension, installed into the host's environment), so a deployment with nothing installed
has none: `host_plugins()` and `mount_host_plugins()`.

    [project.entry-points."agentogami.services"]
    "host:acme_reports" = "acme_platform.routes:mount"

A host plugin may also bring the platform's billing: its entry's module then defines `billing_for(kernel)`, which returns the one
billing object (`hosts/billing_port.py`) or `None`. `billing_provider()` finds it. When one is installed it is the only billing
provider: `serve` builds the billing with it, and `create_app` mounts no billing routes of its own (the plugin's mount, handed the
billing object, mounts them), so two billings never mount side by side. Without one, nothing changes.

The product layer (the workspace store, the vault and Studio's routes) is the brain's. It is opened for the client one of
whose requested entries asks for it, by setting `PRODUCT_LAYER = True` in the entry's module (`agentogami.hosts.brain` does),
and for no other client: `brings_product_layer(client)`. Whether some entry exists in the process (`available()`) says
nothing about which client it is for, and the host never asks it.
"""

from __future__ import annotations

import importlib
import importlib.metadata
from dataclasses import dataclass
from typing import Any

from agentogami.contracts import Secret, SecretErrorKind, SecretRef, SecretUnavailable

__all__ = ["GROUP", "HOST_PLUGIN_PREFIX", "ClientServices", "DeclaredSecrets", "HostBoundServices", "ServiceEntry", "available",
           "billing_provider", "brings_product_layer", "check_client_services", "declared", "host_client_deps", "host_plugins",
           "mount_host_plugins", "requested"]

GROUP = "agentogami.services"
HOST_PLUGIN_PREFIX = "host:"


@dataclass(frozen=True)
class ServiceEntry:
    """One declared service: `serves` is the tools module it is for, `target` is `module:callable`."""

    serves: str
    target: str

    def load(self) -> Any:
        module, _, name = self.target.partition(":")
        if not module or not name:
            raise ValueError(f"service entry {self.serves!r}: {self.target!r} is not module:callable")
        return getattr(importlib.import_module(module), name)


def _entries() -> tuple[ServiceEntry, ...]:
    entries = {(entry.name, entry.value) for entry in importlib.metadata.entry_points(group=GROUP)}
    return tuple(ServiceEntry(*pair) for pair in sorted(entries))


def declared() -> tuple[ServiceEntry, ...]:
    """The client service entries every installed distribution (or checkout `*.dist-info`) declares, sorted by the module they
    serve. Host plugins (`host:` names) are not among them: `host_plugins()`."""
    return tuple(entry for entry in _entries() if not entry.serves.startswith(HOST_PLUGIN_PREFIX))


def host_plugins() -> tuple[ServiceEntry, ...]:
    """The host plugin entries (`host:<name>`) installed in this process, sorted by name."""
    return tuple(entry for entry in _entries() if entry.serves.startswith(HOST_PLUGIN_PREFIX))


def mount_host_plugins(app: Any, *, kernel: Any, authenticator: Any, billing: Any = None) -> tuple[str, ...]:
    """Call each host plugin's mount function on `app` (the module docstring) and return the names mounted. A plugin that fails
    to import or to mount raises: the host does not start with half of an extension the operator installed."""
    mounted = []
    for entry in host_plugins():
        entry.load()(app, kernel=kernel, authenticator=authenticator, billing=billing)
        mounted.append(entry.serves[len(HOST_PLUGIN_PREFIX):])
    return tuple(mounted)


def billing_provider() -> Any:
    """The `billing_for` of the installed host plugin that brings billing (the module docstring), or `None` when none does. Two such
    plugins are a configuration error: the host does not choose between them."""
    found = [(entry.serves, getattr(importlib.import_module(entry.target.partition(":")[0]), "billing_for", None))
             for entry in host_plugins()]
    providers = [(name, factory) for name, factory in found if callable(factory)]
    if len(providers) > 1:
        raise RuntimeError("more than one host plugin brings billing: " + ", ".join(name for name, _ in providers))
    return providers[0][1] if providers else None


def available() -> bool:
    """Whether any distribution declared an entry in this process. It says nothing about which client the entry is for, so
    the host never gates on it (see the module docstring); the test kit's harness reads it."""
    return bool(declared())


def requested(client: Any) -> tuple[ServiceEntry, ...]:
    """The entries a client asks for: those that serve a tools module its agent file lists."""
    modules = set(client.spec.tools.modules)
    return tuple(entry for entry in declared() if entry.serves in modules)


def brings_product_layer(client: Any) -> bool:
    """Whether a service this client asks for brings the product layer: the module of a requested entry sets
    `PRODUCT_LAYER = True`. A client that requests no entry, or only entries without the flag, has no product layer."""
    if getattr(client, "spec", None) is None:  # no client files (a stand-in kernel): nothing can ask for a service
        return False
    return any(getattr(importlib.import_module(entry.target.partition(":")[0]), "PRODUCT_LAYER", False) is True
               for entry in requested(client))


def check_client_services(settings: Any, client: Any) -> None:
    """Let each service a client asks for refuse a start it cannot serve: the module of its entry may define
    `check_client(settings, client)`, which raises `SettingsError` (the host prints the refusal and exits 2)."""
    for entry in requested(client):
        check = getattr(importlib.import_module(entry.target.partition(":")[0]), "check_client", None)
        if check is not None:
            check(settings, client)


# Pattern from hermes-agent@0a374d16 hermes_cli/plugins.py:PluginContext (L231: a plugin is given a facade of the manager,
# never the manager) and hermes_cli/plugins_discovery.py:ENTRY_POINTS_GROUP (L29: plugins found by an entry-point group),
# with changes: the facade is one narrowed `resolve`; the group's entries serve a tools module and run only for the client
# that lists it.
class DeclaredSecrets:
    """The resolver a client's services factory is given: it resolves the references its module declares and no other.

    A misuse guard for trusted, in-process client code, not a security boundary: a factory that resolves a reference it did
    not declare is refused, and the host's resolver is not asked. The host's resolver is held in the `resolve` closure, not in
    an attribute, so ordinary code does not stumble on it; code that looks for it (`resolve.__closure__`) finds it. A reference
    outside the declaration is `SecretUnavailable(NOT_CONFIGURED)`, the reference unmapped for this client.

    DECISION-NEEDED: design 12.2 (FINAL_DESIGN_merged.md L1219-1220) writes a client's secret references in the deploy file's
    `secrets:` section. That section is a field of `DeploySpec`, a record of the contract surface (the semver tool counts a
    change there), so the references are declared by the client's own services module (`SECRETS`) for now, as `plans.py` keeps
    its file beside the deploy file (W9). Recorded as move them into the deploy file if the operator should name them."""

    def __init__(self, resolver: Any, declared_refs: Any) -> None:
        names = frozenset(ref.secret for ref in declared_refs)

        async def resolve(ref: SecretRef) -> Secret:
            if ref.secret not in names:
                raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
            return await resolver.resolve(ref)

        self.resolve = resolve


async def host_client_deps(settings: Any, client: Any, secrets: Any, *, products: Any = None) -> Any:
    """The host's trusted client services for `client` (the factory's result), or `None` when it asks for none. The factory
    is given a `DeclaredSecrets` over `secrets`, narrowed to the references its module declares in `SECRETS`."""
    for entry in requested(client):
        module = importlib.import_module(entry.target.partition(":")[0])
        narrowed = DeclaredSecrets(secrets, getattr(module, "SECRETS", ()))
        return await entry.load()(settings, client, narrowed, products=products)
    return None


class HostBoundServices:
    """A client's trusted services that the wiring binds to the host's ports (units, authority, fence, clock)."""

    def bind_host(self, units: Any, *, authority: Any, fence: Any, clock: Any, recovered_fence: Any = None) -> Any:
        raise NotImplementedError


class ClientServices(HostBoundServices):
    """The client services that carry the product layer the kernel is wired on (`products`): the wiring and the API take it
    from here instead of opening their own."""

    products: Any = None
    # Whether the client's own spec is the platform's resident designer, whose requests leave out the blocks
    # compose writes for built agents (`Composer._designer_refs`), and the tools a design conversation is not offered (its
    # workspace runs, `Runtime._workspace_hidden`, beside 's Home hand-off card). Off and empty unless the client says so.
    designer: bool = False
    design_hidden_tools: frozenset = frozenset()
    # The names a design conversation is offered at most (every other held tool is hidden as above), or None for no list.
    design_offered_tools: frozenset | None = None
    # Tools a design conversation keeps in its scope but is not shown in its requests (a tool another tool calls as a
    # dispatched child, as run_exam calls the quality steps); empty unless the client says so.
    design_unlisted_tools: frozenset = frozenset()

    def is_designer(self, spec) -> bool:
        """Whether `spec` is the resident designer's own: never a built agent's spec composed on the same host (a self-test's
        or a draft trial's kernel opens with the built agent as its client and these services beside it)."""
        return False
