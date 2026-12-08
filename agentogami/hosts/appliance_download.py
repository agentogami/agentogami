""""Run it yourself": the download the client takes away, the platform app's side (Docker feature step 7).

The app never starts a container and never holds the Docker socket. A person's click writes one request into
the same spool Go live uses, the download builder (`appliance_builder.py`, outside this container) builds the image and
writes the folder a client gets, and the app reads the state it wrote and streams the archive:

| What the person does | What the app writes | What it then shows |
|---|---|---|
| "Build the download" on the current version | `requests/dl-<id>.json` and `.zip` (the 05.44 export of that exact build) | the builder's state: building, ready or why not |
| "Download" | nothing | the archive, streamed from the folder the builder wrote |

The request id is the version's (`build_request_id`), so pressing the button twice while a build runs finds the build
that is already running, and a version that has been built is downloaded, never rebuilt.

**What this module refuses.** Only the workspace's own human owner may ask (Go live's rule, `GoLive.human`). A state is
used only when it is this workspace's and this client's, its status is `ready`, its archive is the one its sha256 names
and its path is inside the operator's own downloads folder — the state file is the builder's to write, but it is read
here as data, never as a path to trust. The file is streamed with no name of the server in it.
"""
# No future annotations import here, for the reason `hosts/api.py`'s docstring gives: FastAPI reads a handler's
# annotations, and a stringified one is resolved against the module's globals — where the `actor` alias that
# `downloads_router` builds for its `Depends` is not. With it, `principal` became a query parameter and all three
# routes answered 422 to everyone; the Docker feature's full-suite run found it through the workspace tenancy sweep.

import asyncio
import fcntl
import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, ValidationError

from agentogami.contracts import GuardViolation, NotFound, Principal
from agentogami.hosts.golive_spool import (BUILDER_FILE, BUILD, REQUESTS, STATE, BuildRequest, BuildState, alive,
                                         atomic_write, build_request_id, read_json, utc_now)

DOWNLOADS_VAR = 'AGENTOGAMI_DOWNLOADS_DIR'   # the operator's downloads folder, mounted read-only in the app's container


class DownloadView(BaseModel):
    """What Studio shows about the download. Only facts the builder read back, and never a path on the server."""
    model_config = ConfigDict(extra='forbid', frozen=True)

    configured: bool                       # this server can build downloads at all
    builder_running: bool
    status: Literal['off', 'none', 'building', 'ready', 'failed'] = 'none'
    reason: str | None = None
    step: str | None = None
    version: str | None = None             # the spec hash the state is about
    current: bool = False                  # that version is the committed build
    name: str | None = None                # the archive's file name
    bytes: int | None = None
    sha256: str | None = None
    built_at: str | None = None
    can_build: bool = False


class BuildBody(BaseModel):
    """The click carries nothing: the version to build is the committed one, and the id comes from it."""

    model_config = ConfigDict(extra='forbid', frozen=True)


class Downloads:
    """The app's download entry. `root` is the spool (Go live's folder), `downloads` the builder's output folder."""

    def __init__(self, golive, root: Path | None, downloads: Path | None, *, gate=None) -> None:
        self.golive = golive
        self.gate = gate     # The designer's export gate on a deployment that self-tests its builds, else None
        self.root = None if root is None else Path(root)
        self.downloads = None if downloads is None else Path(downloads)

    @property
    def configured(self) -> bool:
        return self.root is not None and self.downloads is not None

    # -- reads --

    def _state(self, rid: str, wid: str, client_id: str) -> BuildState | None:
        raw = read_json(self.root / STATE / f'{rid}.json')
        if not raw:
            return None
        try:
            state = BuildState.model_validate(raw)
        except ValidationError:
            return None
        if state.request_id != rid or state.workspace_id != wid or state.client_id != client_id:
            return None   # another workspace's or another client's state is not this person's to read
        return state

    def _asked(self, rid: str) -> bool:
        """Whether this build is waiting for the builder. An answered request (moved to `done/`) does not count: its
        state is the answer, and without one — a build whose folder was pruned, a request this server could not read —
        the person may ask again instead of waiting for ever."""
        return (self.root / REQUESTS / f'{rid}.json').exists()

    async def view(self, actor, wid) -> DownloadView:
        await self.golive.human(actor, wid)
        if not self.configured:
            return DownloadView(configured=False, builder_running=False, status='off')
        ref, _audience = await asyncio.to_thread(self.golive._committed, actor, wid)
        running = await asyncio.to_thread(alive, self.root / STATE, BUILDER_FILE)
        if ref is None:
            return DownloadView(configured=True, builder_running=running, status='none',
                                reason='This agent has no build yet.')
        rid = build_request_id(wid, ref.spec_hash)
        state = await asyncio.to_thread(self._state, rid, wid, actor.client_id)
        asked = await asyncio.to_thread(self._asked, rid)
        if asked:
            # A queued request is the build that is happening now; a state beside it belongs to this build (`building`)
            # or to the attempt before it (a failure the person pressed Try again on), and neither is the answer yet.
            step = state.step if state is not None and state.status == 'building' else 'waiting for the server'
            return DownloadView(configured=True, builder_running=running, status='building', step=step,
                                version=ref.spec_hash, current=True, can_build=False)
        if state is None:
            return DownloadView(configured=True, builder_running=running, version=ref.spec_hash, current=True,
                                status='none', can_build=running)
        ready = state.status == 'ready' and state.archive is not None
        if ready and await asyncio.to_thread(self._archive, state) is None:
            # The file is gone (a disk that lost it, a folder removed by hand): the version can be asked for again.
            return DownloadView(configured=True, builder_running=running, status='none', version=ref.spec_hash,
                                current=True, reason='The file is no longer on this server.', can_build=running)
        return DownloadView(
            configured=True, builder_running=running, status=state.status, reason=state.reason, step=state.step,
            version=state.spec_ref.spec_hash, current=state.spec_ref.spec_hash == ref.spec_hash,
            name=state.archive.name if ready else None, bytes=state.archive.bytes if ready else None,
            sha256=state.archive.sha256 if ready else None, built_at=state.built_at,
            can_build=running and state.status == 'failed')

    # -- the click --

    async def start(self, actor, wid, _body: BuildBody) -> DownloadView:
        """Ask the server to build this version's download, unless it is already asked for or built."""
        await self.golive.human(actor, wid)
        if not self.configured:
            raise HTTPException(409, 'This server does not build downloads.')
        ref, audience = await asyncio.to_thread(self.golive._committed, actor, wid)
        if ref is None:
            raise HTTPException(409, 'Build the agent first: there is no version to download.')
        rid = build_request_id(wid, ref.spec_hash)
        state = await asyncio.to_thread(self._state, rid, wid, actor.client_id)
        if await asyncio.to_thread(self._asked, rid):
            return await self.view(actor, wid)      # it is already being built: the same build, not a second one
        if state is not None and state.status == 'ready' and await asyncio.to_thread(self._archive, state) is not None:
            return await self.view(actor, wid)      # it is built and the file is there: nothing to build
        from agentogami.hosts.client_export import ExportRefused
        from agentogami.hosts.golive import EXPORT_CLIENT, _channels
        quality = None
        if self.gate is not None:     # The download is an export too, so it follows Go live's quality gate
            gated, quality = await self.gate(actor, wid)
            if gated != ref:
                raise HTTPException(409, 'The version changed while it was being packaged. Try again.')
        try:
            data = await self.golive.exporter.export(actor, wid, client=EXPORT_CLIENT, audience=audience,
                                                     channels=_channels(audience), expected=ref,   # B3-08
                                                     **({} if quality is None else {'quality': quality}))
        except ExportRefused as refused:
            message = str(refused)
            if 'retry' in message:
                raise HTTPException(409, 'The version changed while it was being packaged. Try again.') from None
            raise HTTPException(409, 'The agent could not be packaged: ' + message[:400]) from None
        request = BuildRequest(schema=1, request_id=rid, client_id=actor.client_id, workspace_id=wid, spec_ref=ref,
                               audience=audience, export_sha256=hashlib.sha256(data).hexdigest(),
                               requested_at=utc_now())
        await asyncio.to_thread(self._write, rid, request, data)
        return await self.view(actor, wid)

    def _write(self, rid: str, request: BuildRequest, data: bytes) -> None:
        requests = self.root / REQUESTS
        requests.mkdir(parents=True, exist_ok=True)
        with open(requests / '.app.lock', 'a') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)    # one writer of a request, even with several app processes (golive.py)
            if self._asked(rid):
                return
            atomic_write(requests / f'{rid}.zip', data)
            atomic_write(requests / f'{rid}.json', json.dumps(request.dump()))   # the JSON last: a complete request only

    # -- the file --

    async def file(self, actor, wid) -> FileResponse:
        """The archive of this workspace's newest ready build, streamed. The builder wrote the state; the path is still
        checked here: inside the operator's own downloads folder, a regular file, and the size the state names."""
        await self.golive.human(actor, wid)
        if not self.configured:
            raise HTTPException(404, 'There is no download.')
        ref, _audience = await asyncio.to_thread(self.golive._committed, actor, wid)
        if ref is None:
            raise HTTPException(404, 'There is no download.')
        rid = build_request_id(wid, ref.spec_hash)
        state = await asyncio.to_thread(self._state, rid, wid, actor.client_id)
        if state is None or state.status != 'ready' or state.archive is None:
            raise HTTPException(404, 'This version has not been built yet.')
        path = await asyncio.to_thread(self._archive, state)
        if path is None:
            raise HTTPException(409, 'The file is no longer on this server. Build it again.')
        return FileResponse(path, media_type='application/gzip', filename=state.archive.name,
                            headers={'Cache-Control': 'no-store'})

    def _archive(self, state: BuildState) -> Path | None:
        """The archive the state names, or None: its folder must be inside the operator's downloads folder, named for
        this workspace and this build, and the file must be the regular file of the size the state read back."""
        if not state.folder or not BUILD.match(state.request_id) or state.archive is None:
            return None
        root = self.downloads.resolve()
        try:
            folder = Path(state.folder).resolve()
            folder.relative_to(root)
        except (OSError, ValueError):
            return None
        if folder != (root / state.workspace_id / state.request_id).resolve():
            return None
        path = folder / state.archive.name
        try:
            info = path.lstat()
        except OSError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != state.archive.bytes:
            return None   # a link, a folder, or a file that is not the one that was read back
        return path


def downloads_for(golive, environ=None, *, gate=None) -> Downloads:
    from agentogami.hosts.golive import GOLIVE_VAR

    env = os.environ if environ is None else environ
    spool, out = env.get(GOLIVE_VAR) or None, env.get(DOWNLOADS_VAR) or None
    return Downloads(golive, Path(spool) if spool else None, Path(out) if out else None, gate=gate)


def downloads_router(downloads: Downloads, authenticator) -> APIRouter:
    # Imported here, not at the top: `product_routes` needs the brain package, and this module is imported by tests and
    # tools that do not have it (the served-host allow-list keeps a delivered agent's imports honest, module review F1).
    from agentogami.hosts.api import bearer
    from agentogami.hosts.product_routes import read_body

    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix='/api/workspaces/{ws_id}/designer/download', tags=['designer'])

    async def guarded(call, *args):
        from agentogami.hosts.committed_build import WorkspaceError   # the recorded adapter re-exports it (05.49 ratchet)
        try:
            return await call(*args)
        except HTTPException:
            raise
        except (GuardViolation, NotFound, WorkspaceError):
            raise HTTPException(404, 'The agent is unavailable.') from None
        except (OSError, ValueError, KeyError, TypeError):
            raise HTTPException(409, 'The download could not be read. Try again.') from None

    async def body(request: Request, ws_id: str, principal: actor) -> BuildBody:
        await guarded(downloads.view, principal, ws_id)   # the same person check, before the body is read
        return await read_body(request, BuildBody)

    @router.get('', response_model=DownloadView)
    async def view(ws_id: str, principal: actor):
        return await guarded(downloads.view, principal, ws_id)

    @router.post('/build', response_model=DownloadView)
    async def start(ws_id: str, principal: actor, value: Annotated[BuildBody, Depends(body)]):
        return await guarded(downloads.start, principal, ws_id, value)

    @router.get('/file')
    async def file(ws_id: str, principal: actor):
        return await guarded(downloads.file, principal, ws_id)

    return router


__all__ = ['DOWNLOADS_VAR', 'BuildBody', 'DownloadView', 'Downloads', 'downloads_for', 'downloads_router']
