"""04.40 / design 4.4, 8.1: bounded capability namespaces.

The host registers immutable table declarations. No SQL/table/session or caller
identity reaches the public port. The shared UoW supplies rollback and unknown
COMMIT semantics; a run fence and ownership locks live through that same COMMIT.
"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

from pydantic import JsonValue, TypeAdapter
from pydantic_core import to_jsonable_python
from sqlalchemy import MetaData, Table, and_, or_, select

from agentogami.contracts import CapabilityStoreContext, EffectClass, GuardViolation, RunFence, Scope

# Ported from hermes-agent@0a374d167 plugins/plugin_storage.py:_validate_name
# with changes: Postgres identifiers, fixed shipped namespaces, no profile cache.
_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
CAPABILITY_SCHEMAS = MappingProxyType({"tasks": "cap_tasks", "exec": "cap_exec", "trg": "cap_trg", "ver": "cap_ver", "knowledge": "cap_knowledge", "quality": "cap_quality"})
_JSON = TypeAdapter(JsonValue)


@dataclass(frozen=True)
class StoreTable:
    """Host-only declaration; children inherit a registered root's owner/member ACL."""

    table: Table
    key: str
    revision: str = "revision"
    owner: str = "subject_id"
    members: str | None = None
    immutable: tuple[str, ...] = ()
    root: str | None = None
    root_key: str | None = None


def _freeze(value):
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, (tuple, list)):
        return tuple(_freeze(v) for v in value)
    return value


def _row(row):
    return _freeze(to_jsonable_python(dict(row)))


@dataclass(frozen=True, init=False, slots=True, eq=False)
class NamespaceStore:
    """Internal host-created implementation of contracts.CapabilityStore."""

    _capability: str = field(repr=False)
    _tables: Mapping[str, StoreTable] = field(repr=False)
    _units: Any = field(repr=False)
    _fence: Any = field(repr=False)
    _context: Any = field(repr=False)
    _fence_reads: bool = field(repr=False)

    def __init__(self, capability: str, tables: Mapping[str, StoreTable], *, units, fence, authority, _fence_reads=False):
        if capability not in CAPABILITY_SCHEMAS or fence is None:
            raise ValueError("store requires a shipped namespace and run fence")
        schema = CAPABILITY_SCHEMAS[capability]
        metadata = MetaData()
        frozen = {alias: replace(item, table=item.table.to_metadata(metadata), immutable=tuple(item.immutable))
                  for alias,item in tables.items()}
        for alias, item in frozen.items():
            if (item.table.schema, item.table.name) == ('cap_exec', 'rpc'):
                raise ValueError('private RPC journal is not capability state')
            if (item.table.schema, item.table.name) == ('cap_exec', 'pr_phases'):
                raise ValueError('private publication journal is not capability state')
            if (not isinstance(alias, str) or not _NAME.fullmatch(alias)
                    or item.table.schema != schema or not _NAME.fullmatch(item.table.name)):
                raise ValueError("invalid capability table registration")
            required = {item.key, item.revision, "client_id", "tenant_id", *item.immutable}
            if item.root is None:
                required.add(item.owner)
                if item.members is not None:
                    required.add(item.members)
            elif item.root not in frozen or item.root_key is None:
                raise ValueError("child requires a registered ownership root")
            else:
                required.add(item.root_key)
                if frozen[item.root].root is not None:
                    raise ValueError("ownership root cannot itself inherit ownership")
            if not required <= set(item.table.c.keys()):
                raise ValueError("table lacks required ownership/key/revision columns")
        for key,value in {"_capability":capability,"_tables":MappingProxyType(frozen),
                          "_units":units,"_fence":fence,"_context":authority,"_fence_reads":_fence_reads}.items():
            object.__setattr__(self,key,value)

    def _authority(self):
        current, _ = self._context()
        if (current is None or not current.active or current.capability != self._capability
                or current.cancelled() or current.deps.stop.is_set()):
            raise GuardViolation("store requires current capability authority")
        return current

    @property
    def current(self) -> CapabilityStoreContext:
        # DeepAgents4394bcd backends/store.py:_get_namespace: use current runtime,
        # never a boot-time user; reference get_owned combines all owner predicates.
        deps = self._authority().deps
        return CapabilityStoreContext(principal=deps.identity.principal.model_copy(deep=True),
            session_id=deps.identity.session_id, run_id=deps.identity.run_id, scope=deps.scope.model_copy(deep=True))

    @asynccontextmanager
    async def transaction(self):
        authority = self._authority()
        _, call = self._context()
        tx = _NamespaceTransaction(self, authority, call)
        tx._check()
        principal = authority.deps.identity.principal
        async with self._units(Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)) as uow:
            tx._unit = uow
            uow.before_commit(tx._before_commit)
            try:
                # Private shipped-task option: a receipt/no-op is still a write
                # invocation and needs current authorization before any reads.
                if self._fence_reads and authority.effect in (EffectClass.WRITE_IDEMPOTENT,
                        EffectClass.WRITE_RECONCILABLE, EffectClass.WRITE_UNSAFE):
                    await tx._write()
                yield tx
            finally:
                tx._body_open = False
        tx._closed = True


class _NamespaceTransaction:
    def __init__(self, store, authority, call):
        self._store, self._authority, self._call = store, authority, call
        self._unit = None
        self._closed, self._body_open, self._fenced = False, True, False

    def _check(self, *, write=False, commit=False):
        call, authority = self._call, self._authority
        if (self._closed or (not commit and not self._body_open) or call is None
                or not call.active or call.authority is not authority or self._store._context()[1] is not call
                or call.task is not asyncio.current_task() or self._store._authority() is not authority):
            raise GuardViolation("store transaction requires its active same-task guarded call")
        if write and authority.effect not in (EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE, EffectClass.WRITE_UNSAFE):
            raise GuardViolation("READ and recovery cannot mutate capability state")

    async def _before_commit(self):
        self._check(commit=True)

    def _table(self, alias):
        self._check()
        if type(alias) is not str or alias not in self._store._tables:
            raise GuardViolation("table is outside the capability namespace")
        return self._store._tables[alias]

    def _scope(self, table):
        p = self._authority.deps.identity.principal
        return (table.c.client_id == p.client_id, table.c.tenant_id == p.tenant_id)

    def _owned(self, item):
        p = self._authority.deps.identity.principal
        owner = item.table.c[item.owner] == p.subject_id
        return owner if item.members is None else or_(owner, item.table.c[item.members].contains([p.subject_id]))

    def _visible(self, item):
        if item.root is None:
            return and_(*self._scope(item.table), self._owned(item))
        root = self._store._tables[item.root]
        return and_(*self._scope(item.table), select(root.table.c[root.key]).where(
            *self._scope(root.table), self._owned(root),
            root.table.c[root.key] == item.table.c[item.root_key]).exists())

    async def _write(self):
        self._check(write=True)
        if not self._fenced:
            identity = self._authority.deps.identity
            run = await self._store._fence(self._unit, RunFence(run_id=identity.run_id, generation=identity.generation))
            if (run.principal != identity.principal or run.session_id != identity.session_id or run.cancel_requested):
                raise GuardViolation("store run owner/session/cancellation changed")
            self._fenced = True
        self._check(write=True)

    async def _lock_root(self, item, values):
        if item.root is None:
            return
        root = self._store._tables[item.root]
        row = (await self._unit.session.execute(select(root.table.c[root.key]).where(
            *self._scope(root.table), self._owned(root), root.table.c[root.key] == values[item.root_key]
        ).with_for_update())).first()
        if row is None:
            raise GuardViolation("ownership root is unavailable")
        self._check(write=True)

    async def get(self, table, key):
        item = self._table(table)
        self._key(key)
        row = (await self._unit.session.execute(select(item.table).where(
            self._visible(item), item.table.c[item.key] == key))).mappings().first()
        self._check()
        return None if row is None else _row(row)

    async def list(self, table, *, equal, limit):
        item = self._table(table)
        # NET-NEW bound: reuse an explicit host registration-independent page ceiling
        # of 100 rows so this port cannot materialize unbounded capability state.
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("list limit must be between 1 and 100")
        values = self._values(item, equal, querying=True)
        stmt = select(item.table).where(self._visible(item), *(item.table.c[k] == v for k,v in values.items()))
        rows = (await self._unit.session.execute(stmt.order_by(item.table.c[item.key]).limit(limit))).mappings().all()
        self._check()
        return tuple(_row(row) for row in rows)

    def _values(self, item, values, *, querying=False, inserting=False):
        values = _JSON.validate_python(dict(values), strict=True)
        reserved = {"client_id", "tenant_id", item.owner, item.revision}
        if not querying and not inserting:
            reserved.update(item.immutable)
        if not set(values) <= set(item.table.c.keys()) or set(values) & reserved:
            raise GuardViolation("identity, revision and immutable fields are store-owned")
        if querying and any(isinstance(v, (list, dict)) for v in values.values()):
            raise ValueError("list accepts scalar equality only")
        return values

    async def insert(self, table, values):
        item = self._table(table)
        values = self._values(item, values, inserting=True)
        if item.key not in values:
            raise ValueError("insert requires a key")
        self._key(values[item.key])
        await self._write()
        await self._lock_root(item, values)
        p = self._authority.deps.identity.principal
        values.update(client_id=p.client_id, tenant_id=p.tenant_id)
        values[item.revision] = 0
        if item.root is None:
            values[item.owner] = p.subject_id
        stmt = item.table.insert().values(**values).returning(item.table)  # writer-check: capability-store
        row = (await self._unit.session.execute(stmt)).mappings().one()
        self._check(write=True)
        return _row(row)

    async def compare_and_set(self, table, key, *, expected_revision, values):
        item = self._table(table)
        self._key(key)
        values = self._values(item, values)
        if item.key in values or item.root_key in values or type(expected_revision) is not int or expected_revision < 0:
            raise GuardViolation("CAS cannot change keys and requires a non-negative revision")
        await self._write()
        # Lock root before child, retaining membership/ownership through COMMIT.
        if item.root is not None:
            row = await self.get(table, key)
            if row is None:
                return None
            await self._lock_root(item, row)
        stmt = item.table.update().where(self._visible(item), item.table.c[item.key] == key,  # writer-check: capability-store
            item.table.c[item.revision] == expected_revision).values(**values, **{item.revision: expected_revision+1}).returning(item.table)  # writer-check: capability-store
        row = (await self._unit.session.execute(stmt)).mappings().first()
        self._check(write=True)
        return None if row is None else _row(row)

    @staticmethod
    def _key(key):
        if type(key) is not str or not key:
            raise TypeError("store key must be a non-empty string")
