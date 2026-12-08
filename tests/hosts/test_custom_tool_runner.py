"""W7b (B1-01): the host runs a custom tool in its own Python process, so a crash or a hang never takes the
agent down: a timeout, an output cap, a fresh empty working folder and no inherited secret in its environment. The answer
is the function's return value; anything the code prints never corrupts it. Network is not restricted (no address
allowlist now)."""
import os
import time
from types import SimpleNamespace

import pytest

from agentogami import custom_tools
from agentogami.contracts import OutcomeKind
from agentogami.hosts.custom_tools import CustomTools
from agentogami.testing.db import run_async


@pytest.fixture(autouse=True)
def _unconfined_runner(monkeypatch):
    """These tests exercise the tool's own semantics, so they opt in to the local, unconfined runner by name
    (agentogami/testing/custom_tools_local.py); production has no runner unless a confined one is configured."""
    from agentogami.testing.custom_tools_local import allow_unconfined
    allow_unconfined(monkeypatch)


HASH = 'sha256:' + 'b' * 64


def _bound(code, *, name='lookup', **options):
    manifest = {'name': name, 'version': 1, 'purpose': 'test', 'side_effects': False, 'secret_refs': [], 'egress': [],
                'dependencies': [], 'reads': [], 'writes': [], 'traces_to': []}
    [tool] = custom_tools.custom_tool(custom_tools.declaration_of(manifest, code, HASH))
    [bound] = CustomTools(**options).bind(None, (tool,))
    assert bound.spec == tool.spec, 'binding changes the body, never the declaration'
    return bound


def _call(bound, **args):
    return run_async(bound.fn(SimpleNamespace(prepared=SimpleNamespace(args=args)), None))


def test_the_tool_runs_in_its_own_process_and_answers_with_its_return_value():
    bound = _bound('import os\n\ndef lookup(order_id: int) -> dict:\n'
                   '    print("debug output never reaches the answer")\n'
                   '    return {"pid": os.getpid(), "id": order_id, "cwd": os.listdir(".")}\n')
    outcome = _call(bound, order_id=42)
    assert outcome.kind is OutcomeKind.SUCCESS, outcome
    result = outcome.model_result['result']
    assert result['id'] == 42 and result['pid'] != os.getpid() and result['cwd'] == []


def test_an_async_tool_is_awaited():
    bound = _bound('import asyncio\n\nasync def lookup(n: int) -> int:\n    await asyncio.sleep(0)\n    return n * 2\n')
    assert _call(bound, n=21).model_result == {'result': 42}


@pytest.mark.parametrize('text', ['\u00a0', '\u00e9', '\u2028', '\u2029', '\u0085', 'line\nbreak'])
def test_any_text_in_an_answer_is_the_answer_never_a_crash(text):
    """W7b review (2): an answer holding a line or paragraph separator (U+2028, U+2029, U+0085) or any non-ASCII text is
    still the answer: the child writes ASCII JSON, so the parent's line split never cuts it."""
    bound = _bound('def lookup(text: str) -> dict:\n    return {"echo": text, "len": len(text)}\n')
    outcome = _call(bound, text=text)
    assert outcome.kind is OutcomeKind.SUCCESS, outcome
    assert outcome.model_result == {'result': {'echo': text, 'len': len(text)}}


def test_an_error_in_the_tool_is_a_plain_failure_with_no_effect():
    bound = _bound('def lookup(order_id: int) -> dict:\n    raise LookupError(f"no order {order_id}")\n')
    outcome = _call(bound, order_id=7)
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE
    assert outcome.model_result == {'error': 'tool_failed', 'message': 'LookupError: no order 7'}


def test_a_library_missing_where_the_agent_runs_is_named():
    bound = _bound('import not_installed_anywhere\n\ndef lookup() -> int:\n    return 1\n')
    outcome = _call(bound)
    assert outcome.model_result['error'] == 'tool_failed'
    assert "No module named 'not_installed_anywhere'" in outcome.model_result['message']


def test_a_hung_tool_is_stopped_at_its_timeout_and_the_host_keeps_working():
    bound = _bound('def lookup() -> int:\n    while True:\n        pass\n', timeout_s=1.0)
    started = time.monotonic()
    outcome = _call(bound)
    assert time.monotonic() - started < 10
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE and outcome.model_result['error'] == 'tool_timeout'
    assert _call(_bound('def lookup() -> int:\n    return 1\n')).model_result == {'result': 1}


def test_a_crashing_tool_is_a_plain_failure():
    bound = _bound('import os\n\ndef lookup() -> int:\n    os._exit(3)\n')
    outcome = _call(bound)
    assert outcome.model_result['error'] == 'tool_crashed' and '3' in outcome.model_result['message']


def test_an_answer_over_the_cap_is_refused_whole():
    bound = _bound('def lookup() -> str:\n    return "x" * 3000\n', max_bytes=1000)
    outcome = _call(bound)
    assert outcome.model_result['error'] == 'tool_answer_too_large'


def test_the_tool_inherits_no_secret_from_the_host(monkeypatch):
    monkeypatch.setenv('AGENTOGAMI_TEST_API_KEY', 'synthetic-secret-value')
    monkeypatch.setenv('AGENTOGAMI_DATABASE_URL', 'postgresql://user:synthetic-password@db/x')
    monkeypatch.setenv('SHOP_TOKEN', 'synthetic-token')
    monkeypatch.setenv('LANG', 'C.UTF-8')
    bound = _bound('import os\n\ndef lookup() -> dict:\n    return dict(os.environ)\n')
    environment = _call(bound).model_result['result']
    assert 'synthetic' not in repr(environment)
    assert not any(name.startswith('AGENTOGAMI_') or 'TOKEN' in name or 'KEY' in name for name in environment)
    assert environment.get('LANG') == 'C.UTF-8' and 'PATH' in environment


@pytest.mark.skipif(os.name == 'nt', reason='process groups are POSIX')
def test_a_child_the_tool_started_is_stopped_with_it(tmp_path):
    marker = tmp_path / 'child.pid'
    code = ('import subprocess, sys, time\n\ndef lookup() -> int:\n'
            f'    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
            f'    open({str(marker)!r}, "w").write(str(child.pid))\n'
            '    while True:\n        time.sleep(0.01)\n')
    outcome = _call(_bound(code, timeout_s=1.0))
    assert outcome.model_result['error'] == 'tool_timeout'
    pid = int(marker.read_text())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        with open(f'/proc/{pid}/stat') as stat:
            if stat.read().split(')')[-1].split()[0] == 'Z':
                break   # killed, waiting for its new parent to reap it
    else:
        pytest.fail('the child the tool started outlived the tool: the whole process group must be stopped')
