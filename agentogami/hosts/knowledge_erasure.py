"""item 10 S6.3: the knowledge custodian's deletion port (S6.1/S6.2 pattern).

Knowledge indexes are tenant-wide: an index name is not an owner. What belongs to a workspace is exactly what
its own ingest jobs selected, the rule the export reader and `KnowledgeStore.owned_chunk` use
(`hosts/client_export_knowledge.py`): a job row of `cap_knowledge.ingest_results` with the workspace owner's
`owner_subject_id` and a `run_id` of one of the workspace's runs (live, or erased: found through the
`erased_runs` receipts by `workspace_id`, `kernel/policy/erasure.py:workspace_runs`), and the sources its
`selection` names (`KnowledgeStore.selected_source_id`, the key `hosts/knowledge.py:_publish` writes).

Erased with the workspace: its job rows, and the `sources` rows (with their `chunks`) that ONLY its jobs ever
selected. Kept and listed (switch `SHARED_REFERENCE_POLICY`; any value but keep_shared refuses): a
source that a job of another owner, another workspace or an unattributed run also selected (the same text
ingested again reuses the row: `_publish` skips an unchanged hash). The index rows themselves are tenant
configuration and are never touched. Sources no job selected (older ingests) are nobody's to erase here and
are not looked at. Knowledge writes no blobs, so it freezes no names.

Three private steps for one workspace, called by the retirement coordinator (S8), never by a route:

1. `knowledge_census(uow, workspace)`: plain scoped reads under the retirement barrier. It refuses unfinished
   or uncertain jobs (`selected`, `running`, `unresolved`) and a job of the workspace's run owned by someone
   else. It returns one `knowledge` member per erased job and source.
2. `check_knowledge_manifest(uow, census)`: in the canonical binding-owned retirement transaction, after
   `publish_retirement` and before its COMMIT: the census again must equal the given one and the frozen
   members. Knowledge keeps no receipt table: the frozen manifest is its receipt. Writes nothing.
3. `purge_knowledge_rows(uow, workspace)`: only after that COMMIT. Every row found must be a frozen member;
   it takes the index rows FOR UPDATE (the lock `replace_source` takes before it deletes chunks), then deletes
   chunks, sources and jobs, and verifies absence. A replay deletes nothing more.

Pattern from hermes-agent@0a374d16 hermes_cli/profiles.py:delete_profile (L1779-1869), as the other custodians; the ownership rule is
`KnowledgeStore.owned_chunk` (agentogami/capabilities/knowledge/store.py).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from sqlalchemy import delete, false, func, select

from agentogami.capabilities.knowledge.store import chunk_rows, indexes, ingest_results, selected_source_id, sources
from agentogami.contracts import GuardViolation
from agentogami.kernel.policy.erasure import (
    CustodyRefused, erasure_scope, erasure_workspace, keeps_shared, refuse_inside_retirement, retired_lifecycle,
    workspace_runs,
)
from agentogami.kernel.state.repositories import in_scope

MAX_MEMBERS = 10_000
_UNFINISHED = ("selected", "running", "unresolved")
_DOMAINS = {kind: (f"agentogami/erasure/knowledge/{kind}/v1\x00".encode(),
                   f"agentogami/erasure/knowledge/{kind}-provenance/v1\x00".encode()) for kind in ("job", "source")}


def _sha(domain: bytes, parts: list) -> str:
    return hashlib.sha256(domain + json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _in(column, values):
    return column.in_(sorted(values)) if values else false()


def _source_ids(selection) -> set[tuple[str, str]]:
    """`(kind, source_id)` pairs a job selection names; anything malformed names nothing ('s one key rule)."""
    if not isinstance(selection, dict) or not isinstance(selection.get("kind"), str) \
            or not isinstance(selection.get("sources"), list):
        return set()
    return {(selection["kind"], source_id) for source in selection["sources"]
            if (source_id := selected_source_id(selection, source)) is not None}


@dataclass(frozen=True)
class KnowledgeCensus:
    workspace: object
    job_ids: tuple[str, ...]
    source_ids: tuple[str, ...]  # "<index>/<source_id>" of the erased sources
    members: tuple[dict, ...]
    shared: tuple[str, ...] = ()  # "<index>/<source_id>", kept and listed
    counts: dict = field(default_factory=dict, compare=False)

    @property
    def complete(self) -> bool:
        return not self.shared


@dataclass(frozen=True)
class KnowledgePurge:
    """Rows deleted by this call (zero on a replay); absence is verified before it returns."""

    chunks: int
    sources: int
    ingest_results: int


@dataclass
class _Rows:
    jobs: dict  # job_id -> row
    erased: dict  # (index, source_id) -> row
    shared: set
    busy: set
    foreign: set

    def members(self, scope) -> set[tuple[str, str, str]]:
        found = set()
        identity, provenance = _DOMAINS["job"]
        for job_id, row in self.jobs.items():
            found.add(("knowledge", _sha(identity, [scope.client_id, scope.tenant_id, job_id]),
                       _sha(provenance, [job_id, row["index_name"], row["state"], row["run_id"], row["pages_read"],
                                         row["chunks"]])))
        identity, provenance = _DOMAINS["source"]
        for (index, source_id), row in self.erased.items():
            found.add(("knowledge", _sha(identity, [scope.client_id, scope.tenant_id, index, source_id]),
                       _sha(provenance, [index, source_id, row["kind"], row["content_sha256"], row["chunks"]])))
        return found


async def _knowledge_rows(uow, scope, workspace) -> _Rows:
    run_ids, _, _ = await workspace_runs(uow, scope, workspace)
    # A copied workspace's jobs name the copy's job run, which has no run row; the retirement of the copy finds them.
    from agentogami.hosts.agent_copy_origins import knowledge_origins
    run_ids = set(await knowledge_origins(uow.session, scope.client_id, scope.tenant_id, workspace.subject_id, workspace.workspace_id, tuple(run_ids)))
    rows = _Rows({}, {}, set(), set(), set())
    columns = [ingest_results.c[name] for name in ("job_id", "index_name", "state", "run_id", "owner_subject_id",
                                                  "selection", "pages_read", "chunks")]
    for row in (await uow.session.execute(select(*columns).where(
            *in_scope(ingest_results, scope), _in(ingest_results.c.run_id, run_ids)))).mappings():
        rows.jobs[row["job_id"]] = dict(row)
        if row["owner_subject_id"] != workspace.subject_id:
            rows.foreign.add(row["job_id"])  # a job of another owner inside this workspace's run: corrupt custody
        elif row["state"] in _UNFINISHED:
            rows.busy.add(row["job_id"])
    if not rows.jobs:
        return rows
    mine: dict[str, set[str]] = {}  # index -> source ids this workspace's jobs selected
    for row in rows.jobs.values():
        mine.setdefault(row["index_name"], set()).update(source_id for _, source_id in _source_ids(row["selection"]))
    for index, wanted in sorted(mine.items()):
        if not wanted:
            continue
        found = {row["source_id"]: dict(row) for row in (await uow.session.execute(select(
            sources.c.source_id, sources.c.kind, sources.c.content_sha256).where(
            *in_scope(sources, scope), sources.c.index_name == index, _in(sources.c.source_id, wanted)))).mappings()}
        if not found:
            continue
        counts = dict((await uow.session.execute(select(chunk_rows.c.source_id, func.count()).where(
            *in_scope(chunk_rows, scope), chunk_rows.c.index_name == index,
            _in(chunk_rows.c.source_id, found)).group_by(chunk_rows.c.source_id))).all())
        # Every other job of this index that selected the same source: it is shared, whoever owns that job.
        others: set[str] = set()
        for job in (await uow.session.execute(select(ingest_results.c.job_id, ingest_results.c.selection).where(
                *in_scope(ingest_results, scope), ingest_results.c.index_name == index,
                ingest_results.c.job_id.not_in(sorted(rows.jobs))))).mappings():
            others.update(source_id for _, source_id in _source_ids(job["selection"]))
        for source_id, row in found.items():
            row["chunks"] = counts.get(source_id, 0)
            if source_id in others:
                rows.shared.add(f"{index}/{source_id}")
            else:
                rows.erased[(index, source_id)] = row
    return rows


async def knowledge_census(uow, workspace) -> KnowledgeCensus:
    """Plain scoped reads only. Raises `CustodyRefused` (nothing written) or returns the rows to erase."""
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    rows = await _knowledge_rows(uow, scope, workspace)
    shared = sorted(rows.shared)
    if rows.busy or rows.foreign or (shared and not keeps_shared()):
        raise CustodyRefused("knowledge", busy=sorted(rows.busy), residue=sorted(rows.foreign), shared=shared)
    members = rows.members(scope)
    if len(members) > MAX_MEMBERS:
        raise GuardViolation("workspace knowledge rows exceed the manifest bound")
    counts = {"ingest_results": len(rows.jobs), "sources": len(rows.erased),
              "chunks": sum(row["chunks"] for row in rows.erased.values())}
    return KnowledgeCensus(
        workspace=workspace, job_ids=tuple(sorted(rows.jobs)),
        source_ids=tuple(sorted(f"{index}/{source_id}" for index, source_id in rows.erased)),
        members=tuple({"custodian": "knowledge", "kind": kind, "identity_digest": identity,
                       "provenance_digest": provenance}
                      for kind, identity, provenance in sorted(members, key=lambda item: item[1])),
        shared=tuple(shared), counts=counts)


def _frozen(row) -> set[tuple[str, str, str]]:
    document = row["manifest"] or {}
    return {(member["kind"], member["identity_digest"], member["provenance_digest"])
            for member in document.get("members", ()) if member.get("custodian") == "knowledge"}


async def check_knowledge_manifest(uow, census: KnowledgeCensus) -> None:
    """In the retirement transaction, after `publish_retirement` and before its COMMIT. Writes nothing."""
    permit = getattr(uow, "_workspace_retirement_permit", None)
    if (not isinstance(census, KnowledgeCensus) or permit is None or permit.uow is not uow
            or uow.session.get_transaction() is not permit.transaction or permit.workspace != census.workspace):
        raise GuardViolation("workspace retirement permit is unavailable")
    workspace = erasure_workspace(census.workspace)
    row = await retired_lifecycle(uow, workspace, ("retiring",))
    again = await knowledge_census(uow, workspace)
    if again != census or {(m["kind"], m["identity_digest"], m["provenance_digest"]) for m in census.members} != _frozen(row):
        raise GuardViolation("knowledge erasure census differs from the frozen manifest")


async def purge_knowledge_rows(uow, workspace) -> KnowledgePurge:
    """After the retirement COMMIT: delete the workspace's knowledge rows in the caller's unit."""
    refuse_inside_retirement(uow)
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    row = await retired_lifecycle(uow, workspace)
    rows = await _knowledge_rows(uow, scope, workspace)
    if rows.busy or rows.foreign or (rows.shared and not keeps_shared()):
        raise GuardViolation("workspace knowledge rows changed after the retirement")
    if not rows.members(scope) <= _frozen(row):
        raise GuardViolation("workspace knowledge rows differ from the frozen manifest")
    counts = dict.fromkeys(("chunks", "sources", "ingest_results"), 0)
    by_index: dict[str, set[str]] = {}
    for index, source_id in rows.erased:
        by_index.setdefault(index, set()).add(source_id)
    if by_index:
        # The lock replace_source takes before it deletes chunks, in index-name order.
        await uow.session.execute(select(indexes.c.name).where(
            *in_scope(indexes, scope), indexes.c.name.in_(sorted(by_index))).order_by(indexes.c.name).with_for_update())
    for index in sorted(by_index):
        ids = by_index[index]
        counts["chunks"] += (await uow.session.execute(delete(chunk_rows).where(
            *in_scope(chunk_rows, scope), chunk_rows.c.index_name == index, _in(chunk_rows.c.source_id, ids)))).rowcount
        counts["sources"] += (await uow.session.execute(delete(sources).where(
            *in_scope(sources, scope), sources.c.index_name == index, _in(sources.c.source_id, ids)))).rowcount
    if rows.jobs:
        counts["ingest_results"] = (await uow.session.execute(delete(ingest_results).where(
            *in_scope(ingest_results, scope), ingest_results.c.job_id.in_(sorted(rows.jobs))))).rowcount
    left = await _knowledge_rows(uow, scope, workspace)
    if left.jobs or left.erased:
        raise GuardViolation("workspace knowledge erasure left rows")
    return KnowledgePurge(**counts)


__all__ = ["KnowledgeCensus", "KnowledgePurge", "check_knowledge_manifest", "knowledge_census",
           "purge_knowledge_rows"]
