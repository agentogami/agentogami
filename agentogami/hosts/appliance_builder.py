"""The download builder: "Run it yourself" in Studio, on the server's side (Docker feature step 7).

    python -m agentogami.hosts.appliance_builder --config builder.yaml [--once]

It runs beside the Go live deployer (`golive_deployer.py`) as the operator's user, in the Docker group, OUTSIDE the
platform app, which never gets the Docker socket. It reads the same spool and answers one kind of request:

| Folder | Written by | Holds |
|---|---|---|
| `requests/dl-<32 hex>.json` + `.zip` | the app | a `BuildRequest` (ids and the version) and the 05.44 export of that exact build |
| `state/dl-<32 hex>.json` | the builder | a `BuildState`: `building`, then `ready` (with the archive the app streams) or `failed` |
| `state/builder.json` | the builder | its heartbeat, so the app can say whether the server can build at all |
| `<downloads>/<workspace>/<request>/` | the builder | the folder a client gets: the archive, SHA256SUMS, compose.yaml, RUNBOOK.md, receipt.json |

It is a second process, not a third job of the deployer, because one build takes minutes of Docker work: a serve, a stop
and a conversation read must not wait behind it, and a builder that is stopped or has no Docker leaves Go live untouched.

**What it refuses.** A request whose file is not a `BuildRequest`, whose export is missing or whose sha256 is not the one
the request names, is `failed` by name and never built: the app and the builder are two users, and the zip is the app's
to write. Nothing in a request names an image, a tag, a path or a command — the builder's own config names them.

**What it keeps.** The newest `keep` builds of each workspace; an older folder is removed whole once a newer build is
ready, so the disk holds what the owner might still download and nothing else.

The archive and its folder are written in the builder's primary group (as the deployer writes a conversation result,
05.58), so the app's container streams the file as a member of that group without ever holding the Docker socket.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import pwd
import shutil
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Callable, Sequence

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from agentogami.hosts.appliance_build import BuildError, build
from agentogami.hosts.sandbox_service import PINNED_IMAGE
from agentogami.hosts.golive_spool import (BUILDER_FILE, DONE, MAX_BUILD_REQUEST_BYTES, REQUESTS, STATE, Archive,
                                         BuildRequest, BuildState, EraseAnswer, EraseRequest, atomic_write, erase_answer_name,
                                         files_of, read_json, utc_now)

POLL_S = 5.0
BEAT_S = 30.0
MAX_BUILDS_PER_PASS = 2
DONE_TTL_S = 7 * 24 * 3600   # an answered request and its export stay a week, for an operator looking back
ARCHIVE_MODE = 0o640      # the app's container reads it as a member of this group, as it reads a conversation result
FOLDER_MODE = 0o750


class BuilderConfig(BaseModel):
    """The operator's file. Every path is the operator's: the builder invents none."""
    model_config = ConfigDict(extra='forbid', frozen=True)

    spool: Path
    home: Path
    source: Path                                  # the agentogami tree this release builds from (the Docker build context)
    ui_dist: Path                                 # the built UI the image serves
    downloads: Path                               # where a client's folder is written
    product: Annotated[str, StringConstraints(strict=True, pattern=r'^[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}$')] = 'agentogami'
    keep: Annotated[int, Field(strict=True, ge=1, le=20)] = 2
    # S2 / the code sandbox's sidecar image, pinned by digest, for an agent that runs code (its companion container);
    # without it such an agent's build is refused by name. Never part of a request: the operator's alone.
    sandbox_image: Annotated[str, StringConstraints(strict=True, pattern=PINNED_IMAGE)] | None = None


def load_config(path: Path) -> BuilderConfig:
    raw = yaml.safe_load(Path(path).read_text(encoding='utf-8'))
    if not isinstance(raw, dict):
        raise ValueError('the builder config must be a mapping')
    return BuilderConfig.model_validate(raw)


def _primary_gid() -> int:
    """The builder user's primary group, as the deployer reads it (`golive_deployer._primary_gid`): the group the
    operator puts in the app's `group_add`, not whatever group this process happens to run under."""
    return pwd.getpwuid(os.getuid()).pw_gid


class Builder:
    """One pass answers the waiting build requests; `run` keeps passing until it is stopped."""

    def __init__(self, config: BuilderConfig, *, builder: Callable[..., Any] = build,
                 log: Callable[[str], None] | None = None, clock: Callable[[], str] = utc_now) -> None:
        self.config = config
        self.build = builder
        self.clock = clock
        self.log = log or (lambda line: print(line, file=sys.stderr, flush=True))
        self.requests = config.spool / REQUESTS
        self.done = self.requests / DONE
        self.state_dir = config.spool / STATE
        for folder in (self.requests, self.done, self.state_dir):
            folder.mkdir(parents=True, exist_ok=True)
        config.home.mkdir(parents=True, exist_ok=True)
        os.chmod(config.home, 0o700)
        config.downloads.mkdir(parents=True, exist_ok=True)
        self._group = _primary_gid()
        self._lock = None
        self._stopping = threading.Event()   # set when `run` ends: the heartbeat thread stops with it

    # -- the loop --

    def lock(self) -> None:
        """One builder per home: a second one exits instead of racing the first for the same request."""
        handle = open(self.config.home / '.builder.lock', 'w')
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise SystemExit('another download builder is running on this home') from None
        self._lock = handle

    def heartbeat(self) -> None:
        atomic_write(self.state_dir / BUILDER_FILE, json.dumps({
            'schema': 1, 'pid': os.getpid(), 'uid': os.getuid(), 'gid': self._group,
            'product': self.config.product, 'updated_at': self.clock()}))

    def _beat_forever(self) -> None:
        while not self._stopping.wait(BEAT_S):   # a build of minutes must not look like a dead builder (the app's 120 s)
            try:
                self.heartbeat()
            except OSError:
                pass

    def run(self, *, once: bool = False) -> None:
        self.lock()
        threading.Thread(target=self._beat_forever, name='appliance-builder-heartbeat', daemon=True).start()
        try:
            self._loop(once=once)
        finally:
            self._stopping.set()

    def _loop(self, *, once: bool) -> None:
        while True:
            self.heartbeat()
            try:
                self.tick()
            except Exception as error:   # one bad request never stops the builder; only the kind of failure is logged
                self.log(f'appliance builder: a build failed unexpectedly: {type(error).__name__}')
            if once:
                return
            time.sleep(POLL_S)

    def tick(self) -> int:
        """Build what is waiting (at most `MAX_BUILDS_PER_PASS`). Returns how many requests were answered."""
        self._sweep_done()
        self.erase_pending()     # An erased workspace's downloads go before anything is built
        answered = 0
        for path in sorted(self.requests.glob('dl-*.json'))[:MAX_BUILDS_PER_PASS]:
            if self._answer(path):
                answered += 1
            try:
                self.heartbeat()     # a spool this builder cannot write to is not a reason to stop answering
            except OSError:
                pass
        return answered

    # -- a workspace erased on the platform --

    def erase_pending(self) -> list[str]:
        """Answer each erase request this builder has not answered: the workspace's download folder and every build file of
        it (requests, answered requests with their exports, states) go. The request is the app's file and stays where it is."""
        handled = []
        for path in sorted(self.requests.glob('er-*.json')):
            try:
                request = EraseRequest.model_validate(read_json(path, limit=MAX_BUILD_REQUEST_BYTES) or {})
                if request.request_id != path.stem:
                    raise ValueError('request id differs from its file name')
            except (ValidationError, ValueError):
                continue
            answer = self.state_dir / erase_answer_name(request.request_id, 'builder')
            if answer.exists():
                continue
            wid, removed = request.workspace_id, {'folders': 0, 'spool_files': 0}
            root = self.config.downloads / wid
            if root.is_symlink():
                root.unlink()
            elif root.exists():
                shutil.rmtree(root)
                removed['folders'] = 1
            for place in (self.requests, self.done, self.state_dir):
                for found in files_of(place, 'dl-', wid):
                    for file in (found.with_suffix('.zip'), found):
                        if file.exists():
                            file.unlink()
                            removed['spool_files'] += 1
            atomic_write(answer, json.dumps(EraseAnswer(request_id=request.request_id, workspace_id=wid, by='builder',
                                                        removed=removed, erased_at=self.clock()).dump()))
            self.log(f'appliance builder: {wid} erased')
            handled.append(request.request_id)
        return handled

    # -- one request --

    def _answer(self, path: Path) -> bool:
        """One request, answered once. Anything unexpected is still that one request failing: a request is never left
        for the next pass to build again, and a person waiting is never left without an answer."""
        rid = path.stem
        try:
            return self._build_one(path, rid)
        except Exception as problem:   # the build's own refusals are handled inside; this is everything else
            self.log(f'appliance builder: {rid} failed unexpectedly: {type(problem).__name__}')
            try:
                request = BuildRequest.model_validate(read_json(path, limit=MAX_BUILD_REQUEST_BYTES) or {})
                return self._fail(request, f'the build failed unexpectedly ({type(problem).__name__})')
            except Exception:
                # Even the answer could not be written (a full or read-only spool). The request still goes: a build
                # repeated every pass is worse than a person who has to ask again.
                self.log(f'appliance builder: {rid} could not be answered either')
                self._retire(path)
                return False

    def _build_one(self, path: Path, rid: str) -> bool:
        raw = read_json(path, limit=MAX_BUILD_REQUEST_BYTES)
        if raw is None:
            return self._give_up(path, rid, 'the request could not be read')
        try:
            request = BuildRequest.model_validate(raw)
        except ValidationError:
            return self._give_up(path, rid, 'the request is not a build request')
        if request.request_id != rid:
            return self._give_up(path, rid, 'the request names another id')
        if self._answered(request):
            self._retire(path)            # answered on an earlier pass: the state stays, the request goes
            return False
        export = path.with_suffix('.zip')
        if not export.is_file():
            return self._fail(request, 'the export was not written beside the request')
        if hashlib.sha256(export.read_bytes()).hexdigest() != request.export_sha256:
            return self._fail(request, 'the export is not the one the request names')

        self._write(BuildState(schema=1, request_id=rid, workspace_id=request.workspace_id, client_id=request.client_id,
                               status='building', step='building the image', spec_ref=request.spec_ref,
                               updated_at=self.clock()))
        folder = self.config.downloads / request.workspace_id / rid
        shutil.rmtree(folder, ignore_errors=True)
        try:
            made = self.build(export, folder, source=self.config.source, ui_dist=self.config.ui_dist,
                              product=self.config.product, keep_image=False, work=self.config.home,
                              **({} if self.config.sandbox_image is None else {'sandbox_image': self.config.sandbox_image}))
        except BuildError as refused:
            shutil.rmtree(folder, ignore_errors=True)
            return self._fail(request, refused.message)
        except Exception:              # `_answer` turns anything else into this one build's refusal
            shutil.rmtree(folder, ignore_errors=True)
            raise
        self._share(folder)
        self._write(BuildState(
            schema=1, request_id=rid, workspace_id=request.workspace_id, client_id=request.client_id, status='ready',
            spec_ref=request.spec_ref, image=made.tag, folder=str(folder),
            archive=Archive(name=made.archive.name, bytes=made.archive_bytes, sha256=made.archive_sha256),
            receipt=made.receipt, built_at=self.clock(), updated_at=self.clock()))
        self._retire(path)
        self._prune(request.workspace_id, keep_id=rid)
        self.log(f'appliance builder: {rid} ready ({made.archive.name}, {made.archive_bytes} bytes)')
        return True

    def _answered(self, request: BuildRequest) -> bool:
        """Whether this very request was already answered. A `ready` build is never built again (its file is there to
        download). A `failed` one is: the id is the version's, so a person pressing "Try again" writes a request asked
        after that failure — only a request asked before it is thrown away. The two times are the ones we write
        (`requested_at`, `updated_at`), not the file system's, which rounds on some mounts."""
        state = read_json(self.state_dir / f'{request.request_id}.json') or {}
        if state.get('status') == 'ready':
            return True
        if state.get('status') != 'failed':
            return False
        try:
            asked = datetime.fromisoformat(request.requested_at)
            answered = datetime.fromisoformat(str(state.get('updated_at')))
        except (TypeError, ValueError):
            return False    # a time we cannot read is not a reason to throw a person's request away
        return asked < answered

    def _share(self, folder: Path) -> None:
        """The folder and its files in the builder's primary group, so the app streams the archive without the socket.
        The workspace's own folder above it too: the app has to walk through it."""
        for path in [self.config.downloads, folder.parent, folder, *folder.rglob('*')]:
            try:
                os.chown(path, -1, self._group)
                os.chmod(path, FOLDER_MODE if path.is_dir() else ARCHIVE_MODE)
            except OSError:
                pass   # a server where the app runs as the same user needs none of this

    def _write(self, state: BuildState) -> None:
        atomic_write(self.state_dir / f'{state.request_id}.json', json.dumps(state.dump()), mode=0o644)

    def _fail(self, request: BuildRequest, reason: str) -> bool:
        self._write(BuildState(schema=1, request_id=request.request_id, workspace_id=request.workspace_id,
                               client_id=request.client_id, status='failed', reason=reason[:400],
                               spec_ref=request.spec_ref, updated_at=self.clock()))
        self._retire(self.requests / f'{request.request_id}.json')
        self.log(f'appliance builder: {request.request_id} failed: {reason[:200]}')
        return True

    def _give_up(self, path: Path, rid: str, reason: str) -> bool:
        """A file this builder cannot read as a request: it is moved aside and named in the log, and no state is
        written, because a state's ids would have to be invented. The person's next click writes a new request, which a
        builder of the app's own release reads (the app counts only a queued request as asked)."""
        self.log(f'appliance builder: {rid} ignored: {reason}')
        self._retire(path)
        return False

    def _sweep_done(self) -> None:
        """An answered request and its export are kept for a while (an operator looking at what was asked), then go: a
        25 MiB export per build would otherwise fill the spool for ever. Only this builder's own files."""
        old = time.time() - DONE_TTL_S
        for path in self.done.glob('dl-*'):
            try:
                if path.is_file() and path.stat().st_mtime < old:
                    path.unlink()
            except OSError:
                pass

    def _retire(self, path: Path) -> None:
        for file in (path, path.with_suffix('.zip')):
            try:
                if file.exists():
                    os.replace(file, self.done / file.name)
            except OSError:
                pass

    def _prune(self, workspace_id: str, *, keep_id: str) -> None:
        """Keep the newest `keep` folders of this workspace (the one just built among them) and remove the rest."""
        root = self.config.downloads / workspace_id
        if not root.is_dir():
            return
        folders = sorted((folder for folder in root.iterdir() if folder.is_dir()),
                         key=lambda folder: folder.stat().st_mtime, reverse=True)
        for folder in folders[self.config.keep:]:
            if folder.name == keep_id:
                continue
            shutil.rmtree(folder, ignore_errors=True)
            state = self.state_dir / f'{folder.name}.json'
            kept = read_json(state)
            if kept and kept.get('status') == 'ready':
                try:
                    state.unlink()     # the app then says the version must be built again, instead of a missing file
                except OSError:
                    pass


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='python -m agentogami.hosts.appliance_builder',
                                     description='Build the download a person asked for in Studio.')
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--once', action='store_true', help='answer what is waiting once and exit')
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except (OSError, ValueError, ValidationError) as error:
        print(f'appliance builder: the config is refused: {type(error).__name__}', file=sys.stderr)
        return 2
    Builder(config).run(once=args.once)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
