"""R4 through the real ingest service and store (STUDY-2026-11 4.5, 9, 11): a PDF is cut by section and stored with its
spans, pages and anatomy under form 2 ids; an unchanged ingest skips; a PDF stored under form 1 (before R4) is cut again once and then
skips; a CSV is cut at its records under form 3; a replace by a source without structure clears the anatomy. Offline: one mocked embedding
wire records every request body."""
from __future__ import annotations

import io
import re

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import select, update

from test_knowledge_internal_columns import CATALOG, SCOPE, deps_of, document_rig, gateway_db  # noqa: F401

from agentogami.capabilities.knowledge.ingest import assemble_section, chunk_body
from agentogami.capabilities.knowledge.store import chunk_rows
from agentogami.capabilities.knowledge.text_normal import chunk_id

LINES = [f"Sentence {n} of the quarterly report states the figure for item {n} plainly." for n in range(70)]


def pdf_of(pages, outline=()):
    """A PDF whose pages hold the given lines (one text line each)."""
    writer = PdfWriter()
    for lines in pages:
        page = writer.add_blank_page(width=600, height=800)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
        body = "BT /F1 9 Tf 11 TL 20 780 Td " + " T* ".join(f"({line}) Tj" for line in lines) + " ET"
        stream = DecodedStreamObject()
        stream.set_data(body.encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    for title, number in outline:
        writer.add_outline_item(title=title, page_number=number)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


PAGES = [["Chapter One", *LINES[:34]], LINES[34:70], ["Chapter Two", *LINES[:30]]]
PDF = pdf_of(PAGES, outline=[("Chapter One", 0), ("Chapter Two", 2)])
EXPECTED = [line for page in PAGES for line in page]


async def stored(rig):
    async with rig.store.engine.connect() as conn:
        chunks = [dict(row) for row in (await conn.execute(select(chunk_rows).where(chunk_rows.c.index_name == rig.index)
                                                           .order_by(chunk_rows.c.source_id, chunk_rows.c.position))).mappings()]
    [source] = await rig.source_rows()
    return source, chunks


def form1_ids(rig, source, chunks):
    """What a source chunked before R4 looks like: form 1 ids, no spans, no anatomy."""
    async def rewrite():
        async with rig.store.engine.begin() as conn:
            for row in chunks:
                await conn.execute(update(chunk_rows).where(chunk_rows.c.index_name == rig.index, chunk_rows.c.chunk_id == row["chunk_id"])
                    .values(chunk_id=chunk_id(source["source_id"], source["content_sha256"], row["position"], 1), section_id=None,
                            start_char=None, end_char=None, page_from=None, page_to=None))
            from agentogami.capabilities.knowledge.store import sources
            await conn.execute(update(sources).where(sources.c.index_name == rig.index).values(anatomy=None))
    return rewrite()


@pytest.mark.postgres
def test_a_pdf_is_cut_by_section_stored_with_its_spans_pages_and_anatomy_and_skips_when_unchanged(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=PDF, name="report.pdf")
        row = await rig.ingest()
        assert row["state"] == "complete" and row["pages_skipped"] == [] and len(rig.sent) == 1
        source, chunks = await stored(rig)
        digest, sid = source["content_sha256"], source["source_id"]
        assert len(chunks) >= 6 and [c["chunk_id"] for c in chunks] == [chunk_id(sid, digest, n, 2) for n in range(1, len(chunks) + 1)]
        anatomy = source["anatomy"]
        assert anatomy["version"] == 1 and anatomy["pages"] == 3 and anatomy["method"] == "bookmarks"
        assert [s["title"] for s in anatomy["sections"] if s["kind"] == "body"] == ["Chapter One", "Chapter Two"]
        by_id = {s["id"]: s for s in anatomy["sections"]}
        text, reassembled = [], []
        for chunk in chunks:
            assert chunk["section_id"] in by_id and chunk["start_char"] < chunk["end_char"] and 1 <= chunk["page_from"] <= chunk["page_to"] <= 3
            assert chunk_body(chunk["text"], chunk["start_char"], chunk["end_char"]).strip()
            assert chunk["text"].startswith("report.pdf › ") and " · p. " in chunk["text"].split("\n", 1)[0]
        for section_id in by_id:
            reassembled.append(assemble_section([(c["start_char"], c["end_char"], c["text"]) for c in chunks if c["section_id"] == section_id]))
        assert [line for part in reassembled for line in part.split("\n") if line.strip()] == EXPECTED, "no text lost, none repeated"
        # the citation label is the one it always was
        found = await rig.search("quarterly report figure")
        assert found and all(re.fullmatch(r"report\.pdf \(chunk \d+ of \d+\)", passage.source) for passage in found)
        # the same file again costs nothing
        again = await rig.ingest()
        assert again["pages_skipped"] == [{"source": rig.artifact, "reason": "unchanged"}] and len(rig.sent) == 1
        assert (await stored(rig))[1] == chunks
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_a_pdf_stored_under_form_1_is_cut_again_once_and_then_skips(gateway_db, tmp_path):
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=PDF, name="report.pdf")
        await rig.ingest()
        source, chunks = await stored(rig)
        await form1_ids(rig, source, chunks)
        old_source, old = await stored(rig)
        assert old_source["anatomy"] is None and all(c["start_char"] is None for c in old)
        assert old[0]["chunk_id"] == chunk_id(source["source_id"], source["content_sha256"], 1, 1)
        row = await rig.ingest()                                      # same file, form-1 ids: cut again, embedded again
        assert row["pages_skipped"] == [] and len(rig.sent) == 2
        new_source, new = await stored(rig)
        assert [c["chunk_id"] for c in new] == [c["chunk_id"] for c in chunks] and new_source["anatomy"] == source["anatomy"]
        assert all(c["start_char"] is not None for c in new) and len(await rig.source_rows()) == 1
        again = await rig.ingest()                                    # now current
        assert again["pages_skipped"] == [{"source": rig.artifact, "reason": "unchanged"}] and len(rig.sent) == 2
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_an_unchanged_structured_pdf_is_never_downgraded_when_the_page_reader_is_busy(gateway_db, tmp_path, monkeypatch):
    """R4 review (ratchet): R2's reader is optional (None on a busy slot, a timeout or a failure). The same file arriving with no pages
    must not re-embed and must not lose the stored form-2 chunks, their spans or the anatomy; with the reader back it still skips."""
    from agentogami.hosts import knowledge as knowledge_host
    real_pages = knowledge_host._document_pages
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=PDF, name="report.pdf")
        await rig.ingest()
        before_source, before = await stored(rig)
        assert before_source["anatomy"] is not None and len(rig.sent) == 1
        async def busy(raw, name, text):
            return None
        monkeypatch.setattr(knowledge_host, "_document_pages", busy)
        row = await rig.ingest()                                      # the reader returned None: unchanged content, no downgrade
        assert row["pages_skipped"] == [{"source": rig.artifact, "reason": "unchanged"}] and len(rig.sent) == 1
        after_source, after = await stored(rig)
        assert after == before and after_source["anatomy"] == before_source["anatomy"]
        assert all(c["start_char"] is not None and c["section_id"] is not None for c in after)
        monkeypatch.setattr(knowledge_host, "_document_pages", real_pages)
        again = await rig.ingest()                                    # the reader is back: still skipped
        assert again["pages_skipped"] == [{"source": rig.artifact, "reason": "unchanged"}] and len(rig.sent) == 1
        assert (await stored(rig))[1] == before
    gateway_db.run(scenario)


@pytest.mark.postgres
def test_a_csv_is_cut_at_its_records_under_form_3_and_skips_when_unchanged_and_a_replace_clears_the_anatomy(gateway_db, tmp_path):
    """A CSV is no longer form 1 (chunk_document): its chunks hold whole records under its column names, form 3. Still no
    anatomy and no spans, and an unchanged re-ingest still costs nothing."""
    run = gateway_db.seed_run()
    deps = deps_of(gateway_db, run)

    async def scenario(engine):
        rig = await document_rig(engine, run, deps, tmp_path, content=CATALOG, name="catalog.csv")
        await rig.ingest()
        source, chunks = await stored(rig)
        assert source["anatomy"] is None and all(c["section_id"] is None and c["start_char"] is None and c["page_from"] is None for c in chunks)
        assert [c["chunk_id"] for c in chunks] == [chunk_id(source["source_id"], source["content_sha256"], n, 3) for n in range(1, len(chunks) + 1)]
        assert chunks[0]["text"].split("\n")[:2] == ["catalog.csv › SKU, نام کالا / Name, Price (toman), cost_price, Supplier, Notes",
                                                      f"Chunk 1 of {len(chunks)}"]
        again = await rig.ingest()
        assert again["pages_skipped"] == [{"source": rig.artifact, "reason": "unchanged"}] and len(rig.sent) == 1
    gateway_db.run(scenario)

    run2 = gateway_db.seed_run()
    deps2 = deps_of(gateway_db, run2)

    async def replace(engine):
        rig = await document_rig(engine, run2, deps2, tmp_path, content=PDF, name="report.pdf")
        await rig.ingest()
        before, _ = await stored(rig)
        assert before["anatomy"] is not None
        new = await rig.upload(CATALOG, "catalog.csv")
        row = await rig.ingest(artifact=new, replaces="report.pdf")
        assert row["state"] == "complete" and row["pages_skipped"] == []
        after, chunks = await stored(rig)
        assert after["source_id"] == before["source_id"] and after["anatomy"] is None, "the replaced content's anatomy is gone"
        assert all(c["section_id"] is None and c["start_char"] is None for c in chunks)
    gateway_db.run(replace)
