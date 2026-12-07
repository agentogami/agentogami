"""Native catalog evidence must reject leaked storage and forged body results."""
import pytest

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import ToolOutcome
from agentogami.testing.conformance import composition
from agentogami.testing.db import isolated_schema
from test_catalog_gate import _client

pytestmark = pytest.mark.postgres


@pytest.fixture(scope="module")
def native_catalog_schema(pg_schema):
    with isolated_schema(pg_schema.url) as schema:
        composition.migrate(schema)
        yield schema


def _memory_check(schema, monkeypatch):
    from agentogami.testing.catalog import check_catalog_conformance
    monkeypatch.setattr(composition, "CATALOG", {"memory": CATALOG["memory"]})
    return check_catalog_conformance(_client({"memory": {"agent_notes": True}}), schema)


def test_memory_catalog_runs_real_callbacks_and_restores_inert_descriptor(native_catalog_schema, monkeypatch):
    from agentogami.capabilities.memory.descriptor import descriptor
    assert descriptor._port is None
    [evidence] = _memory_check(native_catalog_schema, monkeypatch)
    assert evidence.capability_id == "memory" and evidence.requests > 0
    assert set(evidence.body_tools) == {"memory_write", "memory_read", "memory_search", "memory_edit"}
    assert {"native replay", "durable approval", "tenant isolation"} <= set(evidence.checks)
    assert descriptor._port is None


@pytest.mark.parametrize("dimension", ["client_id", "tenant_id", "subject_id"])
def test_memory_catalog_refuses_cross_owner_store_response(native_catalog_schema, monkeypatch, dimension):
    from brain.ext.workspace import WorkspaceStore
    from agentogami.capabilities.memory.descriptor import descriptor
    original, own = WorkspaceStore.memory_read, {}
    injected, snapshot_reads = [], []

    def leak(store, principal, folder, path, *, _check=None):
        row = original(store, principal, folder, path, _check=_check)
        if _check is not None:
            snapshot_reads.append(path)
        if row is not None:
            own["row"] = row
        if getattr(principal, dimension) == "foreign-" + dimension:
            injected.append((principal, dict(own["row"])))
            return own["row"]
        return row

    monkeypatch.setattr(WorkspaceStore, "memory_read", leak)
    with pytest.raises(AssertionError, match="memory fixture crossed owner scope"):
        _memory_check(native_catalog_schema, monkeypatch)
    [(foreign, leaked)] = injected
    owner_field = "person" if dimension == "subject_id" else dimension
    assert leaked[owner_field] != getattr(foreign, dimension)
    assert leaked["path"] == "catalog.md" and "new preference" in leaked["content"]
    assert "MEMORY.md" in snapshot_reads, "the native immutable snapshot must traverse the preserved checked-read seam"
    assert descriptor._port is None


def test_memory_catalog_refuses_forged_search_without_native_body(native_catalog_schema, monkeypatch):
    from agentogami.capabilities.memory import adapter
    original = adapter.make_parts

    async def forged(action, context):
        return ToolOutcome.success(model_result={"matches": [{"path": "catalog.md", "content": "new preference"}]})

    def parts(port, **config):
        made = original(port, **config)
        return made.model_copy(update={"tools": tuple(
            binding.model_copy(update={"fn": forged}) if binding.spec.name == "memory_search" else binding
            for binding in made.tools)})

    monkeypatch.setattr(adapter, "make_parts", parts)
    with pytest.raises(AssertionError, match="native callback body census differs"):
        _memory_check(native_catalog_schema, monkeypatch)


@pytest.mark.parametrize("name", ["exec", "memory"])
def test_native_catalog_refuses_replacement_shipped_descriptor(native_catalog_schema, monkeypatch, name):
    from importlib import import_module
    from agentogami.testing.fakes.capability_conformance import FIXTURES
    module = import_module("agentogami.capabilities." + name + ".descriptor")
    original = FIXTURES[name][0]
    monkeypatch.setattr(module, "descriptor", type(original)())
    configured = {name: {"timeout_s": 5.0} if name == "exec" else {}}
    monkeypatch.setattr(composition, "CATALOG", {name: CATALOG[name]})
    from agentogami.testing.catalog import check_catalog_conformance
    with pytest.raises(AssertionError, match="executable fixture belongs to another descriptor"):
        check_catalog_conformance(_client(configured), native_catalog_schema)


@pytest.mark.parametrize("entrypoint", ["explicit-assembly", "conformance-plugin"])
def test_native_offline_bindings_require_explicit_certification(native_catalog_schema, entrypoint):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from agentogami.capabilities.memory.descriptor import descriptor
    from agentogami.contracts import SpecRejected
    from agentogami.hosts.memory import MemoryHost
    from agentogami.testing.fakes.native_capabilities import CURRENT

    selected = _client({"memory": {"agent_notes": True}})
    assert descriptor._port is None and CURRENT.get() is None
    # Generic assembly must not invent a host for an inert catalog descriptor.
    with pytest.raises(SpecRejected, match="memory requires trusted host product bindings"):
        with composition.assembled(selected, native_catalog_schema):
            pass
    assert descriptor._port is None and CURRENT.get() is None

    request = SimpleNamespace(config=SimpleNamespace())
    if entrypoint == "explicit-assembly":
        certified = composition.assembled(selected, native_catalog_schema, _native_catalog=True)
    else:
        from agentogami.testing.conformance.plugin import client_composition
        certified = contextmanager(client_composition.__wrapped__)(selected, native_catalog_schema, request)
    with certified as made:
        port, _ = CURRENT.get()
        assert type(port) is MemoryHost and descriptor._port is port
        assert made.composer._memory is port
        assert made.composer._client_deps is None, "certification must use trusted host routing"
        assert {binding.name for binding in made.bindings} == {
            "memory_write", "memory_read", "memory_search", "memory_edit"}
        if entrypoint == "conformance-plugin":
            assert request.config._agentogami_card_composition is made
    assert descriptor._port is None and CURRENT.get() is None
