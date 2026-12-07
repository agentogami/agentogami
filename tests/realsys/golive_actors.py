"""The processes of a Go live hand-off, started by `test_rs_golive_cross_uid.py` as the users the live servers run as (a script, not a
test module: pytest does not collect it).

reference run 8 (P111) found that the app and the deployer are different users on the real server (the app's container is uid 10001, the
deployer is the operator, uid 1000), and that the app's 0600 sealed file could not be opened by the deployer. No in-process test can
show it: a user reads its own 0600 file. So each actor here is its own process under its own uid, gid and supplementary groups, and
they meet only in the spool folder, as on the server.

    deployer-up BASE            the deployer's start: its folders, its key, its heartbeat (uid and gid), and the operator's one setup
                                step (the app may write `requests/`)
    hand-over BASE ZIP WID [plant]  the app's `GoLive._write` of a sealed request; `plant` makes it write 0600 as the app did before P111
    read-as BASE RID            what this user can read of the sealed file (opens it, as another user would)
    tick BASE WID               the deployer's pass over the queue, with Docker and the served agent's API as stand-ins

Every answer is one JSON line on stdout. A value never leaves a process: the actors print whether a stored value equals the expected
one, never the value.
"""
import hashlib
import json
import os
import stat
import sys
import types
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def bootstrap():
    """Make the helper modules of the Go live tests importable in this process (a started actor; pytest has its own paths)."""
    for path in (REPO, REPO / 'clients' / 'brain' / 'src', REPO / 'tests' / 'hosts'):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    # The helpers sit in a module that also imports the Postgres fixtures; an actor touches no database, so they are not loaded.
    sys.modules.setdefault('test_api', types.SimpleNamespace(api_db=None, no_network=None))


def answer(**fields):
    print(json.dumps(fields), flush=True)


def describe(path: Path) -> dict:
    info = path.stat()
    return {'mode': stat.S_IMODE(info.st_mode), 'uid': info.st_uid, 'gid': info.st_gid}


def deployer_up(base: Path):
    from test_golive_credentials import deployer_with
    deployer = deployer_with(base)
    os.chmod(deployer.requests, 0o777)         # the operator's setup: the app's container writes its requests here
    beat = json.loads((deployer.config.spool / 'state' / 'deployer.json').read_text())
    answer(uid=os.getuid(), gid=os.getgid(), beat={key: beat[key] for key in ('uid', 'gid')},
           requests=describe(deployer.requests), home=describe(deployer.config.home))


def write_request(root: Path, data: bytes, wid: str, *, plant: bool = False) -> str:
    """What the app does at Go live after the click, from the sealing to the spool: seal each value the export needs to the deployer's
    published key, then `GoLive._write` (the sealed file, the zip, and the request last). `plant` is the app of before P111."""
    from test_golive_credentials import VALUES
    from test_golive_deployer import SPEC
    from agentogami.hosts.golive import GoLive
    from agentogami.hosts.golive_credentials import needs_of_zip
    from agentogami.hosts.golive_seal import Sealer, deployer_key
    from agentogami.hosts.golive_spool import ServeRequest, request_id_for
    golive = GoLive.__new__(GoLive)
    golive.root = root
    if plant:
        golive._secrets_access = lambda: (0o600, None)     # 0600 whatever the deployer's user: what the app wrote before P111
    rid = request_id_for(wid, 'ev1')
    sha = hashlib.sha256(data).hexdigest()
    sealer = Sealer(deployer_key(root / 'state'), request_id=rid, workspace_id=wid, export_sha256=sha)
    for need in needs_of_zip(data):
        sealer.add(need.ref, need.kind, VALUES[need.ref])
    request = ServeRequest(request_id=rid, kind='serve', reason='go_live', workspace_id=wid, spec_ref=SPEC, order=1,
                           audience='customer', export_sha256=sha, requested_at='2026-10-18T10:00:01+00:00')
    golive._write(rid, request, data, None, sealer.dump())
    return rid


def hand_over(base: Path, export: str, wid: str, mode: str = ''):
    root = base / 'spool'
    rid = write_request(root, Path(export).read_bytes(), wid, plant=mode == 'plant')
    requests = root / 'requests'
    refused = requests / f'refused-{rid}.json'
    answer(uid=os.getuid(), gid=os.getgid(), groups=sorted(os.getgroups()), rid=rid,
           files={path.name: describe(path) for path in sorted(requests.iterdir()) if path.is_file()},
           refused=json.loads(refused.read_text())['reason'] if refused.exists() else None)


def read_as(base: Path, rid: str):
    path = base / 'spool' / 'requests' / f'{rid}.secrets'
    try:
        size = len(path.read_bytes())
    except OSError as error:
        answer(uid=os.getuid(), gid=os.getgid(), groups=sorted(os.getgroups()), read=False, error=type(error).__name__)
    else:
        answer(uid=os.getuid(), gid=os.getgid(), groups=sorted(os.getgroups()), read=True, size=size)


def tick_result(base: Path, wid: str) -> dict:
    """The deployer's pass over the queue (Docker and the served agent's API are the stand-ins), and what came of it."""
    from test_golive_credentials import VALUES, deployer_with
    from test_golive_deployer import state
    deployer = deployer_with(base)
    ran = deployer.tick()
    served = state(deployer, wid)
    rows = deployer.http.rows
    return dict(uid=os.getuid(), ran=ran, status=served.status, reason=served.reason, stored={ref: row['kind'] for ref, row in rows.items()},
                values_match={ref: row['value'] == VALUES[ref] for ref, row in rows.items()},
                sealed_left=sorted(path.name for path in (base / 'spool' / 'requests').rglob('*.secrets')))


def tick(base: Path, wid: str):
    answer(**tick_result(base, wid))


if __name__ == '__main__':
    bootstrap()
    command, base, *rest = sys.argv[1:]
    {'deployer-up': deployer_up, 'hand-over': hand_over, 'read-as': read_as, 'tick': tick}[command](Path(base), *rest)
