"""The webhook triggers of live agents and their deliveries, the ONE writer of `webhook_triggers` and `webhook_deliveries`
(migration 0059, `PRIVATE_TABLE_WRITERS`). Host tables of the platform app, client-wide (`tenant_id = '*'`, as 0046's developer
keys and 0053's copies), not in the kernel's metadata.

- `webhook_triggers`: one row per trigger: the workspace, the name, the instruction the agent runs when it fires, the top-level
  body fields given to the agent (empty: the whole body), on or off, and the signing secret SEALED with the credential vault's
  own key and AEAD (`adapters/secrets/sealed_pg.seal`, the vault reference `webhook:<trigger_id>` in its associated data). The
  secret's plain text exists only in the answer that shows it once (create, rotate) and in the accepting route's memory while it
  checks one signature. `secret_generation` counts rotations.
- `webhook_deliveries`: one row per call that reached a trigger: when, the sender's delivery id, `accepted` (the agent's run was
  admitted), `failed` (signed, but the agent could not be reached: the sender may retry the same id), or `refused` (why), and the
  run it started. The replay guard is the unique index on `(client_id, trigger_id, delivery_id)` over `accepted` rows: one
  delivery id starts work once, across restarts and app processes. A call that names no trigger leaves no row (a log line).

No foreign keys (0056's rule: a parent-row lock would sit outside `state/lock_order.py`); deleting a trigger deletes its deliveries
in the same unit. Every function takes the caller's unit of work and names the client.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Boolean, Column, DateTime, Integer, LargeBinary, MetaData, Table, Text, and_, delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert

from agentogami.kernel.state import CLIENT_WIDE_TENANT

__all__ = ["DELIVERY_KEEP", "webhook_deliveries", "webhook_triggers", "accepted_delivery", "add_delivery", "claim_delivery", "count_triggers",
           "delete_trigger", "finish_delivery", "get_trigger", "list_deliveries", "list_triggers", "insert_trigger", "purge_workspace",
           "set_enabled", "set_secret"]

# PROPOSED (docs/REFERENCE-PARAMETERS.md, "Webhooks in"): deliveries kept per trigger; older ones are pruned on each new one, but
# never one inside the signature window (its id still guards a replay)
DELIVERY_KEEP = 50

_metadata = MetaData()
webhook_triggers = Table(
    'webhook_triggers', _metadata,
    Column('client_id', Text, primary_key=True), Column('trigger_id', Text, primary_key=True),
    Column('tenant_id', Text, nullable=False), Column('workspace_id', Text, nullable=False),
    Column('name', Text, nullable=False), Column('instruction', Text, nullable=False), Column('fields', JSONB, nullable=False),
    Column('enabled', Boolean, nullable=False), Column('key_id', Text, nullable=False),
    Column('nonce', LargeBinary, nullable=False), Column('ciphertext', LargeBinary, nullable=False),
    Column('secret_generation', Integer, nullable=False), Column('revision', Integer, nullable=False),
    Column('created_by', Text, nullable=False),
    Column('created_at', DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column('updated_at', DateTime(timezone=True), nullable=False, server_default=func.now()))
webhook_deliveries = Table(
    'webhook_deliveries', _metadata,
    Column('client_id', Text, primary_key=True), Column('record_id', Text, primary_key=True),
    Column('tenant_id', Text, nullable=False), Column('trigger_id', Text, nullable=False),
    Column('delivery_id', Text), Column('outcome', Text, nullable=False), Column('reason', Text),
    Column('run_id', Text),
    Column('created_at', DateTime(timezone=True), nullable=False, server_default=func.now()))

ACCEPTED_UNIQUE = 'uq_webhook_deliveries_accepted'


def _trigger(client_id: str, trigger_id: str):
    return and_(webhook_triggers.c.client_id == client_id, webhook_triggers.c.trigger_id == trigger_id)


async def count_triggers(uow, client_id: str, workspace_id: str) -> int:
    return int((await uow.session.execute(select(func.count()).select_from(webhook_triggers).where(
        webhook_triggers.c.client_id == client_id, webhook_triggers.c.workspace_id == workspace_id))).scalar_one())


async def list_triggers(uow, client_id: str, workspace_id: str) -> list[dict[str, Any]]:
    rows = (await uow.session.execute(select(webhook_triggers).where(
        webhook_triggers.c.client_id == client_id, webhook_triggers.c.workspace_id == workspace_id)
        .order_by(webhook_triggers.c.created_at, webhook_triggers.c.trigger_id))).mappings().all()
    return [dict(row) for row in rows]


async def get_trigger(uow, client_id: str, trigger_id: str, *, lock: bool = False) -> dict[str, Any] | None:
    query = select(webhook_triggers).where(_trigger(client_id, trigger_id))
    if lock:
        query = query.with_for_update()
    row = (await uow.session.execute(query)).mappings().first()
    return None if row is None else dict(row)


async def insert_trigger(uow, values: dict[str, Any]) -> None:
    if values.get('tenant_id', CLIENT_WIDE_TENANT) != CLIENT_WIDE_TENANT:
        raise ValueError('webhook triggers are client-wide rows')
    await uow.session.execute(insert(webhook_triggers).values(**{**values, 'tenant_id': CLIENT_WIDE_TENANT}))  # writer-check: webhook_triggers


async def set_enabled(uow, client_id: str, trigger_id: str, enabled: bool, now: datetime) -> dict[str, Any] | None:
    row = (await uow.session.execute(update(webhook_triggers).where(_trigger(client_id, trigger_id)).values(  # writer-check: webhook_triggers
        enabled=enabled, revision=webhook_triggers.c.revision + 1, updated_at=now).returning(*webhook_triggers.c))).mappings().first()
    return None if row is None else dict(row)


async def set_secret(uow, client_id: str, trigger_id: str, *, generation: int, key_id: str, nonce: bytes, ciphertext: bytes,
                     now: datetime) -> bool:
    """The rotated secret, sealed for `generation` (the caller locked the row and read the previous generation)."""
    changed = (await uow.session.execute(update(webhook_triggers).where(  # writer-check: webhook_triggers
        _trigger(client_id, trigger_id), webhook_triggers.c.secret_generation == generation - 1).values(
        secret_generation=generation, key_id=key_id, nonce=nonce, ciphertext=ciphertext,
        revision=webhook_triggers.c.revision + 1, updated_at=now).returning(webhook_triggers.c.trigger_id))).scalar_one_or_none()
    return changed is not None


async def delete_trigger(uow, client_id: str, trigger_id: str) -> bool:
    await uow.session.execute(delete(webhook_deliveries).where(  # writer-check: webhook_deliveries
        webhook_deliveries.c.client_id == client_id, webhook_deliveries.c.trigger_id == trigger_id))
    gone = (await uow.session.execute(delete(webhook_triggers).where(_trigger(client_id, trigger_id))  # writer-check: webhook_triggers
                                      .returning(webhook_triggers.c.trigger_id))).scalar_one_or_none()
    return gone is not None


async def purge_workspace(uow, client_id: str, workspace_id: str) -> dict[str, int]:
    """A retired workspace's triggers (with their sealed signing secrets) and every delivery of them, deleted after the
    retirement COMMIT by the coordinator's `webhooks` step (`hosts/workspace_retirement.py`). Replay-safe: a second run counts 0."""
    mine = select(webhook_triggers.c.trigger_id).where(
        webhook_triggers.c.client_id == client_id, webhook_triggers.c.workspace_id == workspace_id)
    deliveries = (await uow.session.execute(delete(webhook_deliveries).where(  # writer-check: webhook_deliveries
        webhook_deliveries.c.client_id == client_id, webhook_deliveries.c.trigger_id.in_(mine))
        .returning(webhook_deliveries.c.record_id))).scalars().all()
    triggers = (await uow.session.execute(delete(webhook_triggers).where(  # writer-check: webhook_triggers
        webhook_triggers.c.client_id == client_id, webhook_triggers.c.workspace_id == workspace_id)
        .returning(webhook_triggers.c.trigger_id))).scalars().all()
    return {"triggers": len(triggers), "deliveries": len(deliveries)}


async def _prune(uow, client_id: str, trigger_id: str, keep_since: datetime) -> None:
    newest = (select(webhook_deliveries.c.record_id).where(
        webhook_deliveries.c.client_id == client_id, webhook_deliveries.c.trigger_id == trigger_id)
        .order_by(webhook_deliveries.c.created_at.desc(), webhook_deliveries.c.record_id.desc()).limit(DELIVERY_KEEP))
    await uow.session.execute(delete(webhook_deliveries).where(  # writer-check: webhook_deliveries
        webhook_deliveries.c.client_id == client_id, webhook_deliveries.c.trigger_id == trigger_id,
        webhook_deliveries.c.created_at < keep_since, webhook_deliveries.c.record_id.not_in(newest)))


async def add_delivery(uow, client_id: str, trigger_id: str, record_id: str, *, outcome: str, reason: str | None,
                       delivery_id: str | None, now: datetime, keep_s: float) -> None:
    """A refused call to a known trigger (why), then the trigger's old rows pruned (never one younger than `keep_s`)."""
    if outcome != 'refused':
        raise ValueError('only a refusal is added here; an acceptance is claimed')
    await uow.session.execute(insert(webhook_deliveries).values(  # writer-check: webhook_deliveries
        client_id=client_id, tenant_id=CLIENT_WIDE_TENANT, record_id=record_id, trigger_id=trigger_id,
        delivery_id=delivery_id, outcome='refused', reason=reason, run_id=None, created_at=now))
    await _prune(uow, client_id, trigger_id, now - timedelta(seconds=keep_s))


async def claim_delivery(uow, client_id: str, trigger_id: str, record_id: str, *, delivery_id: str, now: datetime,
                         keep_s: float) -> bool:
    """Record `delivery_id` as accepted, or False when this trigger already accepted it (a replay): the unique index decides,
    so two calls racing with one id cannot both pass."""
    claimed = (await uow.session.execute(pg_insert(webhook_deliveries).values(  # writer-check: webhook_deliveries
        client_id=client_id, tenant_id=CLIENT_WIDE_TENANT, record_id=record_id, trigger_id=trigger_id, delivery_id=delivery_id,
        outcome='accepted', reason=None, run_id=None, created_at=now)
        .on_conflict_do_nothing(index_elements=['client_id', 'trigger_id', 'delivery_id'],
                                index_where=webhook_deliveries.c.outcome == 'accepted')
        .returning(webhook_deliveries.c.record_id))).scalar_one_or_none()
    if claimed is None:
        return False
    await _prune(uow, client_id, trigger_id, now - timedelta(seconds=keep_s))
    return True


async def accepted_delivery(uow, client_id: str, trigger_id: str, delivery_id: str) -> dict[str, Any] | None:
    """The row that accepted `delivery_id` for this trigger, or None."""
    row = (await uow.session.execute(select(webhook_deliveries).where(
        webhook_deliveries.c.client_id == client_id, webhook_deliveries.c.trigger_id == trigger_id,
        webhook_deliveries.c.delivery_id == delivery_id, webhook_deliveries.c.outcome == 'accepted'))).mappings().first()
    return None if row is None else dict(row)


async def finish_delivery(uow, client_id: str, record_id: str, *, run_id: str | None, reason: str | None = None) -> None:
    """An accepted delivery's run, or (`run_id` None) its failure to reach the agent: the row leaves `accepted`, so the sender's
    retry with the same id is a new try (the agent's own request key still starts its work once)."""
    values = {'run_id': run_id} if run_id is not None else {'outcome': 'failed', 'reason': reason or 'agent_unavailable'}
    await uow.session.execute(update(webhook_deliveries).where(  # writer-check: webhook_deliveries
        webhook_deliveries.c.client_id == client_id, webhook_deliveries.c.record_id == record_id,
        webhook_deliveries.c.outcome == 'accepted').values(**values))


async def list_deliveries(uow, client_id: str, trigger_id: str, limit: int) -> list[dict[str, Any]]:
    rows = (await uow.session.execute(select(webhook_deliveries).where(
        webhook_deliveries.c.client_id == client_id, webhook_deliveries.c.trigger_id == trigger_id)
        .order_by(webhook_deliveries.c.created_at.desc(), webhook_deliveries.c.record_id.desc()).limit(limit))).mappings().all()
    return [dict(row) for row in rows]
