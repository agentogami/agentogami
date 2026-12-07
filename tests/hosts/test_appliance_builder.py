"""The download builder (`hosts/appliance_builder.py`; Docker feature step 7): the server's side of
"Run it yourself". The app writes a request and the export beside it; the builder builds the image and writes the
folder a client gets, or says in one line why it did not.

Each refusal of the step's "proves" column is a case here: an export that is not the one the request names is never
built, a file that is not a request of ours is never acted on, a request answered once is never built twice, and an
older build is removed only after a newer one is ready.
"""

from __future__ import annotations

import json
import os
import threading
import time
import zipfile
from pathlib import Path

import pytest
import yaml

from agentogami.contracts import SpecRef
from agentogami.hosts.appliance_build import Agent, BuildError, Built
from agentogami.hosts.appliance_builder import Builder, BuilderConfig, load_config
from agentogami.hosts.golive_spool import BUILDER_FILE, BuildRequest, BuildState, alive, build_request_id, utc_now

WID = 'ws_0f797a5c46a6'
CLIENT = 'client-1'
SPEC = SpecRef(client_id=CLIENT, name=WID, spec_hash='a' * 64, version='b' * 64)
OTHER = SpecRef(client_id=CLIENT, name=WID, spec_hash='c' * 64, version='d' * 64)


def export(path: Path, text: str = 'name: bakery\nversion: b\n') -> bytes:
    with zipfile.ZipFile(path, 'w') as bundle:
        bundle.writestr('agent.yaml', text)
    return path.read_bytes()


def config_of(tmp_path: Path, **extra) -> BuilderConfig:
    return BuilderConfig(spool=tmp_path / 'spool', home=tmp_path / 'home', source=tmp_path / 'tree',
                         ui_dist=tmp_path / 'ui', downloads=tmp_path / 'downloads', **extra)


class FakeBuild:
    """The build seam (`appliance_build.build`): it writes a folder like the real one and records how it was called."""

    def __init__(self, *, fail: str | None = None, size: int = 1024) -> None:
        self.calls: list[dict] = []
        self.fail = fail
        self.size = size

    def __call__(self, agent, out, *, source, ui_dist, product, keep_image=True, work=None, **rest):
        self.calls.append({'agent': Path(agent), 'out': Path(out), 'source': Path(source), 'ui_dist': Path(ui_dist),
                           'product': product, 'keep_image': keep_image, 'work': work, **rest})
        if self.fail:
            raise BuildError(self.fail)
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        archive = out / 'agentogami-bakery-aaaaaaaaaaaa.tar.gz'
        archive.write_bytes(b'x' * self.size)
        (out / 'SHA256SUMS').write_text('sum  ' + archive.name, encoding='utf-8')
        (out / 'RUNBOOK.md').write_text('# run it', encoding='utf-8')
        receipt = {'schema': 1, 'status': 'smoke_passed', 'image': {'digest': 'sha256:' + 'e' * 64}}
        (out / 'receipt.json').write_text(json.dumps(receipt), encoding='utf-8')
        facts = Agent(folder=out, name='bakery', display='Bakery', spec_hash='a' * 64, version='b' * 64,
                      audience='customer', export_sha256=None)
        return Built(out=out, tag='agentogami-bakery:aaaaaaaaaaaa', digest='sha256:' + 'e' * 64, archive=archive,
                     archive_bytes=self.size, archive_sha256='f' * 64, agent=facts, smoke='run completed',
                     receipt=receipt)


def ask(builder: Builder, tmp_path: Path, *, ref: SpecRef = SPEC, rid: str | None = None,
        data: bytes | None = None, sha: str | None = None) -> str:
    """Write a request and its export, as the app does."""
    import hashlib

    rid = rid or build_request_id(WID, ref.spec_hash)
    zipped = data if data is not None else export(tmp_path / f'{rid}-source.zip')
    (builder.requests / f'{rid}.zip').write_bytes(zipped)
    request = BuildRequest(schema=1, request_id=rid, client_id=CLIENT, workspace_id=WID, spec_ref=ref,
                           audience='customer', export_sha256=sha or hashlib.sha256(zipped).hexdigest(),
                           requested_at=utc_now())
    (builder.requests / f'{rid}.json').write_text(json.dumps(request.dump()), encoding='utf-8')
    return rid


def state_of(builder: Builder, rid: str) -> BuildState:
    return BuildState.model_validate(json.loads((builder.state_dir / f'{rid}.json').read_text(encoding='utf-8')))


def test_a_build_writes_the_clients_folder_and_a_state_made_of_what_came_back(tmp_path) -> None:
    made = FakeBuild()
    builder = Builder(config_of(tmp_path), builder=made)
    rid = ask(builder, tmp_path)

    assert builder.tick() == 1
    call = made.calls[0]
    assert call['agent'] == builder.done / f'{rid}.zip' or call['agent'] == builder.requests / f'{rid}.zip'
    assert call['source'] == tmp_path / 'tree' and call['ui_dist'] == tmp_path / 'ui'
    assert call['keep_image'] is False and call['product'] == 'agentogami'

    state = state_of(builder, rid)
    assert state.status == 'ready' and state.workspace_id == WID and state.client_id == CLIENT
    assert state.archive.name == 'agentogami-bakery-aaaaaaaaaaaa.tar.gz' and state.archive.bytes == 1024
    assert state.image == 'agentogami-bakery:aaaaaaaaaaaa' and state.receipt['status'] == 'smoke_passed'
    assert state.folder == str(tmp_path / 'downloads' / WID / rid)
    assert (Path(state.folder) / state.archive.name).exists()
    # The request is retired, so the next pass builds nothing again.
    assert not (builder.requests / f'{rid}.json').exists() and (builder.done / f'{rid}.json').exists()
    assert builder.tick() == 0 and len(made.calls) == 1


def test_an_export_that_is_not_the_one_the_request_names_is_never_built(tmp_path) -> None:
    made = FakeBuild()
    builder = Builder(config_of(tmp_path), builder=made)
    rid = ask(builder, tmp_path, sha='0' * 64)

    assert builder.tick() == 1
    assert made.calls == []
    state = state_of(builder, rid)
    assert state.status == 'failed' and state.reason == 'the export is not the one the request names'
    assert not (tmp_path / 'downloads' / WID / rid).exists()


def test_a_request_without_its_export_is_refused_by_name(tmp_path) -> None:
    made = FakeBuild()
    builder = Builder(config_of(tmp_path), builder=made)
    rid = ask(builder, tmp_path)
    (builder.requests / f'{rid}.zip').unlink()

    assert builder.tick() == 1
    assert made.calls == []
    assert state_of(builder, rid).reason == 'the export was not written beside the request'


def test_a_file_that_is_not_a_request_of_ours_is_moved_aside_and_never_built(tmp_path) -> None:
    made = FakeBuild()
    builder = Builder(config_of(tmp_path), builder=made)
    (builder.requests / ('dl-' + '0' * 32 + '.json')).write_text('{"not": "a request"}', encoding='utf-8')
    (builder.requests / ('dl-' + '1' * 32 + '.json')).write_text('not json at all', encoding='utf-8')

    assert builder.tick() == 0
    assert made.calls == []
    assert len(list(builder.done.glob('dl-*.json'))) == 2
    # No state is invented from a file that did not parse; the person's next click is a new request (the test above).
    assert list(builder.state_dir.glob('dl-*.json')) == []


def test_a_build_that_is_refused_says_so_in_one_line_and_leaves_no_folder(tmp_path) -> None:
    made = FakeBuild(fail='the image was built but did not pass the smoke: run ended failed')
    builder = Builder(config_of(tmp_path), builder=made)
    rid = ask(builder, tmp_path)

    assert builder.tick() == 1
    state = state_of(builder, rid)
    assert state.status == 'failed' and 'did not pass the smoke' in state.reason
    assert not (tmp_path / 'downloads' / WID / rid).exists()


def test_while_it_builds_the_state_says_so(tmp_path) -> None:
    seen: list[str] = []

    class Slow(FakeBuild):
        def __call__(self, agent, out, **rest):
            seen.append(state_of(builder, rid).status)
            return super().__call__(agent, out, **rest)

    builder = Builder(config_of(tmp_path), builder=Slow())
    rid = ask(builder, tmp_path)
    builder.tick()
    assert seen == ['building']
    assert state_of(builder, rid).status == 'ready'


def test_only_the_newest_builds_are_kept_and_a_removed_one_is_no_longer_offered(tmp_path) -> None:
    made = FakeBuild()
    builder = Builder(config_of(tmp_path, keep=1), builder=made)
    first = ask(builder, tmp_path)
    builder.tick()
    older = Path(state_of(builder, first).folder)
    assert older.exists()
    os.utime(older, (1, 1))                     # the older build, by its folder's time

    second = ask(builder, tmp_path, ref=OTHER)
    builder.tick()
    assert state_of(builder, second).status == 'ready'
    assert not older.exists()                                   # the disk keeps what the owner might still download
    assert not (builder.state_dir / f'{first}.json').exists()    # and the app offers the version that is gone no more


def test_a_build_that_fails_in_an_unexpected_way_is_still_one_failed_build(tmp_path) -> None:
    """Anything that is not a refusal — a library's error, a bad value — must not make the builder build the same
    request again every pass, with the person waiting for ever."""
    class Breaks(FakeBuild):
        def __call__(self, agent, out, **rest):
            super().__call__(agent, out, **rest)
            raise RuntimeError('something nobody expected')

    made = Breaks()
    builder = Builder(config_of(tmp_path), builder=made)
    rid = ask(builder, tmp_path)

    assert builder.tick() == 1
    assert state_of(builder, rid).status == 'failed'
    assert 'unexpectedly (RuntimeError)' in state_of(builder, rid).reason
    assert builder.tick() == 0 and len(made.calls) == 1     # not built again on the next pass
    assert not (tmp_path / 'downloads' / WID / rid).exists()


def test_a_request_this_builder_cannot_read_is_moved_aside_and_the_next_one_is_built(tmp_path) -> None:
    """An app that writes a request this builder does not understand (a newer schema) is logged and set aside, with no
    state invented from it. Nobody waits for ever: the app counts only a queued request as asked, so the person's next
    click is a fresh request, which a builder of the app's own release builds."""
    made = FakeBuild()
    builder = Builder(config_of(tmp_path), builder=made)
    rid = build_request_id(WID, SPEC.spec_hash)
    (builder.requests / f'{rid}.json').write_text(json.dumps({'schema': 2, 'request_id': rid}), encoding='utf-8')

    assert builder.tick() == 0
    assert not (builder.state_dir / f'{rid}.json').exists()      # its ids would have to be invented
    assert (builder.done / f'{rid}.json').exists() and not (builder.requests / f'{rid}.json').exists()

    ask(builder, tmp_path)                                       # the person clicks again, this time understood
    assert builder.tick() == 1
    assert state_of(builder, rid).status == 'ready' and len(made.calls) == 1


def test_try_again_after_a_failed_build_really_builds(tmp_path) -> None:
    """The id is the version's, so a failed build leaves a state for that version. A person pressing Try again writes a
    newer request, and that one must be built — not thrown away as "already answered"."""
    made = FakeBuild(fail='the image was built but did not pass the smoke: run ended failed')
    builder = Builder(config_of(tmp_path), builder=made)
    rid = ask(builder, tmp_path)
    assert builder.tick() == 1 and state_of(builder, rid).status == 'failed'

    made.fail = None                                   # whatever it was is fixed; the person asks again
    ask(builder, tmp_path)
    assert builder.tick() == 1
    assert state_of(builder, rid).status == 'ready' and len(made.calls) == 2
    assert (Path(state_of(builder, rid).folder) / state_of(builder, rid).archive.name).exists()


def test_a_request_no_newer_than_the_failure_it_belongs_to_is_not_built_again(tmp_path) -> None:
    """The other side of that rule: the request the builder has already failed is retired, never rebuilt in a loop."""
    made = FakeBuild(fail='no')
    builder = Builder(config_of(tmp_path), builder=made)
    rid = ask(builder, tmp_path)
    assert builder.tick() == 1 and len(made.calls) == 1
    # The request that failed, put back as it was (a retire that could not finish, say): it was asked before that
    # failure, so it is not built again, whatever the file system says about its time.
    (builder.requests / f'{rid}.json').write_text((builder.done / f'{rid}.json').read_text(encoding='utf-8'), encoding='utf-8')
    old = state_of(builder, rid)
    os.utime(builder.requests / f'{rid}.json', (time.time() + 60, time.time() + 60))
    assert builder.tick() == 0 and len(made.calls) == 1
    assert state_of(builder, rid).updated_at == old.updated_at


def test_a_failure_after_the_build_is_still_one_failed_build(tmp_path) -> None:
    """Not only the build call: anything up to the state being written must end as this build's refusal, or the request
    would be built again every pass."""
    class Empty(FakeBuild):
        def __call__(self, agent, out, **rest):
            made = super().__call__(agent, out, **rest)
            return made.__class__(**{**made.__dict__, 'archive_bytes': 0})   # a value the state refuses

    made = Empty()
    builder = Builder(config_of(tmp_path), builder=made)
    rid = ask(builder, tmp_path)
    assert builder.tick() == 1
    assert state_of(builder, rid).status == 'failed' and 'unexpectedly' in state_of(builder, rid).reason
    assert builder.tick() == 0 and len(made.calls) == 1


def test_a_request_whose_answer_cannot_be_written_is_still_let_go(tmp_path) -> None:
    """A spool that is full or read-only: the build cannot be answered either, and a request left queued would be
    built again every pass. The request goes; the person asks again."""
    builder = Builder(config_of(tmp_path), builder=FakeBuild())
    rid = ask(builder, tmp_path)
    builder.state_dir.chmod(0o500)
    try:
        assert builder.tick() == 0
    finally:
        builder.state_dir.chmod(0o700)
    assert not (builder.requests / f'{rid}.json').exists()
    assert list(builder.state_dir.glob('dl-*.json')) == []
    assert builder.tick() == 0     # and nothing is built again on the next pass


def test_the_builder_leaves_the_deployers_requests_alone(tmp_path) -> None:
    """One spool, two daemons: a serve, a stop and a conversation read are the deployer's, and this builder never
    touches them."""
    made = FakeBuild()
    builder = Builder(config_of(tmp_path), builder=made)
    serve = builder.requests / ('gl-' + 'a' * 32 + '.json')
    read = builder.requests / ('cv-' + 'b' * 32 + '.json')
    for path in (serve, read):
        path.write_text('{"schema": 1}', encoding='utf-8')
    ask(builder, tmp_path)

    assert builder.tick() == 1
    assert serve.exists() and read.exists()
    assert list(builder.done.glob('gl-*')) == [] and list(builder.done.glob('cv-*')) == []
    assert made.calls and made.calls[0]['agent'].name.startswith('dl-')


def test_an_answered_request_and_its_export_do_not_stay_for_ever(tmp_path) -> None:
    builder = Builder(config_of(tmp_path), builder=FakeBuild())
    rid = ask(builder, tmp_path)
    builder.tick()
    kept = sorted(path.name for path in builder.done.glob('dl-*'))
    assert kept == [f'{rid}.json', f'{rid}.zip']           # an operator can still see what was asked

    old = time.time() - (8 * 24 * 3600)
    for path in builder.done.glob('dl-*'):
        os.utime(path, (old, old))
    builder.tick()
    assert list(builder.done.glob('dl-*')) == []           # a week later the export is nobody's


def test_the_heartbeat_says_the_server_can_build_and_keeps_beating_through_a_build(tmp_path) -> None:
    builder = Builder(config_of(tmp_path), builder=FakeBuild())
    assert alive(builder.state_dir, BUILDER_FILE) is False
    builder.heartbeat()
    assert alive(builder.state_dir, BUILDER_FILE) is True
    beat = json.loads((builder.state_dir / BUILDER_FILE).read_text(encoding='utf-8'))
    assert beat['pid'] == os.getpid() and beat['product'] == 'agentogami'

    # A build is minutes and the app calls a heartbeat older than two minutes dead, so `run` beats on a thread of its
    # own while it works. Driven through `run` itself, so the wiring is what is proved.
    import agentogami.hosts.appliance_builder as module

    slow = Builder(config_of(tmp_path / 'second'), builder=FakeBuild())
    before = json.loads((slow.state_dir / BUILDER_FILE).read_text(encoding='utf-8')) if (slow.state_dir / BUILDER_FILE).exists() else None
    assert before is None
    beats: list[str] = []

    def one_long_pass() -> int:
        slow.state_dir.mkdir(parents=True, exist_ok=True)
        for _ in range(100):
            beat = slow.state_dir / BUILDER_FILE
            if beat.exists():
                stamp = json.loads(beat.read_text(encoding='utf-8'))['updated_at']
                if stamp not in beats:
                    beats.append(stamp)      # a NEW beat: the one `run` writes before a pass does not count twice
                if len(beats) >= 2:
                    return 0
            time.sleep(0.02)
        return 0

    slow.tick = one_long_pass                              # type: ignore[method-assign]
    was, module.BEAT_S = module.BEAT_S, 0.01
    try:
        slow.run(once=True)
    finally:
        module.BEAT_S = was
    assert len(beats) >= 2, 'the builder beats while a pass is running'


def test_two_builders_on_one_home_are_refused(tmp_path) -> None:
    first = Builder(config_of(tmp_path), builder=FakeBuild())
    first.lock()
    with pytest.raises(SystemExit):
        Builder(config_of(tmp_path), builder=FakeBuild()).lock()


def test_the_config_names_every_path_and_refuses_a_stranger(tmp_path) -> None:
    file = tmp_path / 'builder.yaml'
    file.write_text(yaml.safe_dump({'spool': str(tmp_path / 's'), 'home': str(tmp_path / 'h'),
                                    'source': str(tmp_path / 'tree'), 'ui_dist': str(tmp_path / 'ui'),
                                    'downloads': str(tmp_path / 'd'), 'product': 'Acme', 'keep': 3}), encoding='utf-8')
    config = load_config(file)
    assert config.product == 'Acme' and config.keep == 3
    file.write_text(yaml.safe_dump({'spool': str(tmp_path / 's'), 'home': str(tmp_path / 'h'),
                                    'source': str(tmp_path / 'tree'), 'ui_dist': str(tmp_path / 'ui'),
                                    'downloads': str(tmp_path / 'd'), 'image': 'something:latest'}), encoding='utf-8')
    with pytest.raises(Exception):
        load_config(file)
