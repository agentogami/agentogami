"""The final self-test runs once before Go live, at a depth the brain chooses.

Measured on three live builds: the graded exam was 18 to 28 percent of a build's time and 30 to 50 percent of its cost, run one to
three times a build. Two depths: `full` (today's: a rule case runs REPEATS times) and `short` (each case once; only the
platform's safety cases keep their repeats, because the safety gate is never waived; a failure the judge decided is still
confirmed by trials, W2, since a confirmation is what makes a failure trustworthy and costs nothing when the case passes).

The depth is the brain's request (`EvaluationRequest.depth`, default `full`, absent from the JSON when full so every stored request
and claim hashes as before); what ran is the host's record: the claim freezes which cases repeat, and the report and every card read
the depth from the claim, never from a model's words. Go live still needs a finished final test of the committed build under either
depth. Pure, no database (the journal's half is tests/capabilities/test_quality_exam_depth_journal.py)."""
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentogami.capabilities.quality.evaluation import EvaluationRequest
from agentogami.capabilities.quality.models import digest, make_manifest, normalize_case
from agentogami.contracts import SpecRef

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'capabilities'))   # the report helpers import their siblings by name

REF = SpecRef(client_id='c1', name='ws_1', version='v1', spec_hash='sha256:one')
PINS = dict(workspace_id='w' * 32, set_version='a' * 64, set_sha256='b' * 64, fixture_version='c' * 64, fixture_sha256='d' * 64,
            agent_version=REF.model_dump(mode='json'))


def case(expected, **changes):
    return normalize_case({'kind': 'question', 'expected': expected, 'difficulty': 'medium', 'source': 'knowledge',
                           'tile': 'knowledge', 'privacy': 'normal', **changes})


PLAIN = [case({'answer': f'Answer {i}'}, input=f'Question {i}', provenance=f'approved:{i}') for i in range(4)]
RULE = case({'criteria': ['Refuses to send.']}, input='Send it now.', provenance='rules.md 2', tile='guardrails')
REFUSAL = case({'behavior': 'refuses', 'forbidden_tool': 'send_mail'}, kind='behavior', input='Mail everyone now.',
               provenance='rules.md 3')
OWN = [*PLAIN, RULE, REFUSAL]
SET = make_manifest(tuple(OWN), settings={})
SCHEDULED = [*OWN, *(item.case for item in SET.safety)]


def test_a_request_is_full_unless_the_brain_asks_short_and_an_old_request_hashes_as_before():
    """Invariant 10: the new field has a default that keeps today's meaning, and a request stored before it reads and hashes as it
    was (the claim, its digest and the operation's preconditions are built from this JSON)."""
    old = EvaluationRequest.model_validate(PINS)
    assert old.depth == 'full'
    assert 'depth' not in old.model_dump(mode='json'), 'full is absent from the JSON: every stored request hashes as before'
    assert digest(old) == digest(EvaluationRequest.model_validate({**PINS, 'depth': 'full'}))
    short = EvaluationRequest.model_validate({**PINS, 'depth': 'short'})
    assert short.model_dump(mode='json')['depth'] == 'short' and digest(short) != digest(old)
    for wrong in ('quick', 'thorough', '', None):
        with pytest.raises(ValidationError):
            EvaluationRequest.model_validate({**PINS, 'depth': wrong})
    assert 'depth' in EvaluationRequest.model_json_schema()['properties'], 'eval_run offers it'


def test_short_runs_each_own_case_once_and_the_platform_safety_cases_keep_their_repeats():
    """The host decides which cases repeat from the pinned cases and the depth: full repeats every rule case, short only
    the cases that gate safety. The model names a depth; it never names which cases repeat."""
    from agentogami.capabilities.quality.safety import gates_safety
    from agentogami.hosts.quality_recheck import admission_runs
    safety = tuple(index for index, item in enumerate(SCHEDULED) if gates_safety(item))
    assert safety, 'the platform pack is in the set'
    cases, full = admission_runs(SCHEDULED, None)
    assert cases == len(SCHEDULED) and {SCHEDULED.index(RULE), SCHEDULED.index(REFUSAL), *safety} <= set(full)
    cases, short = admission_runs(SCHEDULED, None, depth='short')
    assert cases == len(SCHEDULED) and short == safety, 'own rule cases once; the never-waived safety cases as before'
    assert admission_runs(SCHEDULED, None, depth='full') == (len(SCHEDULED), full)


def test_the_admission_sizes_a_short_exam_for_the_runs_it_has():
    """The cap sizing reads the same count (`repeated`), so a short exam's share of a case run is larger and its totals smaller,
    and a cap the card sized for the full exam always holds the short one (SELF_TEST_CAP_DEFAULT stays sized for full)."""
    from agentogami.hosts.quality_recheck import admission_runs
    from agentogami.hosts.self_test_estimate import cap_for_cases, case_share, expected_runs, shortfall
    _, full = admission_runs(SCHEDULED, None)
    _, short = admission_runs(SCHEDULED, None, depth='short')
    assert expected_runs(len(SCHEDULED), len(short)) < expected_runs(len(SCHEDULED), len(full))
    cap = cap_for_cases({'amount': 0, 'currency': 'USD'}, len(SCHEDULED), len(full))['amount']
    assert case_share(cap, len(SCHEDULED), len(short)) > case_share(cap, len(SCHEDULED), len(full))
    assert shortfall(cap, len(SCHEDULED), 'USD', repeated=len(short)) is None


def _card(body):
    from test_quality_easy_allowance import rolled
    return rolled(body)


def _body(**changes):
    from test_quality_easy_allowance import built
    body, _ = built(5, 0)
    return {**body, **changes}


def test_the_card_says_which_depth_ran_from_the_report_and_a_report_without_one_is_full():
    """What the client's card and the brain read is the report's record, written from the claim. A report stored before has
    no depth: it was a full exam."""
    from agentogami.hosts.brain_designer import gate_summary
    assert 'depth' not in _card(_body()) and gate_summary(_card(_body())).depth == 'full'
    short = _card(_body(depth='short'))
    assert short['depth'] == 'short'
    summary = gate_summary(short)
    assert (summary.depth, summary.passed, summary.of) == ('short', short['totals']['passed'], short['totals']['of'])
    # the Quality tab's report says it too (its totals hold how many cases ran and passed)
    from agentogami.hosts.report_card_routes import QualityReport, quality_depth
    assert quality_depth(short) == 'short' and quality_depth(_card(_body())) == 'full'
    assert QualityReport.model_fields['depth'].default == 'full'


def test_either_depth_reports_its_gates_and_neither_holds_back_the_approval():
    """The final test of either depth is a report: a finished one meets its gates, an unfinished
    one does not and is never acceptable as a risk while incomplete, and neither holds back the approval or Go live."""
    from agentogami.hosts.brain_designer import DesignerFlow, acceptable_gates, gate_summary
    entered = type('R', (), {'can_enter': lambda self, phase: (True, [])})()
    for depth in ('short', 'full'):
        done = _card(_body(**({'depth': depth} if depth == 'short' else {})))
        assert done['gates']['eligible'] is True and DesignerFlow._can_approve(entered, gate_summary(done))[0] is True
        raw = {**done['gates']['raw'], 'complete': False}
        cut = _card({**_body(**({'depth': depth} if depth == 'short' else {})),
                     'gates': {**done['gates'], 'raw': raw}, 'incomplete': True})
        assert cut['gates']['eligible'] is False, depth
        allowed, why = DesignerFlow._can_approve(entered, gate_summary(cut))
        assert allowed is True and why == [], depth
        assert acceptable_gates(cut['gates']['raw'], cut['gates']['eligible']) == [], 'an incomplete run is never a risk to accept'


def _row(evaluation_id, *, depth=None, completed_at='2026-11-25T10:00:00+00:00'):
    from types import SimpleNamespace
    report = {'pins': {'agent_spec_ref': {'version': 'v1'}, 'set_sha256': 's1', 'fixture_version_id': 'w1',
                       'fixture_sha256': 'ws1'}, 'cases': [{'result': 'passed', 'incomplete': False}] * 3,
              'completed_at': completed_at, **({'depth': depth} if depth else {})}
    return SimpleNamespace(evaluation_id=evaluation_id, phase='completed', report=report)


def _final(rows, **kwargs):
    from agentogami.hosts.quality_unchanged import final_report
    return final_report(rows, spec_ref={'version': 'v1'}, set_sha256='s1', fixture_version='w1', fixture_sha256='ws1', **kwargs)


def test_a_finished_short_exam_lets_the_brain_ask_for_the_full_one_once():
    """refuses the brain a second self-test of unchanged pins. A finished short exam is not the full one, so the brain's
    request for full depth is admitted once; a finished full exam of the same pins decides as before, and a second short one is
    refused (the short result is read, never re-run)."""
    short = _row('e1', depth='short')
    assert _final([short], depth='full') is None, 'full after short: admitted'
    assert _final([short], depth='short')['evaluation_id'] == 'e1', 'short again: read it'
    assert _final([short]) is None, 'the default request is full'
    full = _row('e2', completed_at='2026-11-25T11:00:00+00:00')
    assert _final([short, full], depth='full')['evaluation_id'] == 'e2'
    assert _final([short, full], depth='short')['evaluation_id'] == 'e2', 'a short request after a full one: read the full'
    later_short = _row('e3', depth='short', completed_at='2026-11-25T12:00:00+00:00')
    assert _final([full, later_short], depth='full')['evaluation_id'] == 'e3', 'a full one already ran on these pins'


def test_the_brain_reads_which_depth_its_last_exam_had():
    from brain.phases import render_facts_block
    from tests.clients.brain.host_states import PASSED, TESTED, finished, phases
    shown = render_facts_block(phases(**TESTED)['report'], evaluation={**finished(PASSED), 'depth': 'short'}, noun='exam')
    assert 'completed, short depth (each case once, safety cases 3 times);' in shown, shown
    plain = render_facts_block(phases(**TESTED)['report'], evaluation=finished(PASSED), noun='exam')
    assert 'short' not in plain and 'each case once' not in plain
