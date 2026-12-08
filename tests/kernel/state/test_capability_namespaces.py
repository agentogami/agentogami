"""04.40 / the capability store refuses namespace and principal escapes."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import timedelta
from dataclasses import FrozenInstanceError

import pytest
from sqlalchemy import Column, DateTime, Integer, MetaData, Table, Text, func, select
from sqlalchemy.dialects.postgresql import JSONB
from agentogami import contracts
from agentogami.contracts import EffectClass, GuardViolation, RunDeps, RunIdentity, RunScope, Principal, StaleGeneration
from agentogami.kernel.runtime.lifecycle import Runtime
from agentogami.kernel.dispatch.namespaces import namespace_authority, namespace_call, namespace_context
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.testing.db import run_async


class Stop:
    def is_set(self): return False
    def reason(self): return None
    def set(self, reason): raise AssertionError("unexpected stop")


def declarations(suffix=""):
    metadata = MetaData()
    def item(name, **kw):
        return Table(name, metadata, Column("id", Text, primary_key=True), Column("client_id", Text, nullable=False),
            Column("tenant_id", Text, nullable=False), Column("revision", Integer, nullable=False),
            Column("created_at",DateTime(timezone=True),server_default=func.now()),
            Column("value", Text, nullable=False), *kw.pop("columns", ()), schema="cap_tasks")
    roots = item("ns_roots"+suffix, columns=(Column("subject_id", Text, nullable=False), Column("members", JSONB, nullable=False)))
    children = item("ns_children"+suffix, columns=(Column("root_id", Text, nullable=False),))
    return metadata, roots, children


def runtime(units, now):
    return Runtime(units=units, clock=lambda: now, spec_ref=None, core_release="0.1.0", root_scope=None,
        reject_pending=None, currency="USD", emit=None, assembler=None, agent_check=None, budget=None,
        deltas=None, polling_tools=None, run_end=None)


def deps_for(row, *, subject=None, tenant=None, client=None, generation=None):
    p = dict(row["principal"])
    if subject is not None: p["subject_id"] = subject
    if tenant is not None: p["tenant_id"] = tenant
    if client is not None: p["client_id"] = client
    identity = RunIdentity(principal=Principal.model_validate(p), session_id=row["session_id"], run_id=row["run_id"],
        root_run_id=row["root_run_id"], parent_run_id=None, segment_id="segment", acting_as=None, policy_revision=0,
        generation=row["generation"] if generation is None else generation)
    return RunDeps(identity=identity, scope=RunScope.model_validate(row["scope"]), stop=Stop())


@contextmanager
def call(ns, deps, *, effect=EffectClass.WRITE_IDEMPOTENT, capability="tasks", cancelled=lambda: False):
    with namespace_authority((deps.identity.run_id,"call"), deps, capability, effect, cancelled):
        with namespace_call((deps.identity.run_id,"call")):
            yield


def test_namespace_store_registration_and_capability_owner_are_immutable():
    from agentogami.kernel.state import namespaces as ns
    _,roots,_=declarations()
    store=ns.NamespaceStore("tasks",{"items":ns.StoreTable(roots,"id",members="members")},units=None,
        fence=object(),authority=namespace_context)
    with pytest.raises(FrozenInstanceError): store._capability="exec"
    with pytest.raises(TypeError): store._tables["kernel"]=ns.StoreTable(tables.operations,"op_id")


def test_namespace_registration_detaches_tables_and_immutable_fields_from_host():
    from agentogami.kernel.state import namespaces as ns
    _,roots,_=declarations()
    immutable=["value"]
    store=ns.NamespaceStore("tasks",{"items":ns.StoreTable(roots,"id",members="members",immutable=immutable)},units=None,
        fence=object(),authority=namespace_context)
    roots.schema="cap_exec"
    immutable.clear()
    assert store._tables["items"].table.schema == "cap_tasks", "registration must detach host table metadata"
    assert store._tables["items"].immutable == ("value",), "immutable fields cannot be revoked by a retained host list"


@pytest.mark.postgres
def test_capability_store_limited_to_own_schema_and_scope(state_db):
    assert hasattr(contracts, "CapabilityStore"), "04.40 requires the SQL-free scoped capability store port"
    from agentogami.kernel.state import namespaces as ns
    row = state_db.run_row(lease_owner="worker", lease_expires_at=state_db.run_row()["deadline"])
    state_db.insert(tables.runs, row)
    deps = deps_for(row)
    attackers = []
    for client, tenant, subject in (("c1", "t1", "stranger"), ("c1", "other", "u1"), ("other", "t1", "u1")):
        attacker = state_db.run_row(client_id=client, tenant_id=tenant,
            principal=state_db.principal(client, tenant, subject), lease_owner="worker", lease_expires_at=row["deadline"])
        state_db.insert(tables.runs, attacker)
        attackers.append(deps_for(attacker))
    metadata, roots, children = declarations()
    async def go(engine):
        engine = engine.execution_options(schema_translate_map={"cap_tasks": state_db.schema.name})
        async with engine.begin() as conn: await conn.run_sync(metadata.create_all)
        units = SqlUnitOfWorkFactory(engine)
        store = ns.NamespaceStore("tasks", {"items":ns.StoreTable(roots,"id",members="members"),
            "children":ns.StoreTable(children,"id",root="items",root_key="root_id")}, units=units, fence=runtime(units,row["deadline"]-timedelta(days=1)).fence,authority=namespace_context)
        with call(ns,deps):
            assert isinstance(store, contracts.CapabilityStore)
            async with store.transaction() as tx:
                created=await tx.insert("items", {"id":"own","value":"original","members":["member"]})
                assert created["client_id"] == "c1" and created["tenant_id"] == "t1" and created["subject_id"] == "u1"
                assert isinstance(created["created_at"],str), "SQL-free rows carry JSON timestamp data"
                await tx.insert("children", {"id":"child","root_id":"own","value":"child-original"})
                assert await tx.get("items","own") == created
                assert len(await tx.list("items",equal={"id":"own"},limit=1)) == 1
                with pytest.raises(TypeError): created["value"]="changed"
                with pytest.raises(TypeError): created["members"][0]="changed"
            for alias in ("cap_exec.items","cap_tasks.items","operations","runs","other"):
                async with store.transaction() as tx:
                    for attack in (lambda:tx.get(alias,"own"), lambda:tx.list(alias,equal={},limit=1),
                                   lambda:tx.insert(alias,{"id":"bad","value":"bad"}),
                                   lambda:tx.compare_and_set(alias,"own",expected_revision=0,values={"value":"bad"})):
                        with pytest.raises(GuardViolation): await attack()
            async with store.transaction() as tx:
                with pytest.raises(GuardViolation): await tx.insert("items",{"id":"bad","client_id":"foreign","value":"bad"})
                with pytest.raises(GuardViolation): await tx.compare_and_set("items","own",expected_revision=0,values={"subject_id":"foreign"})
                with pytest.raises(ValueError): await tx.list("items",equal={},limit=101)
                with pytest.raises(TypeError): await tx.get("items", roots.c.id)
                with pytest.raises(TypeError): await tx.compare_and_set("items", roots.c.id, expected_revision=0,values={"value":"expression-attack"})
                assert await tx.compare_and_set("items","own",expected_revision=99,values={"value":"bad"}) is None
        # Each attacker has a real, correctly scoped run: the runtime fence succeeds,
        # so refusal here independently proves the capability row/root predicates.
        for attacker in attackers:
            with call(ns,attacker):
                async with store.transaction() as tx:
                    assert await tx.get("items","own") is None
                    assert await tx.get("children","child") is None
                    assert await tx.list("items",equal={},limit=10) == ()
                    assert await tx.list("children",equal={},limit=10) == ()
                    assert await tx.compare_and_set("items","own",expected_revision=0,values={"value":"stolen"}) is None
                    assert await tx.compare_and_set("children","child",expected_revision=0,values={"value":"stolen"}) is None
                    with pytest.raises(GuardViolation):
                        await tx.insert("children",{"id":"stolen-child","root_id":"own","value":"stolen"})
        with call(ns,deps,effect=EffectClass.READ):
            async with store.transaction() as tx:
                assert (await tx.get("items","own"))["value"] == "original"
                assert (await tx.get("children","child"))["value"] == "child-original"
        with call(ns,deps_for(row,subject="member"),effect=EffectClass.READ):
            async with store.transaction() as tx:
                assert (await tx.get("children","child"))["root_id"] == "own"
        async with engine.connect() as conn:
            assert (await conn.execute(select(roots.c.id))).scalars().all() == ["own"]
        with pytest.raises(ValueError): ns.NamespaceStore("tasks",{"kernel":ns.StoreTable(tables.operations,"op_id")},units=units,fence=runtime(units,row["deadline"]-timedelta(days=1)).fence,authority=namespace_context)
    state_db.run(go)


@pytest.mark.postgres
def test_namespace_child_write_holds_ownership_root_and_generation_until_commit(state_db):
    from agentogami.kernel.state import namespaces as ns
    from sqlalchemy.exc import OperationalError
    row=state_db.run_row(lease_owner="worker",lease_expires_at=state_db.run_row()["deadline"])
    state_db.insert(tables.runs,row)
    deps=deps_for(row); metadata,roots,children=declarations("_locked")
    async def go(engine):
        async with engine.begin() as conn: await conn.run_sync(metadata.create_all)
        units=SqlUnitOfWorkFactory(engine)
        store=ns.NamespaceStore("tasks",{"items":ns.StoreTable(roots,"id",members="members"),
            "children":ns.StoreTable(children,"id",root="items",root_key="root_id")},units=units,
            fence=runtime(units,row["deadline"]-timedelta(days=1)).fence,authority=namespace_context)
        with call(ns,deps):
            async with store.transaction() as tx:
                await tx.insert("items",{"id":"root","value":"root","members":[]})
                await tx.insert("children",{"id":"child","root_id":"root","value":"original"})
            async with store.transaction() as tx:
                assert (await tx.compare_and_set("children","child",expected_revision=0,values={"value":"changed"}))["revision"]==1
                for target, key, value in ((roots,"id","root"),(tables.runs,"run_id",row["run_id"])):
                    async with engine.connect() as other:
                        with pytest.raises(OperationalError) as caught:
                            await other.execute(select(target).where(target.c[key]==value).with_for_update(nowait=True))
                        assert caught.value.orig.sqlstate == "55P03", "root/fence lock must be held through store COMMIT"
            async with engine.begin() as other:
                assert (await other.execute(select(roots).where(roots.c.id=="root").with_for_update(nowait=True))).first()
                assert (await other.execute(select(tables.runs).where(tables.runs.c.run_id==row["run_id"]).with_for_update(nowait=True))).first()
    state_db.run(go)


@pytest.mark.postgres
def test_namespace_transaction_rejects_retained_authority_cancel_and_stale_generation(state_db):
    from agentogami.kernel.state import namespaces as ns
    from contextvars import copy_context
    row=state_db.run_row(lease_owner="worker",lease_expires_at=state_db.run_row()["deadline"])
    state_db.insert(tables.runs,row)
    deps=deps_for(row); metadata,roots,children=declarations("_lifetime")
    async def go(engine):
        async with engine.begin() as conn: await conn.run_sync(metadata.create_all)
        units=SqlUnitOfWorkFactory(engine)
        store=ns.NamespaceStore("tasks",{"items":ns.StoreTable(roots,"id",members="members")},units=units,
            fence=runtime(units,row["deadline"]-timedelta(days=1)).fence,authority=namespace_context)
        with pytest.raises(GuardViolation): _=store.current
        with pytest.raises(GuardViolation):
            async with store.transaction(): pass
        with namespace_authority((row["run_id"],"call"),deps,"tasks",EffectClass.READ):
            assert store.current.session_id == row["session_id"]  # metadata in preparation, never DB authority
            with pytest.raises(GuardViolation):
                async with store.transaction(): pass
        with call(ns,deps):
            copied=copy_context(); current=store.current
            async with store.transaction() as tx:
                await tx.insert("items",{"id":"kept","value":"original","members":[]})
                async def inherited():
                    with pytest.raises(GuardViolation): await tx.get("items","kept")
                await asyncio.create_task(inherited())
        with pytest.raises(GuardViolation): copied.run(lambda: store.current)
        assert current.principal.subject_id == "u1"
        with call(ns,deps):
            with pytest.raises(GuardViolation): await tx.get("items","kept")
        cancelled=[False]
        with call(ns,deps,cancelled=lambda:cancelled[0]):
            with pytest.raises(GuardViolation):
                async with store.transaction() as tx:
                    await tx.compare_and_set("items","kept",expected_revision=0,values={"value":"rolled-back"})
                    cancelled[0]=True
        with call(ns,deps,effect=EffectClass.READ):
            async with store.transaction() as tx:
                assert (await tx.get("items","kept"))["value"] == "original"
                with pytest.raises(GuardViolation): await tx.insert("items",{"id":"bad-read","value":"bad","members":[]})
        with call(ns,deps_for(row,generation=2)):
            with pytest.raises(StaleGeneration):
                async with store.transaction() as tx: await tx.insert("items",{"id":"bad-generation","value":"bad","members":[]})
        with call(ns,deps,capability="exec"):
            with pytest.raises(GuardViolation): _=store.current
        async with engine.connect() as conn:
            assert (await conn.execute(select(roots.c.id))).scalars().all() == ["kept"]
    state_db.run(go)
