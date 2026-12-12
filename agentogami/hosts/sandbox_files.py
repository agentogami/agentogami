"""S2 / a person's files into a built agent's code sandbox, and the agent's files back out as a download.

A door's host (Go live, the code export, the appliance) reaches its sidecar over a socket (hosts/code_sandbox.py). The
sidecar's `put` and `get` (adapters/code_sandbox/server.py) move one chunk of a regular file of a conversation's folder; this
module is the host's side, and three routes on the host's API:

| Route | What |
|---|---|
| `POST /api/sessions/{id}/sandbox/files?name=report.csv` | the request body is the file (at most TRANSFER_MAX_BYTES); it lands at `uploads/report.csv` in this person's folder for that conversation, where the agent reads it with its own tools |
| `GET /api/sessions/{id}/sandbox/files` | the regular files of the folder (relative paths) |
| `GET /api/sessions/{id}/sandbox/files/{path}` | one file of the folder, as a download |
| `DELETE /api/sessions/{id}/sandbox/files` | the conversation's whole folder is removed (the person's own erasure) |

Every route needs the `tools.execute` scope (the code sandbox's own tools need it), a person opens at most FOLDERS_PER_PERSON
conversation folders an hour through them, and an upload is staged and renamed whole (S3-1).

The folder is the run's own: its key is `conversation_key_of(principal, session)` (sha256 of client, tenant, subject and
session), so a person reaches only the folder their own runs use, and another person with the same session id reaches a
different, empty one (and is refused earlier: the conversation's owner check is the one the attachment route makes). The
sidecar confines every path to the folder by permissions, realpath and O_NOFOLLOW, and refuses a link or a folder by name.
A download carries `Content-Disposition: attachment`, `nosniff` and `no-store`, and always the type
`application/octet-stream`: a file the agent made is never served as a page.

Benchmark (AGENTS.md; commits in the S2 commit message). Hermes `tools/environments/file_sync.py` refuses a sandbox's tar
over a size cap before extracting it and stages with `filter="data"`; OpenHands `workspace/local.py:file_upload` and
`file_download` copy one file and return an error result. Here the size bound is on every chunk and on the file, the
version (size and modification time) is compared across chunks so a file changed under a download is named, and a name is
one plain file name.
"""
import base64
import hashlib
import re
import secrets
import time
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from starlette.exceptions import HTTPException

from agentogami.adapters.code_sandbox import client as wire_client
from agentogami.adapters.code_sandbox.server import TRANSFER_CHUNK_BYTES, TRANSFER_MAX_BYTES
from agentogami.capabilities.code_sandbox.tools import FILE_TOOL_S
from agentogami.contracts import Principal
from agentogami.hosts.code_sandbox import conversation_key_of
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.conversation import check_conversation_owner

__all__ = ['FilesRefused', 'SandboxFiles', 'safe_name', 'sandbox_files_router', 'send_file', 'workspace_conversations']

UPLOADS = 'uploads'
# NET-NEW: the files one listing names (the sidecar's own page limit is 1000).
LISTED = 200
# NET-NEW (S3-2): the conversation folders one person's token may open through these routes in a window of an hour (the
# sidecar reaps a folder idle for 3600 s, server.IDLE_REAP_S). Each folder holds one of the sidecar's 256 uids; a staff
# member rarely has more than a few conversations open in an hour, and 16 keeps 16 tokens from filling the pool where an
# unbounded token could fill it alone. A conversation already open does not count again.
FOLDERS_PER_PERSON = 16
FOLDER_WINDOW_S = 3600.0
SCOPE = 'tools.execute'   # the scope the code sandbox's own tools need (capabilities/code_sandbox/tools.py)
_NAME = re.compile(r'^[^\x00-\x1f\x7f/\\]{1,120}$')
# The sidecar's refusals as the caller's HTTP statuses: the person's own mistakes are 4xx, the sandbox's state 503.
_STATUS = {'not_found': 404, 'outside_folder': 400, 'not_a_file': 400, 'bad_request': 400, 'binary_file': 400,
           'too_large': 413, 'bad_offset': 409, 'busy': 503, 'sandbox_full': 503, 'timeout': 503}


class FilesRefused(Exception):
    """A transfer that did not happen, with the HTTP status and one plain sentence for the person."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(f'{code}: {message}')
        self.status, self.code, self.message = status, code, message


def safe_name(name) -> str:
    """One plain file name: no folder, no control character, not hidden (`.agentogami-write-*` are the sidecar's own)."""
    if not isinstance(name, str) or not _NAME.fullmatch(name) or name.startswith('.') or name != name.strip():
        raise FilesRefused(400, 'bad_name', 'a file name is one plain name (no folder, no leading dot) of at most 120 characters')
    return name


async def send_file(send, name, data: bytes) -> dict:
    """`data` as `uploads/<name>` through the sidecar's `put`, one chunk per `send(args)` (the person's upload, and the files the
    host stages for a run: hosts/sandbox_staging.py). The name is one plain file name, and the size is at most TRANSFER_MAX_BYTES."""
    name = safe_name(name)
    if len(data) > TRANSFER_MAX_BYTES:
        raise FilesRefused(413, 'too_large', f'a file is at most {TRANSFER_MAX_BYTES:,} bytes')
    path, offset, upload = f'{UPLOADS}/{name}', 0, secrets.token_hex(16)
    # S3-1: the bytes are staged under a hidden name by this upload's id and renamed over the file by the last chunk, so
    # a stopped upload leaves the old file whole and two uploads of one name never mix.
    while True:
        chunk = data[offset:offset + TRANSFER_CHUNK_BYTES]
        last = offset + len(chunk) >= len(data)
        await send({'path': path, 'data_b64': base64.b64encode(chunk).decode('ascii'),
                    'offset': offset, 'upload': upload, 'final': last})
        offset += len(chunk)
        if last:
            break
    return {'path': path, 'name': name, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}


class SandboxFiles:
    """The host's side of `put` and `get` for one door sidecar."""

    def __init__(self, connector, *, clock=time.monotonic, folders_per_person=FOLDERS_PER_PERSON):
        self.connector, self._clock, self._cap = connector, clock, folders_per_person
        self._opened: dict[tuple, dict[str, float]] = {}   # person -> conversation key -> when the route last used it

    def _admit(self, principal, key: str) -> None:
        """S3-2: a person opens at most `folders_per_person` conversation folders an hour through these routes."""
        now = self._clock()
        person = (principal.client_id, principal.tenant_id, principal.subject_id)
        mine = {k: t for k, t in self._opened.get(person, {}).items() if now - t < FOLDER_WINDOW_S}
        if key not in mine and len(mine) >= self._cap:
            self._opened[person] = mine
            raise FilesRefused(429, 'too_many_conversations', f'a person may use the sandbox in at most {self._cap} '
                               'conversations an hour; continue in one you already have')
        mine[key] = now
        self._opened[person] = mine

    async def _call(self, op, principal, session_id, args):
        key = conversation_key_of(principal, session_id)
        if op != 'forget':   # forgetting opens nothing, so it is never capped
            self._admit(principal, key)
        try:
            return await wire_client.request(self.connector, op, key, args, timeout=FILE_TOOL_S)
        except wire_client.SandboxRefused as refused:
            raise FilesRefused(_STATUS.get(refused.code, 502), refused.code, refused.message) from None
        except wire_client.SandboxUnavailable:
            raise FilesRefused(503, 'sandbox_unavailable', 'the code sandbox is not reachable; try again shortly') from None
        except (wire_client.SandboxStopped, TimeoutError):
            raise FilesRefused(503, 'sandbox_stopped', 'the code sandbox stopped during the transfer; try again') from None

    async def put(self, principal, session_id, name, data: bytes) -> dict:
        """The bytes as `uploads/<name>` in the person's folder for the conversation, in chunks."""
        async def send(args):
            await self._call('put', principal, session_id, args)
        return await send_file(send, name, data)

    async def get(self, principal, session_id, path: str) -> bytes:
        """The whole file, chunk by chunk; a file that changes between chunks is a named conflict, never a mixed file."""
        parts, offset, version = [], 0, None
        while True:
            got = await self._call('get', principal, session_id, {'path': path, 'offset': offset})
            if version is not None and got['version'] != version:
                raise FilesRefused(409, 'changed', 'the file changed while it was being downloaded; try again')
            version = got['version']
            chunk = base64.b64decode(got['data_b64'])
            parts.append(chunk)
            offset += len(chunk)
            if got['eof'] or not chunk:
                break
        data = b''.join(parts)
        if len(data) != version[0]:
            raise FilesRefused(409, 'changed', 'the file changed while it was being downloaded; try again')
        return data

    async def listing(self, principal, session_id) -> list[str]:
        found = await self._call('search_files', principal, session_id,
                                 {'pattern': '*', 'target': 'files', 'path': '.', 'limit': LISTED})
        return [name for name in found.get('files', []) if not name.rsplit('/', 1)[-1].startswith('.upload-')]

    async def forget(self, principal, session_id) -> None:
        """S3-3: remove this conversation's folder in the sandbox (uploads, results, everything)."""
        await self._call('forget', principal, session_id, {})
        self._opened.get((principal.client_id, principal.tenant_id, principal.subject_id), {}).pop(
            conversation_key_of(principal, session_id), None)


def _disposition(name: str) -> str:
    from urllib.parse import quote
    plain = ''.join(c if c.isascii() and c.isprintable() and c not in '"\\' else '_' for c in name)
    return f'attachment; filename="{plain}"; filename*=UTF-8\'\'{quote(name, safe="")}'


def sandbox_files_router(kernel, authenticator, files: SandboxFiles):
    from agentogami.hosts.api import SessionId, bearer
    from agentogami.hosts.home_conversation import refuse_reserved_session

    router = APIRouter(prefix='/api')
    actor = Annotated[Principal, Depends(bearer(authenticator))]

    async def owned(principal, session_id):
        if SCOPE not in principal.scopes:   # S3-2: the sandbox is the staff's tool; a token without it never reaches the folder
            raise HTTPException(403, f'forbidden: the sandbox files need the {SCOPE} scope')
        refuse_reserved_session(session_id)   # never into a host-owned `home:`/`report:` or public-channel conversation by name
        async with kernel.host.units(scope_of(principal)) as uow:
            await check_conversation_owner(uow, principal, session_id)

    async def guarded(call):
        try:
            return await call
        except FilesRefused as refused:
            raise HTTPException(refused.status, f'{refused.code}: {refused.message}') from None

    @router.post('/sessions/{session_id}/sandbox/files', status_code=201)
    async def upload(session_id: SessionId, request: Request, principal: actor,
                     name: Annotated[str, Query(max_length=400)]):
        await owned(principal, session_id)
        try:
            safe_name(name)
        except FilesRefused as refused:
            raise HTTPException(refused.status, f'{refused.code}: {refused.message}') from None
        body, total = [], 0
        async for part in request.stream():
            total += len(part)
            if total > TRANSFER_MAX_BYTES:
                raise HTTPException(413, f'too_large: a file is at most {TRANSFER_MAX_BYTES:,} bytes')
            body.append(part)
        return await guarded(files.put(principal, session_id, name, b''.join(body)))

    @router.get('/sessions/{session_id}/sandbox/files')
    async def listing(session_id: SessionId, principal: actor):
        await owned(principal, session_id)
        return {'files': await guarded(files.listing(principal, session_id))}

    @router.delete('/sessions/{session_id}/sandbox/files', status_code=204)
    async def forget(session_id: SessionId, principal: actor):
        await owned(principal, session_id)
        await guarded(files.forget(principal, session_id))
        return Response(status_code=204)

    @router.get('/sessions/{session_id}/sandbox/files/{path:path}')
    async def download(session_id: SessionId, path: str, principal: actor):
        await owned(principal, session_id)
        data = await guarded(files.get(principal, session_id, path))
        return Response(content=data, media_type='application/octet-stream', headers={
            'Content-Disposition': _disposition(path.rsplit('/', 1)[-1]), 'X-Content-Type-Options': 'nosniff',
            'Cache-Control': 'no-store'})

    return router


async def workspace_conversations(uow, workspace) -> list:
    """(principal, session id) of every conversation a workspace's runs were in, for `forget_conversations` (S3-3). The
    principal is what the sandbox key was made of: client, tenant and subject."""
    from types import SimpleNamespace
    from sqlalchemy import select
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    runs = tables.runs
    rows = (await uow.session.execute(select(
        runs.c.client_id, runs.c.tenant_id, runs.c.principal['subject_id'].astext, runs.c.session_id).where(
        *in_scope(runs, uow.scope), runs.c.workspace_id == workspace.workspace_id).distinct())).all()
    return [(SimpleNamespace(client_id=client, tenant_id=tenant, subject_id=subject), session)
            for client, tenant, subject, session in rows]
