"""D272: the existing bounded parser never persists unattributed upload bytes."""
import asyncio

import pytest
from starlette.datastructures import Headers, UploadFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartParser

from agentogami.hosts.attachments import MAX_FILE_SIZE, _BoundedFiles
from agentogami.testing.db import run_async


HEADER = b'--d272\r\nContent-Disposition: form-data; name="files"; filename="fixture.txt"\r\nContent-Type: text/plain\r\n\r\n'
END = b'\r\n--d272--\r\n'


def parser(stream):
    return _BoundedFiles(Headers({'content-type': 'multipart/form-data; boundary=d272'}),
        stream, max_files=4, max_fields=0)


def test_d272_actual_multipart_above_one_mib_stays_memory_only_and_closes():
    async def scenario():
        async def chunks():
            yield HEADER
            yield b'x' * (2 * 1024 * 1024)
            yield END
        subject = parser(chunks())
        form = await subject.parse()
        [file] = form.getlist('files')
        try:
            assert file.size == 2 * 1024 * 1024
            assert not file.file._rolled, 'accepted upload persisted an unattributed OS spool'
            assert await file.read() == b'x' * (2 * 1024 * 1024)
            assert MultiPartParser.spool_max_size == 1024 * 1024, 'global parser was changed'
        finally:
            await form.close()
        assert file.file.closed
    run_async(scenario())


def test_d272_upload_overcap_is_rejected_before_write_and_closes_without_disk(monkeypatch):
    writes = []
    original = UploadFile.write
    async def observe(self, data):
        writes.append((self.size or 0) + len(data))
        await original(self, data)
    monkeypatch.setattr(UploadFile, 'write', observe)
    async def scenario():
        async def chunks():
            yield HEADER
            for _ in range(25):
                yield b'x' * (1024 * 1024)
            yield b'x'  # This byte must never reach a spool write.
            yield END
        subject = parser(chunks())
        with pytest.raises(HTTPException) as refused:
            await subject.parse()
        assert refused.value.status_code == 413
        assert max(writes) == MAX_FILE_SIZE
        assert len(subject._files_to_close_on_error) == 1
        assert all(file.closed and not file._rolled for file in subject._files_to_close_on_error)
    run_async(scenario())


def test_d272_cancelled_multipart_closes_partial_memory_spool_without_persistence():
    async def scenario():
        async def chunks():
            yield HEADER
            yield b'x' * (2 * 1024 * 1024)
            raise asyncio.CancelledError
        subject = parser(chunks())
        with pytest.raises(asyncio.CancelledError):
            await subject.parse()
        assert len(subject._files_to_close_on_error) == 1
        assert all(file.closed and not file._rolled for file in subject._files_to_close_on_error)
    run_async(scenario())
