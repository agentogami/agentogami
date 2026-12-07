"""A self-test of an agent with the web capability runs, and its web tools read the public web
exactly as the delivered agent will (they only read: 's rule for a connector's reads, 's tools).

Before: `TestWorldHost.validate_client` admitted only woocommerce, retrieval, code_sandbox, email and handoff (and designed helpers), so
the target host of every case of a web agent raised `SpecRejected({'refusals': ['unsupported test world target or adapter']})` before
its attempt was claimed. The driver logged "failed: SpecRejected", the scanner "drive failed (SpecRejected: )" and retried the whole
drive eight times over twenty minutes; the evaluation stayed `not_started` for good. The build had been accepted, and try_draft had told
the brain to "ask for the build and run the self-test on the sample world" for exactly this draft.

The real brain builds the agent on the client's one build card (its draft gets `web: {}` as add_capability sets it), publishes a set and
the made-up fixture, and the real evaluation driver runs the self-test. The models are CensusTransports and the public web a fake
network behind the web adapter's own client (its address checks and reader are the real ones): nothing leaves the process.
"""
import socket

import httpcore
import pytest

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_api import no_network  # noqa: F401
from test_quality_driver import _case, brain_api_db  # noqa: F401  (fixture)
from test_selftest_approved_writes import _run_selftest
from agentogami.testing.census.models import Text, ToolCall

pytestmark = pytest.mark.postgres
QUESTION = 'When did the GDPR start to apply?'
PAGE_URL = 'http://public.example/gdpr'
ANSWER = '25 May 2018'
PAGE = b'<html><head><title>GDPR</title></head><body>The GDPR applies from 25 May 2018.</body></html>'


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """A code-graded case and no judge (as tests/hosts/test_selftest_approved_writes.py)."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


class _Stream(httpcore.AsyncNetworkStream):
    def __init__(self, data, network):
        self.data, self.network = data, network

    async def read(self, max_bytes, timeout=None):
        chunk, self.data = self.data[:max_bytes], self.data[max_bytes:]
        return chunk

    async def write(self, data, timeout=None):
        self.network.sent.append(data)

    async def aclose(self):
        pass


class _PublicWeb(httpcore.AsyncNetworkBackend):
    """The public web as the web adapter's own client dials it: one page, every request recorded."""

    def __init__(self):
        self.sent, self.dialled = [], []

    async def connect_tcp(self, host, port, **kwargs):
        self.dialled.append((host, port))
        head = (b'HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: ' + str(len(PAGE)).encode()
                + b'\r\nConnection: close\r\n\r\n')
        return _Stream(head + PAGE, self)

    async def connect_unix_socket(self, path, **kwargs):
        raise AssertionError('no unix socket')

    async def sleep(self, seconds):
        raise AssertionError('no invisible retry')


@pytest.fixture
def public_web(monkeypatch):
    """`public.example` resolves to a public address (every other name as before) and the web adapter's client dials the fake."""
    web = _PublicWeb()
    resolve = socket.getaddrinfo

    def resolving(host, port, *args, **kwargs):
        if host == 'public.example':
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', port))]
        return resolve(host, port, *args, **kwargs)
    monkeypatch.setattr(socket, 'getaddrinfo', resolving)
    from agentogami.adapters.http import web as web_adapter
    made = web_adapter.create_web_client
    monkeypatch.setattr(web_adapter, 'create_web_client',
                        lambda **kwargs: made(**{**kwargs, 'network_backend': web}))
    return web


async def _researching(sent_request):
    body = sent_request.body.decode()
    if QUESTION in body and 'tool_result' not in body:
        return ToolCall('web_fetch', {'url': PAGE_URL})
    if QUESTION in body:
        return Text(ANSWER)   # the exact expected answer, so code decides the case (no judge here)
    return Text('Done')


def test_a_self_test_of_a_web_agent_runs_and_its_web_fetch_reads_the_public_page(
        brain_api_db, brain_client, tmp_path, monkeypatch, public_web):
    """The case runs (no SpecRejected), its run calls web_fetch, the fake public web receives exactly that one GET, and the case
    passes on the page's answer. Plant: take `web` out of the test world's admitted capabilities again (every case's target host
    raises SpecRejected and the driver never reaches its report)."""
    case = _case('web', {'answer': ANSWER}, kind='question', text=QUESTION)
    seen = _run_selftest(brain_api_db, brain_client, tmp_path, monkeypatch, capability='web', config={}, case=case,
                         answer=_researching)
    assert seen['calls'] == ['web_fetch'], (seen['calls'], seen['row'])
    assert seen['row']['result'] == 'passed', (seen['row']['result'], seen['row'].get('evidence'), seen['row'].get('mode'))
    assert seen['report'].phase == 'completed', seen['report']
    assert public_web.dialled == [('93.184.216.34', 80)], public_web.dialled
    request = b''.join(public_web.sent)
    assert request.startswith(b'GET /gdpr HTTP/1.1\r\n') and b'Host: public.example' in request, request
    assert request.count(b'GET ') == 1, request
