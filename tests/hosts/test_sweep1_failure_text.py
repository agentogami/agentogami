"""Bug-class sweep 1, P58: a reason the brain or the client must act on is read whole.

R7 run 1: the status line cut a failure reason mid-sentence (fixed in 11A for that one line). The sweep found the same cut at
every other place a refusal or a failure reason is clipped to 200-400 characters before the brain or the client reads it:
the last sentence of a rule message is the one that names the fix. Each test feeds a reason longer than the old cut whose
LAST words matter, and a list longer than its cap, and asserts the end of the text and the "and N more" survive."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentogami.contracts import AgentSpec, SpecRef, SpecRejected
from agentogami.hosts import brain_designer_ops as engine
from brain import designer_ops as ops

END = ' THE-LAST-WORDS-NAME-THE-FIX.'
LONG = 'This rule is long because it explains itself. ' * 12            # about 550 characters, past every old cut


def _spec():
    return AgentSpec.model_validate(engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000).spec)


def _purpose():
    return ops.OpsRequest.model_validate({'ops': [{'op': 'set_purpose', 'text': 'Answer questions.',
        'evidence': {'kind': 'client_words', 'text': 'x'}}]})


# designer ops: the findings the brain fixes its next batch from -----------------------------------------------------------
def test_a_validation_finding_keeps_its_last_sentence_and_a_capped_list_says_how_many_more():
    def validate(spec):
        return [{'rule': f'r{n}', 'where': 'spec', 'message': LONG + END, 'hint': 'fix it'} for n in range(11)]
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(_spec(), _purpose(), validate=validate)
    findings = refused.value.findings
    assert len(findings) == 9 and all(f['message'].endswith(END) for f in findings[:8])
    assert findings[8]['rule'] == 'more' and findings[8]['message'].startswith('and 3 more')
    exact = [{'rule': 'r', 'where': 'spec', 'message': 'm'} for _ in range(8)]
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(_spec(), _purpose(), validate=lambda spec: exact)
    assert len(refused.value.findings) == 8, 'a list that fits says nothing about more'


def test_a_refused_operation_keeps_its_whole_reason_and_a_long_list_of_names_says_how_many_more():
    known = tuple(('menu', f'{n:064x}', f'https://cafe.example/page-{n:02d}') for n in range(13))
    request = ops.OpsRequest.model_validate({'ops': [{'op': 'add_knowledge', 'index': 'menu',
        'sources': ['https://cafe.example/nope'], 'evidence': {'kind': 'client_words', 'text': 'x'}}]})
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(_spec(), request, defaults=ops.Defaults(embedding_model='m:embed', knowledge_sources=known))
    [finding] = refused.value.findings
    assert 'https://cafe.example/page-09' in finding['message'] and 'page-10' not in finding['message']
    assert finding['message'].endswith(' and 3 more') and len(finding['message']) > 300


def test_the_deployments_own_refusals_are_read_whole():
    from agentogami.hosts.brain_designer_tools import designer_hooks
    models = {'main': SimpleNamespace(model='m:main', max_output_tokens=10)}
    client = SimpleNamespace(spec=SimpleNamespace(models=models, tools=SimpleNamespace(modules=()),
        budget=SimpleNamespace(per_run=None, currency='USD')), deploy=SimpleNamespace(mcp={'wiki': object()}))

    def bounded(draft, _preparing_target=False):
        raise SpecRejected({'refusals': [LONG + END, 'second']})
    defaults, validate, _ = designer_hooks(SimpleNamespace(routes=SimpleNamespace(bounded=bounded), client=client))
    assert defaults.mcp_servers == ('wiki',)
    [first, second] = validate(SimpleNamespace(capabilities=()))   # a real draft (an AgentSpec) always has capabilities; S1 reads them
    assert first['message'].endswith(END) and second['message'] == 'second'


# the improvement tools and the candidate editor ---------------------------------------------------------------------------
def test_a_host_refusal_of_the_improvement_tools_is_read_whole_and_a_blank_one_names_its_class():
    from agentogami.hosts.brain_improvement import refusal_text
    assert refusal_text(ValueError(LONG + END)).endswith(END)
    assert refusal_text(ValueError(' \n ')) == 'ValueError'


def test_edit_candidate_answers_its_whole_refusal():
    from agentogami.capabilities.quality.candidate_tools import make_candidate_tool

    class Publication:
        async def edit_candidate(self, action):
            raise ValueError(LONG + END)
    binding = make_candidate_tool(Publication(), idempotency_window_s=60)
    outcome = asyncio.run(binding.fn(object(), object()))
    assert outcome.model_result.endswith(END)


# the build tool ---------------------------------------------------------------------------------------------------------
def test_a_refused_registration_names_every_shown_refusal_whole_and_how_many_more():
    from agentogami.hosts.buildspec_destination import _build_refusal
    shown = _build_refusal({'refusals': [f'{n} ' + LONG + END for n in range(7)]})
    assert shown.count(END) == 5 and shown.endswith('; and 2 more')
    assert _build_refusal({'refusals': []}) == 'build refused: the spec was refused'
    assert _build_refusal({'refusals': ['only one']}) == 'build refused: only one'


# the sandbox test run ---------------------------------------------------------------------------------------------------
def test_a_failing_test_run_keeps_the_end_of_its_traceback(tmp_path):
    from brain.ext.scaffold import run_sandbox_tests
    from brain.ext import scaffold_sandbox as seam
    from tests.test_scaffold_sandbox import _scaffolded
    traceback = 'Traceback (most recent call last):\n' + '  File "tool.py", line 1, in run\n    x()\n' * 220 + \
        'AssertionError: price 7 != 8'

    class Failing:
        tier = seam.SandboxTier.CONTAINER

        async def run(self, command, *, timeout_s=None):
            return SimpleNamespace(exit_code=1, stdout='', stderr=traceback)
    store, ws = _scaffolded(tmp_path)
    out = asyncio.run(run_sandbox_tests(Failing(), store, ws, 'lookup_order'))
    assert out['ok'] is False and len(traceback) > 2000
    assert out['error'].endswith('AssertionError: price 7 != 8'), 'the assertion is the last line of a traceback'
    assert out['error'].startswith('Traceback (most recent call last):') and 'TRUNCATED' in out['error']
    assert len(out['error']) < 2400
    short = asyncio.run(run_sandbox_tests(SimpleNamespace(tier=seam.SandboxTier.CONTAINER, run=_short), store, ws, 'lookup_order'))
    assert short['error'] == 'boom'


async def _short(command, *, timeout_s=None):
    return SimpleNamespace(exit_code=1, stdout='', stderr='boom')


# the connector import --------------------------------------------------------------------------------------------------
def test_a_connector_import_refusal_is_read_whole(tmp_path):
    from brain.connector_drafts import BrainConnectorDestination
    from brain.ext.workspace import WorkspaceStore
    store = WorkspaceStore(tmp_path / 'workspaces')
    ws = store.create()

    class SpecImportError(Exception):
        pass

    class Importer:
        pass
    Importer.SpecImportError = SpecImportError

    def refuse(text, source_url=None):
        raise SpecImportError(LONG + END)
    Importer.from_openapi = staticmethod(refuse)
    destination = BrainConnectorDestination(SimpleNamespace(store=store, workspace_id=ws, _status=lambda wid: None), Importer)
    args = {'name': 'orders', 'source': 'openapi', 'text': 'not a document'}

    class Prepared:
        tool, tool_version = 'propose_connector', '1'

        def __init__(self):
            self.resource_key, self.args = destination.resource(), args
            self.preconditions = destination.preconditions()

        def model_dump(self, mode='json'):
            return {'args': args}
    action = SimpleNamespace(prepared=Prepared(), idempotency_key='k1')
    outcome = destination.execute(action)
    assert json.loads(outcome.model_result)['error'].endswith(END)


# the client's go-live reasons ------------------------------------------------------------------------------------------
def test_the_clients_go_live_reasons_are_read_whole(tmp_path, monkeypatch):
    from agentogami.hosts import golive_deployer
    from agentogami.hosts.blueprint import _live_step
    from agentogami.hosts.golive import GoLive
    from agentogami.hosts.golive_spool import REQUESTS, atomic_write
    # a refusal the deployer wrote for a request
    golive = object.__new__(GoLive)
    golive.root = tmp_path
    (tmp_path / REQUESTS).mkdir(parents=True)
    atomic_write(tmp_path / REQUESTS / 'refused-gl-1.json', json.dumps({'reason': LONG + END}))
    assert golive._refusal('gl-1').endswith(END)
    # the failed state the deployer writes
    written = []
    deployer = object.__new__(golive_deployer.Deployer)
    deployer._write_state = written.append
    deployer._base_state = lambda request, agent: {}
    deployer.done = tmp_path / 'done'
    deployer._failed(SimpleNamespace(request_id='gl-2', workspace_id='ws_1'), LONG + END, {})
    assert written[0]['reason'].endswith(END)
    assert json.loads((deployer.done / 'gl-2.failed').read_text())['reason'].endswith(END), 'kept for the conversation too'
    # the last line of a docker message, with a value-looking assignment masked
    assert golive_deployer._tail('first\n' + LONG + END + ' TOKEN_VALUE=hunter2').endswith(END + ' TOKEN_VALUE=…')
    # a refusal that lists names says how many more, never a name cut in half
    assert golive_deployer._listed(['a.example', 'b.example']) == 'a.example, b.example'
    many = [f'host{n}.example.com' for n in range(11)]
    assert golive_deployer._listed(many) == ', '.join(many[:8]) + ' and 3 more'
    # the review step's sentence
    spec = SpecRef(client_id='c1', name='orders', version='v2', spec_hash='a' * 64)
    monkeypatch.setattr('agentogami.hosts.delivery_receipt.delivered', lambda *args, **kwargs: True)
    monkeypatch.setattr('agentogami.hosts.live_fact.stop_requested', lambda *args, **kwargs: False)   # R2-3: no ledger here
    monkeypatch.setattr('agentogami.hosts.delivery_receipt.receipt_state',
                        lambda *args, **kwargs: {'image_digest': '', 'provider': '', 'created_at': '', 'local': True})
    products = SimpleNamespace(owned=lambda principal, wid: object())
    serving = SimpleNamespace(spec_ref=spec, status='failed', reason=LONG + END, kind='serve', serving=None)   # a ServeState's own fields
    step = _live_step(products, object(), 'ws_000000000000', {'ref': spec.model_dump(mode='json')}, False, serving)
    assert step.summary.endswith(END) and step.summary.startswith('Going live failed: ')
