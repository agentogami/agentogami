"""The diagnosis runs by default after a self-test that did not meet the gate, from the testing cap.

Tested by attack, with the host's parts scripted (a workspace ledger in memory, a report card, a critic): it never runs when the gate
was met or for a focused re-check; a cap that cannot hold it records the refusal in words and runs nothing more; a critic that flags
every failing case changes no report, total or gate (the module has no path to one); a replay never runs the critic twice. Offline."""
import ast
from pathlib import Path
from types import SimpleNamespace

from agentogami.capabilities.quality.critic_brief import Critique
from agentogami.capabilities.quality.findings import CriticFindings, Finding
from agentogami.hosts import quality_diagnosis
from agentogami.hosts.task_controls import TaskAllowanceEnded
from agentogami.testing.db import run_async

A, B = 'a' * 64, 'b' * 64


class Ledger:
    """The workspace store's event part (`_events`, `record_event`, `writer`), in memory."""
    def __init__(self):
        self.events = []

    def owned(self, actor, wid):
        return self

    def writer(self, wid):
        from contextlib import nullcontext
        return nullcontext()

    def _events(self, wid):
        return list(self.events)

    def record_event(self, wid, kind, payload, *, subject=None):
        self.events.append({'event_id': f'ev{len(self.events)}', 'type': kind, 'subject': subject, 'payload': payload})
        return self.events[-1]['event_id']


def card(*, eligible=False, focused=False, failed=2, incomplete=False):
    return {'incomplete': incomplete, 'totals': {'failed': failed, 'of': 5},
            'gates': {'eligible': eligible, **({'focused': True} if focused else {})}}


def flag(case):
    import json
    return Finding.model_validate_json(json.dumps({'category': 'verdict_looks_wrong', 'failed_check': 'The window was called unsupported.',
        'expected_vs_observed': 'campaign-rules.md states it.', 'cases': [case],
        'evidence': [{'case_version_id': case, 'quotes': ['Emails go out Tuesday to Thursday.']}],
        'hypothesis': 'The verdict is wrong.', 'proposal': {'kind': 'verdict_flag', 'reason': 'The document states the rule.'},
        'risk': 'None.'}))


class Improvement:
    def __init__(self, shown, *, refuse=None, task='task-1'):
        self.shown, self.refuse, self.task, self.critiques = shown, refuse, task, 0
        self.evaluation = SimpleNamespace(report_card=self._card)

    async def _card(self, actor, wid, evaluation_id):
        return self.shown

    async def improvement_task(self, actor, wid):
        return self.task

    async def critique(self, actor, wid, task, evaluation_id, *, diagnosis):
        assert diagnosis is True, 'the claim says that the platform looks, not a round'
        self.critiques += 1
        if self.refuse is not None:
            raise self.refuse
        found = CriticFindings(findings=(flag(A), flag(B)), uncovered=(), do_not_change=(A, B))
        return Critique(evidence_sha256='c' * 64, findings=found)

    async def second_look(self, actor, wid, task, evaluation_id, flagged):
        return []   # 's second look (test_quality_second_look): here no outcome, so the critic's flags stand


def diagnose(improvement, ledger):
    return run_async(quality_diagnosis.diagnose(improvement, ledger, 'owner', 'ws', 'eval-1'))


def test_it_never_runs_when_the_gate_was_met_for_a_focused_check_an_incomplete_run_or_no_failure():
    for shown in (card(eligible=True), card(focused=True), card(incomplete=True), card(failed=0)):
        ledger, improvement = Ledger(), Improvement(shown)
        assert diagnose(improvement, ledger) is None and improvement.critiques == 0 and ledger.events == [], shown


def test_a_missed_gate_is_diagnosed_once_and_the_brain_reads_it_compact():
    ledger, improvement = Ledger(), Improvement(card())
    found = diagnose(improvement, ledger)
    assert found['evaluation_id'] == 'eval-1' and improvement.critiques == 1
    shown = found['diagnosis']
    assert [item['category'] for item in shown['findings']] == ['verdict_looks_wrong'] * 2
    assert shown['do_not_change'] == [A, B] and shown['uncovered'] == []
    assert shown['findings'][0]['proposal'].startswith('the verdict looks wrong: ')
    assert diagnose(improvement, ledger) == found and improvement.critiques == 1, 'a replay never runs the critic twice'
    assert quality_diagnosis.diagnosis_of(ledger, 'ws', 'eval-1') == found


def test_a_cap_that_cannot_hold_it_records_the_refusal_in_words_and_runs_nothing_more():
    ledger, improvement = Ledger(), Improvement(card(), refuse=TaskAllowanceEnded('task allowance ended'))
    found = diagnose(improvement, ledger)
    assert 'diagnosis' not in found and found['refused'] and improvement.critiques == 1
    assert diagnose(improvement, ledger) == found and improvement.critiques == 1
    none = Improvement(card(), task=None)
    assert 'no improvement task' in diagnose(none, Ledger())['refused'] and none.critiques == 0


def test_a_flag_on_every_failing_case_changes_no_report_result_or_gate():
    """The module has no path to a report, an attempt, a case or a gate: it reads the report card and writes one ledger event."""
    source = Path(quality_diagnosis.__file__).read_text(encoding='utf-8')
    names = {node.attr for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Attribute)}
    assert not names & {'finish_attempt', 'complete', 'record_report', 'update', 'insert', 'execute'}, names
    ledger, improvement = Ledger(), Improvement(card())
    before = dict(improvement.shown)
    diagnose(improvement, ledger)
    assert improvement.shown == before and [event['type'] for event in ledger.events] == ['quality_diagnosis']


def test_the_brain_reads_the_diagnosis_or_pending_with_the_self_test():
    from agentogami.hosts.brain_home import _with_diagnosis
    latest = {'evaluation_id': 'eval-1', 'phase': 'completed', 'totals': {'failed': 2},
              'go_live': {'met': False, 'missed': ['overall']}}
    ledger = Ledger()
    assert run_async(_with_diagnosis(ledger, 'owner', 'ws', latest))['diagnosis'] == {'pending': True}
    met = {**latest, 'go_live': {'met': True, 'missed': []}}
    assert 'diagnosis' not in run_async(_with_diagnosis(ledger, 'owner', 'ws', met)), 'never for a met gate'
    focused = {**latest, 'go_live': {'met': False, 'missed': ['full_test']}}
    assert 'diagnosis' not in run_async(_with_diagnosis(ledger, 'owner', 'ws', focused))
    diagnose(Improvement(card()), ledger)
    shown = run_async(_with_diagnosis(ledger, 'owner', 'ws', latest))['diagnosis']
    assert shown['do_not_change'] == [A, B] and len(shown['findings']) == 2


def test_the_scanner_diagnoses_a_finished_job_and_a_diagnosis_failure_never_fails_the_drive(monkeypatch):
    from agentogami.hosts import quality_diagnosis as module
    from agentogami.hosts.quality_scan import QualityEvaluationScan as QualityScanner
    seen = []

    async def fake(host, products, actor, wid, evaluation_id):
        seen.append((actor, wid, evaluation_id))
        raise RuntimeError('the critic is down')
    monkeypatch.setattr(module, 'diagnose', fake)
    from agentogami.contracts import PrincipalKind
    owner = SimpleNamespace(kind=PrincipalKind.USER)

    class Authority:
        async def current(self, client, tenant, subject):
            return SimpleNamespace(principal=owner)
    scanner = object.__new__(QualityScanner)
    scanner.kernel = SimpleNamespace(composer=SimpleNamespace(_authority=Authority()))
    scanner.products = None
    job = SimpleNamespace(evaluation_id='eval-1', claim=SimpleNamespace(scope=SimpleNamespace(
        client_id='c', tenant_id='t', subject_id='u', workspace_id='ws')))
    monkeypatch.setattr('agentogami.hosts.brain_improvement.ImprovementHost', lambda *args: 'host')
    run_async(scanner._diagnose(job))
    assert seen == [(owner, 'ws', 'eval-1')]
