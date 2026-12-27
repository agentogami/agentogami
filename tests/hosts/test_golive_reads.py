"""05.58 / T05.58b: a live agent's conversations are read through the Go live spool (`Deployer.serve_reads`,
`golive_reads.LiveReader`, the contracts in `golive_spool.py`).

Deployer side
- `test_a_read_gets_exactly_one_result_and_the_token_goes_only_in_the_header`
- `test_a_result_is_deleted_when_the_app_has_read_it_and_stale_files_are_swept`
- `test_a_result_over_the_bound_is_refused_not_cut`
- `test_a_read_of_a_workspace_that_is_not_live_or_of_another_client_is_refused`
- `test_a_bad_read_is_refused_and_cannot_reach_another_route`
- `test_the_served_agents_other_answers_are_named_not_passed_on`
- `test_http_refuses_an_answer_over_its_bound`
App side (`LiveReader`)
- `test_the_reader_says_what_happened_and_always_cleans_up`
- `test_a_read_request_holds_ids_and_filters_only`
"""
from __future__ import annotations

import asyncio
import http.server
import json
import os
import pathlib
import pwd
import socket
import threading
import time
import urllib.request
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from agentogami.contracts import SpecRef
from agentogami.hosts import golive_deployer
from agentogami.hosts.golive_deployer import Deployer, READ_TIMEOUT_S
from agentogami.hosts.golive_reads import READ_WAIT_S, LiveReader
from agentogami.hosts.golive_spool import (ACK, MAX_RESULT_BYTES, RESULT_TTL_S, ReadQuery, ReadRequest, ReadResult, ServeState,
                                         atomic_write, read_request_id, utc_now)
from tests.hosts.test_golive_deployer import WID, WID2, Docker, config_of, routes_file_of

CLIENT = 'client-1'
TOKEN = 'akt-live-0123456789abcdef0123456789abcdef0123456789abcdef'
CUSTOMER = 'WHERE-IS-MY-ORDER-7731'          # a customer's words: in a result, in no log
HANDLE = 'cv_' + 'a' * 32
PAGE = {'items': [{'session_id': HANDLE, 'preview': CUSTOMER}], 'next_cursor': None}


class Served:
    """The served agent's API, as the deployer's `http` seam: answers by URL and keeps what it was asked."""

    def __init__(self):
        self.calls, self.reply = [], lambda url: (200, PAGE)

    def __call__(self, method, url, headers=None, body=None, timeout=10):
        self.calls.append((method, url, dict(headers or {}), timeout))
        return self.reply(url)


def deployer_for(tmp_path, served=None, lines=None):
    served = served or Served()
    lines = lines if lines is not None else []
    deployer = Deployer(config_of(tmp_path), docker=Docker(), port_free=lambda port: True, http=served, log=lines.append,
                        routes_file=routes_file_of(tmp_path))
    return deployer, served, lines


def go_live(deployer, wid=WID, *, client=CLIENT, status='live', kind='serve', port=18470, token=TOKEN, serving=None):
    folder = deployer.config.home / wid
    (folder / 'secrets').mkdir(parents=True, exist_ok=True)
    (folder / 'secrets' / 'staff_token').write_text(token)
    deployer._save_agent(wid, {'port': port})
    state = ServeState(workspace_id=wid, request_id='gl-' + '0' * 32, kind=kind, status=status, updated_at=utc_now(), serving=serving,
                       spec_ref=SpecRef(client_id=client, name=wid, version='v1', spec_hash='1' * 64))
    atomic_write(deployer.state_dir / f'{wid}.json', json.dumps(state.dump()))


def ask(deployer, *, wid=WID, client=CLIENT, op='list', session=None, **query):
    request = ReadRequest(request_id=read_request_id(), client_id=client, workspace_id=wid, op=op, session_id=session,
                          query=ReadQuery.model_validate(query), requested_at=utc_now())
    atomic_write(deployer.requests / f'{request.request_id}.json', json.dumps(request.dump()))
    return request.request_id


def result_of(deployer, rid):
    return ReadResult.model_validate(json.loads((deployer.state_dir / f'{rid}.json').read_text()))


def test_a_read_gets_exactly_one_result_and_the_token_goes_only_in_the_header(tmp_path):
    deployer, served, lines = deployer_for(tmp_path)
    go_live(deployer)
    rid = ask(deployer, feedback='down', **{'from': '2026-10-20'}, q='order 100%', limit=5)
    assert deployer.serve_reads() == 1
    path = deployer.state_dir / f'{rid}.json'
    found = result_of(deployer, rid)
    assert (found.outcome, found.http_status, found.body, found.reason) == ('ok', 200, PAGE, None)
    assert path.stat().st_mode & 0o777 == 0o640, 'a result holds customer words: the deployer writes it, its group reads it, nobody else'
    assert path.stat().st_gid == pwd.getpwuid(os.getuid()).pw_gid, "in the deployer user's primary group, whatever group the process runs in"
    assert not (deployer.requests / f'{rid}.json').exists(), 'the request is retired with its answer'
    assert deployer.serve_reads() == 0 and len(served.calls) == 1, 'one request, one call, one result'
    assert sorted(p.name for p in deployer.state_dir.glob('cv-*')) == [f'{rid}.json']
    [(method, url, headers, timeout)] = served.calls
    assert method == 'GET' and timeout == READ_TIMEOUT_S and headers == {'Authorization': 'Bearer ' + TOKEN}
    assert READ_TIMEOUT_S < READ_WAIT_S, 'a served call ends before the app stops waiting: an answer after it has no reader'
    assert url == 'http://127.0.0.1:18470/api/conversations?feedback=down&from=2026-10-20&q=order+100%25&limit=5'
    assert TOKEN not in path.read_text() and not any(TOKEN in line for line in lines), 'the token is in no result and no log'
    assert not any(CUSTOMER in line for line in lines), 'no conversation text in any log'
    # the detail route: the handle is the one path segment (nothing else can be, ReadRequest holds only `cv_` and 32 hex digits)
    detail = ask(deployer, op='detail', session=HANDLE)
    assert deployer.serve_reads() == 1 and result_of(deployer, detail).outcome == 'ok'
    assert served.calls[-1][1] == 'http://127.0.0.1:18470/api/conversations/' + HANDLE


def test_a_result_is_deleted_when_the_app_has_read_it_and_stale_files_are_swept(tmp_path):
    deployer, served, lines = deployer_for(tmp_path)
    go_live(deployer)
    read, kept = ask(deployer), ask(deployer)
    assert deployer.serve_reads() == 2
    atomic_write(deployer.requests / f'{read}{ACK}', b'')          # the app has read the first result
    deployer.serve_reads()
    assert not (deployer.state_dir / f'{read}.json').exists() and not (deployer.requests / f'{read}{ACK}').exists(), \
        'deleted as soon as it is read, and the ack with it'
    assert (deployer.state_dir / f'{kept}.json').exists(), 'a result nobody has read yet waits for its reader'
    # the sweep: anything older than the TTL goes, whatever it is, and what is fresh stays
    old = time.time() - RESULT_TTL_S - 5
    stale_result = deployer.state_dir / f'cv-{"1" * 32}.json'
    stale_request = deployer.requests / f'{ask(deployer)}.json'         # a valid read nobody has waited for in a minute
    stale_ack = deployer.requests / f'cv-{"3" * 32}{ACK}'
    fresh_ack = deployer.requests / f'cv-{"4" * 32}{ACK}'
    for path in (stale_result, stale_ack, fresh_ack):
        path.write_text(CUSTOMER)
    for path in (stale_result, stale_request, stale_ack, (deployer.state_dir / f'{kept}.json')):
        os.utime(path, (old, old))
    calls = len(served.calls)
    deployer.serve_reads()
    assert not any(p.exists() for p in (stale_result, stale_request, stale_ack, deployer.state_dir / f'{kept}.json'))
    assert len(served.calls) == calls, 'a stale request is dropped, never answered'
    assert not fresh_ack.exists(), 'an ack whose request is gone has done its work'
    # the app gave up before the answer: its ack stops the request from being answered at all
    gave_up = ask(deployer)
    atomic_write(deployer.requests / f'{gave_up}{ACK}', b'')
    deployer.serve_reads()
    assert len(served.calls) == calls and not (deployer.state_dir / f'{gave_up}.json').exists()
    assert not (deployer.requests / f'{gave_up}.json').exists()


def test_a_result_over_the_bound_is_refused_not_cut(tmp_path):
    served = Served()
    served.reply = lambda url: (200, {'items': [{'preview': 'x' * (MAX_RESULT_BYTES + 10)}]})
    deployer, _, lines = deployer_for(tmp_path, served)
    go_live(deployer)
    rid = ask(deployer)
    deployer.serve_reads()
    found = result_of(deployer, rid)
    assert (found.outcome, found.reason, found.body) == ('refused', 'too_large', None)
    assert (deployer.state_dir / f'{rid}.json').stat().st_size < 1000
    served.reply = lambda url: (0, 'TooLarge')        # what `_http` answers for a body over its own bound
    again = ask(deployer)
    deployer.serve_reads()
    assert result_of(deployer, again).reason == 'too_large'
    just_under = {'k': 'x' * (MAX_RESULT_BYTES - 500)}
    served.reply = lambda url: (200, just_under)
    last = ask(deployer)
    deployer.serve_reads()
    assert result_of(deployer, last).outcome == 'ok' and result_of(deployer, last).body == just_under


def test_http_refuses_an_answer_over_its_bound() -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            size = 1500 if self.path == '/big' else 100
            body = json.dumps({'k': 'x' * size}).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f'http://127.0.0.1:{server.server_address[1]}'
        assert golive_deployer._http('GET', base + '/big', limit=1000) == (0, 'TooLarge')
        status, body = golive_deployer._http('GET', base + '/small', limit=1000)
        assert status == 200 and body == {'k': 'x' * 100}
    finally:
        server.shutdown()


def test_a_read_of_a_workspace_that_is_not_live_or_of_another_client_is_refused(tmp_path):
    deployer, served, lines = deployer_for(tmp_path)
    got = {}

    def read(name, **more):
        rid = ask(deployer, **more)
        deployer.serve_reads()
        got[name] = result_of(deployer, rid)

    read('unknown', wid=WID2)                                            # no state at all
    for status in ('stopped', 'failed', 'starting'):
        go_live(deployer, WID2, status=status)
        read(status, wid=WID2)
    go_live(deployer, WID2, kind='stop', status='live')
    read('stop_kind', wid=WID2)
    go_live(deployer, WID)
    read('other_client', client='client-2')
    (deployer.config.home / WID / 'secrets' / 'staff_token').unlink()
    read('no_token')
    for name in ('unknown', 'stopped', 'failed', 'starting', 'stop_kind'):
        assert (got[name].outcome, got[name].reason) == ('refused', 'not_live'), name
    assert (got['other_client'].outcome, got['other_client'].reason) == ('refused', 'other_client'), "another client's workspace"
    assert (got['no_token'].outcome, got['no_token'].reason) == ('refused', 'unavailable')
    assert served.calls == [], 'a refused read never reaches the served agent'
    assert all(result.body is None for result in got.values())
    go_live(deployer, WID)
    read('live')
    assert got['live'].outcome == 'ok' and len(served.calls) == 1, 'the same workspace, live and its own client, is read'


def test_a_bad_read_is_refused_and_cannot_reach_another_route(tmp_path):
    deployer, served, lines = deployer_for(tmp_path)
    go_live(deployer)
    good = ask(deployer)
    base = json.loads((deployer.requests / f'{good}.json').read_text())

    def variant(**changes):
        rid = read_request_id()
        return rid, json.dumps({**base, 'request_id': rid, **changes}).encode()
    cases = {
        'not json': (read_request_id(), b'not json'),
        'a huge file': (read_request_id(), b'{"x": "' + b'a' * 6000 + b'"}'),
        'extra field': variant(path='/api/credentials'),
        'extra filter': variant(query={'cursor': 'a', 'x': '1'}),
        'a staff session': variant(op='detail', session_id='staff-own-chat'),
        'a traversal': variant(op='detail', session_id='../credentials'),
        'a long search': variant(query={'q': 'x' * 201}),
        'a big limit': variant(query={'limit': 51}),
        'a list with a session': variant(session_id=HANDLE),
        'a raw session name': variant(op='detail', session_id='widget:abc:def'),
    }
    ids = {}
    for name, (rid, raw) in cases.items():
        (deployer.requests / f'{rid}.json').write_bytes(raw)
        ids[name] = rid
    deployer.serve_reads()
    assert result_of(deployer, good).outcome == 'ok'
    for name, rid in ids.items():
        found = result_of(deployer, rid)
        assert (found.outcome, found.reason) == ('refused', 'bad_request'), name
    assert len(served.calls) == 1 and served.calls[0][1] == 'http://127.0.0.1:18470/api/conversations', \
        'only the one good read reached the served agent, and only its one route'
    # a file whose name is not a read id is dropped, answered by nothing
    (deployer.requests / 'cv-nothex.json').write_text('{}')
    deployer.serve_reads()
    assert not (deployer.requests / 'cv-nothex.json').exists() and not list(deployer.state_dir.glob('cv-nothex*'))
    with pytest.raises(ValidationError):
        ReadRequest(request_id=read_request_id(), client_id=CLIENT, workspace_id=WID, op='detail', session_id='staff-chat', requested_at='x')
    assert not any(CUSTOMER in line for line in lines)


def test_the_served_agents_other_answers_are_named_not_passed_on(tmp_path):
    served = Served()
    deployer, _, lines = deployer_for(tmp_path, served)
    go_live(deployer)
    out = {}
    for name, reply in (('error', (500, None)), ('down', (0, 'ConnectionRefusedError')),
                        ('forbidden', (403, None)), ('text', (200, '<html>not json</html>')), ('list', (200, ['not', 'a', 'dict']))):
        served.reply = lambda url, reply=reply: reply
        out[name] = ask(deployer)
        deployer.serve_reads()
    # P77: the list route never answers 404 itself, so a 404 there is an agent served before 05.58 (no such route): named, with
    # no body and no status to read as an empty list. A detail's 404 is the route's own "no such conversation" and stays an answer.
    served.reply = lambda url: (404, None)
    old_list, gone = ask(deployer), ask(deployer, op='detail', session=HANDLE)
    deployer.serve_reads()
    found = result_of(deployer, old_list)
    assert (found.outcome, found.reason, found.http_status, found.body) == ('refused', 'not_supported', None, None)
    found = result_of(deployer, gone)
    assert (found.outcome, found.reason, found.http_status) == ('ok', None, 404)
    for name in ('error', 'down', 'forbidden', 'text', 'list'):
        found = result_of(deployer, out[name])
        assert (found.outcome, found.reason, found.body) == ('refused', 'unavailable', None), name
    # a failure inside the deployer is logged by its kind only
    served.reply = lambda url: (_ for _ in ()).throw(RuntimeError(CUSTOMER + TOKEN))
    boom = ask(deployer)
    deployer.serve_reads()
    assert result_of(deployer, boom).reason == 'unavailable'
    assert any('RuntimeError' in line for line in lines) and not any(CUSTOMER in line or TOKEN in line for line in lines)


def run(coro):
    return asyncio.run(coro)


def test_the_reader_says_what_happened_and_always_cleans_up(tmp_path):
    spool = tmp_path / 'spool'
    (spool / 'requests').mkdir(parents=True)
    (spool / 'state').mkdir(parents=True)

    def request(**more):
        return ReadRequest(request_id=read_request_id(), client_id=CLIENT, workspace_id=WID, op='list', requested_at=utc_now(), **more)

    # not configured: nothing to ask
    assert run(LiveReader(None).read(request())).reason == 'not_live'
    # no heartbeat: nothing would answer, so nothing is written
    quiet = request()
    assert run(LiveReader(spool).read(quiet)).reason == 'deployer_down'
    assert list((spool / 'requests').iterdir()) == []
    atomic_write(spool / 'state' / 'deployer.json', json.dumps({'updated_at': utc_now()}))
    # the deployer is alive but does not answer: a short wait, then timeout, the request withdrawn and an ack left
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds

    clock = [0.0]
    late = request()
    reader = LiveReader(spool, wait_s=1.0, poll_s=0.25, sleep=sleep, clock=lambda: clock[0])
    assert run(reader.read(late)).reason == 'timeout' and sum(slept) >= 1.0
    assert not (spool / 'requests' / f'{late.request_id}.json').exists() and (spool / 'requests' / f'{late.request_id}{ACK}').exists()
    # an answer: returned, the request withdrawn, an ack left so the deployer deletes the result at once
    answered = request()

    async def answer_on_second_look(seconds):
        clock[0] += seconds
        if clock[0] >= 0.5:
            atomic_write(spool / 'state' / f'{answered.request_id}.json', json.dumps(ReadResult.model_validate(
                {'schema': 1, 'request_id': answered.request_id, 'outcome': 'ok', 'http_status': 200, 'body': PAGE}).dump()))

    clock[0] = 0.0
    got = run(LiveReader(spool, wait_s=5, poll_s=0.25, sleep=answer_on_second_look, clock=lambda: clock[0]).read(answered))
    assert (got.reason, got.status, got.body) == (None, 200, PAGE)
    assert not (spool / 'requests' / f'{answered.request_id}.json').exists() and (spool / 'requests' / f'{answered.request_id}{ACK}').exists()
    # a named refusal, and an answer that is not a result at all
    refused = request()
    atomic_write(spool / 'state' / f'{refused.request_id}.json', json.dumps(ReadResult.model_validate(
        {'schema': 1, 'request_id': refused.request_id, 'outcome': 'refused', 'reason': 'too_large'}).dump()))
    assert run(LiveReader(spool, wait_s=1).read(refused)).reason == 'too_large'
    old = request()
    atomic_write(spool / 'state' / f'{old.request_id}.json', json.dumps(ReadResult.model_validate(
        {'schema': 1, 'request_id': old.request_id, 'outcome': 'refused', 'reason': 'not_supported'}).dump()))
    assert run(LiveReader(spool, wait_s=1).read(old)).reason == 'not_supported', 'an agent served before conversations: its own reason'
    forged = request()
    atomic_write(spool / 'state' / f'{forged.request_id}.json', json.dumps({'outcome': 'ok', 'body': {'items': []}}))
    assert run(LiveReader(spool, wait_s=1).read(forged)).reason == 'unavailable', 'only a ReadResult is an answer'
    other = request()
    atomic_write(spool / 'state' / f'{other.request_id}.json', json.dumps(ReadResult.model_validate(
        {'schema': 1, 'request_id': read_request_id(), 'outcome': 'ok', 'http_status': 200, 'body': PAGE}).dump()))
    assert run(LiveReader(spool, wait_s=1).read(other)).reason == 'unavailable', "another request's result is not this one's"


def test_a_read_request_holds_ids_and_filters_only() -> None:
    request = ReadRequest(request_id=read_request_id(), client_id=CLIENT, workspace_id=WID, op='list',
                          query=ReadQuery.model_validate({'feedback': 'down', 'from': '2026-10-20', 'limit': 5}), requested_at=utc_now())
    dumped = request.dump()
    assert set(dumped) == {'schema', 'request_id', 'client_id', 'workspace_id', 'op', 'query', 'requested_at'}
    assert dumped['query'] == {'feedback': 'down', 'from': '2026-10-20', 'limit': 5}
    assert ReadRequest.model_validate(dumped) == request
    for field in ('token', 'staff_token', 'authorization', 'url', 'port', 'path'):
        with pytest.raises(ValidationError):
            ReadRequest.model_validate({**dumped, field: 'x'})
    for query in ({'feedback': 'sideways'}, {'from': '20-10-2026'}, {'channel': 'test'}, {'limit': 0}, {'limit': '5'}, {'cursor': '../x'}, {'q': ''}):
        with pytest.raises(ValidationError):
            ReadQuery.model_validate(query)


def test_the_result_carries_the_group_the_operator_names(tmp_path):
    """The app's container reads the result through `group_add`: the file is in the deployer's group, not the process's."""
    others = [gid for gid in os.getgroups() if gid != os.getgid()]
    assert others, 'the test user belongs to a second group'
    deployer, _, _ = deployer_for(tmp_path)
    go_live(deployer)
    deployer._result_group = others[0]
    rid = ask(deployer)
    deployer.serve_reads()
    stat = (deployer.state_dir / f'{rid}.json').stat()
    assert (stat.st_gid, stat.st_mode & 0o777) == (others[0], 0o640)
    assert golive_deployer._primary_gid() == pwd.getpwuid(os.getuid()).pw_gid


def test_a_result_the_app_may_not_open_is_a_permission_reason_never_an_exception(tmp_path, monkeypatch):
    spool = tmp_path / 'spool'
    (spool / 'requests').mkdir(parents=True)
    (spool / 'state').mkdir(parents=True)
    atomic_write(spool / 'state' / 'deployer.json', json.dumps({'updated_at': utc_now()}))
    request = ReadRequest(request_id=read_request_id(), client_id=CLIENT, workspace_id=WID, op='list', requested_at=utc_now())
    result = spool / 'state' / f'{request.request_id}.json'
    atomic_write(result, json.dumps(ReadResult.model_validate(
        {'schema': 1, 'request_id': request.request_id, 'outcome': 'ok', 'http_status': 200, 'body': PAGE}).dump()), mode=0o640)
    if os.geteuid() != 0:                 # the real thing: a result in a group this process is not in
        result.chmod(0o000)
        got = run(LiveReader(spool, wait_s=1).read(request))
        assert (got.reason, got.status, got.body) == ('permission', None, None)
        result.chmod(0o640)
    real = pathlib.Path.read_text

    def refuse(self, *args, **kwargs):     # the same, whoever runs the test
        if self == result:
            raise PermissionError(13, 'Permission denied')
        return real(self, *args, **kwargs)
    monkeypatch.setattr(pathlib.Path, 'read_text', refuse)
    got = run(LiveReader(spool, wait_s=1).read(request))
    assert (got.reason, got.status, got.body) == ('permission', None, None)
    assert (spool / 'requests' / f'{request.request_id}{ACK}').exists(), 'it still says it is done, so the deployer deletes the result'
    monkeypatch.undo()
    assert run(LiveReader(spool, wait_s=1).read(request)).reason is None, 'readable again, it is an answer'


def within(seconds, function, *args):
    """Run `function` on a thread; (finished in time, its result or exception)."""
    box = {}

    def target():
        try:
            box['value'] = function(*args)
        except BaseException as error:   # noqa: BLE001 - the test reports it
            box['error'] = error
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    return not thread.is_alive(), box


def test_nothing_the_app_leaves_in_the_spool_can_crash_or_stall_a_pass(tmp_path):
    """A directory, a FIFO, a link or a huge file named like a request (the app's folder is the app's to write)."""
    deployer, served, lines = deployer_for(tmp_path)
    go_live(deployer)
    directory = deployer.requests / f'cv-{"a" * 32}.json'
    directory.mkdir()
    fifo = deployer.requests / f'cv-{"b" * 32}.json'
    os.mkfifo(fifo)
    secret = tmp_path / 'secret.json'
    secret.write_text(json.dumps({'oops': 1}))
    link = deployer.requests / f'cv-{"c" * 32}.json'
    link.symlink_to(secret)
    ack_dir = deployer.requests / f'cv-{"d" * 32}{ACK}'
    ack_dir.mkdir()
    good = ask(deployer)
    old = time.time() - RESULT_TTL_S - 5
    for path in (directory, fifo, ack_dir):
        os.utime(path, (old, old), follow_symlinks=False)
    os.mkfifo(deployer.state_dir / f'cv-{"e" * 32}.json')                     # even a FIFO in the folder the deployer writes
    os.utime(deployer.state_dir / f'cv-{"e" * 32}.json', (old, old))
    finished, box = within(5, deployer.serve_reads)
    assert finished and 'error' not in box, box
    assert box['value'] == 1 and result_of(deployer, good).outcome == 'ok', 'the one real request is answered'
    assert directory.is_dir() and fifo.exists() and link.is_symlink() and ack_dir.is_dir(), 'nothing odd is opened, followed or removed'
    assert not list(deployer.state_dir.glob(f'cv-{"[abcd]" * 32}*')), 'and none of it is answered'
    finished, box = within(5, deployer.serve_reads)
    assert finished and box.get('value') == 0, 'the next pass is as calm'


def test_a_pass_is_bounded_in_time_and_the_main_loop_never_waits_for_reads(tmp_path, monkeypatch):
    deployer, served, lines = deployer_for(tmp_path)
    go_live(deployer)
    rid = ask(deployer)
    monkeypatch.setattr(golive_deployer, 'READS_PASS_S', -1)           # a pass whose time is already spent answers nothing
    assert deployer.serve_reads() == 0 and (deployer.requests / f'{rid}.json').exists() and not served.calls
    monkeypatch.undo()
    # a read that holds the reads lock (a stuck one) does not hold Go live: neither `tick` nor `run` takes it
    with deployer._reads_lock:
        finished, box = within(5, deployer.tick)
        assert finished and box.get('value') == [], 'tick returned with the reads lock held'
    (tmp_path / 'second').mkdir()
    second, _, _ = deployer_for(tmp_path / 'second')
    with second._reads_lock:
        finished, box = within(10, lambda: second.run(once=True))
        assert finished and 'error' not in box, 'run(once=True) returned with the reads lock held: reads are not in the main loop'
    assert second._stopping.is_set(), 'and the reads thread was told to stop with it'


def test_half_written_temp_files_are_swept_after_the_ttl(tmp_path):
    deployer, _, _ = deployer_for(tmp_path)
    old = time.time() - RESULT_TTL_S - 5
    stale = [deployer.state_dir / f'.cv-{"1" * 32}_abc123.tmp', deployer.requests / f'.cv-{"2" * 32}_def456.tmp']
    fresh = [deployer.state_dir / f'.cv-{"3" * 32}_aaa111.tmp', deployer.requests / f'.cv-{"4" * 32}_bbb222.tmp']
    for path in (*stale, *fresh):
        path.write_text(CUSTOMER)
    for path in stale:
        os.utime(path, (old, old))
    deployer.serve_reads()
    assert not any(path.exists() for path in stale) and all(path.exists() for path in fresh)
    other = deployer.state_dir / '.deployer_x.tmp'          # a temp file of something else is not ours to sweep
    other.write_text('x')
    os.utime(other, (old, old))
    deployer.serve_reads()
    assert other.exists()


class _Recorder(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append((self.path, self.headers.get('Authorization')))
        if self.path.startswith('/redirect'):
            self.send_response(302)
            self.send_header('Location', self.server.elsewhere + '/landed')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _server(elsewhere=''):
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Recorder)
    server.seen, server.elsewhere = [], elsewhere
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f'http://127.0.0.1:{server.server_address[1]}'


def test_the_bearer_token_follows_neither_a_redirect_nor_a_proxy(monkeypatch):
    other, other_url = _server()
    target, target_url = _server(other_url)
    proxy, proxy_url = _server()
    try:
        monkeypatch.setenv('http_proxy', proxy_url)
        monkeypatch.setenv('HTTP_PROXY', proxy_url)
        monkeypatch.delenv('no_proxy', raising=False)
        monkeypatch.delenv('NO_PROXY', raising=False)
        monkeypatch.setattr(urllib.request, '_opener', None)         # a process-wide opener built earlier would hide a proxy
        auth = {'Authorization': 'Bearer ' + TOKEN}
        assert golive_deployer._http('GET', target_url + '/plain', headers=auth) == (200, {'ok': True})
        status, _ = golive_deployer._http('GET', target_url + '/redirect', headers=auth)
        assert status == 302, 'a redirect is an answer, not an instruction'
        assert target.seen == [('/plain', 'Bearer ' + TOKEN), ('/redirect', 'Bearer ' + TOKEN)]
        assert other.seen == [], 'the token never reached the address a redirect named'
        assert proxy.seen == [], 'the request never went through the environment\'s proxy'
    finally:
        for server in (other, target, proxy):
            server.shutdown()


def test_a_spool_that_cannot_be_written_is_unavailable_not_an_exception(tmp_path):
    spool = tmp_path / 'spool'
    (spool / 'state').mkdir(parents=True)
    atomic_write(spool / 'state' / 'deployer.json', json.dumps({'updated_at': utc_now()}))
    (spool / 'requests').write_text('not a folder')          # the folder the request goes in cannot be made
    request = ReadRequest(request_id=read_request_id(), client_id=CLIENT, workspace_id=WID, op='list', requested_at=utc_now())
    assert run(LiveReader(spool, wait_s=1).read(request)).reason == 'unavailable'


def test_read_json_opens_nothing_it_could_block_on_follow_or_overrun(tmp_path):
    """The spool's one reader (every request, state and heartbeat goes through it): a FIFO, a link, a directory, a big file."""
    from agentogami.hosts.golive_spool import read_json
    good = tmp_path / 'good.json'
    good.write_text('{"a": 1}')
    fifo = tmp_path / 'fifo.json'
    os.mkfifo(fifo)
    link = tmp_path / 'link.json'
    link.symlink_to(good)
    folder = tmp_path / 'folder.json'
    folder.mkdir()
    big = tmp_path / 'big.json'
    big.write_text('{"a": "' + 'x' * 5000 + '"}')
    odd = tmp_path / 'odd.json'
    odd.write_bytes(b'\xff\xfe not utf-8')
    finished, box = within(5, lambda: {name: read_json(path, limit=4096) for name, path in (
        ('good', good), ('fifo', fifo), ('link', link), ('folder', folder), ('big', big), ('odd', odd), ('missing', tmp_path / 'none.json'))})
    assert finished, 'a FIFO does not stall the reader'
    assert box['value'] == {'good': {'a': 1}, 'fifo': None, 'link': None, 'folder': None, 'big': None, 'odd': None, 'missing': None}


def test_a_fifo_named_like_a_go_live_request_cannot_stall_the_queue(tmp_path):
    deployer, _, _ = deployer_for(tmp_path)
    fifo = deployer.requests / f'gl-{"b" * 32}.json'
    os.mkfifo(fifo)
    finished, box = within(5, deployer.tick)
    assert finished and 'error' not in box, 'tick returned'
    assert not fifo.exists() and (deployer.requests / 'refused' / fifo.name).exists(), 'and put it aside as the request it is not'


@pytest.mark.parametrize('status', ['starting', 'failed'])
def test_while_and_after_another_version_is_tried_the_agent_that_answers_is_read_as_before(tmp_path, status):
    """A failed Go live over a live version hid that agent's conversations and the cards that waited for its team, although it answered."""
    deployer, served, lines = deployer_for(tmp_path)
    go_live(deployer, status=status, serving=SpecRef(client_id=CLIENT, name=WID, version='v0', spec_hash='0' * 64))
    rid = ask(deployer)
    deployer.serve_reads()
    assert result_of(deployer, rid).outcome == 'ok' and len(served.calls) == 1
