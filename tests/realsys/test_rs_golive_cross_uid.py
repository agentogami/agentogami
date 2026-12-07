"""W5 / Go live with credentials when the app and the deployer are different users, through the spool.

reference's server runs the app's container as uid 10001 and the deployer as the operator (uid 1000). Go live seals a shop key pair and a
kept query's database login to the deployer's key and hands them over in the spool, a file the app writes and the deployer opens. In
run 8 the app wrote it 0600, the deployer (another user) could not open it, and Go live failed for every agent with credentials
("could not be read; press Start"). No in-process test shows that: one user can always read its own 0600 file. So these tests start
each party as its own process under its own uid, gid and groups (`golive_actors.py`), and they meet only in the spool folder.

The tests that start processes as other users need root (the sandbox of the builders is root; a developer laptop is not): they
SKIP BY NAME on any other user, and the same hand-over runs in one process, with the real seal and the real group change, in
the last two tests, which run everywhere; the real-vault test (a Postgres test, which may not skip) runs everywhere too, with a real
deployer process only as root. Docker is not needed: the deployer's Docker and the served agent's API are the stand-ins of
`tests/hosts/test_golive_deployer.py`; the real-Docker Go live is the evidence-folder run and needs the live stack.

| test | live bug class it pins |
|---|---|
| a deployer (uid 1000) and an app (uid 65534, group 1000) hand a sealed request over: 0640 in the group, ciphertext only, a third user refused, the served agent goes live with every value | P111: the deployer could not open the app's sealed file |
| the app of before P111 (0600) against a deployer of another user: refused by name, nothing stored | the plant: proves the real-user check fails when the bug is present |
| an app outside the deployer's group refuses by name and writes no credentials, no zip, no request | P111: no half-written request, an operator action named ("group_add") |
| the persons own values released from the real vault (Postgres) by `GoLive.view` are opened and stored by a deployer that is another user | P111/end to end on the real vault: the release, the seal, the hand-over, the open, the store |
| the hand-over in one process with the real group change, for another user and for the same user | P111 on any machine (no root, no mocks): 0640 in the deployer's group, or 0600 for the same user, and the deployer goes live |
"""
import hashlib
import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from test_api import api_db, no_network  # noqa: F401 (fixtures)
from test_golive_credentials import (DB_LOGIN, QUERY, VALUES, WOO_KEY, WOO_SECRET, _app_run, _click, _destination, _golive, _put,  # noqa: F401
                                     credentialed_zip, deployer_with, kept, platform)
from test_golive_deployer import SPEC, WID, state

import golive_actors
from agentogami.hosts.golive_credentials import needs_of_zip
from agentogami.hosts.golive_seal import open_sealed
from agentogami.hosts.golive_spool import request_id_for

ACTORS = Path(golive_actors.__file__)
DEPLOYER_UID, APP_UID, THIRD_UID = 1000, 65534, 1
IS_ROOT = os.geteuid() == 0


def _user(uid):
    try:
        return pwd.getpwuid(uid)
    except KeyError:
        return None


CAN_START_AS_USERS = IS_ROOT and all(_user(uid) for uid in (DEPLOYER_UID, APP_UID, THIRD_UID))
real_users = pytest.mark.skipif(
    not CAN_START_AS_USERS,
    reason='W5: starting the deployer as uid 1000, the app as uid 65534 and a third user as uid 1 needs root and those three accounts; '
           'the same hand-over runs in one process in the last two tests of this file (run this one as root, e.g. in the builders\' sandbox)')


def deployer_gid():
    return _user(DEPLOYER_UID).pw_gid


@pytest.fixture
def base():
    """A spool's folder every user may enter (0755), owned by the deployer's user, in /tmp (pytest's own folders are 0700)."""
    folder = Path(tempfile.mkdtemp(prefix='w5-golive-'))
    os.chmod(folder, 0o755)
    if IS_ROOT:
        os.chown(folder, DEPLOYER_UID, deployer_gid())
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


def run_as(command, folder, *args, user=None, group=None, extra_groups=()):
    """One actor of the hand-over as its own user: a process with that uid, gid and supplementary groups and nothing of ours but a path."""
    repo = golive_actors.REPO
    env = {'PATH': '/usr/bin:/bin', 'HOME': '/nonexistent', 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONUTF8': '1',
           'PYTHONPATH': os.pathsep.join(str(path) for path in (repo, repo / 'clients' / 'brain' / 'src', repo / 'tests' / 'hosts'))}
    done = subprocess.run([sys.executable, '-B', str(ACTORS), command, str(folder), *map(str, args)], capture_output=True, text=True,
                          timeout=300, cwd='/', env=env, user=user, group=group, extra_groups=list(extra_groups))
    assert done.returncode == 0, f'{command} as {user}: {done.stderr[-3000:]}'
    return json.loads(done.stdout.strip().splitlines()[-1])


def deployer_up(folder):
    gid = deployer_gid()
    up = run_as('deployer-up', folder, user=DEPLOYER_UID, group=gid)
    assert up['uid'] == DEPLOYER_UID and up['beat'] == {'uid': DEPLOYER_UID, 'gid': gid}, 'the heartbeat names the deployer\'s user and group'
    return up


def export_for(folder, **options):
    data = credentialed_zip(queries=[QUERY], **options)
    (folder / 'export.zip').write_bytes(data)
    os.chmod(folder / 'export.zip', 0o644)
    return data


def hand_over(folder, *, groups, plant=False):
    """The app (uid 65534) writes the request; `groups` are its supplementary groups (the container's `group_add`)."""
    return run_as('hand-over', folder, folder / 'export.zip', WID, *(['plant'] if plant else []), user=APP_UID, group=APP_UID,
                  extra_groups=groups)


def spool_bytes(folder):
    return b''.join(path.read_bytes() for path in (folder / 'spool').rglob('*') if path.is_file() and path.name != 'deployer.json')


# --- two real users --------------------------------------------------------------------------------------------------------------

@real_users
def test_p111_a_deployer_of_another_user_opens_what_the_app_sealed_and_the_agent_goes_live_with_every_value(base):
    """The sequence of the server, one process per party: the deployer starts (its key and its heartbeat), the app seals the shop key
    pair and the database login to that key and writes the request, the deployer is told nothing but finds the file. The sealed file is
    the app's (uid 65534) and 0640 in the deployer's group; a third user cannot read it; the plain values are in no file; the deployer
    opens it and the served agent's vault receives all three values, each by kind; the file is retired with its request (C4)."""
    data = export_for(base)
    deployer_up(base)
    handed = hand_over(base, groups=[deployer_gid()])
    rid = handed['rid']
    assert rid == request_id_for(WID, 'ev1') and handed['refused'] is None
    assert handed['uid'] == APP_UID and deployer_gid() in handed['groups'], 'the app carries the deployer\'s group, as `group_add` does'
    sealed = handed['files'][f'{rid}.secrets']
    assert sealed == {'mode': 0o640, 'uid': APP_UID, 'gid': deployer_gid()}, 'the app\'s file, readable by the deployer\'s group only'
    assert {f'{rid}.zip', f'{rid}.json'} <= set(handed['files']), 'the zip and the request follow the sealed file'
    raw = spool_bytes(base)
    assert raw and not any(value.encode() in raw for value in VALUES.values()), 'ciphertext only: no value is in any file of the spool'
    third = run_as('read-as', base, rid, user=THIRD_UID, group=THIRD_UID)
    assert third['read'] is False and third['error'] == 'PermissionError', 'a user outside the group never reads it'
    served = run_as('tick', base, WID, user=DEPLOYER_UID, group=deployer_gid())
    assert served['uid'] == DEPLOYER_UID and served['ran'] == [rid]
    assert served['status'] == 'live', served['reason']
    assert served['stored'] == {'woo-key': 'http', 'woo-secret': 'http', 'shop_db': 'mysql'}
    assert served['values_match'] == {'woo-key': True, 'woo-secret': True, 'shop_db': True}, 'each value reached the served vault intact'
    assert served['sealed_left'] == [], 'the sealed file ends with its request'


@real_users
def test_p111_the_app_of_before_the_fix_writes_a_file_the_deployer_cannot_open_the_plant(base):
    """The plant: the same hand-over with the app writing 0600 as it did before P111. The deployer, another user, cannot read the file
    (the real PermissionError), the request fails by name with "press Start", and nothing is stored: the live failure of run 8, here
    for the price of two processes. It proves the tests above would have failed on the old app."""
    export_for(base)
    deployer_up(base)
    handed = hand_over(base, groups=[deployer_gid()], plant=True)
    rid = handed['rid']
    assert handed['files'][f'{rid}.secrets'] == {'mode': 0o600, 'uid': APP_UID, 'gid': APP_UID}
    deployer_read = run_as('read-as', base, rid, user=DEPLOYER_UID, group=deployer_gid())
    assert deployer_read['read'] is False and deployer_read['error'] == 'PermissionError'
    served = run_as('tick', base, WID, user=DEPLOYER_UID, group=deployer_gid())
    assert served['status'] == 'failed' and 'could not be read' in served['reason'] and 'press Start' in served['reason'], served
    assert served['stored'] == {}, 'nothing reached the served vault'


@real_users
def test_p111_an_app_outside_the_deployers_group_refuses_by_name_and_writes_no_credentials(base):
    """The app's container without `group_add`: it cannot give the file to the deployer's group, and it says so in words the operator
    can act on, instead of leaving a file nobody can read. No sealed file, no zip, no request: a half request is never left behind."""
    export_for(base)
    deployer_up(base)
    handed = hand_over(base, groups=[])
    rid = handed['rid']
    assert deployer_gid() not in handed['groups']
    assert 'group_add' in handed['refused'] and 'press Start' in handed['refused']
    assert not {f'{rid}.secrets', f'{rid}.json', f'{rid}.zip'} & set(handed['files']), sorted(handed['files'])
    assert not list((base / 'spool' / 'requests').glob('.*.tmp')), 'no temporary file is left'
    assert not any(value.encode() in spool_bytes(base) for value in VALUES.values())


# --- the real vault, the real hand-over ------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_p111_the_persons_own_values_released_from_the_real_vault_are_opened_and_stored_by_a_deployer_of_another_user(
        api_db, tmp_path, platform, base):
    """end to end where it can be without Docker: the person's values are put in the real vault (Postgres, the 04.86 credential
    API), `GoLive.view` releases them, seals them and writes the request into a spool whose deployer is another user, and that deployer's
    pass opens the file and stores what the person put, by value. As root the deployer is a real process of uid 1000 (the app here is the
    test's own user, so the group refusal is the earlier test's); as another user it is the deployer of this process with a heartbeat that
    names another user and the group of this process, so the same release and hand-over run, with no skip (a Postgres test never skips
    under `AGENTOGAMI_REQUIRE_POSTGRES=1`)."""
    if CAN_START_AS_USERS:
        deployer_up(base)
        group = deployer_gid()
    else:
        deployer_with(base)
        heartbeat = base / 'spool' / 'state' / 'deployer.json'
        heartbeat.write_text(json.dumps({**json.loads(heartbeat.read_text()), 'uid': os.geteuid() + 1, 'gid': os.getgid()}))
        group = os.getgid()

    async def body(client, service, actor, host):
        query = kept(client=host.settings.client_id, tenant='t1', subject='u1', version='0')
        data = credentialed_zip(queries=[query])
        await _put(client, 'woo-key', WOO_KEY)
        await _put(client, 'woo-secret', WOO_SECRET)
        await _put(client, 'shop_db', DB_LOGIN, kind='mysql', destination=_destination(query))
        golive, products, wid = _golive(base, service, actor, data)
        event = _click(products, actor, wid)['event_id']
        view = await golive.view(actor, wid)
        rid = request_id_for(wid, event)
        sealed = base / 'spool' / 'requests' / f'{rid}.secrets'
        assert sealed.exists(), view
        info = sealed.stat()
        assert (stat.S_IMODE(info.st_mode), info.st_gid) == (0o640, group), 'the heartbeat of the deployer decided it'
        assert hashlib.sha256(data).hexdigest() == json.loads((base / 'spool' / 'requests' / f'{rid}.json').read_text())['export_sha256']
        return wid, rid
    wid, rid = _app_run(api_db, tmp_path, platform, body)
    if CAN_START_AS_USERS:
        served = run_as('tick', base, wid, user=DEPLOYER_UID, group=deployer_gid())
    else:
        served = golive_actors.tick_result(base, wid)
    assert served['ran'] == [rid] and served['status'] == 'live', served
    assert served['values_match'] == {'woo-key': True, 'woo-secret': True, 'shop_db': True}
    assert served['sealed_left'] == []


# --- the same hand-over in one process, anywhere ---------------------------------------------------------------------------------

def beat_of(root):
    return json.loads((root / 'state' / 'deployer.json').read_text())


def hand_over_in_process(tmp_path, *, deployer_is_another_user, monkeypatch):
    """The real seal, the real `GoLive._write` and the real deployer pass in one process. For 'another user' the heartbeat names a user
    that is not ours and the group of the process (a group every user holds), so the real `fchown` is permitted without root."""
    deployer = deployer_with(tmp_path)
    root = tmp_path / 'spool'
    if deployer_is_another_user:
        beat = beat_of(root)
        (root / 'state' / 'deployer.json').write_text(json.dumps({**beat, 'uid': os.geteuid() + 1, 'gid': os.getgid()}))
    changed = []
    real = os.fchown
    monkeypatch.setattr(os, 'fchown', lambda fd, uid, gid: (changed.append((uid, gid)), real(fd, uid, gid))[1])
    data = credentialed_zip(queries=[QUERY])
    rid = golive_actors.write_request(root, data, WID)
    return deployer, rid, root / 'requests', changed, data


def test_p111_the_hand_over_in_one_process_gives_the_file_to_the_deployers_group_for_another_user_and_the_deployer_serves(
        tmp_path, monkeypatch):
    deployer, rid, requests, changed, data = hand_over_in_process(tmp_path, deployer_is_another_user=True, monkeypatch=monkeypatch)
    sealed = requests / f'{rid}.secrets'
    assert changed == [(-1, os.getgid())], 'the real group change, to the group the heartbeat names'
    assert stat.S_IMODE(sealed.stat().st_mode) == 0o640 and sealed.stat().st_gid == os.getgid()
    assert open_sealed(sealed.read_bytes(), deployer._credential_key, request_id=rid, workspace_id=WID,
                       export_sha256=hashlib.sha256(data).hexdigest(), expected={n.ref: n.kind for n in needs_of_zip(data)}) == VALUES
    assert not any(value.encode() in b''.join(p.read_bytes() for p in requests.rglob('*') if p.is_file()) for value in VALUES.values())
    assert deployer.tick() == [rid]
    live = state(deployer)
    assert live.status == 'live', live.reason
    assert {ref: row['value'] for ref, row in deployer.http.rows.items()} == VALUES
    assert not list(requests.rglob('*.secrets')), 'retired with its request'


def test_p111_the_hand_over_in_one_process_for_the_same_user_stays_0600_and_the_deployer_serves(tmp_path, monkeypatch):
    deployer, rid, requests, changed, data = hand_over_in_process(tmp_path, deployer_is_another_user=False, monkeypatch=monkeypatch)
    sealed = requests / f'{rid}.secrets'
    assert changed == [], 'no group change for the same user'
    assert stat.S_IMODE(sealed.stat().st_mode) == 0o600
    assert deployer.tick() == [rid]
    assert state(deployer).status == 'live'
    assert {ref: row['value'] for ref, row in deployer.http.rows.items()} == VALUES
