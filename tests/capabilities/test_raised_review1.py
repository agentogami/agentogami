"""The paths by which a held-out raised answer's text reached the brain, each closed.

- C2-2: the stored card's failure rows keep `held_out`, so the weekly check's filter never alerts one by its question (the Inbox
  summary and record_weekly_check read the alert).
- C2-3: a refusal that names cases (the change kept nothing, a change drops cases, a retired case, removes) names a held-out one
  by the words that stand for it.
- C2-4: the readers' own wiring: the status line's failing cases (`brain._failing`), the Resume block
  (`brain_resume.failing_cases`), read_agent_quality's list (`brain_home.shown_question`).
- C2-5: neither a relabelled copy nor a removes entry finds a held-out case by its exact question.
- C2-7: the service's staff-only check and the bound of a proper answer.
Pure: no database, no model.
"""
import asyncio
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from starlette.exceptions import HTTPException

from agentogami.capabilities.quality import feedback_rows as rows
from agentogami.capabilities.quality.models import digest, make_manifest, normalize_case
from agentogami.capabilities.quality.reporting import _failure
from agentogami.capabilities.quality.safety import HELD_OUT_NAME
from agentogami.capabilities.quality.service import (ChangeCarry, QualityRefused, _change_unkept_refusal, _resolve_removes,
                                                   _retired_refusal, change_drop_refusal)
from test_quality_grading import TARGET
from test_quality_reporting import evaluation, reports
from tests.capabilities.test_p97f_comparable_evaluations import questions

MARK = 'ZEBRA-QUESTION-7731'
RIGHT = 'ZEBRA-ANSWER-4410'


def held(flag=True, fid='fb_' + '4' * 32, question=f'What is the {MARK} refund window?'):
    return normalize_case(rows.raised_case(fid, question, RIGHT, flag))


def report_rows():
    out = held()
    cases = (*questions(1), out)
    manifest = make_manifest(cases, settings={})
    scheduled = cases + tuple(item.case for item in manifest.safety)
    report = reports().build_report(manifest, cases, evaluation(manifest, scheduled, target=TARGET,
        changes={digest(out): 'failed', digest(questions(1)[0]): 'failed'}))
    # a judge's reason can quote the expected answer: the held-out row's own evidence says it, as a real judge's might
    rows_ = [{**row, 'evidence': [f'failed: expected "{RIGHT}"']} if row['id'] == digest(out) else row for row in report['cases']]
    return out, rows_


def test_the_weekly_check_never_alerts_a_held_out_case_by_its_question(tmp_path):
    from agentogami.contracts import Principal, PrincipalKind
    from agentogami.hosts import quality_weekly
    from agentogami.hosts.brain_improvement import WeeklyResult, _shown_alert
    from agentogami.hosts.inbox import _weekly_alert_of
    from agentogami.hosts.product import ProductServices
    out, cases = report_rows()
    failures = [_failure(row) for row in cases if row['result'] != 'passed']
    assert [row.get('held_out') for row in failures if row['id'] == digest(out)] == [True]
    products = ProductServices(tmp_path / 'products')
    who = Principal(client_id='c', tenant_id='t', subject_id='u', kind=PrincipalKind.USER, scopes=frozenset({'tools.read'}))
    wid = products.create(who)
    store = products.owned(who, wid)

    class Evaluation:
        async def _human(self, actor, workspace_id):
            return store

        async def report_card(self, actor, workspace_id, evaluation_id):
            return {'report_sha256': '1' * 64, 'failures': failures}
    alert = asyncio.run(quality_weekly.weekly_alert(Evaluation(), who, wid, 'week-1', None))
    assert [item.id for item in alert.new_failures] == [digest(questions(1)[0])], 'the ordinary failure still alerts'
    inbox = _weekly_alert_of(products, who, wid)
    shown = _shown_alert(WeeklyResult(evaluation_id='week-1', alerted=True, alert=alert))
    for text in (repr(alert), repr(inbox), repr(shown)):
        assert MARK not in text and RIGHT not in text


def test_a_refusal_that_names_cases_names_a_held_out_one_by_the_words_that_stand_for_it():
    out = held().model_dump(mode='json')
    kept = held(False, 'fb_' + '1' * 32, 'Another question about refunds?').model_dump(mode='json')
    for text in (_change_unkept_refusal([out]), change_drop_refusal([out]), _retired_refusal(out, 'retired')):
        assert MARK not in text and HELD_OUT_NAME in text and digest(normalize_case(out)) in text
    assert 'Another question about refunds?' in change_drop_refusal([kept]), 'a raised case that is not held out is named as before'
    current = ChangeCarry([out, kept, *[item.model_dump(mode='json') for item in questions(1)]])
    with pytest.raises(QualityRefused) as refused:   # its exact question finds nothing, as for any question not in the set
        _resolve_removes(current, [out['input']])
    assert refused.value.code == 'removes_unknown' and HELD_OUT_NAME in str(refused.value)
    assert str(refused.value).count(MARK) == 1, 'only the words the brain sent come back'
    assert _resolve_removes(current, [digest(normalize_case(out))]) == [digest(normalize_case(out))], 'its id still names it'


def test_the_status_line_the_resume_block_and_the_set_list_never_quote_a_held_out_case():
    from agentogami.hosts.brain import _failing
    from agentogami.hosts.brain_home import shown_question
    from agentogami.hosts.brain_resume import failing_cases
    out, cases = report_rows()
    for text in (repr(_failing(cases)), repr(failing_cases(cases)), shown_question(out)):
        assert MARK not in text and RIGHT not in text and HELD_OUT_NAME in text
    assert MARK in shown_question(held(False)), 'a raised case that is not held out is listed as before'


def test_a_relabelled_copy_of_a_held_out_question_gets_no_answer():
    from agentogami.hosts.test_world import relabelled
    out, kept = held(), held(False, 'fb_' + '1' * 32)
    copy = normalize_case({**questions(1)[0].model_dump(mode='json'), 'input': out.input})
    assert relabelled([copy], [out]) == [], 'no oracle of a held-out question'
    assert relabelled([copy], [kept]) == [(copy, kept)], 'a recorded case that is not held out keeps its marks'


def test_only_staff_give_a_proper_answer_and_it_is_bounded():
    from agentogami.hosts.feedback import FeedbackBody, FeedbackService, FlagBody
    service = FeedbackService(kernel=None, authenticator=None)
    who = SimpleNamespace(client_id='c', tenant_id='t', subject_id='u')
    for giver, rating in (('end_user', 'down'), ('staff', 'down')):
        with pytest.raises(HTTPException) as refused:   # refused before anything is read or written
            asyncio.run(service.record(who, giver_kind=giver, body=FeedbackBody(message_id='run-1', rating=rating),
                                       proper_answer='Refund all.'))
        assert refused.value.status_code == 403
    FlagBody(message_id='run-1', proper_answer='x' * rows.MAX_PROPER_ANSWER)
    with pytest.raises(ValidationError):
        FlagBody(message_id='run-1', proper_answer='x' * (rows.MAX_PROPER_ANSWER + 1))
    with pytest.raises(ValueError):
        rows.raised_origin('x' * (rows.MAX_PROPER_ANSWER + 1))
