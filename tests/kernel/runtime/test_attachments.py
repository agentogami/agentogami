"""T04.39: real ingestion, publication races, and first checkpoint persistence."""

import asyncio
import hashlib
import importlib.util
import io
from uuid import uuid4

import pytest
from runtime_harness import Ports, make_runtime, principal
from sqlalchemy import select, text

from agentogami.contracts import BlobRef, NotFound
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.request_keys import request_key_digest

pytestmark = pytest.mark.postgres


class MemoryStore:
    """ArtifactStore test transport; optional gate/failure before bytes are acknowledged."""
    def __init__(self):
        self.blobs = {}
        self.puts = []
        self.gate = None
        self.fail = False

    async def put(self, scope, data, media_type):
        if self.gate:
            await self.gate()
        if self.fail:
            raise OSError("store unavailable")
        ref = BlobRef(name=uuid4().hex, sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        self.blobs[ref.name] = data
        self.puts.append((scope, data, media_type))
        return ref

    async def open(self, ref):
        return self.blobs[ref.name]


class HookUnits:
    """Crash/gate at a real UOW boundary; SQL and transaction semantics stay real."""
    def __init__(self, units, *, before=None, after=None):
        self.units, self.before, self.after = units, before, after

    def __call__(self, scope):
        unit, before, after = self.units(scope), self.before, self.after
        class Wrapped:
            async def __aenter__(self):
                opened = await unit.__aenter__()
                if before:
                    opened.before_commit(before)
                return opened
            async def __aexit__(self, typ, exc, tb):
                result = await unit.__aexit__(typ, exc, tb)
                if exc is None and after:
                    await after()
                return result
        return Wrapped()


def service(units, store):
    assert importlib.util.find_spec("agentogami.kernel.dispatch.attachments") is not None, "D100 ingestion is missing"
    from agentogami.kernel.dispatch.attachments import AttachmentService
    return AttachmentService(units=units, store=store)


def _coverage_pdf(texts):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    writer = PdfWriter()
    for body in texts:
        page = writer.add_blank_page(width=200, height=200)
        if body:
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                     NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 20 100 Td ({body}) Tj ET".encode())
            page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize("pages", [1, 3])
def test_text_free_pdf_refused(runtime_db, pages):
    from agentogami.kernel.dispatch.attachment_conversion import AttachmentConversionError
    async def go(engine):
        units, store = SqlUnitOfWorkFactory(engine), MemoryStore()
        who, session = principal("scanned-" + uuid4().hex), uuid4().hex
        with pytest.raises(AttachmentConversionError, match="probably scanned.*This version can't read"):
            await service(units, store).ingest(who, session, _coverage_pdf([""] * pages), "scan.pdf")
        assert store.puts == [] and store.blobs == {}, "refusal must precede every artifact write"
        async with engine.connect() as conn:
            assert not (await conn.execute(select(tables.attachment_sources).where(
                tables.attachment_sources.c.session_id == session))).first()
            assert not (await conn.execute(select(tables.artifacts).where(
                tables.artifacts.c.owner == who.subject_id))).first()
    runtime_db.run(go)


def test_pdf_coverage_survives_stored_conversion_and_retry(runtime_db):
    from agentogami.kernel.dispatch.attachments import attachment_texts
    from agentogami.kernel.dispatch.attachment_rendering import render_attachment_blocks
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state.repositories import RunRepository
    async def go(engine):
        units, store = SqlUnitOfWorkFactory(engine), MemoryStore()
        who, session = principal(), uuid4().hex
        raw = _coverage_pdf(["BEGIN_REPORT " + "paragraph " * 2000, "", "", "END_REPORT with readable text."])
        uploaded = await service(units, store).ingest(who, session, raw, "report.pdf")
        assert await service(units, store).ingest(who, session, raw, "report.pdf") == uploaded
        assert len(store.puts) == 3 and store.puts[0][1] == raw
        assert store.puts[1][1].startswith(b"[EXTRACTION COVERAGE WARNING:")
        assert uploaded.converter_version == "2"
        run_id = await make_runtime(engine, Ports()).start(who, session, "read the report", uuid4().hex)
        async with units(scope_of(who)) as uow:
            run = await RunRepository(uow.session, uow.scope).get(run_id)
            sources = (await uow.session.execute(select(tables.attachment_sources).where(
                tables.attachment_sources.c.session_id == session))).mappings().all()
            assert len(sources) == 1 and sources[0]["converter_version"] == "2"
            assert len({sources[0][field] for field in ("artifact_id", "text_artifact_id", "index_artifact_id")}) == 3
        items = await attachment_texts(units, store, run, [uploaded.artifact_ref])
        shown = render_attachment_blocks(items, window=4000)
        assert shown.count("probably scanned") == 1
        assert "Pages 2-3" in shown and "This version can't read them" in shown
        assert shown.index("Pages 2-3") < shown.index("BEGIN_REPORT")
        assert "excerpt" in shown and "END_REPORT" in shown and len(shown.encode()) <= 1200
    runtime_db.run(go)


def test_attachment_stored_and_converted_once(runtime_db, monkeypatch):
    async def go(engine):
        units, store = SqlUnitOfWorkFactory(engine), MemoryStore()
        upload = service(units, store)
        from agentogami.kernel.dispatch import attachments
        original = attachments.convert_attachment
        conversions = []
        async def counted(*args):
            conversions.append(args)
            return await original(*args)
        monkeypatch.setattr(attachments, "convert_attachment", counted)
        who, session = principal(), uuid4().hex
        one, two = await asyncio.gather(*(upload.ingest(who, session, b"plain report", "report.txt") for _ in range(2)))
        assert one == two
        # Reopened service reuses committed source, including its text/index.
        assert await service(units, store).ingest(who, session, b"plain report", "report.txt") == one
        assert len(conversions) == 1 and len(store.puts) == 3
        async with engine.connect() as conn:
            rows = (await conn.execute(select(tables.attachment_sources).where(tables.attachment_sources.c.session_id == session))).mappings().all()
            assert len(rows) == 1 and rows[0]["artifact_id"] == one.artifact_ref
            assert len((await conn.execute(select(tables.artifacts).where(tables.artifacts.c.artifact_id.in_(
                [one.artifact_ref, rows[0]["text_artifact_id"], rows[0]["index_artifact_id"]])))).all()) == 3
        assert one.name == "report.txt" and one.tokens == len(b"plain report")
    runtime_db.run(go)


@pytest.mark.parametrize("first", ["upload", "start"])
def test_attachment_upload_start_race(runtime_db, first):
    async def go(engine):
        units, store = SqlUnitOfWorkFactory(engine), MemoryStore()
        upload = service(units, store)
        owner, other = principal("upload-owner"), principal("run-owner")
        session = uuid4().hex
        if first == "start":
            converting, release = asyncio.Event(), asyncio.Event()
            async def gate():
                converting.set()
                await asyncio.wait_for(release.wait(), 5)
            store.gate = gate
            task = asyncio.create_task(upload.ingest(owner, session, b"first", "first.txt"))
            await asyncio.wait_for(converting.wait(), 5)
            await make_runtime(engine, Ports()).start(other, session, "first", "winner")
            release.set()
            with pytest.raises(NotFound):
                await task
        else:
            publishing, release, reserved = asyncio.Event(), asyncio.Event(), asyncio.Event()
            async def gate():
                publishing.set()
                await asyncio.wait_for(release.wait(), 5)
            task = asyncio.create_task(service(HookUnits(units, before=gate), store).ingest(owner, session, b"first", "first.txt"))
            await asyncio.wait_for(publishing.wait(), 5)
            runtime = make_runtime(engine, Ports())
            original = runtime._reserve
            async def reserve(*args):
                result = await original(*args)
                reserved.set()
                return result
            runtime._reserve = reserve
            start = asyncio.create_task(runtime.start(other, session, "first", "loser"))
            await asyncio.wait_for(reserved.wait(), 5)
            assert not start.done()
            release.set()
            await task
            with pytest.raises(NotFound):
                await start
        async with engine.connect() as conn:
            sources = (await conn.execute(select(tables.attachment_sources.c.owner).where(tables.attachment_sources.c.session_id == session))).scalars().all()
            runs = (await conn.execute(select(tables.runs.c.principal).where(tables.runs.c.session_id == session))).scalars().all()
            assert (sources, [r["subject_id"] for r in runs]) == (
                (["upload-owner"], []) if first == "upload" else ([], ["run-owner"]))
            assert not (await conn.execute(select(tables.run_requests).where(tables.run_requests.c.request_key == request_key_digest("loser")))).first()
    runtime_db.run(go)


def test_attachment_competing_upload_owners(runtime_db):
    async def go(engine):
        units, store = SqlUnitOfWorkFactory(engine), MemoryStore()
        upload = service(units, store)
        arrived, ready = 0, asyncio.Event()
        async def gate():
            nonlocal arrived
            arrived += 1
            if arrived >= 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), 5)
        store.gate = gate
        session = uuid4().hex
        outcomes = await asyncio.gather(*(upload.ingest(principal(owner), session, b"same", "same.txt")
                                          for owner in ("one", "two")), return_exceptions=True)
        assert sum(isinstance(value, NotFound) for value in outcomes) == 1
        assert sum(not isinstance(value, BaseException) for value in outcomes) == 1
        async with engine.connect() as conn:
            assert len((await conn.execute(select(tables.attachment_sources).where(tables.attachment_sources.c.session_id == session))).all()) == 1
    runtime_db.run(go)


@pytest.mark.parametrize("failure", ["conversion", "blob", "commit"])
def test_attachment_failures_publish_nothing(runtime_db, failure):
    async def go(engine):
        units, store = SqlUnitOfWorkFactory(engine), MemoryStore()
        async def fail():
            raise RuntimeError("precommit crash")
        upload = service(HookUnits(units, before=fail) if failure == "commit" else units, store)
        store.fail = failure == "blob"
        session = uuid4().hex
        with pytest.raises((ValueError, OSError, RuntimeError)):
            await upload.ingest(principal("failed"), session, b"\xff" if failure == "conversion" else b"ok", "file.txt")
        async with engine.connect() as conn:
            assert not (await conn.execute(select(tables.attachment_sources).where(tables.attachment_sources.c.session_id == session))).first()
            assert not (await conn.execute(select(tables.artifacts).where(tables.artifacts.c.owner == "failed"))).first()
        # A failed upload cannot reserve the session against another subject.
        assert await make_runtime(engine, Ports()).start(principal("next"), session, "works", uuid4().hex)
    runtime_db.run(go)


def test_attachment_commit_reply_loss_reuses_published_conversion(runtime_db):
    async def go(engine):
        units, store = SqlUnitOfWorkFactory(engine), MemoryStore()
        class LostReply(BaseException):
            pass
        async def fail():
            raise LostReply()
        session = uuid4().hex
        with pytest.raises(LostReply):
            await service(HookUnits(units, after=fail), store).ingest(principal(), session, b"durable", "file.txt")
        answer = await service(units, store).ingest(principal(), session, b"durable", "file.txt")
        assert answer.artifact_ref and len(store.puts) == 3
    runtime_db.run(go)


def test_attachment_start_body_accepts_only_bounded_explicit_refs():
    from agentogami.hosts.api import StartBody
    refs = ["a"*32]
    assert StartBody(input="x", request_key="key", attachment_refs=refs).attachment_refs == refs
    # the body admits the CEILING (8: an admin's or a paid account's); the caller's own number, 4 or 8, is the host's check
    # (`tests/hosts/test_attachment_limits.py`)
    assert len(StartBody(input="x", request_key="key", attachment_refs=["b"*32]*8).attachment_refs) == 8
    for refs in (["b"*32]*9, [3], ["not-a-ref"]):
        with pytest.raises(ValueError):
            StartBody(input="x", request_key="key", attachment_refs=refs)


def test_attachment_checkpoint_restart_reuses_message(runtime_db):
    import inspect
    from agentogami.kernel.runtime import Runtime
    assert "_render_attachments" in inspect.signature(Runtime).parameters, "first checkpoint needs the model-window renderer"
    import httpx
    import runtime_probe_tools
    from execute_harness import Rig, Turn
    from pydantic_ai.messages import ModelMessagesTypeAdapter, UserPromptPart
    from agentogami.contracts import RunStatus

    async def go(engine):
        store, units = MemoryStore(), SqlUnitOfWorkFactory(engine)
        run_id = None
        class Crash(BaseException):
            pass
        async def first(sent):
            async with engine.connect() as conn:
                persisted = (await conn.execute(select(tables.messages.c.payload).where(tables.messages.c.run_id == run_id))).scalars().all()
            import json
            messages = ModelMessagesTypeAdapter.validate_json(json.dumps(persisted))
            prompts = [part.content for message in messages for part in message.parts if isinstance(part, UserPromptPart)]
            assert len(prompts) == 1 and prompts[0].startswith("user's exact text\n\n")
            assert "attached fact" in prompts[0] and '<untrusted_tool_result source="attachment">' in prompts[0]
            raise Crash()
        rig = Rig(runtime_db, [first, Turn(text="done")], allowed_tools=frozenset({"read_artifact", "search_artifact"}), window=64000)
        uploaded = await service(units, store).ingest(rig.principal(), rig.session_id, b"attached fact", "fact.txt")
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client, artifacts=store)
            run_id = await runtime.start(rig.principal(), rig.session_id, "user's exact text", "first", attachment_refs=[uploaded.artifact_ref])
            [lease] = await runtime.claim("a", 1)
            with pytest.raises(Crash):
                await runtime.execute(lease)
            # Remove the blobs after the durable first checkpoint: restart must use
            # that exact stored user message and never reconstruct/reconvert it.
            store.blobs.clear()
            rig.clock.advance(61)
            assert await runtime.recover(run_id) is RunStatus.INTERRUPTED
            await runtime.resume(run_id, rig.principal())
            replacement = await rig.wired(engine, client, artifacts=store)
            [next_lease] = await replacement.claim("b", 1)
            await replacement.execute(next_lease)
            assert (await replacement.result(run_id, rig.principal())).status is RunStatus.COMPLETED
        async with engine.connect() as conn:
            import json
            payloads = (await conn.execute(select(tables.messages.c.payload).where(tables.messages.c.run_id == run_id).order_by(tables.messages.c.idx))).scalars().all()
        messages = ModelMessagesTypeAdapter.validate_json(json.dumps(payloads))
        assert sum(isinstance(part, UserPromptPart) for message in messages for part in message.parts) == 1
        assert len(store.puts) == 3
    runtime_db.run(go)


def test_search_artifact_returns_ranked_passages(runtime_db):
    from agentogami.kernel.dispatch.spill import RESERVED_TOOL_NAMES
    assert "search_artifact" in RESERVED_TOOL_NAMES, "the governed artifact search tool is missing"
    import httpx
    import runtime_probe_tools
    from execute_harness import Call, Rig, Turn
    from pydantic_ai.messages import ModelMessagesTypeAdapter, ToolReturnPart
    from agentogami.kernel.events.untrusted import maybe_wrap_untrusted
    async def go(engine):
        units, store = SqlUnitOfWorkFactory(engine), MemoryStore()
        uploaded = None
        async def question(sent):
            return Turn(calls=(Call("search_artifact", {"ref": uploaded.artifact_ref, "questions": ["quasar nebula"]}),))
        rig = Rig(runtime_db, [question, Turn(text="found")], allowed_tools=frozenset({"read_artifact", "search_artifact"}), window=64000)
        # The unique answer is deep in a document that must not fit inline.
        body = ("ordinary rainfall statistics " * 1800 + "\n\nquasar nebula unique-answer\n\n" + "daily weather records " * 1800)
        # Real pypdf conversion and search of a long PDF, not a text-only stand-in.
        import io
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        writer = PdfWriter()
        page = writer.add_blank_page(width=200, height=200)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 20 100 Td ({body}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
        pdf = io.BytesIO()
        writer.write(pdf)
        uploaded = await service(units, store).ingest(rig.principal(), rig.session_id, pdf.getvalue(), "report.pdf")
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client, artifacts=store)
            run_id = await runtime.start(rig.principal(), rig.session_id, "find quasar nebula", "search", attachment_refs=[uploaded.artifact_ref])
            [lease] = await runtime.claim("search", 1)
            await runtime.execute(lease)
        async with engine.connect() as conn:
            import json
            payloads = (await conn.execute(select(tables.messages.c.payload).where(tables.messages.c.run_id == run_id).order_by(tables.messages.c.idx))).scalars().all()
        messages = ModelMessagesTypeAdapter.validate_json(json.dumps(payloads))
        answers = [part.content for m in messages for part in m.parts if isinstance(part, ToolReturnPart)]
        assert len(answers) == 1 and "unique-answer" in answers[0]
        assert "[chars " in answers[0] and len(maybe_wrap_untrusted("search_artifact", answers[0]).encode()) <= 5000
        assert len(store.puts) == 3, "search must not spill itself"
    runtime_db.run(go)


@pytest.mark.parametrize("boundary", ["tenant", "client", "owner", "conversation", "owned"])
def test_attachment_of_other_tenant_not_found(runtime_db, boundary):
    import httpx
    import runtime_probe_tools
    from execute_harness import Call, Rig, Turn
    from pydantic_ai.messages import ModelMessagesTypeAdapter, ToolReturnPart
    async def go(engine):
        units, store = SqlUnitOfWorkFactory(engine), MemoryStore()
        uploaded = None
        async def question(sent):
            return Turn(calls=tuple(Call(tool, args) for tool, args in (
                ("read_artifact", {"ref": uploaded.artifact_ref}),
                ("read_artifact", {"ref": "0"*32}),
                ("search_artifact", {"ref": uploaded.artifact_ref, "questions": ["private fact"]}),
                ("search_artifact", {"ref": "0"*32, "questions": ["private fact"]}))))
        rig = Rig(runtime_db, [question, Turn(text="done")], allowed_tools=frozenset({"read_artifact", "search_artifact"}), window=64000)
        who, session = rig.principal(), rig.session_id
        if boundary == "tenant":
            who = who.model_copy(update={"tenant_id": "other-tenant"})
        elif boundary == "client":
            who = who.model_copy(update={"client_id": "other-client"})
        elif boundary == "owner":
            who = who.model_copy(update={"subject_id": "other-owner"})
            session = "other-session"
        elif boundary == "conversation":
            session = "other-session"
        uploaded = await service(units, store).ingest(who, session, b"private fact", "private.txt")
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client, artifacts=store)
            run_id = await runtime.start(rig.principal(), rig.session_id, "read these", "reads")
            [lease] = await runtime.claim("reader", 1)
            await runtime.execute(lease)
        async with engine.connect() as conn:
            import json
            payloads = (await conn.execute(select(tables.messages.c.payload).where(tables.messages.c.run_id == run_id).order_by(tables.messages.c.idx))).scalars().all()
        messages = ModelMessagesTypeAdapter.validate_json(json.dumps(payloads))
        answers = [part.content for m in messages for part in m.parts if isinstance(part, ToolReturnPart)]
        assert len(answers) == 4
        if boundary == "owned":
            assert "private fact" in answers[0] and "private fact" in answers[2]
        else:
            assert answers[0] == answers[1] == answers[2] == answers[3]
            assert "private fact" not in str(answers)
    runtime_db.run(go)
