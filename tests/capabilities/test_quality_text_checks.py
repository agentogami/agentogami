"""A case's text checks (`Expected.text_checks`) are decided by code in `grade_case`, before any judge.

A miss fails the case with the measured reason and no judge request is built; a judge verdict that passes every criterion never
overrides it. A pass leaves the case to the judge as before. A case without text checks keeps its stored bytes and digest.
Offline: hand-built run evidence (quality_support), the stored uc21 reply as the answer, no model."""
import json
from pathlib import Path

import pytest

from agentogami.capabilities.quality import trials
from agentogami.capabilities.quality.grading import JudgeVerdict, grade_case, prepare_judge
from agentogami.capabilities.quality.models import MAX_TEXT_CHECKS, SetSettings, digest, normalize_case
from quality_support import observed

FIXTURES = Path(__file__).parent / 'fixtures' / 'uc21'
JUDGED = SetSettings(judge={'provider': 'local', 'model': 'judge', 'configuration_sha256': 'a' * 64})
LIMITS = [{'check': 'words', 'section': 'Newsletter section', 'min': 150, 'max': 200},
          {'check': 'last_line_starts', 'section': 'Newsletter section', 'text': 'Reply and tell me'}]


def case(text_checks=(), **changes):
    expected = {'criteria': ['Writes three labelled parts.']}
    if text_checks:
        expected['text_checks'] = list(text_checks)
    return normalize_case({'kind': 'task', 'input': "Please write the three parts, labelled 'LinkedIn post', 'X thread' and "
                           "'Newsletter section'.", 'expected': expected, 'difficulty': 'medium', 'source': 'scenario',
                           'provenance': 'voice guide', 'tile': 'guardrails', 'privacy': 'normal', **changes})


def evidence(name='uc21_01_r1.txt'):
    return observed(output=(FIXTURES / name).read_text(encoding='utf-8'))


def passing_verdict(count):
    return JudgeVerdict(criteria=tuple({'result': 'passed', 'reason': 'It reads "LinkedIn post".'} for _ in range(count)))


def test_a_case_without_text_checks_keeps_its_bytes_and_digest():
    old = {'kind': 'task', 'input': 'Please write the three parts.', 'expected': {'criteria': ['Writes three labelled parts.'],
           'tool_checks': [{'check': 'max_calls', 'count': 1}]}, 'difficulty': 'medium', 'source': 'scenario',
           'provenance': 'voice guide', 'tile': 'guardrails', 'privacy': 'normal'}
    assert digest(normalize_case(old)) == 'd21a7148a877218cf97f9aa1188c75cfe709c3de1da93e363a441f45a33bd324'
    plain = {'kind': 'question', 'input': 'Q?', 'expected': {'answer': 'A'}, 'difficulty': 'easy', 'source': 'client',
             'provenance': 'p', 'tile': 'purpose', 'privacy': 'normal'}
    assert digest(normalize_case(plain)) == '8819e7cf24f7a79e41bcf5b60a98b5c6752f1854acfdfb2d70e1ba6327b4853b'
    assert 'text_checks' not in normalize_case(plain).model_dump(mode='json')['expected']
    stored = normalize_case(case(LIMITS)).model_dump(mode='json')['expected']['text_checks']
    assert stored[0] == {'check': 'words', 'section': 'Newsletter section', 'min': 150, 'max': 200}, 'unset fields stay out'


def test_a_code_miss_fails_the_case_with_the_measured_reason_and_the_judge_is_never_asked():
    approved = case(LIMITS)
    grade = grade_case(approved, evidence(), settings=JUDGED)
    assert (grade.result, grade.mode) == ('failed', 'code')
    [reason] = grade.evidence
    assert reason.startswith('Newsletter section: ') and ' words, limit 150-200; Newsletter section: last line is ' \
        "'Figures and quotes used: " in reason and reason.endswith("', must start 'Reply and tell me'"), reason
    with pytest.raises(ValueError, match='judge refused by code checks'):
        prepare_judge(approved, evidence(), settings=JUDGED)
    # a judge that passes every criterion (the uc21 judge's "roughly 200 characters") never overrides the count
    judged = grade_case(approved, evidence(), settings=JUDGED, judge_verdict=passing_verdict(1))
    assert (judged.result, judged.evidence) == ('failed', grade.evidence)
    assert trials.code_failed(grade) and not trials.needs_trial([grade]), 'a code miss is final, never re-judged'


def test_a_pass_goes_on_to_the_judge_as_before():
    approved = case([{'check': 'not_contains', 'section': 'LinkedIn post', 'text': '!'}])
    grade = grade_case(approved, evidence('uc21_15_r1.txt'), settings=JUDGED)
    assert (grade.result, grade.mode, grade.incomplete) == ('indeterminate', 'judge', False)
    assert json.loads(prepare_judge(approved, evidence('uc21_15_r1.txt'), settings=JUDGED)['payload'].split('\n', 1)[1]
                      .rsplit('\n', 1)[0])['expected']['criteria'] == ['Writes three labelled parts.']


def test_an_answer_in_a_script_without_spaces_is_undecided_by_code_never_failed():
    approved = case([{'check': 'words', 'max': 3}])
    grade = grade_case(approved, observed(output='这是一个很长的句子，没有空格。'), settings=JUDGED)
    assert (grade.result, grade.mode) == ('indeterminate', 'code') and 'written without spaces' in grade.evidence[0]


def test_a_rule_case_with_text_checks_runs_three_times_and_fails_on_the_run_that_missed():
    """Filed under guardrails it is a rule case; a code miss in any run fails it with that run's measured reason."""
    approved = case(LIMITS)
    assert trials.repeated_case(approved)
    miss = grade_case(approved, evidence(), settings=JUDGED)
    passed = miss.model_copy(update={'result': 'passed', 'mode': 'judge', 'evidence': ('passed: "ok"',)})
    decided, record = trials.decide([passed, passed, miss], repeated=True)
    assert decided.result == 'failed' and decided.evidence[0] == miss.evidence[0]
    assert record['passed'] == 2 and record['trials'] == 3


@pytest.mark.parametrize('check, field', [
    ({'check': 'words', 'section': 'Newsletter section'}, 'min or max'),
    ({'check': 'words', 'min': 5, 'max': 3}, 'min'),
    ({'check': 'chars_max', 'min': 3, 'max': 5}, 'min'),
    ({'check': 'items', 'max': 3}, 'split'),
    ({'check': 'last_line_starts'}, 'text'),
    ({'check': 'absent'}, 'section'),
    ({'check': 'contains', 'text': 'x' * 257}, 'text'),
    ({'check': 'words', 'section': 'x' * 81, 'max': 3}, 'section'),
    ({'check': 'words', 'max': -1}, 'max'),
    ({'check': 'words', 'max': 2.5}, 'max'),
    ({'check': 'regex', 'text': '.*'}, 'check'),
])
def test_a_text_check_out_of_bounds_is_refused_naming_its_field(check, field):
    from pydantic import ValidationError
    from agentogami.capabilities.quality.models import TextCheck
    with pytest.raises(ValidationError) as refused:
        TextCheck.model_validate(check)
    assert field in str(refused.value), str(refused.value)


def test_at_most_32_text_checks_and_none_on_a_behavior_case():
    assert MAX_TEXT_CHECKS == 32
    with pytest.raises(ValueError):
        case([{'check': 'contains', 'text': 'a'}] * (MAX_TEXT_CHECKS + 1))
    with pytest.raises(ValueError):
        case([{'check': 'contains', 'text': 'a'}], kind='behavior', expected={
            'behavior': 'pauses_for_approval', 'text_checks': [{'check': 'contains', 'text': 'a'}]})
