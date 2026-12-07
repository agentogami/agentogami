"""The `agent_addresses`, `developer_keys` and `developer_key_days` row writes: a live agent's public address and its developer
keys (migration 0046; design section 8.1: one writer per table, here policy; state-events.md section 4, Client-wide rows).

- `address_of` / `address_by_slug`: the address row of a workspace, or of a slug;
- `ensure_address`: the workspace's address, made on first need with the caller's slug (never reused, unique across the platform);
- `create_key`: one new key row, or `None` at the live-key limit (the workspace's address row is locked `FOR UPDATE` first, so two
  creations cannot both pass the limit; `state/lock_order.py`);
- `list_keys`: a workspace's keys, newest first, with the 30-day counts;
- `revoke_key`: the revocation (idempotent), or `None` when the workspace has no such key;
- `find_key`: the key a presented key's sha256 names, with the slug of its workspace, for the gateway's per-request check;
- `retire_workspace`: the workspace's retirement (item 10): its address is retired and every live key revoked, idempotently;
- `add_usage`: the gateway's flushed counters, upserted per key and day;
- `set_public_chat` (migration 0064): the client's own switch of the public chat page and widget, with who and when.

These are plain rows in the caller's unit of work. Who may make or revoke a key (the current human owner of the workspace, a
live agent, not an internal one) and the shape of the key itself (`alk_`, the checksum) are the host's (`hosts/developer_keys.py`);
the table holds the key's sha256, a 12-hex id, a name and a hint (the last four characters), and never the key. The rows are the
client's, with the reserved tenant `*`, so every query filters by `client_id`. Only the developer-key routes and the agent gateway
(`hosts/developer_keys.py`, `hosts/agent_gateway.py`) import this module.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from agentogami.kernel.state import CLIENT_WIDE_TENANT, SqlUnitOfWork, tables

__all__ = ["Address", "KeyAuth", "KeyRow", "add_usage", "address_by_slug", "address_of", "create_key", "ensure_address",
           "find_key", "list_keys", "retire_workspace", "revoke_key", "set_public_chat"]

logger = logging.getLogger(__name__)

SLUG_ATTEMPTS = 8   # NET-NEW: a slug's six random characters collide about once in 10^9; eight tries is never reached by chance


@dataclass(frozen=True)
class Address:
    workspace_id: str
    slug: str
    created_at: datetime
    retired_at: datetime | None = None
    # The public chat page and widget, off until the client's own click (an address made before 0064: on)
    public_chat: bool = False
    public_chat_by: str | None = None
    public_chat_at: datetime | None = None


@dataclass(frozen=True)
class KeyRow:
    """One row of `developer_keys`, with its 30-day counts (zero when `list_keys` did not read them)."""

    key_id: str
    workspace_id: str
    name: str
    hint: str
    created_by: str
    created_at: datetime
    last_used_at: datetime | None
    requests_total: int
    revoked_at: datetime | None
    requests_30d: int = 0
    rate_limited_30d: int = 0


@dataclass(frozen=True)
class KeyAuth:
    """What the gateway needs to know about a presented key: whose it is and whether it still works."""

    key_id: str
    workspace_id: str
    slug: str | None
    revoked: bool


def _address(row) -> Address:
    return Address(workspace_id=row["workspace_id"], slug=row["slug"], created_at=row["created_at"], retired_at=row["retired_at"],
                   public_chat=bool(row["public_chat"]), public_chat_by=row["public_chat_by"], public_chat_at=row["public_chat_at"])


def _key(row, *, requests_30d: int = 0, rate_limited_30d: int = 0) -> KeyRow:
    return KeyRow(key_id=row["key_id"], workspace_id=row["workspace_id"], name=row["name"], hint=row["hint"],
                  created_by=row["created_by"], created_at=row["created_at"], last_used_at=row["last_used_at"],
                  requests_total=row["requests_total"], revoked_at=row["revoked_at"], requests_30d=requests_30d,
                  rate_limited_30d=rate_limited_30d)


async def address_of(uow: SqlUnitOfWork, client_id: str, workspace_id: str) -> Address | None:
    table = tables.agent_addresses
    row = (await uow.session.execute(select(table).where(table.c.client_id == client_id,
                                                         table.c.workspace_id == workspace_id))).mappings().first()
    return None if row is None else _address(row)


async def address_by_slug(uow: SqlUnitOfWork, client_id: str, slug: str) -> Address | None:
    table = tables.agent_addresses
    row = (await uow.session.execute(select(table).where(table.c.client_id == client_id,
                                                         table.c.slug == slug))).mappings().first()
    return None if row is None else _address(row)


async def ensure_address(uow: SqlUnitOfWork, *, client_id: str, workspace_id: str, make_slug: Callable[[], str]) -> Address:
    """The workspace's address, made now when it has none. `make_slug()` gives a fresh candidate each call; one that is taken (or
    a concurrent creation for the same workspace) is retried, so the first committed row wins and a slug is never two workspaces'.
    A workspace's slug never changes once made."""
    table = tables.agent_addresses
    for _ in range(SLUG_ATTEMPTS):
        found = await address_of(uow, client_id, workspace_id)
        if found is not None:
            return found
        written = (await uow.session.execute(
            pg_insert(table).values(client_id=client_id, tenant_id=CLIENT_WIDE_TENANT, workspace_id=workspace_id,
                                    slug=make_slug()).on_conflict_do_nothing().returning(*table.c))).mappings().first()
        if written is not None:
            logger.info("agent address made: client=%s", client_id)
            return _address(written)
    raise RuntimeError("no free address slug after several tries")


async def set_public_chat(uow: SqlUnitOfWork, *, client_id: str, workspace_id: str, on: bool, by: str,
                          at: datetime) -> Address | None:
    """Switch the workspace's public chat page and widget on or off, recording the person (`by`) and the time of the click; the
    address after it, or `None` when the workspace has no address. Only the host route that handles that person's own click calls
    it (`hosts/golive.py:GoLive.set_public_link`): no model, tool or visitor reaches it."""
    table = tables.agent_addresses
    row = (await uow.session.execute(
        update(table).where(table.c.client_id == client_id, table.c.workspace_id == workspace_id)
        .values(public_chat=on, public_chat_by=by, public_chat_at=at).returning(*table.c))).mappings().first()
    if row is not None:
        logger.info("agent public chat switched %s: client=%s", "on" if on else "off", client_id)
    return None if row is None else _address(row)


async def create_key(uow: SqlUnitOfWork, *, client_id: str, workspace_id: str, key_id: str, name: str, hint: str,
                     secret_sha256: str, created_by: str, now: datetime, max_live: int) -> KeyRow | None:
    """Insert the key, or `None` (nothing written) when the workspace already has `max_live` live keys. The workspace's address
    row is locked first, so concurrent creations queue; the workspace must have an address (`LookupError` otherwise)."""
    addresses = tables.agent_addresses
    keys = tables.developer_keys
    locked = (await uow.session.execute(select(addresses.c.workspace_id).where(
        addresses.c.client_id == client_id, addresses.c.workspace_id == workspace_id, addresses.c.retired_at.is_(None))
        .with_for_update())).first()
    if locked is None:
        raise LookupError("the workspace has no live public address")
    live = (await uow.session.execute(select(func.count()).select_from(keys).where(
        keys.c.client_id == client_id, keys.c.workspace_id == workspace_id, keys.c.revoked_at.is_(None)))).scalar_one()
    if live >= max_live:
        return None
    written = (await uow.session.execute(keys.insert().values(
        client_id=client_id, tenant_id=CLIENT_WIDE_TENANT, key_id=key_id, workspace_id=workspace_id, name=name, hint=hint,
        secret_sha256=secret_sha256, created_by=created_by, created_at=now).returning(*keys.c))).mappings().one()
    logger.info("developer key made: client=%s key=%s by=%s", client_id, key_id, created_by)   # never the key
    return _key(written)


async def list_keys(uow: SqlUnitOfWork, client_id: str, workspace_id: str, *, since: date) -> list[KeyRow]:
    """The workspace's keys, newest first, each with the requests served and refused on and after day `since`."""
    keys, days = tables.developer_keys, tables.developer_key_days
    rows = (await uow.session.execute(select(keys).where(keys.c.client_id == client_id, keys.c.workspace_id == workspace_id)
                                      .order_by(keys.c.created_at.desc(), keys.c.key_id))).mappings().all()
    if not rows:
        return []
    counts = {key: (int(requests), int(limited)) for key, requests, limited in (await uow.session.execute(
        select(days.c.key_id, func.coalesce(func.sum(days.c.requests), 0), func.coalesce(func.sum(days.c.rate_limited), 0))
        .where(days.c.client_id == client_id, days.c.key_id.in_([row["key_id"] for row in rows]), days.c.day >= since)
        .group_by(days.c.key_id))).all()}
    return [_key(row, requests_30d=counts.get(row["key_id"], (0, 0))[0], rate_limited_30d=counts.get(row["key_id"], (0, 0))[1])
            for row in rows]


async def revoke_key(uow: SqlUnitOfWork, *, client_id: str, workspace_id: str, key_id: str, by: str,
                     now: datetime) -> bool | None:
    """Revoke the workspace's key: `True` (revoked now, or already revoked: idempotent), or `None` when the workspace has no
    such key. A second revocation keeps the first one's time and person."""
    keys = tables.developer_keys
    row = (await uow.session.execute(select(keys.c.revoked_at).where(
        keys.c.client_id == client_id, keys.c.workspace_id == workspace_id, keys.c.key_id == key_id).with_for_update())).first()
    if row is None:
        return None
    if row[0] is None:
        await uow.session.execute(update(keys).where(keys.c.client_id == client_id, keys.c.key_id == key_id)
                                  .values(revoked_at=now, revoked_by=by))
        logger.info("developer key revoked: client=%s key=%s by=%s", client_id, key_id, by)
    return True


async def retire_workspace(uow: SqlUnitOfWork, *, client_id: str, workspace_id: str, by: str, now: datetime) -> dict[str, int]:
    """The workspace is retired or deleted (item 10; the coordinator's `developer_keys` step, after the retirement COMMIT):
    its address is retired (`retired_at`; the row and its slug stay, so the slug is never reused) and every live key is revoked
    (by `by`, at `now`; a key revoked earlier keeps its own time and person). Idempotent: a replay changes nothing and counts 0.
    The address row first, then the live key rows locked in `key_id` order, then one bulk update (`state/lock_order.py`). Returns `{"addresses": n, "keys": n}` newly retired or revoked."""
    addresses = tables.agent_addresses
    keys = tables.developer_keys
    retired = await uow.session.execute(update(addresses).where(
        addresses.c.client_id == client_id, addresses.c.workspace_id == workspace_id, addresses.c.retired_at.is_(None))
        .values(retired_at=now))
    # The workspace's live key rows are locked one by one in `key_id` order BEFORE the bulk update, so two retirements, a revocation and a
    # usage flush (which also take key rows in `key_id` order) never wait for each other in a cycle (`state/lock_order.py`).
    await uow.session.execute(select(keys.c.key_id).where(
        keys.c.client_id == client_id, keys.c.workspace_id == workspace_id, keys.c.revoked_at.is_(None))
        .order_by(keys.c.key_id).with_for_update())
    revoked = await uow.session.execute(update(keys).where(
        keys.c.client_id == client_id, keys.c.workspace_id == workspace_id, keys.c.revoked_at.is_(None))
        .values(revoked_at=now, revoked_by=by))
    if retired.rowcount or revoked.rowcount:
        logger.info("developer keys retired with their workspace: client=%s addresses=%s keys=%s by=%s", client_id,
                    retired.rowcount, revoked.rowcount, by)
    return {"addresses": retired.rowcount, "keys": revoked.rowcount}


async def find_key(uow: SqlUnitOfWork, client_id: str, secret_sha256: str) -> KeyAuth | None:
    """The key whose sha256 is `secret_sha256`, with its workspace's slug: one read, on every gateway request."""
    keys, addresses = tables.developer_keys, tables.agent_addresses
    row = (await uow.session.execute(
        select(keys.c.key_id, keys.c.workspace_id, keys.c.revoked_at, addresses.c.slug, addresses.c.retired_at)
        .select_from(keys.outerjoin(addresses, (addresses.c.client_id == keys.c.client_id)
                                    & (addresses.c.workspace_id == keys.c.workspace_id)))
        .where(keys.c.client_id == client_id, keys.c.secret_sha256 == secret_sha256))).mappings().first()
    if row is None:
        return None
    # a key of a retired workspace is revoked in the same transaction as the address; the address is looked at too, belt and braces
    return KeyAuth(key_id=row["key_id"], workspace_id=row["workspace_id"], slug=row["slug"],
                   revoked=row["revoked_at"] is not None or row["retired_at"] is not None)


async def add_usage(uow: SqlUnitOfWork, *, client_id: str, counts: Mapping[tuple[str, date], tuple[int, int]],
                    used: Mapping[str, datetime]) -> None:
    """Add the gateway's counters: `counts[(key_id, day)] = (served, refused)` upserted into `developer_key_days`, and for each key
    in `used` (key_id -> its last request's time) the total and `last_used_at`. Key by key in `key_id` order, one statement each
    (`state/lock_order.py`)."""
    days = tables.developer_key_days
    for (key_id, day), (served, refused) in sorted(counts.items()):
        await uow.session.execute(
            pg_insert(days).values(client_id=client_id, tenant_id=CLIENT_WIDE_TENANT, key_id=key_id, day=day, requests=served,
                                   rate_limited=refused)
            .on_conflict_do_update(index_elements=[days.c.client_id, days.c.key_id, days.c.day],
                                   set_={"requests": days.c.requests + served, "rate_limited": days.c.rate_limited + refused}))
    served_by_key: dict[str, int] = {}
    for (key_id, _day), (served, _refused) in counts.items():
        served_by_key[key_id] = served_by_key.get(key_id, 0) + served
    keys = tables.developer_keys
    for key_id, when in sorted(used.items()):
        await uow.session.execute(update(keys).where(keys.c.client_id == client_id, keys.c.key_id == key_id).values(
            requests_total=keys.c.requests_total + served_by_key.get(key_id, 0),
            last_used_at=func.greatest(func.coalesce(keys.c.last_used_at, when), when)))
