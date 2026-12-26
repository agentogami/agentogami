"""Erasing a workspace removes its served agent and its downloads from this server.

Before this, a workspace erasure never reached the Go live side: the served agent kept running with its own database (its
conversations, approvals, `approval_rules`, memory and knowledge), and the deployer's folder, the spool's exports and the built
downloads stayed. Now the retirement's `golive` step writes one erase request (`requests/er-<id>.json`); the deployer takes the
agent down with its volumes and removes its folder, route, state and spool files; the download builder removes the workspace's
downloads and build files; each answers by name, and the app removes the request once every needed answer is there.

Docker is the deployer tests' stand-in: what is asserted is the exact calls (`down -v`, the volume check) and what is left on disk.
Each part is checked against another workspace whose files must stay, and by running it again (replay-safe)."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from test_appliance_builder import CLIENT, SPEC as BUILD_SPEC, WID as BWID, FakeBuild, ask, config_of as builder_config
from test_golive_deployer import WID, WID2, Docker, deployer_of, enqueue, state

from agentogami.contracts import GuardViolation
from agentogami.hosts.appliance_builder import Builder
from agentogami.hosts.golive_erasure import LiveAgentErasure
from agentogami.hosts.golive_spool import (BUILDER_FILE, DEPLOYER_FILE, BuildRequest, EraseAnswer, EraseRequest,
                                         build_request_id, erase_answer_name, erase_request_id, utc_now)


def erase_request(spool, wid=WID):
    rid = erase_request_id(wid)
    request = EraseRequest(request_id=rid, workspace_id=wid, requested_at=utc_now())
    (spool / 'requests' / f'{rid}.json').write_text(json.dumps(request.dump()))
    return rid


def answer(spool, rid, by):
    return EraseAnswer.model_validate_json((spool / 'state' / erase_answer_name(rid, by)).read_text())


def test_the_deployer_takes_the_agent_down_with_its_volumes_and_removes_everything_of_it(tmp_path):
    deployer = deployer_of(tmp_path)
    mine, theirs = enqueue(deployer), enqueue(deployer, wid=WID2, event='e2')
    deployer.tick()
    stop = enqueue(deployer, kind='stop', order=2, event='e3')
    deployer.tick()
    assert state(deployer).status == 'stopped' and (deployer.config.home / WID).is_dir(), "a stop keeps the agent's data"
    spool = deployer.config.spool
    failed = spool / 'requests' / 'done' / f'{mine}.failed'      # why a request did not go through is kept beside it, and goes with it
    failed.write_text('{}')
    rid = erase_request(spool)
    calls = len(deployer.docker.calls)
    assert rid in deployer.tick()
    assert not failed.exists()

    down = [call for call in deployer.docker.calls[calls:] if call[:1] == ['compose']]
    assert down and all(call[1:3] == ['-p', f'aklive-{WID}'] and call[5:] == ['down', '-v', '--remove-orphans'] for call in down)
    assert ['volume', 'ls', '-q', '--filter', f'label=com.docker.compose.project=aklive-{WID}'] in deployer.docker.calls[calls:]
    assert not (deployer.config.home / WID).exists(), "the agent's folder (versions, secrets, env files) is gone"
    assert not (spool / 'state' / f'{WID}.json').exists() and not (spool / 'state' / f'{WID}.route.json').exists()
    for request in (mine, stop):
        assert not any((folder / f'{request}{suffix}').exists() for folder in (spool / 'requests', spool / 'requests' / 'done')
                       for suffix in ('.json', '.zip')), "the exports and requests of the workspace are gone"
    done = answer(spool, rid, 'deployer')
    assert done.workspace_id == WID and done.removed['volumes_checked'] == 1 and done.removed['spool_files'] >= 3
    # Another workspace's agent is untouched.
    assert state(deployer, WID2).status == 'live' and (deployer.config.home / WID2 / 'agent.json').is_file()
    assert (spool / 'requests' / 'done' / f'{theirs}.zip').is_file()
    assert not any(call[1:3] == ['-p', f'aklive-{WID2}'] for call in deployer.docker.calls[calls:])
    # Replay-safe: the answered request is not erased again.
    calls = len(deployer.docker.calls)
    deployer.tick()
    assert deployer.docker.calls[calls:] == [] and answer(spool, rid, 'deployer') == done


def test_a_volume_left_after_down_is_removed_and_one_that_stays_leaves_the_erase_unanswered(tmp_path):
    class Volumes(Docker):
        def __init__(self, left):
            super().__init__()
            self.left = list(left)

        def __call__(self, args, timeout=900):
            if args[:2] == ['volume', 'ls']:
                self.calls.append(list(args))
                return 0, '\n'.join(self.left)
            if args[:2] == ['volume', 'rm']:
                self.calls.append(list(args))
                if 'stuck' not in args:
                    self.left = []
                return 0, ''
            return super().__call__(args, timeout)

    docker = Volumes([f'aklive-{WID}_pgdata'])
    deployer = deployer_of(tmp_path, docker=docker)
    enqueue(deployer)
    deployer.tick()
    docker.left = [f'aklive-{WID}_pgdata']
    rid = erase_request(deployer.config.spool)
    deployer.tick()
    assert ['volume', 'rm', f'aklive-{WID}_pgdata'] in docker.calls and answer(deployer.config.spool, rid, 'deployer')

    stuck = Volumes(['stuck'])
    (tmp_path / 'other').mkdir()
    other = deployer_of(tmp_path / 'other', docker=stuck)
    enqueue(other)
    other.tick()
    stuck.left = ['stuck']
    rid = erase_request(other.config.spool)
    other.tick()
    assert not (other.config.spool / 'state' / erase_answer_name(rid, 'deployer')).exists(), "never answered while data stays"
    assert (other.config.home / WID).is_dir(), "the folder is kept until the volumes are gone, so the next pass can retry"


def test_a_failed_down_leaves_the_erase_for_the_next_pass(tmp_path):
    deployer = deployer_of(tmp_path)
    enqueue(deployer)
    deployer.tick()
    deployer.docker.fail['down'] = 1
    rid = erase_request(deployer.config.spool)
    deployer.tick()
    assert not (deployer.config.spool / 'state' / erase_answer_name(rid, 'deployer')).exists()
    assert (deployer.config.home / WID).is_dir()
    del deployer.docker.fail['down']
    deployer.tick()
    assert answer(deployer.config.spool, rid, 'deployer').workspace_id == WID and not (deployer.config.home / WID).exists()


def test_the_builder_removes_the_workspaces_downloads_and_build_files_only(tmp_path):
    builder = Builder(builder_config(tmp_path), builder=FakeBuild())
    mine = ask(builder, tmp_path)
    builder.tick()
    other = 'ws_' + 'c' * 12
    theirs = build_request_id(other, BUILD_SPEC.spec_hash)
    (builder.requests / f'{theirs}.zip').write_bytes((builder.done / f'{mine}.zip').read_bytes())
    import hashlib
    (builder.requests / f'{theirs}.json').write_text(json.dumps(BuildRequest(
        schema=1, request_id=theirs, client_id=CLIENT, workspace_id=other, spec_ref=BUILD_SPEC, audience='customer',
        export_sha256=hashlib.sha256((builder.requests / f'{theirs}.zip').read_bytes()).hexdigest(),
        requested_at=utc_now()).dump()))
    builder.tick()
    downloads = builder.config.downloads
    assert (downloads / BWID / mine).is_dir() and (downloads / other / theirs).is_dir()

    from agentogami.hosts.golive_spool import read_json
    rid = erase_request(builder.config.spool, BWID)
    builder.tick()
    assert not (downloads / BWID).exists()
    assert not (builder.state_dir / f'{mine}.json').exists() and not (builder.done / f'{mine}.json').exists()
    assert not (builder.done / f'{mine}.zip').exists()
    assert answer(builder.config.spool, rid, 'builder').removed['folders'] == 1
    assert (downloads / other / theirs).is_dir() and read_json(builder.state_dir / f'{theirs}.json')['status'] == 'ready'
    builder.tick()   # replay: nothing more to do, nothing of the other workspace touched
    assert (downloads / other / theirs).is_dir()


def _beat(spool, name, age_s=0):
    (spool / 'state').mkdir(parents=True, exist_ok=True)
    stamp = (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat()
    (spool / 'state' / name).write_text(json.dumps({'schema': 1, 'updated_at': stamp}))


def _answer_for(spool, wid, by, removed=None):
    rid = erase_request_id(wid)
    (spool / 'state' / erase_answer_name(rid, by)).write_text(json.dumps(EraseAnswer(
        request_id=rid, workspace_id=wid, by=by, removed=removed or {'x': 1}, erased_at=utc_now()).dump()))


def test_a_workspace_that_never_went_live_asks_nothing(tmp_path):
    spool = tmp_path / 'spool'
    (spool / 'requests' / 'done').mkdir(parents=True)
    _beat(spool, DEPLOYER_FILE)
    receipt = asyncio.run(LiveAgentErasure(spool).erase(WID))
    assert receipt == {'configured': True, 'asked': False}
    assert not list((spool / 'requests').glob('er-*'))
    assert asyncio.run(LiveAgentErasure(None).erase(WID)) == {'configured': False, 'asked': False}


def test_a_served_workspace_is_erased_once_the_deployer_answers_and_the_request_is_removed(tmp_path):
    spool = tmp_path / 'spool'
    (spool / 'requests' / 'done').mkdir(parents=True)
    _beat(spool, DEPLOYER_FILE)
    (spool / 'state' / f'{WID}.json').write_text('{}')
    (spool / 'state' / f'{WID2}.json').write_text('{}')
    erasure = LiveAgentErasure(spool, wait_s=5.0, poll_s=0.01)

    async def deployer_answers_later():
        while not (spool / 'requests' / f'{erase_request_id(WID)}.json').exists():
            await asyncio.sleep(0.01)
        request = EraseRequest.model_validate_json((spool / 'requests' / f'{erase_request_id(WID)}.json').read_text())
        assert request.workspace_id == WID
        (spool / 'state' / f'{WID}.json').unlink()
        _answer_for(spool, WID, 'deployer', {'volumes_checked': 1})

    async def go():
        return (await asyncio.gather(erasure.erase(WID), deployer_answers_later()))[0]
    receipt = asyncio.run(go())
    assert receipt == {'configured': True, 'asked': True, 'answers': {'deployer': {'volumes_checked': 1}}}
    assert not (spool / 'requests' / f'{erase_request_id(WID)}.json').exists(), "the answered request is removed"
    assert (spool / 'state' / f'{WID2}.json').exists()
    # Replay after the answer: nothing of the workspace is left, nothing is asked again.
    assert asyncio.run(erasure.erase(WID)) == {'configured': True, 'asked': False}


def test_downloads_wait_for_the_builder_and_a_silent_or_stopped_deployer_stays_unfinished(tmp_path):
    spool = tmp_path / 'spool'
    (spool / 'requests' / 'done').mkdir(parents=True)
    _beat(spool, DEPLOYER_FILE)
    _beat(spool, BUILDER_FILE, age_s=3600)
    (spool / 'state' / ('dl-' + '0' * 32 + '.json')).write_text(json.dumps({'workspace_id': WID}))
    erasure = LiveAgentErasure(spool, wait_s=0.05, poll_s=0.01)
    with pytest.raises(GuardViolation, match='download builder is not running'):
        asyncio.run(erasure.erase(WID))
    assert (spool / 'requests' / f'{erase_request_id(WID)}.json').exists(), "the request stays: the next DELETE resumes"
    _beat(spool, BUILDER_FILE)
    with pytest.raises(GuardViolation, match='has not answered'):
        asyncio.run(erasure.erase(WID))
    _answer_for(spool, WID, 'builder', {'folders': 1})
    assert asyncio.run(erasure.erase(WID))['answers'] == {'builder': {'folders': 1}}
