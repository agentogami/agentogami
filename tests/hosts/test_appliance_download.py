""""Run it yourself": the platform app's side (`hosts/appliance_download.py`; Docker feature step 7).

The app writes one request into the Go live spool and reads the builder's state; it never builds, and the file it
streams is checked against what the builder read back. The cases here are the refusals: another workspace's state, a
state that names a path outside the operator's folder, a file whose size is not the one that was read back, a second
click while a build runs, and a server that has no builder at all.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from starlette.exceptions import HTTPException

from agentogami.contracts import SpecRef
from agentogami.hosts.client_export import ExportRefused
from agentogami.hosts.appliance_download import DOWNLOADS_VAR, BuildBody, Downloads, downloads_for
from agentogami.hosts.golive_spool import (BUILDER_FILE, BuildRequest, BuildState, Archive, atomic_write,
                                         build_request_id, utc_now)
from tests.hosts.test_golive import Exporter, golive_of, owned, run  # noqa: F401  (owned is a fixture)
from tests.hosts.test_golive_deployer import SPEC, SPEC2, export_zip

DATA = export_zip()
OTHER = SpecRef(client_id=SPEC.client_id, name=SPEC.name, spec_hash='c' * 64, version='d' * 64)


def downloads_of(tmp_path, products, alice, *, ref=SPEC, spool=True, out=True, exporter=None) -> Downloads:
    golive = golive_of(tmp_path, products, alice, ref=ref, exporter=exporter)
    return Downloads(golive, tmp_path / 'spool' if spool else None, tmp_path / 'downloads' if out else None)


def beating(downloads: Downloads) -> None:
    """The builder's heartbeat: without it the app says the server cannot build."""
    state = downloads.root / 'state'
    state.mkdir(parents=True, exist_ok=True)
    atomic_write(state / BUILDER_FILE, json.dumps({'schema': 1, 'pid': 1, 'updated_at': utc_now()}))


def ready(downloads: Downloads, alice, wid: str, *, ref=SPEC, size: int = 2048,
          client_id: str | None = None, folder: Path | None = None) -> BuildState:
    """A build the builder finished: its folder, its archive and its state."""
    rid = build_request_id(wid, ref.spec_hash)
    where = folder or (downloads.downloads / wid / rid)
    where.mkdir(parents=True, exist_ok=True)
    archive = where / 'agentogami-bakery-aaaaaaaaaaaa.tar.gz'
    archive.write_bytes(b'x' * size)
    state = BuildState(schema=1, request_id=rid, workspace_id=wid, client_id=client_id or alice.client_id,
                       status='ready', spec_ref=ref, image='agentogami-bakery:aaaa', folder=str(where),
                       archive=Archive(name=archive.name, bytes=size, sha256='f' * 64),
                       receipt={'schema': 1}, built_at=utc_now(), updated_at=utc_now())
    (downloads.root / 'state').mkdir(parents=True, exist_ok=True)
    atomic_write(downloads.root / 'state' / f'{rid}.json', json.dumps(state.dump()))
    return state


def test_without_a_builder_the_app_says_so_and_offers_nothing(tmp_path, owned) -> None:
    products, _store, wid, alice = owned
    off = downloads_of(tmp_path, products, alice, spool=False, out=False)
    view = run(off.view(alice, wid))
    assert view.configured is False and view.status == 'off' and view.can_build is False

    stopped = downloads_of(tmp_path, products, alice)        # a spool, but no heartbeat
    view = run(stopped.view(alice, wid))
    assert view.configured is True and view.builder_running is False and view.can_build is False
    with pytest.raises(HTTPException) as refused:
        run(off.start(alice, wid, BuildBody()))
    assert refused.value.status_code == 409


def test_a_click_writes_one_request_with_the_export_and_a_second_click_adds_nothing(tmp_path, owned) -> None:
    products, _store, wid, alice = owned
    exporter = Exporter()
    downloads = downloads_of(tmp_path, products, alice, exporter=exporter)
    beating(downloads)

    view = run(downloads.start(alice, wid, BuildBody()))
    rid = build_request_id(wid, SPEC.spec_hash)
    requests = downloads.root / 'requests'
    written = BuildRequest.model_validate(json.loads((requests / f'{rid}.json').read_text(encoding='utf-8')))
    assert written.workspace_id == wid and written.client_id == alice.client_id
    assert written.spec_ref == SPEC and written.audience == 'customer'
    assert written.export_sha256 == hashlib.sha256(DATA).hexdigest()
    assert (requests / f'{rid}.zip').read_bytes() == DATA
    assert view.status == 'building' and view.can_build is False
    # Nothing in the request names an image, a path or a command: it is ids and the version.
    assert set(written.dump()) == {'schema', 'request_id', 'client_id', 'workspace_id', 'spec_ref', 'audience',
                                   'export_sha256', 'requested_at'}

    again = run(downloads.start(alice, wid, BuildBody()))     # the id is the version's: the same build, not a second
    assert again.status == 'building' and len(exporter.calls) == 1
    assert sorted(path.name for path in requests.glob(f'{rid}.*')) == [f'{rid}.json', f'{rid}.zip']


def test_d661_the_download_follows_the_export_gate_and_a_refused_build_writes_nothing(tmp_path, owned) -> None:
    """The download is an export too. With the designer's gate (`DesignerFlow.export_gate`, tested on its records in
    test_export_quality_gate), a refused build is refused with the gate's words before anything is packaged or filed; a build
    the gate lets through is packaged with the gate's quality block."""
    products, _store, wid, alice = owned
    exporter = Exporter()
    downloads = downloads_of(tmp_path, products, alice, exporter=exporter)
    beating(downloads)

    async def refused(actor, wid_):
        raise HTTPException(409, 'This version cannot be exported yet: Not ready: not tested yet.')
    downloads.gate = refused
    with pytest.raises(HTTPException) as caught:
        run(downloads.start(alice, wid, BuildBody()))
    assert caught.value.status_code == 409 and 'not tested yet' in caught.value.detail
    assert exporter.calls == [] and not (downloads.root / 'requests').exists()

    seen = []

    async def export(principal_, wid_, **kwargs):
        seen.append(kwargs)
        return DATA
    exporter.export = export

    async def passed(actor, wid_):
        return SPEC, {'eligible': True, 'accepted_risks': []}
    downloads.gate = passed
    run(downloads.start(alice, wid, BuildBody()))
    assert [call['quality'] for call in seen] == [{'eligible': True, 'accepted_risks': []}]


def test_a_build_that_lands_between_the_read_and_the_export_is_not_filed_under_the_click(tmp_path, owned) -> None:
    """B3-08, the download's own copy of the window: the click read the committed build (SPEC) and then the person's build card
    committed another. The export is asked for SPEC, as the real one refuses ('retry') to package another build, so no request
    is written under SPEC with the other build's archive."""
    products, _store, wid, alice = owned

    class Landing(Exporter):
        async def export(self, principal_, wid_, *, expected=None, **options):
            downloads.golive.committed = [SPEC2, 'customer']                   # the build lands after the click's read
            if expected is not None and expected != SPEC2:
                raise ExportRefused('workspace build changed before export; retry')      # what ClientExport._capture does
            return await super().export(principal_, wid_, expected=expected, **options)

    downloads = downloads_of(tmp_path, products, alice, exporter=Landing())
    beating(downloads)
    with pytest.raises(HTTPException) as refused:
        run(downloads.start(alice, wid, BuildBody()))
    assert refused.value.status_code == 409 and 'changed while it was being packaged' in refused.value.detail
    assert list((downloads.root / 'requests').glob('*')) == [], 'DEFECT: another build was filed under the clicked version'


def test_a_ready_build_is_offered_and_its_file_is_streamed(tmp_path, owned) -> None:
    products, _store, wid, alice = owned
    downloads = downloads_of(tmp_path, products, alice)
    beating(downloads)
    state = ready(downloads, alice, wid)

    view = run(downloads.view(alice, wid))
    assert view.status == 'ready' and view.current is True and view.name == state.archive.name
    assert view.bytes == 2048 and view.sha256 == 'f' * 64 and view.built_at
    assert view.can_build is False                  # it is built; there is nothing to ask for

    answer = run(downloads.file(alice, wid))
    assert Path(answer.path) == Path(state.folder) / state.archive.name
    assert answer.headers['content-disposition'].endswith(f'filename="{state.archive.name}"')
    assert answer.media_type == 'application/gzip' and answer.headers['cache-control'] == 'no-store'


def test_a_state_of_another_workspace_or_client_is_not_this_persons_to_read(tmp_path, owned) -> None:
    products, _store, wid, alice = owned
    downloads = downloads_of(tmp_path, products, alice)
    beating(downloads)
    ready(downloads, alice, wid, client_id='another-client')

    assert run(downloads.view(alice, wid)).status == 'none'
    with pytest.raises(HTTPException) as refused:
        run(downloads.file(alice, wid))
    assert refused.value.status_code == 404


def test_a_file_outside_the_operators_folder_is_never_streamed(tmp_path, owned) -> None:
    products, _store, wid, alice = owned
    downloads = downloads_of(tmp_path, products, alice)
    beating(downloads)
    outside = tmp_path / 'elsewhere'
    ready(downloads, alice, wid, folder=outside)

    # The state says ready, but a file the app may not serve is no file: the panel offers to build it again.
    view = run(downloads.view(alice, wid))
    assert view.status == 'none' and view.can_build is True
    with pytest.raises(HTTPException) as refused:
        run(downloads.file(alice, wid))
    assert refused.value.status_code == 409


def test_a_file_that_is_not_the_one_that_was_read_back_is_refused(tmp_path, owned) -> None:
    products, _store, wid, alice = owned
    downloads = downloads_of(tmp_path, products, alice)
    beating(downloads)
    state = ready(downloads, alice, wid)
    archive = Path(state.folder) / state.archive.name

    archive.write_bytes(b'y' * 4096)                            # not the size the builder read back
    with pytest.raises(HTTPException) as changed:
        run(downloads.file(alice, wid))
    assert changed.value.status_code == 409

    # A link whose own length is the size the state names: only a regular-file check refuses this one. (A link's stat
    # size is the length of the path it holds, so the state is written for exactly that.)
    linked_state = ready(downloads, alice, wid, ref=OTHER, size=len(str(tmp_path / 'secret.tar.gz')))
    link = Path(linked_state.folder) / linked_state.archive.name
    link.unlink()
    (tmp_path / 'secret.tar.gz').write_bytes(b'a provider key')
    link.symlink_to(tmp_path / 'secret.tar.gz')
    assert link.lstat().st_size == linked_state.archive.bytes
    downloads.golive.committed = [OTHER, 'customer']      # that version is the one the panel is about
    with pytest.raises(HTTPException) as linked_refused:
        run(downloads.file(alice, wid))
    assert linked_refused.value.status_code == 409


def test_a_build_whose_file_was_pruned_can_be_asked_for_again(tmp_path, owned) -> None:
    """The builder keeps the newest builds and removes the state of one it removed; the request it answered stays in
    `done/`. The person must be able to ask for that version again, not wait for ever on an answered request."""
    products, _store, wid, alice = owned
    downloads = downloads_of(tmp_path, products, alice)
    beating(downloads)
    run(downloads.start(alice, wid, BuildBody()))
    rid = build_request_id(wid, SPEC.spec_hash)
    requests = downloads.root / 'requests'
    (requests / 'done').mkdir(parents=True, exist_ok=True)
    for name in (f'{rid}.json', f'{rid}.zip'):              # the builder answers and retires the request
        (requests / name).rename(requests / 'done' / name)

    view = run(downloads.view(alice, wid))
    assert view.status == 'none' and view.can_build is True
    again = run(downloads.start(alice, wid, BuildBody()))
    assert again.status == 'building' and (requests / f'{rid}.json').exists()


def test_a_built_file_that_is_gone_can_be_asked_for_again(tmp_path, owned) -> None:
    """A state that says ready while its file is not there would otherwise offer only a Download that answers "build it
    again" — with no way to."""
    products, _store, wid, alice = owned
    downloads = downloads_of(tmp_path, products, alice)
    beating(downloads)
    state = ready(downloads, alice, wid)
    (Path(state.folder) / state.archive.name).unlink()

    view = run(downloads.view(alice, wid))
    assert view.status == 'none' and view.can_build is True and 'no longer on this server' in view.reason
    asked = run(downloads.start(alice, wid, BuildBody()))
    assert asked.status == 'building'
    assert (downloads.root / 'requests' / f'{build_request_id(wid, SPEC.spec_hash)}.json').exists()


def test_a_build_that_failed_can_be_asked_for_again_and_says_why(tmp_path, owned) -> None:
    products, _store, wid, alice = owned
    downloads = downloads_of(tmp_path, products, alice)
    beating(downloads)
    rid = build_request_id(wid, SPEC.spec_hash)
    failed = BuildState(schema=1, request_id=rid, workspace_id=wid, client_id=alice.client_id, status='failed',
                        reason='the image was built but did not pass the smoke', spec_ref=SPEC, updated_at=utc_now())
    (downloads.root / 'state').mkdir(parents=True, exist_ok=True)
    atomic_write(downloads.root / 'state' / f'{rid}.json', json.dumps(failed.dump()))

    view = run(downloads.view(alice, wid))
    assert view.status == 'failed' and 'did not pass the smoke' in view.reason and view.can_build is True
    with pytest.raises(HTTPException) as gone:
        run(downloads.file(alice, wid))
    assert gone.value.status_code == 404


def test_an_older_version_that_was_built_is_shown_as_not_the_current_one(tmp_path, owned) -> None:
    products, _store, wid, alice = owned
    downloads = downloads_of(tmp_path, products, alice, ref=OTHER)   # the committed build moved on
    beating(downloads)
    ready(downloads, alice, wid, ref=SPEC)                                 # the build that exists is the older version

    view = run(downloads.view(alice, wid))
    assert view.status == 'none' and view.version == OTHER.spec_hash and view.can_build is True


def test_the_app_and_the_builder_meet_over_one_spool(tmp_path, owned) -> None:
    """The seam itself: the app's request is what the builder reads, the builder's state is what the app shows, and the
    archive the builder wrote is the file the app streams. The build is stood in for (`appliance_build.build` has its
    own tests, and the real images are built in `deploy/appliance/check.sh`); everything else here is the product."""
    from agentogami.hosts.appliance_builder import Builder, BuilderConfig
    from tests.hosts.test_appliance_builder import FakeBuild

    products, _store, wid, alice = owned
    downloads = downloads_of(tmp_path, products, alice)
    builder = Builder(BuilderConfig(spool=tmp_path / 'spool', home=tmp_path / 'home', source=tmp_path / 'tree',
                                    ui_dist=tmp_path / 'ui', downloads=tmp_path / 'downloads'), builder=FakeBuild())
    builder.heartbeat()

    asked = run(downloads.start(alice, wid, BuildBody()))
    assert asked.status == 'building' and asked.builder_running is True
    assert builder.tick() == 1

    view = run(downloads.view(alice, wid))
    assert view.status == 'ready' and view.current is True and view.bytes == 1024
    answer = run(downloads.file(alice, wid))
    assert Path(answer.path).read_bytes() == b'x' * 1024
    assert Path(answer.path).parent == tmp_path / 'downloads' / wid / build_request_id(wid, SPEC.spec_hash)


def test_try_again_after_a_failed_build_is_built_and_downloaded(tmp_path, owned) -> None:
    """The same seam after a failure: the panel offers Try again, the click writes a request, the builder builds it,
    and the file is there. The build id is the version's, so this is the one path that could have thrown it away."""
    from agentogami.hosts.appliance_builder import Builder, BuilderConfig
    from tests.hosts.test_appliance_builder import FakeBuild

    products, _store, wid, alice = owned
    downloads = downloads_of(tmp_path, products, alice)
    made = FakeBuild(fail='the image was built but did not pass the smoke: run ended failed')
    builder = Builder(BuilderConfig(spool=tmp_path / 'spool', home=tmp_path / 'home', source=tmp_path / 'tree',
                                    ui_dist=tmp_path / 'ui', downloads=tmp_path / 'downloads'), builder=made)
    builder.heartbeat()

    run(downloads.start(alice, wid, BuildBody()))
    builder.tick()
    failed = run(downloads.view(alice, wid))
    assert failed.status == 'failed' and failed.can_build is True and 'did not pass the smoke' in failed.reason

    made.fail = None
    again = run(downloads.start(alice, wid, BuildBody()))
    assert again.status == 'building'
    assert builder.tick() == 1 and len(made.calls) == 2

    ready_now = run(downloads.view(alice, wid))
    assert ready_now.status == 'ready' and ready_now.bytes == 1024
    assert Path(run(downloads.file(alice, wid)).path).read_bytes() == b'x' * 1024


def test_only_the_workspaces_own_human_owner_may_ask_look_or_download(tmp_path, owned) -> None:
    """The three routes stand on Go live's rule: a brain run, an API key or another person is refused before anything
    is read or written."""
    products, _store, wid, alice = owned
    downloads = downloads_of(tmp_path, products, alice)
    beating(downloads)
    ready(downloads, alice, wid)
    refused = HTTPException(403, 'Going live requires the current human workspace owner.')

    async def never(_actor, _wid):
        raise refused

    downloads.golive.human = never
    for call in (downloads.view(alice, wid), downloads.start(alice, wid, BuildBody()), downloads.file(alice, wid)):
        with pytest.raises(HTTPException) as stopped:
            run(call)
        assert stopped.value.status_code == 403
    assert not list((downloads.root / 'requests').glob('dl-*.json'))


def test_the_variables_name_the_spool_and_the_downloads_folder(tmp_path, owned) -> None:
    products, _store, _wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    off = downloads_for(golive, environ={})
    assert off.configured is False
    on = downloads_for(golive, environ={'AGENTOGAMI_GOLIVE_DIR': str(tmp_path / 's'), DOWNLOADS_VAR: str(tmp_path / 'd')})
    assert on.configured is True and on.downloads == tmp_path / 'd'


def test_every_route_answers_a_foreign_workspace_with_the_same_404_as_an_unknown_one(tmp_path, owned) -> None:
    """Over HTTP, not only at the object (the workspace tenancy sweep's rule, found by the feature's full-suite run):
    a workspace that is not the caller's and an id that is nobody's are the same 404, and nothing else is said."""
    import httpx
    from fastapi import FastAPI

    from agentogami.hosts.appliance_download import downloads_router

    products, _store, wid, alice = owned
    downloads = downloads_of(tmp_path, products, alice)
    beating(downloads)
    ready(downloads, alice, wid)

    class OneUser:
        """The authenticator as the routes use it: this bearer is always Alice, so the workspace is what differs."""

        def authenticate(self, _request, allow_query_token: bool = False):
            return alice

        async def current(self, *_args):
            from types import SimpleNamespace

            return SimpleNamespace(principal=alice)

    web = FastAPI()
    web.include_router(downloads_router(downloads, OneUser()))
    downloads.golive.authority = OneUser()

    async def answers():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url='http://agentogami.test') as http:
            out = {}
            for method, path in (('GET', ''), ('GET', '/file'), ('POST', '/build')):
                for label, ws in (('foreign', 'ws_someone_else'), ('unknown', 'ws_nobody')):
                    answer = await http.request(method, f'/api/workspaces/{ws}/designer/download{path}', json={})
                    out[f'{method}{path} {label}'] = answer.status_code
            return out

    out = run(answers())
    assert set(out.values()) == {404}, out


def test_no_router_module_stringifies_the_annotation_of_a_local_dependency_alias() -> None:
    """The ratchet for what the sweep found: `from __future__ import annotations` turns every annotation into a
    string, and FastAPI resolves a string against the module's globals — so a `Depends` alias built inside a router
    factory is not found, the principal becomes a query parameter, and the route answers 422 to everyone instead of
    authenticating. `hosts/api.py`'s own docstring says why it has no such import; `hosts/golive.py`, which these
    routes sit beside, has none either. Either the module keeps real annotations or its alias is a global."""
    import re
    from pathlib import Path as PathType

    hosts = PathType(__file__).resolve().parents[2] / 'agentogami'
    trap = []
    for source in sorted(hosts.rglob('*.py')):
        text = source.read_text(encoding='utf-8')
        stringified = re.search(r'^from __future__ import annotations$', text, re.M)   # the statement, not prose
        if stringified and re.search(r'^ +[A-Za-z_]\w* = Annotated\[', text, re.M):
            trap.append(str(source.relative_to(hosts)))
    assert trap == [], f'a local Annotated alias under stringified annotations: {trap}'
