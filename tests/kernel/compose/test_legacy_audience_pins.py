"""04.59 MINOR compatibility: implicit customer preserves immutable 3.0 pins."""
import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import insert, select, text, update

from compose_harness import CLIENT_ID, composer
from agentogami.contracts import AgentSpec, Scope, SpecRef, SpecRejected
from agentogami.kernel.compose import spec_hash
from agentogami.kernel.compose.run_specs import resolve_run_spec
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables

LEGACY_MINIMAL_HASH = "ffe448bfb6fb4a218309c742c989315942f39c8cdfcabf15f8656c86152e31da"


def _legacy_raw():
    fixture = Path(__file__).resolve().parents[2] / "contracts/golden/records/AgentSpec.minimal.json"
    raw = json.loads(fixture.read_text(encoding="utf-8"))
    raw.pop("audience", None)
    return raw


def _digest(raw):
    return hashlib.sha256(json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def test_implicit_customer_preserves_legacy_serialization_and_hash():
    raw = _legacy_raw()
    assert _digest(raw) == LEGACY_MINIMAL_HASH, "frozen pre-3.1 fixture changed"
    implicit = AgentSpec.model_validate(raw)
    explicit = AgentSpec.model_validate({**raw, "audience": "customer"})
    assert spec_hash(implicit) == LEGACY_MINIMAL_HASH
    assert spec_hash(explicit) == LEGACY_MINIMAL_HASH
    assert implicit.audience == explicit.audience == "customer"
    assert implicit.model_dump(mode="json") == explicit.model_dump(mode="json") == raw
    assert "audience" not in implicit.model_dump()
    assert AgentSpec.model_validate_json(implicit.model_dump_json()).audience == "customer"
    internal = AgentSpec.model_validate({**raw, "audience": "internal"})
    assert internal.model_dump(mode="json")["audience"] == "internal"
    assert spec_hash(internal) == _digest({**raw, "audience": "internal"}) != LEGACY_MINIMAL_HASH
    audience = AgentSpec.model_json_schema()["properties"]["audience"]
    assert audience["default"] == "customer" and audience["enum"] == ["customer", "internal"]


async def _stored(connection, digest):
    return (await connection.execute(text(
        "SELECT xmin::text, spec, report, core_release, created_at FROM spec_snapshots "
        "WHERE client_id=:c AND spec_hash=:h"), {"c": CLIENT_ID, "h": digest})).one()


async def _load(units, ref, path):
    if path == "composer":
        spec = await composer(units)._snapshot(ref)
        assert spec.audience == "customer"
        return SpecRef(client_id=ref.client_id, name=spec.name, version=spec.version, spec_hash=spec_hash(spec))
    async with units(Scope.system(CLIENT_ID)) as uow:
        return await resolve_run_spec(uow, CLIENT_ID, ref.spec_hash)


@pytest.mark.postgres
@pytest.mark.parametrize("path", ["composer", "runtime-resolver"])
def test_legacy_customer_pin_loads_snapshot_without_rewriting(compose_db, path):
    raw = {**_legacy_raw(), "name": "legacy-" + path}
    digest = _digest(raw)
    ref = SpecRef(client_id=CLIENT_ID, name=raw["name"], version=raw["version"], spec_hash=digest)
    async def scenario(engine):
        async with engine.begin() as connection:
            await connection.execute(insert(tables.spec_snapshots).values(
                client_id=CLIENT_ID, tenant_id="*", spec_hash=digest, spec=raw, report={}, core_release="3.0.0"))
        async with engine.connect() as connection:
            before = await _stored(connection, digest)
        assert await _load(SqlUnitOfWorkFactory(engine), ref, path) == ref
        async with engine.connect() as connection:
            assert await _stored(connection, digest) == before, "loading rewrote the immutable legacy snapshot"
    compose_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("path", ["composer", "runtime-resolver"])
@pytest.mark.parametrize("direction", ["promote-customer", "drop-internal"])
def test_audience_tampering_refused_by_both_snapshot_loaders(compose_db, path, direction):
    raw = {**_legacy_raw(), "name": "tamper-" + path + "-" + direction}
    if direction == "drop-internal":
        raw["audience"] = "internal"
    digest = _digest(raw)
    changed = {**raw, "audience": "internal"} if direction == "promote-customer" else {
        key: value for key, value in raw.items() if key != "audience"}
    ref = SpecRef(client_id=CLIENT_ID, name=raw["name"], version=raw["version"], spec_hash=digest)
    async def scenario(engine):
        async with engine.begin() as connection:
            await connection.execute(insert(tables.spec_snapshots).values(
                client_id=CLIENT_ID, tenant_id="*", spec_hash=digest, spec=raw, report={}, core_release="3.0.0"))
        async with engine.begin() as connection:
            await connection.execute(update(tables.spec_snapshots).where(
                tables.spec_snapshots.c.client_id == CLIENT_ID, tables.spec_snapshots.c.spec_hash == digest
            ).values(spec=changed))
        with pytest.raises(SpecRejected, match="hash"):
            await _load(SqlUnitOfWorkFactory(engine), ref, path)
    compose_db.run(scenario)
