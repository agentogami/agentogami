"""A refused quality set names the reason the platform refused it.

The set's cases arrive as JSON, so their lists are JSON arrays, and the staging validates each case from its JSON
(`models.normalize_case`), which reads an array as the tuple a case declares. The refusal's text was made by another
validation, of the Python values in strict mode, so every list was reported as "Input should be a valid tuple" and the real
reason was never named: the designer spent two calls finding out that lists were fine."""
from agentogami.capabilities.quality.service import normalize_set
from agentogami.capabilities.quality.tools import _refusal

import pytest


def _case(**expected):
    return {'kind': 'question', 'tile': 'purpose', 'difficulty': 'hard', 'source': 'scenario', 'privacy': 'normal',
            'provenance': 'the sample export', 'input': 'Here is this week\'s export, please write the report.',
            'expected': expected}


def test_d749_a_case_with_lists_is_staged_as_json_gives_it():
    """The run's form: criteria and tool_checks as JSON lists. Valid as they are."""
    staged = normalize_set({'cases': [_case(criteria=['Names the Online drop'],
                                            tool_checks=[{'check': 'calls', 'tool': 'weekly_figures'}])]})
    assert staged['cases'][0]['expected']['criteria'] == ['Names the Online drop']


def test_d749_a_refused_set_names_its_real_reason_never_a_tuple_for_a_json_list():
    """One case has a real fault (a tool check that names no tool); the others are valid with lists. The refusal names that
    fault, on that case, and says nothing about tuples."""
    payload = {'cases': [_case(criteria=['Names the Online drop'], tool_checks=[{'check': 'calls'}]),
                         _case(criteria=['Says there is not enough history'])]}
    with pytest.raises(ValueError):
        normalize_set(payload)
    said = _refusal('set', payload)
    assert 'tuple' not in said, said
    assert said.startswith('quality set refused: cases[0].') and 'tool check calls takes tool' in said, said
    assert 'cases[1]' not in said, said


def test_d749_a_set_whose_cases_are_each_valid_names_the_set_level_reason():
    """Two identical cases: each is valid, the set is not. The refusal says so instead of inventing a field error."""
    case = _case(criteria=['Names the Online drop'])
    payload = {'cases': [case, dict(case)]}
    with pytest.raises(ValueError):
        normalize_set(payload)
    said = _refusal('set', payload)
    assert 'tuple' not in said and 'cases[' not in said, said
    assert 'same case twice' in said, said
