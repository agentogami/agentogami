"""Host plugins: `host:` entries of the `agentogami.services` group (`agentogami/hosts/services.py`).

An operator may install a distribution that adds routes for every person of the deployment (its own trusted extension). Its
entry's name starts with `host:`; the host calls its mount function once from `create_app`. A deployment with nothing installed
mounts nothing, a `host:` entry never serves a client's tools module, and a plugin that cannot mount stops the host instead of
starting it half-extended.
"""

from __future__ import annotations

import sys
from types import ModuleType

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import iter_route_contexts

from agentogami.hosts import services

PLUGIN_MODULE = "host_plugin_probe_module"


@pytest.fixture
def plugin_module(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    module = ModuleType(PLUGIN_MODULE)
    module.calls = []

    def mount(app, *, kernel, authenticator, billing=None):
        module.calls.append((kernel, authenticator, billing))
        router = APIRouter()

        @router.get("/api/probe-plugin")
        async def probe() -> dict:
            return {"enabled": True}

        app.include_router(router)

    def broken(app, **_):
        raise RuntimeError("cannot mount")

    module.mount = mount
    module.broken = broken
    monkeypatch.setitem(sys.modules, PLUGIN_MODULE, module)
    return module


def _installed(monkeypatch: pytest.MonkeyPatch, *pairs: tuple[str, str]) -> None:
    monkeypatch.setattr(services, "_entries", lambda: tuple(services.ServiceEntry(*pair) for pair in sorted(pairs)))


def test_a_host_entry_is_a_plugin_and_never_a_client_service(monkeypatch, plugin_module) -> None:
    _installed(monkeypatch, ("brain.kernel", "agentogami.hosts.brain:host_brain_deps"),
               ("host:probe", f"{PLUGIN_MODULE}:mount"))
    assert [entry.serves for entry in services.declared()] == ["brain.kernel"]
    assert [entry.serves for entry in services.host_plugins()] == ["host:probe"]

    class Spec:
        class tools:
            modules = ["brain.kernel", "host:probe"]   # even a client that lists the name does not request a plugin

    class Client:
        spec = Spec

    assert [entry.serves for entry in services.requested(Client)] == ["brain.kernel"]


def test_the_plugin_is_mounted_once_with_the_hosts_objects(monkeypatch, plugin_module) -> None:
    _installed(monkeypatch, ("host:probe", f"{PLUGIN_MODULE}:mount"))
    app = FastAPI()
    kernel, authenticator, billing = object(), object(), object()
    assert services.mount_host_plugins(app, kernel=kernel, authenticator=authenticator, billing=billing) == ("probe",)
    assert plugin_module.calls == [(kernel, authenticator, billing)]
    assert "/api/probe-plugin" in {getattr(route, "path", "") for route in iter_route_contexts(app.routes)}


def test_nothing_installed_mounts_nothing(monkeypatch) -> None:
    _installed(monkeypatch, ("brain.kernel", "agentogami.hosts.brain:host_brain_deps"))
    app = FastAPI()
    before = len(app.routes)
    assert services.mount_host_plugins(app, kernel=None, authenticator=None) == ()
    assert len(app.routes) == before


def test_a_plugin_that_cannot_mount_stops_the_host(monkeypatch, plugin_module) -> None:
    _installed(monkeypatch, ("host:broken", f"{PLUGIN_MODULE}:broken"))
    with pytest.raises(RuntimeError, match="cannot mount"):
        services.mount_host_plugins(FastAPI(), kernel=None, authenticator=None)
    _installed(monkeypatch, ("host:missing", "no_such_module_for_host_plugins:mount"))
    with pytest.raises(ModuleNotFoundError):
        services.mount_host_plugins(FastAPI(), kernel=None, authenticator=None)


@pytest.mark.postgres
def test_create_app_mounts_an_installed_plugin_and_none_otherwise(pg_schema, monkeypatch, plugin_module) -> None:
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.testing.reference.harness import ReferenceKernel

    async def paths(kernel):
        app = create_app(kernel, await authenticator_for(kernel))
        return app.state.host_plugins, {getattr(route, "path", "") for route in iter_route_contexts(app.routes)}

    _installed(monkeypatch)
    names, without = ReferenceKernel(pg_schema)._drive(paths)
    assert names == () and "/api/probe-plugin" not in without
    _installed(monkeypatch, ("host:probe", f"{PLUGIN_MODULE}:mount"))
    names, with_plugin = ReferenceKernel(pg_schema)._drive(paths)
    assert names == ("probe",) and with_plugin - without == {"/api/probe-plugin"}
