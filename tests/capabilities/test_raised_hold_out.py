"""Every fourth raised answer's case is held out by code.

It counts in the gate like any case, but what the brain and the critic read of it is its result only: the stored report row
carries `held_out`, so every projection a model reads (`safety.hidden_row` through `shown_case_name`, `hidden_ids`,
`shown_evidence`) shows the words that stand for it, never its question, expected answer or the judge's reason; the critic leaves
it out whole (`quality_critic.withheld_ids`), whatever its provider may see. Pure (no database, no model).
"""
from types import SimpleNamespace

from agentogami.capabilities.quality import feedback_rows as rows
from agentogami.capabilities.quality.models import digest, is_held_out, make_manifest, normalize_case
from agentogami.capabilities.quality.safety import HELD_OUT_NAME
from agentogami.hosts import quality_critic
from agentogami.hosts.quality_evaluation import hidden_ids, shown_case_name, shown_evidence
from test_quality_grading import TARGET
from test_quality_reporting import evaluation, reports
from tests.capabilities.test_p97f_comparable_evaluations import questions

SECRET_QUESTION = 'What is the staff discount code this month?'
SECRET_ANSWER = 'The code is TEAM-ORCHID-42.'


def held(fid='fb_' + '4' * 32, flag=True):
    return normalize_case(rows.raised_case(fid, SECRET_QUESTION, SECRET_ANSWER, flag))


def test_the_report_row_of_a_held_out_case_carries_its_result_and_never_its_text_to_a_model():
    out, kept = held(), held('fb_' + '1' * 32, False)
    cases = (*questions(1), out, kept)
    manifest = make_manifest(cases, settings={})
    scheduled = cases + tuple(item.case for item in manifest.safety)
    report = reports().build_report(manifest, cases, evaluation(manifest, scheduled, changes={digest(out): 'failed'},
                                                                target=TARGET))
    by_id = {row['id']: row for row in report['cases']}
    row = by_id[digest(out)]
    assert row['held_out'] is True and row['result'] == 'failed', 'it counts in the gate like any case'
    assert 'held_out' not in by_id[digest(kept)] and 'held_out' not in by_id[digest(questions(1)[0])]
    assert report['totals']['failed'] >= 1
    assert shown_case_name(row) == HELD_OUT_NAME and shown_evidence(row) == ['']
    assert digest(out) in hidden_ids(report['cases']) and digest(kept) not in hidden_ids(report['cases'])
    assert shown_case_name(by_id[digest(kept)]) == SECRET_QUESTION, 'a raised case that is not held out is shown as it is'


def test_the_critic_never_sees_a_held_out_case_even_where_its_provider_may_see_real_data():
    out, kept = held(), held('fb_' + '1' * 32, False)
    allowed = SimpleNamespace(privacy='normal', allowed_judge_providers=('p',))
    blocked = quality_critic.withheld_ids((digest(out), digest(kept)), [out, kept], allowed, 'p', real_data_approved=True)
    assert blocked == frozenset({digest(out)})
    assert is_held_out(out) and not is_held_out(kept)
