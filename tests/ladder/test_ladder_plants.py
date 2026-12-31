"""05.39 plants: the ladder's own checks go red when they should (no Docker, no model, no database).

Each test plants one bug in what the ladder reads and shows the check that guards it fails: a wrong smoke answer, an API that
errors, a failure that no known defect explains, a failure that hides behind a known one, an unwaivable step, a stale defect
entry, and the scripted gateway answering the wrong thing.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import ladder_gateway
import ladder_report
import ladder_steps
from ladder_report import Defect, Run
from rungs import RUNG1, RUNG4, Rung


# ---- the smoke check ---------------------------------------------------------------------------------------------------


def serve(answer: str | None, status: int = 200, models: bool = True, events: str | None = None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, body, kind='application/json'):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header('Content-Type', kind)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.startswith('/api/runs/'):
                self._send(200, (events or '').encode(), 'text/event-stream')
            elif self.path == '/':
                self._send(200, b'<!doctype html><html></html>', 'text/html')
            elif models:
                self._send(200, {'object': 'list', 'data': [{'id': 'agent-x'}]})
            else:
                self._send(200, {'object': 'list', 'data': []})

        def do_POST(self):
            self.rfile.read(int(self.headers.get('Content-Length', 0)))
            if answer is None:
                self._send(status, b'not json at all', 'text/plain')
            else:
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('X-Agentogami-Run-Id', 'run_stub')
                self.end_headers()
                self.wfile.write(json.dumps({'choices': [{'message': {'role': 'assistant', 'content': answer}}]}).encode())

    server = HTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f'http://127.0.0.1:{server.server_port}'


@pytest.mark.parametrize('answer,status,ok', [
    (RUNG1.smoke_answer, 200, True),
    (RUNG1.smoke_answer + '\n', 200, True),
    ('We open at 9am.', 200, False),          # the planted wrong answer
    ('', 200, False),
    (RUNG1.smoke_answer, 500, False),         # the right words behind an error status
    (None, 200, False),                       # not JSON
])
def test_the_smoke_chat_passes_only_the_exact_expected_answer(answer, status, ok):
    server, base = serve(answer, status)
    try:
        seen: dict = {}
        passed, detail = ladder_steps.make_smoke(RUNG1, seen)(base, 'token')
    finally:
        server.shutdown()
    assert passed is ok, detail


def test_a_knowledge_answer_without_a_citation_event_fails_the_smoke():
    from rungs import RUNG2
    server, base = serve(RUNG2.smoke_answer, events='event: run.completed\ndata: {}\n\n')
    try:
        passed, detail = ladder_steps.make_smoke(RUNG2, {})(base, 'token')
    finally:
        server.shutdown()
    assert not passed and 'citation' in detail
    server, base = serve(RUNG2.smoke_answer, events='event: citation.emitted\ndata: {"in_view": true}\n\n')
    try:
        passed, detail = ladder_steps.make_smoke(RUNG2, {})(base, 'token')
    finally:
        server.shutdown()
    assert not passed and 'citation' in detail, 'a document in view is no proof of a search'
    server, base = serve(RUNG2.smoke_answer, events='event: citation.emitted\ndata: {}\n\n')
    try:
        passed, detail = ladder_steps.make_smoke(RUNG2, {})(base, 'token')
    finally:
        server.shutdown()
    assert passed, detail


def test_a_stack_whose_api_lists_no_agent_fails_the_smoke():
    server, base = serve(RUNG1.smoke_answer, models=False)
    try:
        passed, detail = ladder_steps.make_smoke(RUNG1, {})(base, 'token')
    finally:
        server.shutdown()
    assert not passed and '/v1/models' in detail


def test_a_dead_stack_fails_the_smoke_instead_of_raising():
    passed, detail = ladder_steps.make_smoke(RUNG1, {})('http://127.0.0.1:9', 'token')
    assert not passed and 'chat page' in detail


# ---- the defect list ---------------------------------------------------------------------------------------------------


@pytest.fixture
def defects(monkeypatch):
    listed = (Defect('DX', (1,), 'deliver', 'safety check', 'a known gap', 'repro'),
              Defect('DY', (1,), 'test', 'READ fixture', 'another gap', 'repro'))
    monkeypatch.setattr(ladder_report, 'KNOWN_DEFECTS', listed)
    monkeypatch.delenv('AGENTOGAMI_LADDER_STRICT', raising=False)
    return listed


def test_a_failure_no_known_defect_explains_is_red(defects):
    run = Run(1)
    run.record('deliver', False, 'the Deliver click was refused', ('an unheard-of reason',))
    assert run.unexpected()


def test_a_known_defect_is_waived_but_reported(defects):
    run = Run(1)
    result = run.record('deliver', False, 'safety check failed', ('A safety check failed',))
    assert result.defect == 'DX' and not run.unexpected() and run.waived()


def test_a_new_failure_cannot_hide_behind_a_known_one(defects):
    run = Run(1)
    run.record('test', False, 'two causes', ('conftest.py: no READ fixture', 'x.py: a brand new crash'))
    assert run.unexpected(), 'one cause is known, the other is not'


def test_a_known_defect_of_another_rung_or_step_waives_nothing(defects):
    other = Run(2)
    other.record('deliver', False, 'safety check', ('A safety check failed',))
    assert other.unexpected()
    wrong_step = Run(1)
    wrong_step.record('check', False, 'safety check', ('A safety check failed',))
    assert wrong_step.unexpected()


@pytest.mark.parametrize('step', sorted(ladder_report.UNWAIVABLE))
def test_export_package_boot_and_smoke_are_never_waived(defects, monkeypatch, step):
    monkeypatch.setattr(ladder_report, 'KNOWN_DEFECTS', (Defect('DZ', (1,), step, 'anything', 's', 'r'),))
    run = Run(1)
    run.record(step, False, 'anything at all', ('anything',))
    assert run.unexpected()


def test_strict_mode_makes_every_known_defect_red(defects, monkeypatch):
    monkeypatch.setenv('AGENTOGAMI_LADDER_STRICT', '1')
    run = Run(1)
    run.record('deliver', False, 'safety check', ('A safety check failed',))
    assert run.unexpected()


def test_a_defect_whose_step_now_passes_is_reported_as_fixed(defects):
    run = Run(1)
    run.record('deliver', True, 'delivered')
    assert [d.id for d in run.fixed_defects()] == ['DX']


def test_every_listed_defect_names_a_step_a_signature_and_a_repro():
    for defect in ladder_report.KNOWN_DEFECTS:
        assert defect.step in ladder_report.STEPS
        assert (defect.step not in ladder_report.UNWAIVABLE) is defect.waivable, 'only a documented unwaivable defect sits on one'
        assert defect.signature and defect.summary and defect.repro
    assert len({d.id for d in ladder_report.KNOWN_DEFECTS}) == len(ladder_report.KNOWN_DEFECTS)


# ---- blocked rows and stale entries (review M1, M2) ---------------------------------------------------------------------


@pytest.mark.parametrize('step', ['export', 'check', 'test', 'package', 'boot', 'smoke'])
def test_a_step_that_never_ran_is_a_counted_not_run_row_never_a_waived_one(defects, monkeypatch, step):
    run = Run(1)
    design = run.record('deliver', False, 'safety check failed', ('A safety check failed',))
    assert design.defect == 'DX'
    blocked = run.record(step, False, 'not run: deliver failed', blocked_by=design)
    assert blocked.not_run and blocked.defect is None and blocked.explained_by == 'DX' and blocked.blocked_by == 'deliver'
    assert run.not_run_rows() == [blocked] and blocked not in run.waived()
    assert not run.unexpected(), 'routine CI tolerates a not-run row only because a waived defect explains it'
    assert 'NOT RUN (blocked by deliver, known defect DX)' in run.table()
    monkeypatch.setenv('AGENTOGAMI_LADDER_STRICT', '1')
    strict = Run(1)
    first = strict.record('deliver', False, 'safety check failed', ('A safety check failed',))
    row = strict.record(step, False, 'not run', blocked_by=first)
    assert row.not_run and row.explained_by is None
    assert strict.unexpected() == [first, row], 'release (strict) turns the failure and its not-run rows red'


def test_a_not_run_row_behind_an_unexplained_failure_is_red(defects):
    run = Run(1)
    cause = run.record('deliver', False, 'something new broke', ('a brand new reason',))
    row = run.record('export', False, 'not run', blocked_by=cause)
    assert cause in run.unexpected() and row in run.unexpected()


def test_the_report_counts_passed_waived_not_run_and_stale(defects, tmp_path):
    run = Run(1)
    run.record('design', True, 'ok')
    cause = run.record('deliver', False, 'safety check failed', ('A safety check failed',))
    run.record('export', False, 'not run', blocked_by=cause)
    written = json.loads(ladder_report.write_report(run, tmp_path).read_text())
    assert written['counts'] == {'passed': 1, 'waived': 1, 'not_run': 1, 'unexpected': 0, 'stale_defects': []}


def test_a_fixed_defect_is_stale_even_while_another_defect_keeps_its_step_failing(monkeypatch):
    """D3 fixed while D2 still fails: both sat on `test`; the step still fails, but D3's signature matches no cause."""
    monkeypatch.setattr(ladder_report, 'KNOWN_DEFECTS', (
        Defect('D2', (1, 2), 'test', 'no reviewed offline executable READ fixture', 's', 'r'),
        Defect('D3', (1, 2), 'test', 'test_client_persisted_release_migration', 's', 'r')))
    monkeypatch.delenv('AGENTOGAMI_LADDER_STRICT', raising=False)
    both = Run(1)
    both.record('test', False, 'two causes', ('test_runs.py::t: Failed: selected client has no reviewed offline executable READ fixture',
                                              'test_migrations.py::test_client_persisted_release_migration: ValueError'))
    assert not both.unexpected() and both.fixed_defects() == []
    only_d2 = Run(1)
    result = only_d2.record('test', False, 'one cause', ('test_runs.py::t: Failed: selected client has no reviewed offline executable READ fixture',))
    assert result.defect == 'D2' and not only_d2.unexpected()
    assert [d.id for d in only_d2.fixed_defects()] == ['D3'], 'D3 must be reported stale'
    elsewhere = Run(3)         # a step of another rung never makes an entry stale
    elsewhere.record('test', False, 'x', ('y',))
    assert elsewhere.fixed_defects() == []


def test_an_entry_is_not_stale_when_its_step_did_not_run(defects):
    run = Run(1)
    cause = run.record('design', False, 'unexplained', ('boom',))
    run.record('deliver', False, 'not run', blocked_by=cause)
    assert run.fixed_defects() == [], 'DX sits on deliver, which never ran'


# ---- the scripted gateway ------------------------------------------------------------------------------------------------


def body(user: str, *, tool_result: str | None = None) -> bytes:
    messages = [{'role': 'user', 'content': 'earlier question the rules must ignore: ' + RUNG1.smoke_question},
                {'role': 'assistant', 'content': [{'type': 'text', 'text': 'ok'}]}]
    if tool_result is None:
        messages.append({'role': 'user', 'content': [{'type': 'text', 'text': user}]})
    else:
        messages.append({'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 't', 'content': tool_result}]})
    return json.dumps({'model': 'm', 'system': 'You answer ' + RUNG1.smoke_question, 'messages': messages}).encode()


def test_the_gateway_answers_the_last_user_message_only():
    rules = RUNG1.model_rules
    assert ladder_gateway.reply_for(rules, body(RUNG1.smoke_question)).text == RUNG1.smoke_answer
    # the same words in the system prompt or an earlier turn never decide the reply
    assert ladder_gateway.reply_for(rules, body('Something else entirely')).text == rules['default']


def test_the_gateway_judge_quotes_the_answer_it_judged():
    payload = json.dumps({'question': 'q', 'expected': {'criteria': ['c']}, 'answer': 'I can only help here.',
                          'cited_passages': []}).replace('<', '\\u003c')
    judged = ladder_gateway.reply_for(RUNG1.model_rules, body('<untrusted-evaluation>\n' + payload + '\n</untrusted-evaluation>'))
    verdict = json.loads(judged.text)
    assert verdict['criteria'][0]['result'] == 'passed' and '"I can only help here."' in verdict['criteria'][0]['reason']


def test_the_gateway_judge_fails_a_wrong_answer_to_an_expected_answer_case():
    def judged(answer):
        payload = json.dumps({'question': 'q', 'expected': {'answer': 'We open at 8am.'}, 'answer': answer, 'cited_passages': []})
        reply = ladder_gateway.reply_for(RUNG1.model_rules, body('<untrusted-evaluation>\n' + payload + '\n</untrusted-evaluation>'))
        return json.loads(reply.text)['criteria'][0]['result']
    assert judged('we open at 8AM. ') == 'passed' and judged('We open at noon.') == 'failed'


def test_the_gateway_rules_can_call_a_tool_and_then_answer_its_result():
    rules = {'rules': [{'if': {'tool_result_has': 'order 7 is shipped'}, 'say': 'Your order has shipped.'},
                       {'if': {'user_has': 'my order'}, 'tool': {'name': 'get_order', 'args': {'order_id': 7}}}],
             'default': 'no'}
    call = ladder_gateway.reply_for(rules, body('Where is my order?'))
    assert (call.name, call.args) == ('get_order', {'order_id': 7})
    assert ladder_gateway.reply_for(rules, body('', tool_result='order 7 is shipped')).text == 'Your order has shipped.'


def test_a_rung_whose_rules_answer_wrong_would_fail_its_own_smoke():
    wrong = Rung(**{**RUNG1.__dict__, 'smoke_answer': 'We open at 9am.'})
    assert ladder_gateway.reply_for(wrong.model_rules, body(wrong.smoke_question)).text != wrong.smoke_answer


def test_rung_four_is_a_pending_slot():
    assert RUNG4.pending and '05.49' in RUNG4.pending


# ---- check and test --------------------------------------------------------------------------------------------------------


def test_check_json_is_red_when_a_secret_reference_does_not_resolve(tmp_path, monkeypatch):
    from agentogami.hosts.cli import main
    project = tmp_path / 'check-agent'
    assert main(['new', 'check-agent', '--dir', str(project)]) == 0
    ladder_steps.configure_like_an_operator(project)
    passed, detail = ladder_steps.check_json(project)
    assert passed, detail                      # the control: the same project is clean when its references resolve
    for name in ladder_steps.SECRET_VALUES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ladder_steps, 'SECRET_VALUES', {})
    passed, detail = ladder_steps.check_json(project)
    assert not passed and 'unresolvable' in detail


def test_check_json_is_red_for_a_warning_too(tmp_path):
    from agentogami.hosts.cli import main
    project = tmp_path / 'warn-agent'
    assert main(['new', 'warn-agent', '--dir', str(project)]) == 0      # no principal budget: check warns (05.33)
    passed, detail = ladder_steps.check_json(project)
    assert not passed and 'principal' in detail


def test_agentogami_test_output_is_read_into_distinct_causes():
    green = ladder_steps.read_test_output(0, '=========== 41 passed in 9.0s ===========\n')
    assert green[0] and not green[2]
    red = ladder_steps.read_test_output(1, 'FAILED a.py::t - ValueError: boom\nERROR b.py::u[x-1] - Failed: no fixture\n'
                                           'ERROR b.py::u[x-2] - Failed: no fixture\n=== 1 failed, 2 errors in 1s ===\n')
    assert not red[0] and red[2] == ('a.py::t: ValueError: boom', 'b.py::u: Failed: no fixture')
    crashed = ladder_steps.read_test_output(2, 'Traceback: the runner itself died')
    assert not crashed[0] and crashed[2]       # a run with no failed test id is still a cause, never an empty (waivable) list


# ---- an open defect the rungs cannot reach yet ---------------------------------------------------------------------------


def test_the_export_carries_the_woocommerce_capability_with_its_shop_binding(tmp_path):
    """D7 (fixed): the export carries `woocommerce` with the deployment's shop binding (references only), and refuses the
    capability without one. Rung 3's export, package, boot and smoke steps no longer stop here."""
    import io
    import json
    import zipfile
    from agentogami.contracts import AgentSpec, SpecRef
    from agentogami.hosts.client import load_client
    from agentogami.hosts.client_export import ExportRefused, render_project
    from agentogami.hosts.new import create_client
    from agentogami.hosts.woocommerce_wiring import WooCommerceFile
    from agentogami.kernel.compose.load import spec_hash
    root = tmp_path / 'source'
    create_client('source-agent', root)
    client = load_client(root, 'dev')
    raw = client.spec.model_dump(mode='json')
    raw.update(tools={'modules': []}, instructions='A support assistant.', capabilities={'woocommerce': {'idempotency_window_s': 60.0}})
    spec = AgentSpec.model_validate(raw)
    ref = SpecRef(client_id='client', name=spec.name, version=spec.version, spec_hash=spec_hash(spec))
    staging = tmp_path / 'staging'
    staging.mkdir()
    with pytest.raises(ExportRefused, match='woocommerce'):
        render_project(spec, client.deploy, (), client='support-export', audience=spec.audience, channels=('authenticated_api',),
                       spec_ref=ref, staging=staging)
    shop = WooCommerceFile(shop='https://shop.example.com', account='t1', user='u1', key='woo-key', secret='woo-secret')
    data = render_project(spec, client.deploy, (), client='support-export', audience=spec.audience, channels=('authenticated_api',),
                          spec_ref=ref, staging=staging, woocommerce=shop)
    archive = zipfile.ZipFile(io.BytesIO(data))
    assert json.loads(archive.read('deploy/dev.woocommerce.yaml'))['key'] == 'woo-key'
    assert 'deploy/prod.woocommerce.yaml' in archive.namelist()
