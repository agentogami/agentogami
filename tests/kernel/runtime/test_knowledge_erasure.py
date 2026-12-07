"""item 10 S6.3: the knowledge custodian's deletion port, on the real forward migrations.

Indexes are tenant-wide, so ownership is per source: what the workspace's own ingest jobs selected (the rule
of `KnowledgeStore.owned_chunk` and the export reader), found through its runs, live or erased. Its jobs and
the sources only they selected (with their chunks) are erased; a source another owner's, another workspace's or
an unattributed job also selected is kept and listed; sources no job selected and the index rows are
untouched. Unfinished jobs refuse. The purge runs only after the retirement COMMIT, for frozen members only.
"""

from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.sql.dml import Delete
from test_dispatch_policy_erasure import _purge as _purge_core
from test_run_erasure import OWNER, SCOPE, _binding, _bound_root, _lifecycle, _planted_run, _units

from agentogami.capabilities.knowledge.store import chunk_rows, indexes, ingest_results, ocr_jobs, sources
from agentogami.contracts import GuardViolation, Scope
from agentogami.hosts import knowledge_erasure
from agentogami.hosts.workspace_binding import binding_guard
from agentogami.kernel.policy import erasure as policy
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.kernel.state import SqlUnitOfWorkFactory

pytestmark = pytest.mark.postgres

TABLES = {"indexes": indexes, "sources": sources, "chunks": chunk_rows, "ingest_results": ingest_results}


def _index(db, *, client_id="c1", tenant_id="t1"):
    name = "idx_" + uuid4().hex[:10]
    db.execute(insert(indexes).values(client_id=client_id, tenant_id=tenant_id, name=name, model_id="m", dimensions=768))
    return name


def _sid(source, kind="pages"):
    return hashlib.sha256((kind + ":" + source).encode()).hexdigest()


def _source(db, index, source, *, chunks=2, client_id="c1", tenant_id="t1"):
    source_id = _sid(source)
    db.execute(insert(sources).values(client_id=client_id, tenant_id=tenant_id, index_name=index, source_id=source_id,
        kind="page", source=source, content_sha256="a" * 64))
    for position in range(1, chunks + 1):
        db.execute(insert(chunk_rows).values(client_id=client_id, tenant_id=tenant_id, index_name=index,
            chunk_id="ch_" + uuid4().hex, source_id=source_id, position=position, total=chunks,
            text="secret chunk text", model_id="m", dimensions=768, embedding=[0.5] * 768))
    return source_id


def _job(db, index, run_id, selected, *, owner="u1", state="complete", client_id="c1", tenant_id="t1", job_id=None):
    job_id = job_id or "job_" + uuid4().hex
    db.execute(insert(ingest_results).values(client_id=client_id, tenant_id=tenant_id, job_id=job_id, index_name=index,
        pages_read=len(selected), pages_skipped=[], chunks=2, tokens=1, cost={"amount": 0, "currency": "USD"},
        state=state, owner_subject_id=owner, run_id=run_id, selection={"kind": "pages", "sources": list(selected)}))
    return job_id


def _rows(db):
    return {name: sorted(repr(sorted(dict(row._mapping).items())) for row in db.execute(select(table)))
            for name, table in TABLES.items()}


def _world(db):
    """One workspace with a job over three sources: one only it selected, one shared, and a legacy source."""
    binding = _binding()
    root, session, _ = _bound_root(db, binding)
    index = _index(db)
    own, shared = f"https://own.example/{uuid4().hex}", f"https://shared.example/{uuid4().hex}"
    own_id, shared_id = _source(db, index, own), _source(db, index, shared)
    job = _job(db, index, root, [own, shared])
    other = _binding()
    other_run = _planted_run(db, "brain:" + other.workspace_id, origin=other)
    other_job = _job(db, index, other_run, [shared])  # another workspace's job selected the same source
    legacy = _source(db, index, f"https://legacy.example/{uuid4().hex}")  # no job selected it
    return {"binding": binding, "root": root, "index": index, "own_id": own_id, "shared_id": shared_id,
            "job": job, "other_job": other_job, "legacy": legacy, "other_run": other_run, "session": session}


async def _retire(engine, binding, *, tamper=None):
    from agentogami.kernel.runtime import run_erasure as runtime
    async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
        permit = await lifecycle.lock_retirement(decision, binding)
        runs = await runtime.run_census(decision, binding)
        mine = await knowledge_erasure.knowledge_census(decision, binding)
        members = runs.members + tuple(lifecycle.ManifestMember(**m) for m in mine.members)
        if tamper is not None:
            members = tamper(members)
        await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
            workspace=binding, coverage_digest="a" * 64, custodians=("runtime", "knowledge"), members=members))
        await runtime.write_run_receipts(permit, runs.closure)
        await knowledge_erasure.check_knowledge_manifest(decision, mine)
    return runs, mine


def _census(db, binding):
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await knowledge_erasure.knowledge_census(uow, binding)
    return db.run(go)


def _purge(db, binding):
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await knowledge_erasure.purge_knowledge_rows(uow, binding)
    return db.run(go)


def _ids(db, table, column, value):
    return db.execute(select(table).where(table.c[column] == value))


def test_jobs_and_exclusive_sources_are_frozen_before_commit_and_purged_after_the_runtime_purge(runtime_db, monkeypatch):
    w = _world(runtime_db)
    binding, index = w["binding"], w["index"]
    before = _rows(runtime_db)
    runs, mine = runtime_db.run(lambda engine: _retire(engine, binding))
    assert mine.job_ids == (w["job"],) and mine.source_ids == (f"{index}/{w['own_id']}",)
    assert mine.shared == (f"{index}/{w['shared_id']}",) and not mine.complete
    assert mine.counts == {"ingest_results": 1, "sources": 1, "chunks": 2}
    row = _lifecycle(runtime_db, binding)
    assert sum(1 for m in row["manifest"]["members"] if m["custodian"] == "knowledge") == 2
    assert _rows(runtime_db) == before, "the retirement transaction deletes no knowledge row"

    _purge_core(runtime_db, "runtime", binding, runs.closure)  # the job is still found through the receipts

    async def crashing(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            original = uow.session.execute

            async def execute(statement, *args, **kwargs):
                result = await original(statement, *args, **kwargs)
                if isinstance(statement, Delete):
                    raise RuntimeError("synthetic crash after the first knowledge DELETE")
                return result
            monkeypatch.setattr(uow.session, "execute", execute)
            await knowledge_erasure.purge_knowledge_rows(uow, binding)
    with pytest.raises(RuntimeError, match="synthetic crash"):
        runtime_db.run(crashing)
    assert _rows(runtime_db) == before
    monkeypatch.undo()

    assert _purge(runtime_db, binding) == knowledge_erasure.KnowledgePurge(chunks=2, sources=1, ingest_results=1)
    assert not _ids(runtime_db, sources, "source_id", w["own_id"])
    assert not _ids(runtime_db, chunk_rows, "source_id", w["own_id"])
    assert not _ids(runtime_db, ingest_results, "job_id", w["job"])
    # Kept: the shared source with its chunks, the other workspace's job, the legacy source and the index.
    assert len(_ids(runtime_db, sources, "source_id", w["shared_id"])) == 1
    assert len(_ids(runtime_db, chunk_rows, "source_id", w["shared_id"])) == 2
    assert len(_ids(runtime_db, ingest_results, "job_id", w["other_job"])) == 1
    assert len(_ids(runtime_db, sources, "source_id", w["legacy"])) == 1
    assert len(_ids(runtime_db, indexes, "name", index)) == 1
    assert _purge(runtime_db, binding) == knowledge_erasure.KnowledgePurge(0, 0, 0)  # a replay deletes nothing more


def test_a_shared_source_refuses_under_the_fail_closed_value_and_nothing_is_written(runtime_db, monkeypatch):
    w = _world(runtime_db)
    binding = w["binding"]
    before = _rows(runtime_db)
    assert policy.SHARED_REFERENCE_POLICY == "keep_shared"
    monkeypatch.setattr(policy, "SHARED_REFERENCE_POLICY", "refuse")
    with pytest.raises(policy.CustodyRefused) as refused:
        _census(runtime_db, binding)
    assert refused.value.custodian == "knowledge" and refused.value.shared == (f"{w['index']}/{w['shared_id']}",)
    assert refused.value.busy == () and refused.value.residue == ()
    with pytest.raises(GuardViolation):
        runtime_db.run(lambda engine: _retire(engine, binding))
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows(runtime_db) == before


def test_a_job_of_an_unattributed_run_also_makes_the_source_shared(runtime_db):
    """A legacy (NULL-origin) run's job selected the same source: not this workspace's alone."""
    w = _world(runtime_db)
    legacy_run = _planted_run(runtime_db, "legacy_" + uuid4().hex, origin=None)
    source = runtime_db.execute(select(sources.c.source).where(sources.c.source_id == w["own_id"]))[0][0]
    _job(runtime_db, w["index"], legacy_run, [source], owner="u9")
    _, mine = runtime_db.run(lambda engine: _retire(engine, w["binding"]))
    assert mine.source_ids == () and set(mine.shared) == {f"{w['index']}/{w['own_id']}", f"{w['index']}/{w['shared_id']}"}


@pytest.mark.parametrize("state", ["selected", "running", "unresolved"])
def test_an_unfinished_job_refuses_with_nothing_written(runtime_db, state):
    w = _world(runtime_db)
    binding = w["binding"]
    unfinished = _job(runtime_db, w["index"], w["root"], [], state=state)
    before = _rows(runtime_db)
    with pytest.raises(policy.CustodyRefused) as refused:
        _census(runtime_db, binding)
    assert refused.value.busy == (unfinished,) and refused.value.custodian == "knowledge"
    with pytest.raises(GuardViolation):
        runtime_db.run(lambda engine: _retire(engine, binding))
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows(runtime_db) == before


def test_a_job_of_another_owner_inside_the_workspace_runs_refuses(runtime_db):
    w = _world(runtime_db)
    foreign = _job(runtime_db, w["index"], w["root"], [], owner="u2")
    before = _rows(runtime_db)
    with pytest.raises(policy.CustodyRefused) as refused:
        _census(runtime_db, w["binding"])
    assert refused.value.residue == (foreign,) and _rows(runtime_db) == before


@pytest.mark.parametrize("drop", ["job", "source"])
def test_a_manifest_missing_a_member_never_commits(runtime_db, drop):
    w = _world(runtime_db)
    binding = w["binding"]

    def tamper(members):
        mine = [m for m in members if m.custodian == "knowledge"]
        return tuple(m for m in members if m.custodian != "knowledge") + tuple(mine[1:] if drop == "job" else mine[:-1])
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="manifest"):
        runtime_db.run(lambda engine: _retire(engine, binding, tamper=tamper))
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows(runtime_db) == before


def test_a_row_written_after_the_retirement_is_not_purged_without_its_frozen_member(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    runs, _ = runtime_db.run(lambda engine: _retire(engine, binding))
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    _job(runtime_db, w["index"], w["root"], [])  # a late job of an erased run: a fence failure planted
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="frozen"):
        _purge(runtime_db, binding)
    assert _rows(runtime_db) == before


def test_purges_refuse_before_the_retirement_commit_and_inside_its_transaction(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="retir"):
        _purge(runtime_db, binding)

    async def same_transaction(engine):
        from agentogami.kernel.runtime import run_erasure as runtime
        async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
            permit = await lifecycle.lock_retirement(decision, binding)
            runs = await runtime.run_census(decision, binding)
            mine = await knowledge_erasure.knowledge_census(decision, binding)
            await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
                workspace=binding, coverage_digest="a" * 64, custodians=("runtime", "knowledge"),
                members=runs.members + tuple(lifecycle.ManifestMember(**m) for m in mine.members)))
            await runtime.write_run_receipts(permit, runs.closure)
            await knowledge_erasure.purge_knowledge_rows(decision, binding)
    with pytest.raises(GuardViolation, match="commit"):
        runtime_db.run(same_transaction)
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows(runtime_db) == before

    mine = _census(runtime_db, binding)

    async def plain(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await knowledge_erasure.check_knowledge_manifest(uow, mine)
    with pytest.raises(GuardViolation, match="permit"):
        runtime_db.run(plain)


def test_foreign_workspace_tenant_and_client_rows_are_never_touched(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    own_url = runtime_db.execute(select(sources.c.source).where(sources.c.source_id == w["own_id"]))[0][0]
    for scope in ({"tenant_id": "t2"}, {"client_id": "c2"}):  # the same index name, source and run ids elsewhere
        twin = binding.model_copy(update=scope)
        kw = {"client_id": twin.client_id, "tenant_id": twin.tenant_id}
        runtime_db.execute(insert(indexes).values(**kw, name=w["index"], model_id="m", dimensions=768))
        _source(runtime_db, w["index"], own_url, **kw)
        run = _planted_run(runtime_db, w["session"], origin=twin, **kw)
        _job(runtime_db, w["index"], run, [own_url], **kw)
        _job(runtime_db, w["index"], w["root"], [own_url], job_id=w["job"], **kw)  # the same job id, this run id
    before = _rows(runtime_db)
    runs, mine = runtime_db.run(lambda engine: _retire(engine, binding))
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    _purge(runtime_db, binding)
    after = _rows(runtime_db)
    assert {name: len(rows) for name, rows in after.items()} == {
        "indexes": len(before["indexes"]), "sources": len(before["sources"]) - 1,
        "chunks": len(before["chunks"]) - 2, "ingest_results": len(before["ingest_results"]) - 1}


def test_erasure_leaves_no_anatomy_of_an_erased_source_and_keeps_a_shared_ones(runtime_db):
    """R4 (`sources.anatomy`, document text: titles, terms, removed lines): it goes with the source row it lives in; the chunk
    spans go with the chunk rows. The census does not read it, so planting one changes neither the members nor the counts."""
    w = _world(runtime_db)
    binding = w["binding"]
    marker = {"version": 1, "sections": [{"id": "s1", "title": "Confidential merger plan"}], "terms": ["merger"]}
    runtime_db.execute(update(chunk_rows).where(chunk_rows.c.source_id == w["own_id"]).values(
        section_id="s1", start_char=0, end_char=10, page_from=1, page_to=1))
    census_before = _census(runtime_db, binding)
    for source_id in (w["own_id"], w["shared_id"], w["legacy"]):
        runtime_db.execute(update(sources).where(sources.c.source_id == source_id).values(anatomy=marker))
    census_after = _census(runtime_db, binding)
    assert census_after.members == census_before.members and census_after.counts == census_before.counts
    runs, _ = runtime_db.run(lambda engine: _retire(engine, binding))
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    assert _purge(runtime_db, binding) == knowledge_erasure.KnowledgePurge(chunks=2, sources=1, ingest_results=1)
    left = [row.anatomy for row in runtime_db.execute(select(sources).where(sources.c.index_name == w["index"]))]
    assert "Confidential merger plan" in repr(left), "the shared and the legacy source keep theirs"
    assert not _ids(runtime_db, sources, "source_id", w["own_id"]) and len(left) == 2
    assert not [row for row in runtime_db.execute(select(chunk_rows).where(chunk_rows.c.index_name == w["index"],
                                                                         chunk_rows.c.section_id.is_not(None)))], "no span remains"
    assert not [row for row in runtime_db.execute(select(chunk_rows).where(chunk_rows.c.source_id == w["own_id"]))]


def test_erasure_takes_an_erased_sources_ocr_job_with_it_and_keeps_a_shared_ones(runtime_db):
    """An OCR job (`cap_knowledge.ocr_jobs`, it names the original file's blob) goes with its source row (ON DELETE CASCADE),
    so the custodian's own deletes erase it; a shared source keeps its job. The census does not read the table."""
    w = _world(runtime_db)
    binding = w["binding"]
    census_before = _census(runtime_db, binding)
    for source_id in (w["own_id"], w["shared_id"]):
        [row] = runtime_db.execute(select(sources).where(sources.c.source_id == source_id))
        runtime_db.execute(insert(ocr_jobs).values(client_id=row.client_id, tenant_id=row.tenant_id, index_name=row.index_name,
            source_id=source_id, workspace_id=row.workspace_id, content_sha256=row.content_sha256, pages=[{"page": 1, "lang": "fas"}],
            document={"name": "paper.pdf", "blob": {"name": "b" * 64, "sha256": "b" * 64, "size": 1}}))
    census_after = _census(runtime_db, binding)
    assert census_after.members == census_before.members and census_after.counts == census_before.counts
    runs, _ = runtime_db.run(lambda engine: _retire(engine, binding))
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    assert _purge(runtime_db, binding) == knowledge_erasure.KnowledgePurge(chunks=2, sources=1, ingest_results=1)
    left = [row.source_id for row in runtime_db.execute(select(ocr_jobs).where(ocr_jobs.c.index_name == w["index"]))]
    assert left == [w["shared_id"]], "the erased source's job is gone; the shared source keeps its own"


def test_erasure_leaves_no_ai_summary_of_an_erased_source_and_keeps_a_shared_ones(runtime_db):
    """Issue #80, a document's AI summary (`sources.summary`, model-written text from the document) lives in the source row, so the
    custodian's own delete of the row erases it with the source; a shared source keeps its own. The census does not read it."""
    w = _world(runtime_db)
    binding = w["binding"]
    marker = {"state": "done", "sha": "a" * 64, "tries": 1, "model": "p:m", "text": "A summary of the Confidential merger plan"}
    census_before = _census(runtime_db, binding)
    for source_id in (w["own_id"], w["shared_id"]):
        runtime_db.execute(update(sources).where(sources.c.source_id == source_id).values(summary=marker))
    census_after = _census(runtime_db, binding)
    assert census_after.members == census_before.members and census_after.counts == census_before.counts
    runs, _ = runtime_db.run(lambda engine: _retire(engine, binding))
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    assert _purge(runtime_db, binding) == knowledge_erasure.KnowledgePurge(chunks=2, sources=1, ingest_results=1)
    left = [(row.source_id, row.summary) for row in runtime_db.execute(select(sources).where(sources.c.summary.is_not(None)))]
    assert [source_id for source_id, _ in left] == [w["shared_id"]], "the erased source's summary is gone; the shared source keeps its own"
    assert not [row for row in runtime_db.execute(select(sources).where(sources.c.source_id == w["own_id"]))]
