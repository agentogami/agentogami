"""item 10 S6.3: the events custodian's deletion port (S6.1/S6.2 pattern).

Events write `outbox_events` (every committed event of a run: admission, tool and approval payloads, results)
and `event_sequences` (one counter row per run). Both are keyed by `run_id`, so a workspace's rows are those of
its runs, found the way every custodian finds them (S6.1 C2): the immutable 0027 origin while the `runs` rows
exist, and the `erased_runs` receipts (by `workspace_id`) once the runtime purge removed them. This module sits
in the events layer, below policy, so it reads the two state tables itself instead of importing policy's
helpers; the exact same rule decides the runs.

Three private steps for one workspace, called by the retirement coordinator (S8), never by a route:

1. `events_census(uow, workspace)`: plain scoped reads under the retirement barrier. One `run` member per run
   that has events or a sequence row, whose provenance digest freezes the exact event count and last sequence:
   an event written after the retirement changes it and the purge refuses (a fence failure, never a silent
   delete). Nothing here is busy or shared: an event belongs to exactly one run. The runtime census refuses
   unfinished runs, so no producer is mid-flight; the relay and stream fences are S7's. Events already
   exported (`exported_at`) went to the recipient the exporter named: /not erasable from here.
2. `check_events_manifest(uow, census)`: in the canonical binding-owned retirement transaction, after
   `publish_retirement` and before its COMMIT; the frozen manifest is the receipt. Writes nothing.
3. `purge_event_rows(uow, workspace)`: only after that COMMIT (`retiring`/`erased`); every run found must be a
   frozen member; deletes events then sequence rows and verifies absence. A replay deletes nothing more.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from sqlalchemy import delete, func, select

from agentogami.contracts import GuardViolation, Scope
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

MAX_MEMBERS = 10_000  # the manifest's NET-NEW member bound (workspace_lifecycle.ErasureManifest)
_IDENTITY_DOMAIN = b"agentogami/erasure/events/run/v1\x00"
_PROVENANCE_DOMAIN = b"agentogami/erasure/events/run-provenance/v1\x00"


def _sha(domain: bytes, parts: list) -> str:
    return hashlib.sha256(domain + json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _workspace(raw) -> WorkspaceAttribution:
    if not isinstance(raw, WorkspaceAttribution):
        raise GuardViolation("events erasure requires a verified workspace attribution")
    workspace = WorkspaceAttribution.model_validate(raw.model_dump())  # model_copy updates are unchecked
    if workspace.kind != "user":
        raise GuardViolation("events erasure requires the workspace's human owner")
    return workspace


def _scope(uow, workspace) -> Scope:
    scope = uow.scope
    if (scope.client_id, scope.tenant_id) != (workspace.client_id, workspace.tenant_id):
        raise GuardViolation("events erasure scope differs from the workspace")
    return scope


async def _lifecycle(uow, workspace, states):
    table = tables.workspace_lifecycle
    row = (await uow.session.execute(select(table).where(table.c.client_id == workspace.client_id,
        table.c.tenant_id == workspace.tenant_id, table.c.workspace_id == workspace.workspace_id))).mappings().first()
    if row is None or row["owner_subject_id"] != workspace.subject_id or row["contract_version"] != 1:
        raise GuardViolation("workspace retirement ownership is unavailable")
    if row["state"] not in states:
        raise GuardViolation("workspace retirement is not published")
    return row


async def _run_ids(uow, scope, workspace) -> set[str]:
    """The workspace's runs: exact live origin, or its runtime receipt. An owner mismatch is corrupt custody."""
    runs, erased = tables.runs, tables.erased_runs
    live = (await uow.session.execute(select(runs.c.run_id, runs.c.workspace_owner_subject_id).where(
        *in_scope(runs, scope), runs.c.workspace_id == workspace.workspace_id))).all()
    gone = (await uow.session.execute(select(erased.c.run_id, erased.c.workspace_owner_subject_id).where(
        *in_scope(erased, scope), erased.c.workspace_id == workspace.workspace_id))).all()
    if any(row.workspace_owner_subject_id != workspace.subject_id for row in (*live, *gone)):
        raise GuardViolation("workspace run origin owner differs")
    return {row.run_id for row in live} | {row.run_id for row in gone}


@dataclass(frozen=True)
class EventsCensus:
    workspace: object
    run_ids: tuple[str, ...]
    members: tuple[dict, ...]
    counts: dict = field(default_factory=dict, compare=False)

    @property
    def complete(self) -> bool:
        """An event belongs to exactly one run, so nothing is kept back."""
        return True


@dataclass(frozen=True)
class EventsPurge:
    """Rows deleted by this call (zero on a replay); absence is verified before it returns."""

    outbox_events: int
    event_sequences: int


async def _facts(uow, scope, workspace) -> dict[str, tuple[int, int, int | None]]:
    """run id -> (event count, last event seq, sequence counter) for every run of the workspace with rows."""
    run_ids = sorted(await _run_ids(uow, scope, workspace))
    if not run_ids:
        return {}
    events, sequences = tables.outbox_events, tables.event_sequences
    found = {row.run_id: [row.n, row.last, None] for row in (await uow.session.execute(select(
        events.c.run_id, func.count().label("n"), func.max(events.c.seq).label("last")).where(
        *in_scope(events, scope), events.c.run_id.in_(run_ids)).group_by(events.c.run_id))).all()}
    for row in (await uow.session.execute(select(sequences.c.run_id, sequences.c.last_seq).where(
            *in_scope(sequences, scope), sequences.c.run_id.in_(run_ids)))).all():
        found.setdefault(row.run_id, [0, 0, None])[2] = row.last_seq
    return {run_id: tuple(values) for run_id, values in found.items()}


def _members(scope, facts) -> set[tuple[str, str, str]]:
    return {("run", _sha(_IDENTITY_DOMAIN, [scope.client_id, scope.tenant_id, run_id]),
             _sha(_PROVENANCE_DOMAIN, [run_id, *values])) for run_id, values in facts.items()}


async def events_census(uow, workspace) -> EventsCensus:
    """Plain scoped reads only: the runs with event rows and the exact state to freeze."""
    workspace = _workspace(workspace)
    scope = _scope(uow, workspace)
    facts = await _facts(uow, scope, workspace)
    members = _members(scope, facts)
    if len(members) > MAX_MEMBERS:
        raise GuardViolation("workspace event rows exceed the manifest bound")
    return EventsCensus(
        workspace=workspace, run_ids=tuple(sorted(facts)),
        members=tuple({"custodian": "events", "kind": kind, "identity_digest": identity, "provenance_digest": provenance}
                      for kind, identity, provenance in sorted(members, key=lambda item: item[1])),
        counts={"outbox_events": sum(values[0] for values in facts.values()),
                "event_sequences": sum(1 for values in facts.values() if values[2] is not None)})


def _frozen(row) -> set[tuple[str, str, str]]:
    document = row["manifest"] or {}
    return {(member["kind"], member["identity_digest"], member["provenance_digest"])
            for member in document.get("members", ()) if member.get("custodian") == "events"}


async def check_events_manifest(uow, census: EventsCensus) -> None:
    """In the retirement transaction, after `publish_retirement` and before its COMMIT. Writes nothing."""
    permit = getattr(uow, "_workspace_retirement_permit", None)
    if (not isinstance(census, EventsCensus) or permit is None or permit.uow is not uow
            or uow.session.get_transaction() is not permit.transaction or permit.workspace != census.workspace):
        raise GuardViolation("workspace retirement permit is unavailable")
    workspace = _workspace(census.workspace)
    row = await _lifecycle(uow, workspace, ("retiring",))
    again = await events_census(uow, workspace)
    if again != census or {(m["kind"], m["identity_digest"], m["provenance_digest"]) for m in census.members} != _frozen(row):
        raise GuardViolation("events erasure census differs from the frozen manifest")


async def purge_event_rows(uow, workspace) -> EventsPurge:
    """After the retirement COMMIT: delete the workspace's events and sequence rows in the caller's unit."""
    if (getattr(uow, "_workspace_retirement_permit", None) is not None
            or getattr(uow, "_workspace_binding", None) is not None):
        # No payload purge before the retirement COMMIT; its own transaction would see its own receipts.
        raise GuardViolation("events erasure purge must follow the retirement commit")
    workspace = _workspace(workspace)
    scope = _scope(uow, workspace)
    row = await _lifecycle(uow, workspace, ("retiring", "erased"))
    facts = await _facts(uow, scope, workspace)
    if not _members(scope, facts) <= _frozen(row):
        raise GuardViolation("workspace event rows differ from the frozen manifest")
    ids = sorted(facts)
    counts = dict.fromkeys(("outbox_events", "event_sequences"), 0)
    if not ids:
        return EventsPurge(**counts)
    events, sequences = tables.outbox_events, tables.event_sequences
    # Lock order: the sequence rows (sorted), the lock every emitter takes last, then the events.
    await uow.session.execute(select(sequences.c.run_id).where(
        *in_scope(sequences, scope), sequences.c.run_id.in_(ids)).order_by(sequences.c.run_id).with_for_update())
    counts["outbox_events"] = (await uow.session.execute(delete(tables.outbox_events).where(
        *in_scope(events, scope), events.c.run_id.in_(ids)))).rowcount
    counts["event_sequences"] = (await uow.session.execute(delete(tables.event_sequences).where(
        *in_scope(sequences, scope), sequences.c.run_id.in_(ids)))).rowcount
    for table in (events, sequences):
        if await uow.session.scalar(select(func.count()).select_from(table).where(
                *in_scope(table, scope), table.c.run_id.in_(ids))):
            raise GuardViolation("workspace event erasure left rows")
    return EventsPurge(**counts)


# The custody helpers the budget custodian shares. Budget is policy's sibling in the layers, so it cannot import
# policy's `workspace_runs` and friends; it can import this lower layer, which decides the workspace's runs by the
# same two facts (live exact origin, runtime receipt).
workspace_attribution = _workspace
workspace_scope = _scope
lifecycle_row = _lifecycle
workspace_run_ids = _run_ids

__all__ = ["EventsCensus", "EventsPurge", "check_events_manifest", "events_census", "lifecycle_row",
           "purge_event_rows", "workspace_attribution", "workspace_run_ids", "workspace_scope"]
