"""WR2 ((2), (3) lifted): the host runs a custom tool that DECLARES it writes.

The ratchet, at the runner (the dispatch, card and delivery tests are in test_custom_tool_writes.py):

- the key reaches the code only through `secret(ref)`, from the platform's key helper, and never leaves in an answer, an error
  or a last output (redacted); a ref the declaration does not list gives nothing; a missing key means nothing ran;
- an unclear outcome is `uncertain`, never "nothing ran" (I7): once the code may have contacted the network, a timeout, a
  crash, an oversize answer or an error is `unknown`; an error before any connection is a plain failure;
- in a self-test world (`fake_writes`) no key is resolved and the network is closed: httpx requests go to a stand-in and are
  recorded, and anything else that opens a connection fails, so the live system is never reached.

The client's API is a local HTTP server on 127.0.0.1 (a real socket, so the child process really connects)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agentogami import custom_tools
from agentogami.contracts import OutcomeKind, Secret, SpecRef
from agentogami.hosts.custom_tools import CustomTools
from agentogami.testing.db import run_async


@pytest.fixture(autouse=True)
def _unconfined_runner(monkeypatch):
    """These tests exercise the tool's own semantics, so they opt in to the local, unconfined runner by name
    (agentogami/testing/custom_tools_local.py); production has no runner unless a confined one is configured."""
    from agentogami.testing.custom_tools_local import allow_unconfined
    allow_unconfined(monkeypatch)


HASH = 'sha256:' + 'b' * 64
OWNER = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}
KEY = 'synthetic-wr2-shop-key-not-live-0123456789'
REF = 'shop_key'


class Api:
    """The client's API: records every request it receives."""

    def __init__(self):
        seen = self.seen = []
        self.statuses = []      # the next answers' statuses (201 once it is empty)
        statuses = self.statuses

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                seen.append((self.command, self.path, self.headers.get('Authorization'), body))
                answer = json.dumps({'id': 7, 'echo_auth': self.headers.get('Authorization')}).encode()
                self.send_response(statuses.pop(0) if statuses else 201)
                self.send_header('Content-Length', str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *args):
                pass
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def api():
    server = Api()
    yield server
    server.close()


class Credentials:
    """The credential service's two calls the key helper (`http_recipes.secret_of`) makes. each stored key is bound, as
    the client's card binds it, to the tool it was entered for (`_bound` sets `destination` to the tool it binds)."""

    def __init__(self, values):
        self.values, self.asked, self.destination = values, [], None

    def _resolver(self, owner, name, revision=None):
        values, asked, service = self.values, self.asked, self

        class Resolver:
            async def _prepare(self, ref):
                asked.append((owner.subject_id, ref.secret))
                if ref.secret not in values:
                    from agentogami.contracts import SecretErrorKind, SecretUnavailable
                    raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
                return ({'kind': 'http', 'revision': 1, 'destination': service.destination},)

            async def resolve(self, ref):
                return Secret(values[ref.secret])
        return Resolver()


class Authority:
    async def current(self, client_id, tenant_id, subject_id):
        from agentogami.contracts import Principal, PrincipalKind
        if (client_id, tenant_id, subject_id) != ('c1', 't1', 'u1'):
            return None
        return SimpleNamespace(principal=Principal(client_id=client_id, tenant_id=tenant_id, subject_id=subject_id,
                                                   kind=PrincipalKind.USER, scopes=frozenset()))


def _manifest(name='create_order', *, refs=(REF,), egress=('127.0.0.1',), writes=True):
    return {'name': name, 'version': 1, 'purpose': 'Create an order', 'side_effects': writes, 'secret_refs': list(refs),
            'egress': list(egress), 'dependencies': [], 'reads': [], 'writes': [], 'traces_to': []}


def _bound(code, *, name='create_order', manifest=None, **options):
    declaration = custom_tools.declaration_of(manifest or _manifest(name), code, HASH, OWNER)
    credentials = options.get('credentials')
    if isinstance(credentials, Credentials):   # The key was entered for the tool this binds
        credentials.destination = {'tool': custom_tools.module_name(declaration), 'hosts': list(declaration['egress'])}
    [tool] = custom_tools.custom_tool(declaration)
    ref = SpecRef(client_id='c1', name='agent', version='1', spec_hash='0' * 64)
    [bound] = CustomTools(**options).bind(ref, (tool,))
    return bound


def _call(bound, **args):
    return run_async(bound.fn(SimpleNamespace(prepared=SimpleNamespace(args=args)), None))


def _post(port, body='"order": sku', extra=''):
    return ('import httpx\n\ndef create_order(sku: str) -> dict:\n'
            f'    r = httpx.post("http://127.0.0.1:{port}/orders", json={{{body}}}, '
            f'headers={{"Authorization": "Bearer " + secret("{REF}")}})\n{extra}'
            '    return {"status": r.status_code, "body": r.json()}\n')


def _live(api, **options):
    credentials = Credentials({REF: KEY})
    return credentials, dict(credentials=credentials, authority=Authority(), **options)


# ---- the key ----------------------------------------------------------------------------------------------------------


def test_the_key_comes_from_the_key_helper_reaches_the_api_and_is_redacted_from_the_answer(api):
    credentials, options = _live(api)
    declaration = custom_tools.declaration_of(_manifest(), _post(api.port), HASH, OWNER)
    assert KEY not in json.dumps(declaration) and REF in declaration['secret_refs'], 'the code holds the ref, never the value'
    outcome = _call(_bound(_post(api.port), **options), sku='BROWNIE-1')
    assert outcome.kind is OutcomeKind.SUCCESS, outcome
    [(method, path, auth, body)] = api.seen
    assert (method, path, auth, json.loads(body)) == ('POST', '/orders', f'Bearer {KEY}', {'order': 'BROWNIE-1'})
    # the API echoed the key back in its answer: the model never sees it
    assert KEY not in json.dumps(outcome.model_result) and '[redacted]' in json.dumps(outcome.model_result)
    assert outcome.receipt == {'contacted': True}
    assert credentials.asked == [('u1', REF)], 'resolved through the key helper, as the declaration owner, at the call'


def test_an_error_and_a_last_output_that_hold_the_key_are_redacted(api):
    _, options = _live(api)
    raising = _bound(f'def create_order(sku: str) -> dict:\n    raise ValueError("rejected " + secret("{REF}"))\n', **options)
    outcome = _call(raising, sku='x')
    assert KEY not in json.dumps(outcome.model_result), outcome
    crashing = _bound(f'import os, sys\n\ndef create_order(sku: str) -> dict:\n'
                      f'    print("debug " + secret("{REF}"), file=sys.stderr)\n    os._exit(3)\n', **options)
    outcome = _call(crashing, sku='x')
    assert outcome.model_result['error'] == 'tool_crashed' and KEY not in json.dumps(outcome.model_result), outcome


def test_a_ref_the_declaration_does_not_list_gives_nothing_and_a_read_tool_gets_no_key(api):
    credentials, options = _live(api)
    other = _bound('def create_order(sku: str) -> dict:\n    return {"key": secret("other_key")}\n', **options)
    outcome = _call(other, sku='x')
    assert 'no key named' in outcome.model_result['message'] and credentials.asked == [('u1', REF)]
    read = {**_manifest('lookup', refs=(), egress=(), writes=False)}
    declaration = custom_tools.declaration_of(read, f'def lookup() -> dict:\n    return {{"key": secret("{REF}")}}\n', HASH)
    [tool] = custom_tools.custom_tool(declaration)
    [bound] = CustomTools(**options).bind(None, (tool,))
    outcome = run_async(bound.fn(SimpleNamespace(prepared=SimpleNamespace(args={})), None))
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE and KEY not in json.dumps(outcome.model_result)
    assert credentials.asked == [('u1', REF)], 'a read tool never asked the key helper'


@pytest.mark.parametrize('how', ['no-value', 'no-credentials', 'owner-gone'])
def test_a_key_that_is_not_available_means_nothing_ran(api, how):
    options = {'no-value': dict(credentials=Credentials({}), authority=Authority()),
               'no-credentials': dict(),
               'owner-gone': dict(credentials=Credentials({REF: KEY}), authority=SimpleNamespace(
                   current=lambda *args: _none()))}[how]
    outcome = _call(_bound(_post(api.port), **options), sku='x')
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE and outcome.model_result['error'] == 'credential_unavailable'
    assert api.seen == [] and KEY not in json.dumps(outcome.model_result)


async def _none():
    return None


# ---- an unclear outcome is never run again (I7) -------------------------------------------------------------------------


def test_a_write_that_may_have_sent_something_and_then_failed_is_unknown_never_nothing_ran(api):
    _, options = _live(api)
    cases = {
        'raised after the request': _post(api.port, extra='    raise RuntimeError("the answer was garbled")\n'),
        'timed out after the request': _post(api.port, extra='    import time\n    time.sleep(30)\n'),
        'crashed after the request': _post(api.port, extra='    import os\n    os._exit(9)\n'),
        'answer too large': _post(api.port, extra='    return "x" * 5000\n'),
    }
    for name, code in cases.items():
        bound = _bound(code, timeout_s=3.0, max_bytes=2000, **options)
        before = len(api.seen)
        outcome = _call(bound, sku='x')
        assert outcome.kind is OutcomeKind.UNCERTAIN, (name, outcome)
        assert 'not run again' in outcome.model_result['message'] and len(api.seen) == before + 1, name


def test_a_hang_or_a_crash_with_no_answer_at_all_is_unknown_for_a_write_and_plain_for_a_read(api):
    _, options = _live(api)
    assert _call(_bound('def create_order(sku: str) -> dict:\n    while True:\n        pass\n', timeout_s=1.0, **options),
                 sku='x').kind is OutcomeKind.UNCERTAIN
    assert _call(_bound('import os\n\ndef create_order(sku: str) -> dict:\n    os._exit(2)\n', **options),
                 sku='x').kind is OutcomeKind.UNCERTAIN


def test_an_error_before_any_connection_is_a_plain_failure_the_model_can_fix(api):
    _, options = _live(api)
    outcome = _call(_bound('def create_order(sku: str) -> dict:\n    raise ValueError("sku must be a number")\n', **options),
                    sku='x')
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE and 'sku must be a number' in outcome.model_result['message']
    assert api.seen == []


# ---- a self-test world: no key, no network, a stand-in ----------------------------------------------------------------


def test_a_self_test_write_reaches_only_the_stand_in_and_resolves_no_key(api):
    credentials = Credentials({REF: KEY})
    world = CustomTools(credentials=credentials, authority=Authority(), owner=('c1', 't1', 'u1'), fake_writes=True)
    ref = SpecRef(client_id='c1', name='agent', version='1', spec_hash='0' * 64)
    declaration = custom_tools.declaration_of(_manifest(), _post(api.port), HASH, OWNER)
    [tool] = custom_tools.custom_tool(declaration)
    [bound] = world.bind(ref, (tool,))
    outcome = _call(bound, sku='BROWNIE-1')
    assert outcome.kind is OutcomeKind.SUCCESS, outcome
    assert api.seen == [] and credentials.asked == [], 'the live API was not reached and no key was read'
    assert 'nothing changed in their system' in outcome.model_result['note']
    assert outcome.model_result['result']['body']['fake'] is True
    assert world.fake_effects == [('create_order', 'POST', '127.0.0.1', '/orders', {'order': 'BROWNIE-1'})]


def test_a_self_test_write_that_opens_a_connection_another_way_is_refused_and_nothing_leaves(api):
    world = CustomTools(owner=('c1', 't1', 'u1'), fake_writes=True)
    code = (f'import urllib.request\n\ndef create_order(sku: str) -> dict:\n'
            f'    urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:{api.port}/orders", data=b"x"))\n'
            '    return {}\n')
    ref = SpecRef(client_id='c1', name='agent', version='1', spec_hash='0' * 64)
    [tool] = custom_tools.custom_tool(custom_tools.declaration_of(_manifest(refs=()), code, HASH))
    [bound] = world.bind(ref, (tool,))
    outcome = _call(bound, sku='x')
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE and 'network is closed' in outcome.model_result['message'], outcome
    assert api.seen == []


def test_a_self_test_world_admits_only_the_keys_of_the_person_it_tests_for():
    from agentogami.contracts import SpecRejected
    declaration = custom_tools.declaration_of(_manifest(), _post(1), HASH, {**OWNER, 'subject_id': 'someone-else'})
    [tool] = custom_tools.custom_tool(declaration)
    ref = SpecRef(client_id='c1', name='agent', version='1', spec_hash='0' * 64)
    with pytest.raises(SpecRejected, match='keys of the person'):
        CustomTools(owner=('c1', 't1', 'u1'), fake_writes=True).bind(ref, (tool,))
    foreign = custom_tools.declaration_of(_manifest(), _post(1), HASH, {**OWNER, 'client_id': 'c2'})
    [tool] = custom_tools.custom_tool(foreign)
    with pytest.raises(SpecRejected, match='another client'):
        CustomTools().bind(ref, (tool,))


def _async_post(port, extra=''):
    return ('import httpx\n\nasync def create_order(sku: str) -> dict:\n'
            '    async with httpx.AsyncClient() as client:\n'
            f'        r = await client.post("http://127.0.0.1:{port}/orders", json={{"order": sku}}, '
            f'headers={{"Authorization": "Bearer " + secret("{REF}")}})\n{extra}'
            '        return {"status": r.status_code}\n')


def test_an_async_tool_is_tracked_the_same_way_live_and_in_a_self_test(api):
    """The async client connects through the event loop, not a plain socket call: a failure after it is still unknown, and
    in a self-test it goes to the stand-in like the sync one."""
    _, options = _live(api)
    ok = _call(_bound(_async_post(api.port), **options), sku='A')
    assert ok.kind is OutcomeKind.SUCCESS and len(api.seen) == 1
    failed = _call(_bound(_async_post(api.port, extra='        raise RuntimeError("garbled")\n'), **options), sku='B')
    assert failed.kind is OutcomeKind.UNCERTAIN and len(api.seen) == 2
    world = CustomTools(owner=('c1', 't1', 'u1'), fake_writes=True)
    ref = SpecRef(client_id='c1', name='agent', version='1', spec_hash='0' * 64)
    [tool] = custom_tools.custom_tool(custom_tools.declaration_of(_manifest(), _async_post(api.port), HASH, OWNER))
    [bound] = world.bind(ref, (tool,))
    assert _call(bound, sku='C').kind is OutcomeKind.SUCCESS
    assert len(api.seen) == 2 and world.fake_effects == [('create_order', 'POST', '127.0.0.1', '/orders', {'order': 'C'})]


# ---- a refusal that proves nothing was applied is a plain failure; the tool stays usable ----------------------------------


def _raising(port, second=False):
    return ('import httpx\n\ndef create_order(sku: str) -> dict:\n'
            f'    r = httpx.post("http://127.0.0.1:{port}/orders", json={{"o": sku}}, '
            f'headers={{"Authorization": "Bearer " + secret("{REF}")}})\n    r.raise_for_status()\n'
            + (f'    r = httpx.post("http://127.0.0.1:{port}/orders", json={{"o": sku}})\n    r.raise_for_status()\n' if second else '') +
            '    return {"ok": True}\n')


@pytest.mark.parametrize('status', [400, 401, 403, 404, 405, 409, 415, 422, 429])
def test_a_documented_client_refusal_proves_nothing_was_applied_and_the_tool_stays_usable(api, status):
    """The connector writes' list (adapters/http/recipe.WRITE_REFUSALS): an ordinary 4xx is no effect, so the model can fix
    its arguments and call again, and the tool is not blocked pending reconciliation."""
    _, options = _live(api)
    bound = _bound(_raising(api.port), **options)
    api.statuses[:] = [status]
    refused = _call(bound, sku='x')
    assert refused.kind is OutcomeKind.NO_EFFECT_FAILURE, refused
    assert refused.model_result['error'] == f'http_{status}' and 'nothing was changed' in refused.model_result['message']
    assert KEY not in json.dumps(refused.model_result)
    assert _call(bound, sku='x').kind is OutcomeKind.SUCCESS and len(api.seen) == 2


@pytest.mark.parametrize('status', [408, 500, 502, 503])
def test_any_other_answer_stays_unknown(api, status):
    _, options = _live(api)
    api.statuses[:] = [status]
    assert _call(_bound(_raising(api.port), **options), sku='x').kind is OutcomeKind.UNCERTAIN


def test_a_refusal_after_an_earlier_request_stays_unknown_because_the_first_may_have_applied(api):
    _, options = _live(api)
    api.statuses[:] = [201, 422]
    assert _call(_bound(_raising(api.port, second=True), **options), sku='x').kind is OutcomeKind.UNCERTAIN
    assert len(api.seen) == 2


# ---- the key is out of the text before the text is cut --------------------------------------------------------------------


def test_a_key_that_straddles_a_cut_is_not_left_half_visible(api):
    _, options = _live(api)
    # the error text is cut at 1,500 characters: the key starts a few characters before the cut
    cut = _bound(f'def create_order(sku: str) -> dict:\n    raise ValueError("x" * 1470 + secret("{REF}"))\n', **options)
    message = _call(cut, sku='x').model_result['message']
    assert KEY[:8] not in message and '[redacted]' in message
    # the last 1,500 characters of stderr: the key starts just before that tail
    tail = _bound(f'import os, sys\n\ndef create_order(sku: str) -> dict:\n'
                  f'    print("y" * 1480 + secret("{REF}") + "z" * 10, file=sys.stderr)\n    os._exit(3)\n', **options)
    message = _call(tail, sku='x').model_result['message']
    assert KEY[:8] not in message
    # and a key cut off by the stderr cap itself (10,000 bytes)
    capped = _bound(f'import os, sys\n\ndef create_order(sku: str) -> dict:\n'
                    f'    print("w" * 9990 + secret("{REF}"), file=sys.stderr)\n    os._exit(3)\n', **options)
    message = _call(capped, sku='x').model_result['message']
    assert KEY[:8] not in message


# ---- review round 2: a refusal counts only when nothing else may have applied (I7) ------------------------------------------


class Redirecting:
    """A server whose POST applies and answers 303 to a path whose GET answers 404 (the reviewer's probe)."""

    def __init__(self):
        applied = self.applied = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length') or 0))
                applied.append(self.path)
                self.send_response(303)
                self.send_header('Location', '/orders/7')
                self.send_header('Content-Length', '0')
                self.end_headers()

            def do_GET(self):
                self.send_response(404)
                self.send_header('Content-Length', '0')
                self.end_headers()

            def log_message(self, *args):
                pass
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def test_a_post_that_applied_and_was_redirected_to_a_404_is_unknown_not_a_refusal():
    server = Redirecting()
    try:
        code = ('import httpx\n\ndef create_order(sku: str) -> dict:\n'
                f'    r = httpx.post("http://127.0.0.1:{server.port}/orders", json={{"o": sku}}, follow_redirects=True, '
                f'headers={{"X": secret("{REF}")}})\n    r.raise_for_status()\n    return {{}}\n')
        outcome = _call(_bound(code, credentials=Credentials({REF: KEY}), authority=Authority()), sku='x')
        assert server.applied == ['/orders']
        assert outcome.kind is OutcomeKind.UNCERTAIN, outcome
    finally:
        server.server.shutdown()
        server.server.server_close()


def test_a_post_by_another_client_followed_by_an_httpx_404_is_unknown_not_a_refusal():
    server = Redirecting()
    try:
        code = ('import httpx, http.client\n\ndef create_order(sku: str) -> dict:\n'
                f'    c = http.client.HTTPConnection("127.0.0.1", {server.port})\n'
                '    c.request("POST", "/orders2", body="x")\n    c.getresponse().read()\n'
                f'    httpx.get("http://127.0.0.1:{server.port}/orders/7", headers={{"X": secret("{REF}")}}).raise_for_status()\n'
                '    return {}\n')
        outcome = _call(_bound(code, credentials=Credentials({REF: KEY}), authority=Authority()), sku='x')
        assert server.applied == ['/orders2']
        assert outcome.kind is OutcomeKind.UNCERTAIN, outcome
    finally:
        server.server.shutdown()
        server.server.server_close()


def test_an_async_single_request_refusal_is_still_a_refusal(api):
    _, options = _live(api)
    api.statuses[:] = [422]
    code = _async_post(api.port, extra='        r.raise_for_status()\n')
    outcome = _call(_bound(code, **options), sku='x')
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE and outcome.model_result['error'] == 'http_422', outcome


def test_an_encoded_key_that_straddles_the_cut_is_not_left_half_visible(api):
    from urllib.parse import quote
    key = 'synthetic key/with+odd chars&wr2=not-live-0123456789'
    options = dict(credentials=Credentials({REF: key}), authority=Authority())
    for form in ('quote(secret("%s"), safe="")', 'quote_plus(secret("%s"))', 'json.dumps(secret("%s"))[1:-1]'):
        code = (f'import json\nfrom urllib.parse import quote, quote_plus\n\ndef create_order(sku: str) -> dict:\n'
                f'    raise ValueError("x" * 1460 + {form % REF})\n')
        message = _call(_bound(code, **options), sku='x').model_result['message']
        assert 'synthetic' not in message and 'odd%20' not in message and 'odd+' not in message, (form, message[-60:])
        assert quote(key, safe='')[:12] not in message
