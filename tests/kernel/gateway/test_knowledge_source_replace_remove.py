"""P70: replace and remove a knowledge file, through the real ingest service and store.

Evidence: ~/agentogami-temp/e2e-golden/08-synthetic/S6/run-1/README.md (finding 3): the brain had no tool to delete or replace a
file in the agent's knowledge ("I don't know whether a new upload with the same name overwrites it or sits next to it"), so a
weekly catalog refresh could not be promised. A same-name upload sat next to the old file.

- Replace: the client's document selection names one of its OWN sources (`replaces`); the ingest writes the new chunks under
  that source in one transaction (old chunks gone, new there, together; the old stay if anything fails).
- Remove: the client's removal selection names one OWN source; `remove_source` deletes it and every chunk, once.
Both are consumed from a host-issued selection; another workspace's, another tenant's or an unknown source is refused as
unknown. Offline: one mocked embedding wire.
"""
from __future__ import annotations

import hashlib

import pytest
from sqlalchemy import select, update

from test_knowledge_internal_columns import SCOPE, dump, deps_of, document_rig, gateway_db  # noqa: F401

from agentogami.capabilities.knowledge.store import KnowledgeChunk, chunk_rows
from agentogami.contracts import GuardViolation, TenantScope
from agentogami.kernel.gateway.embeddings import EmbeddingVector

NINE = b"Opening hours\n\nWe open at nine every morning.\n"
TEN = b"Opening hours\n\nWe open at ten every morning.\n"
OTHER_TENANT = TenantScope(client_id="c1", tenant_id="t2")


def offline_chunk(chunk_id, text):
    return KnowledgeChunk(chunk_id, text, EmbeddingVector("embed-test", 768, (0.1,) * 768))


async def remove(rig, selection, source_id, **override):
    return await rig.service.remove_source(rig.index, source_id, selection=selection,
        deps=override.get("deps", rig.deps))


async def own_source(rig, name="hours.md"):
    [row] = [row for row in await rig.source_rows() if row["source"] == name]
    return row


@pytest.mark.postgres
def test_an_upload_that_replaces_a_named_source_swaps_its_content_in_place(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=NINE, name="hours.md")
        await rig.ingest()
        before, old_chunks = await own_source(rig), await rig.chunks()
        assert "nine" in dump(old_chunks) and len(rig.sent) == 1
        new = await rig.upload(TEN, "hours.md")
        row = await rig.ingest(artifact=new, replaces="hours.md")
        assert row["state"] == "complete" and row["pages_skipped"] == [] and len(rig.sent) == 2
        assert row["selection"]["replaces"] == before["source_id"] and row["selection"]["replaces_name"] == "hours.md"
        after, chunks = await own_source(rig), await rig.chunks()
        assert len(await rig.source_rows()) == 1                                # replaced in place, not added next to it
        assert after["source_id"] == before["source_id"] and after["content_sha256"] != before["content_sha256"]
        assert not {c["chunk_id"] for c in old_chunks} & {c["chunk_id"] for c in chunks}   # the old chunk ids are gone
        assert "ten" in dump(chunks) and "nine" not in dump(chunks)
        found = await rig.search("open every morning")
        assert found and all("ten" in passage.text and "nine" not in passage.text for passage in found)
        # by id works the same way, and the same content again costs nothing
        third = await rig.upload(NINE, "hours.md")
        again = await rig.ingest(artifact=third, replaces=before["source_id"])
        assert again["state"] == "complete" and len(rig.sent) == 3 and "nine" in dump(await rig.chunks())
        fourth = await rig.upload(NINE, "hours.md")
        same = await rig.ingest(artifact=fourth, replaces="hours.md")
        assert same["pages_skipped"] == [{"source": fourth, "reason": "unchanged"}] and len(rig.sent) == 3
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_without_replaces_a_same_name_upload_still_sits_next_to_the_old_file(gateway_db, tmp_path):
    """The behaviour the brain could not promise away: a second upload of one name is a second source unless the client says
    which source it replaces."""
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=NINE, name="hours.md")
        await rig.ingest()
        await rig.ingest(artifact=await rig.upload(TEN, "hours.md"))
        assert [row["source"] for row in await rig.source_rows()] == ["hours.md", "hours.md"]
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_a_replace_that_fails_before_it_writes_leaves_the_old_content_searchable(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=NINE, name="hours.md")
        await rig.ingest()
        before, chunks = await own_source(rig), await rig.chunks()
        new = await rig.upload(TEN, "hours.md")
        rig.state["refuse"] = True                     # the embedding provider refuses the replacement's request
        row = await rig.ingest(artifact=new, replaces="hours.md")
        assert row["state"] == "failed" and row["chunks"] == 0
        assert await own_source(rig) == before and await rig.chunks() == chunks     # the old source, hash and chunks stand
        found = await rig.search("open every morning")
        assert found and all("nine" in passage.text for passage in found)
    gateway_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("target", ["unknown", "another-workspace", "another-tenant", "ambiguous", "a-page"])
def test_replace_names_only_the_callers_own_document_source(gateway_db, tmp_path, target):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=NINE, name="hours.md")
        await rig.ingest()
        store, index = rig.store, rig.index
        await store.replace_source(index, "foreign-ws", scope=SCOPE, kind="document", source="foreign.md",
            content_sha256="7" * 64, chunks=[offline_chunk("fw", "another agent's file")], workspace_id="ws-other")
        await store.create_index(index, scope=OTHER_TENANT, model_id="embed-test", dimensions=768)
        await store.replace_source(index, "foreign-tenant", scope=OTHER_TENANT, kind="document", source="t2.md",
            content_sha256="8" * 64, chunks=[offline_chunk("ft", "another tenant's file")], workspace_id=None)
        await store.replace_source(index, "a-page", scope=SCOPE, kind="page", source="https://shop.example/hours",
            content_sha256="6" * 64, chunks=[offline_chunk("pg", "a page")], workspace_id=None)
        if target == "ambiguous":
            await rig.ingest(artifact=await rig.upload(TEN, "hours.md"))     # two own sources called hours.md
        wanted = {"unknown": "nope.md", "another-workspace": "foreign-ws", "another-tenant": "foreign-tenant",
                  "ambiguous": "hours.md", "a-page": "a-page"}[target]
        new = await rig.upload(b"Opening hours\n\nWe open at eleven.\n", "hours.md")
        before = (await rig.chunks(), await rig.source_rows())
        with pytest.raises(GuardViolation):
            await rig.service.select_document(run.identity.principal, run.run_id, run.run_id, new, replaces=wanted)
        assert (await rig.chunks(), await rig.source_rows()) == before          # no selection acted on anything
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_remove_deletes_the_named_own_source_and_all_its_chunks_once(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=NINE, name="hours.md")
        await rig.ingest()
        keep = await rig.ingest(artifact=await rig.upload(b"Returns\n\nWithin thirty days.\n", "returns.md"))
        assert keep["state"] == "complete" and len(await rig.source_rows()) == 2
        doomed = await own_source(rig)
        job = await rig.service.select_removal(run.identity.principal, run.run_id, run.run_id, "hours.md")
        stored = [row for row in await rig.jobs() if row["job_id"] == job][0]
        assert stored["state"] == "selected" and stored["selection"]["kind"] == "remove"
        assert stored["selection"]["sources"] == [doomed["source_id"]] and stored["selection"]["source_name"] == "hours.md"
        done = await remove(rig, job, doomed["source_id"])
        assert done["state"] == "complete" and done["removed"] == {
            "source": "hours.md", "source_id": doomed["source_id"], "chunks": 1}
        assert done["cost"]["amount"] == 0 and done["tokens"] == 0 and len(rig.sent) == 2    # nothing was embedded or paid
        assert [row["source"] for row in await rig.source_rows()] == ["returns.md"]
        assert "nine" not in dump(await rig.chunks()) and "thirty days" in dump(await rig.chunks())
        assert await rig.search("open every morning") == [] or all("nine" not in p.text for p in await rig.search("open"))
        # a replay of the consumed selection changes nothing, even if the name came back as a new source
        again = await rig.ingest(artifact=await rig.upload(NINE, "hours.md"))
        assert again["state"] == "complete" and len(await rig.source_rows()) == 2
        replay = await remove(rig, job, doomed["source_id"])
        assert replay["state"] == "complete" and "removed" not in replay and len(await rig.source_rows()) == 2
        # removal jobs are not readings: the tile's and the cards' view of the jobs never lists them
        assert job not in [row["job_id"] for row in await rig.store.blueprint_jobs(scope=SCOPE, owner_subject_id="u1",
            run_ids=(run.run_id,), index_names=(rig.index,))]
        assert job in [row["job_id"] for row in await rig.store.blueprint_jobs(scope=SCOPE, owner_subject_id="u1",
            run_ids=(run.run_id,), index_names=(rig.index,), include_removals=True)]
    gateway_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("target", ["unknown", "another-workspace", "another-tenant", "ambiguous", "another-index"])
def test_removal_is_refused_as_unknown_for_a_source_that_is_not_the_callers_own(gateway_db, tmp_path, target):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=NINE, name="hours.md")
        await rig.ingest()
        store, index = rig.store, rig.index
        await store.replace_source(index, "foreign-ws", scope=SCOPE, kind="document", source="foreign.md",
            content_sha256="7" * 64, chunks=[offline_chunk("fw", "another agent's file")], workspace_id="ws-other")
        await store.create_index(index, scope=OTHER_TENANT, model_id="embed-test", dimensions=768)
        await store.replace_source(index, "foreign-tenant", scope=OTHER_TENANT, kind="document", source="t2.md",
            content_sha256="8" * 64, chunks=[offline_chunk("ft", "another tenant's file")], workspace_id=None)
        if target == "ambiguous":
            await rig.ingest(artifact=await rig.upload(TEN, "hours.md"))
        wanted = {"unknown": "nope.md", "another-workspace": "foreign-ws", "another-tenant": "foreign-tenant",
                  "ambiguous": "hours.md", "another-index": "hours.md"}[target]
        index_asked = index
        if target == "another-index":
            index_asked = "some-other-index"
            await store.create_index(index_asked, scope=SCOPE, model_id="embed-test", dimensions=768)
        before = (await rig.chunks(), await rig.source_rows())
        with pytest.raises(GuardViolation):
            await rig.service.select_removal(run.identity.principal, run.run_id, index_asked, wanted)
        assert (await rig.chunks(), await rig.source_rows()) == before
        async with engine.connect() as conn:
            foreign = (await conn.execute(select(chunk_rows.c.chunk_id).where(
                chunk_rows.c.index_name == index, chunk_rows.c.chunk_id.in_(["fw", "ft"])))).scalars().all()
        assert sorted(foreign) == ["ft", "fw"]   # neither foreign file was touched
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_removal_needs_the_clients_own_selection_for_exactly_that_source(gateway_db, tmp_path):
    """The model cannot confirm itself: no selection, another kind of selection or another source deletes nothing."""
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=NINE, name="hours.md")
        await rig.ingest()
        second = await rig.ingest(artifact=await rig.upload(b"Returns\n\nWithin thirty days.\n", "returns.md"))
        assert second["state"] == "complete"
        hours, returns = await own_source(rig), await own_source(rig, "returns.md")
        before = (await rig.chunks(), await rig.source_rows())
        # a selection id nobody issued
        with pytest.raises(GuardViolation, match="client selection"):
            await remove(rig, "f" * 32, hours["source_id"])
        # a reading's selection is not a removal's
        reading = await rig.service.select_document(run.identity.principal, run.run_id, run.run_id, rig.artifact)
        with pytest.raises(GuardViolation, match="client selection"):
            await remove(rig, reading, hours["source_id"])
        # the removal of one source does not delete another
        removal = await rig.service.select_removal(run.identity.principal, run.run_id, run.run_id, "hours.md")
        with pytest.raises(GuardViolation, match="client selection"):
            await remove(rig, removal, returns["source_id"])
        # and a removal's selection reads nothing in
        with pytest.raises(GuardViolation, match="client selection"):
            await rig.service.ingest_document(rig.index, rig.artifact, selection=removal, deps=deps, embedder=rig.embedder)
        assert (await rig.chunks(), await rig.source_rows()) == before
        assert [row for row in await rig.jobs() if row["job_id"] == removal][0]["state"] == "selected"   # still unused
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_a_source_replaced_after_the_client_chose_it_is_not_removed_under_that_choice(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=NINE, name="hours.md")
        await rig.ingest()
        chosen = await own_source(rig)
        removal = await rig.service.select_removal(run.identity.principal, run.run_id, run.run_id, "hours.md")
        await rig.ingest(artifact=await rig.upload(TEN, "hours.md"), replaces="hours.md")   # the file changed meanwhile
        with pytest.raises(GuardViolation, match="changed"):
            await remove(rig, removal, chosen["source_id"])
        assert [row["source"] for row in await rig.source_rows()] == ["hours.md"] and "ten" in dump(await rig.chunks())
        assert [row for row in await rig.jobs() if row["job_id"] == removal][0]["state"] == "failed"
    gateway_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("flaw", ["not-a-removal", "another-workspace"])
def test_a_job_row_that_is_not_this_callers_removal_is_never_consumed_as_one(gateway_db, tmp_path, flaw):
    """Defence in depth: the host issues only well-formed removal rows, but the consumer checks the row it finds."""
    from uuid import uuid4
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=NINE, name="hours.md")
        await rig.ingest()
        target = await own_source(rig)
        job = await rig.service.select_removal(run.identity.principal, run.run_id, run.run_id, "hours.md")
        genuine = [row for row in await rig.jobs() if row["job_id"] == job][0]["selection"]
        bent = {**genuine, **({"kind": "document"} if flaw == "not-a-removal" else {"workspace_id": "ws-x"})}
        forged = uuid4().hex
        await rig.store.start_job(rig.index, forged, scope=SCOPE, cost={"amount": 0, "currency": "USD", "usage_complete": True},
            owner_subject_id="u1", run_id=run.run_id, selection=bent)
        with pytest.raises(GuardViolation, match="client selection|workspace"):
            await remove(rig, forged, target["source_id"])
        assert (await own_source(rig))["source_id"] == target["source_id"] and await rig.chunks() != []
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_the_removal_and_replace_routes_issue_the_selections_the_tools_consume(gateway_db, tmp_path):
    from hashlib import sha256
    from fastapi import FastAPI
    from agentogami.hosts.auth import Authenticator
    from agentogami.hosts.knowledge_routes import knowledge_router
    from agentogami.kernel.policy.authority import CurrentIdentity
    import httpx
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)
    principal = run.identity.principal
    token = "synthetic-removal-token"
    auth = Authenticator([(sha256(token.encode()).digest(), principal)], identities=[CurrentIdentity(principal, frozenset())])

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=NINE, name="hours.md")
        await rig.ingest()
        target = await own_source(rig)
        app = FastAPI()
        app.include_router(knowledge_router(auth, rig.service))
        body = {"index": rig.index, "run_id": run.run_id, "source": "hours.md"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.post("/api/knowledge/selections/removals", json=body)).status_code == 401
            client.headers["Authorization"] = "Bearer " + token
            for refused in ({"confirm": True}, {"source": ""}, {"source": "x" * 513}, {"run_id": ""}):
                assert (await client.post("/api/knowledge/selections/removals", json={**body, **refused})).status_code == 422
            assert (await client.post("/api/knowledge/selections/removals", json={**body, "source": "nope.md"})).status_code == 403
            assert (await client.post("/api/knowledge/selections/removals", json={**body, "index": "no-such-index"})).status_code == 403
            removal = await client.post("/api/knowledge/selections/removals", json=body)
            assert removal.status_code == 200
            replace = await client.post("/api/knowledge/selections/documents", json={
                "index": rig.index, "run_id": run.run_id, "artifact_id": "b" * 32, "replaces": "hours.md"})
            assert replace.status_code == 200
            assert (await client.post("/api/knowledge/selections/documents", json={
                "index": rig.index, "run_id": run.run_id, "artifact_id": "b" * 32, "replaces": "nope.md"})).status_code == 403
        rows = {row["job_id"]: row["selection"] for row in await rig.jobs()}
        assert rows[removal.json()["job_id"]]["sources"] == [target["source_id"]] and rows[removal.json()["job_id"]]["kind"] == "remove"
        assert rows[replace.json()["job_id"]]["replaces"] == target["source_id"]
        assert rows[replace.json()["job_id"]]["sources"] == ["b" * 32]
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_a_replace_whose_source_was_removed_meanwhile_writes_nothing(gateway_db, tmp_path):
    """The selection named a source that is gone by the time it is consumed: nothing is created under its id."""
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=NINE, name="hours.md")
        await rig.ingest()
        target = await own_source(rig)
        new = await rig.upload(TEN, "hours.md")
        replacing = await rig.service.select_document(run.identity.principal, run.run_id, run.run_id, new, replaces="hours.md")
        removal = await rig.service.select_removal(run.identity.principal, run.run_id, run.run_id, "hours.md")
        await remove(rig, removal, target["source_id"])
        row = await rig.ingest(artifact=new, selection=replacing)
        assert row["state"] == "failed" and row["pages_skipped"][0]["reason"] == "ValueError"
        assert await rig.source_rows() == [] and await rig.chunks() == []
    gateway_db.run(scenario)



PERSIAN_RAW = "\u0622\u0628\u0640\u0640\u064a\u0640\u0640\u0627\u0631\u064a \u0641\u0646\u0627\u0648\u0631\u064a\n".encode()


async def make_unversioned(rig):
    """Rewrite the source's chunk ids to the first form's (sha256(source_id + digest + n), no form version): a source ingested
    before the Persian normaliser, with its raw text in the chunks."""
    [source] = await rig.source_rows()
    async with rig.store.engine.begin() as conn:
        for row in (await conn.execute(select(chunk_rows.c.chunk_id, chunk_rows.c.position).where(
                chunk_rows.c.index_name == rig.index))).all():
            await conn.execute(update(chunk_rows).where(chunk_rows.c.index_name == rig.index,
                chunk_rows.c.chunk_id == row.chunk_id).values(chunk_id=hashlib.sha256(
                    (source["source_id"] + source["content_sha256"] + str(row.position)).encode()).hexdigest()))
    return source


@pytest.mark.postgres
def test_an_unversioned_source_is_rechunked_on_reupload_without_duplicates_and_a_current_one_is_skipped(gateway_db, tmp_path):
    from agentogami.capabilities.knowledge.text_normal import chunk_id
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=PERSIAN_RAW, name="fa.txt")
        await rig.ingest()
        source = await make_unversioned(rig)
        old = await rig.chunks()
        assert chunk_id(source["source_id"], source["content_sha256"], 1, 2) not in {c["chunk_id"] for c in old}
        # the same file again: the hash is equal, but the first form is not the current one, so it is chunked and embedded again
        row = await rig.ingest()
        assert row["pages_skipped"] == [] and len(rig.sent) == 2
        new, after = await rig.chunks(), await rig.source_rows()
        assert len(new) == len(old) and len(after) == 1 and after[0]["content_sha256"] == source["content_sha256"]   # no duplicates
        # R4: a plain-text document is cut by section now, so its ids carry text form 2 (STRUCTURED_TEXT_FORM)
        assert {c["chunk_id"] for c in new} == {chunk_id(source["source_id"], source["content_sha256"], n, 2)
                                                for n in range(1, len(new) + 1)}                                    # no orphan old ids
        assert not {c["chunk_id"] for c in old} & {c["chunk_id"] for c in new}
        assert "\u0640" not in dump(new) and "\u064a" not in dump(new)    # the new chunks hold the normal Persian text
        # now current: the same file again is skipped, as before
        again = await rig.ingest()
        assert again["pages_skipped"] == [{"source": rig.artifact, "reason": "unchanged"}] and len(rig.sent) == 2
        assert await rig.chunks() == new
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_replace_of_an_unversioned_source_with_the_same_content_rewrites_it_in_place(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=NINE, name="hours.md")
        await rig.ingest()
        source = await make_unversioned(rig)
        row = await rig.ingest(artifact=await rig.upload(NINE, "hours.md"), replaces="hours.md")
        assert row["state"] == "complete" and row["pages_skipped"] == [] and len(rig.sent) == 2
        rows, chunks = await rig.source_rows(), await rig.chunks()
        assert [r["source_id"] for r in rows] == [source["source_id"]] and "nine" in dump(chunks)
        assert len(chunks) == 1 and (await rig.search("open every morning"))
        again = await rig.ingest(artifact=await rig.upload(NINE, "hours.md"), replaces="hours.md")
        assert again["pages_skipped"] and len(rig.sent) == 2
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_ingest_document_reads_the_text_the_upload_stored_and_never_converts_it_again(gateway_db, tmp_path, monkeypatch):
    from agentogami.capabilities.knowledge import ingest
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=NINE, name="hours.md")   # the upload converted it once

        async def refuse(raw, filename):
            raise AssertionError("convert_attachment was called for an uploaded artifact")
        monkeypatch.setattr(ingest, "convert_attachment", refuse)
        row = await rig.ingest()
        assert row["state"] == "complete" and "nine" in dump(await rig.chunks())
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_an_upload_whose_stored_text_belongs_to_another_owner_is_refused_and_nothing_is_ingested(gateway_db, tmp_path):
    from sqlalchemy import update as sql_update
    from agentogami.contracts import NotFound
    from agentogami.kernel.state import tables
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=NINE, name="hours.md")
        selection = await rig.service.select_document(run.identity.principal, run.run_id, run.run_id, rig.artifact)
        async with engine.begin() as conn:    # hand-alter the stored text artifact's owner
            text_id = (await conn.execute(select(tables.attachment_sources.c.text_artifact_id).where(
                tables.attachment_sources.c.artifact_id == rig.artifact))).scalar_one()
            await conn.execute(sql_update(tables.artifacts).where(tables.artifacts.c.artifact_id == text_id).values(owner="someone-else"))
        outcome = None
        try:
            outcome = await rig.ingest(selection=selection)
        except NotFound:
            pass
        # refused as unknown (raised, or recorded as a skipped source), and nothing reached the store or the embedding wire
        assert outcome is None or outcome["pages_skipped"], outcome
        assert await rig.chunks() == [] and await rig.source_rows() == [] and len(rig.sent) == 0
    gateway_db.run(scenario)
