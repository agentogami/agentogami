"""/ item 10 S5: the typed erased lookup, read before any stored run payload is decoded.

`erased_runs` (migration 0030) holds a run's identity receipt after workspace erasure; the original `runs`
row, its input, result and history are gone or going. Every path that is about to decode a stored run (the
request-key replay, the spec routing lookups, a fresh continuation's source, the result, inspection and
event-stream readers) asks here first. A hit is the typed `RunErased`, never a malformed or synthetic
`Run`: the receipt wins over the payload decoders, a replay of an erased request key inserts no
`run_requests` or `runs` row, and the retained `run_requests` row is never turned into a fresh admission.

Reads only (runtime writes the table, later, from the retirement transaction). The lookup is scoped by the
caller's client and tenant (`in_scope`), so another client's receipt is invisible. `RunErased` is a
`NotFound`, so every existing host mapping stays a 404 that confirms nothing; a caller that needs the
distinction catches it first. Which public status the typed outcome earns is the DELETE route's decision
(S10), not this slice's.

"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select

from agentogami.contracts import NotFound, Principal
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope
from agentogami.kernel.state.request_keys import request_key_digest


@dataclass(frozen=True)
class ErasedReceipt:
    """The retained identity of an erased run: ids, final status, admitted mode and verified digests. No input,
    result, principal/scope JSON, request key or history (`erased_runs` has no such column)."""

    run_id: str
    workspace_id: str
    root_run_id: str
    parent_run_id: str | None
    status: str
    mode: str
    generation: int
    spec_hash: str
    request_fingerprint: str
    run_created_at: datetime
    created_at: datetime


class RunErased(NotFound):
    """The run (or the run an erased request key belongs to) has an erasure receipt. Private typed outcome of
    the lookups in this module; `receipt` is the retained identity, never a `Run`."""

    def __init__(self, receipt: ErasedReceipt) -> None:
        super().__init__(f"no run {receipt.run_id!r}")
        self.receipt = receipt


_COLUMNS = tuple(tables.erased_runs.c[name] for name in (
    "run_id", "workspace_id", "root_run_id", "parent_run_id", "status", "mode", "generation", "spec_hash",
    "request_fingerprint", "run_created_at", "created_at"))


def _receipt(row: Any) -> ErasedReceipt:
    return ErasedReceipt(**{column.name: row._mapping[column.name] for column in _COLUMNS})


async def erased_receipt(uow: Any, run_id: str) -> ErasedReceipt | None:
    """The receipt of `run_id` in the unit's scope, or ``None``. Reads only the receipt table."""
    erased = tables.erased_runs
    row = (await uow.session.execute(
        select(*_COLUMNS).where(erased.c.run_id == run_id, *in_scope(erased, uow.scope)))).first()
    return None if row is None else _receipt(row)


async def require_not_erased(uow: Any, run_id: str) -> None:
    """Raise `RunErased` when `run_id` has a receipt; call before any `uow.runs.get` of that id."""
    receipt = await erased_receipt(uow, run_id)
    if receipt is not None:
        raise RunErased(receipt)


async def erased_request(uow: Any, principal: Principal, request_key: str) -> tuple[str, ErasedReceipt] | None:
    """The stored fingerprint and receipt of an erased run that `principal` admitted under `request_key`, else
    ``None``. The key is the caller's exact key (hashed here like every comparison of the column); the
    retained `run_requests` row, scoped by client, tenant and subject, names the run, so another subject's or
    tenant's key never finds a receipt. One read of both tables; nothing is inserted."""
    requests, erased = tables.run_requests, tables.erased_runs
    row = (await uow.session.execute(
        select(requests.c.fingerprint, *_COLUMNS)
        .select_from(requests.join(erased, (erased.c.client_id == requests.c.client_id)
                                   & (erased.c.tenant_id == requests.c.tenant_id)
                                   & (erased.c.run_id == requests.c.run_id)))
        .where(requests.c.client_id == principal.client_id, requests.c.tenant_id == principal.tenant_id,
               requests.c.subject_id == principal.subject_id,
               requests.c.request_key == request_key_digest(request_key)))).first()
    if row is None:
        return None
    return row.fingerprint, _receipt(row)


__all__ = ["ErasedReceipt", "RunErased", "erased_receipt", "erased_request", "require_not_erased"]
