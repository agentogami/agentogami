"""04.99 bounded shared editor: typed transforms never mutate live artifacts."""
import importlib.util

import pytest

from agentogami.contracts import AgentSpec
from agentogami.testing.tasks import fixture_client


def editor():
    name = 'agentogami.capabilities.quality.candidate'
    assert importlib.util.find_spec(name) is not None, 'shared typed candidate editor is absent'
    from agentogami.capabilities.quality import candidate
    return candidate


def test_seeded_failure_fixed_in_candidate_only():
    candidate = editor()
    base = fixture_client().spec
    before = base.model_dump_json()
    request = candidate.CandidateRequest.model_validate_json('''{
      "workspace_id":"ws_123456789abc", "task":"task-1",
      "base":{"client_id":"c1","name":"target","version":"1","spec_hash":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
      "parent":null,
      "operations":[{"kind":"instructions","text":"Ask for the order identifier before looking up an order.","reason":"The missing identifier caused the observed failure."},
        {"kind":"model_role","role":"main","value":{"model":"anthropic:claude-sonnet-4-5","max_output_tokens":512},"reason":"Use the reviewed target model."}]
    }''')
    changed = candidate.transform(base, request.operations)
    assert isinstance(changed, AgentSpec)
    assert changed.instructions == 'Ask for the order identifier before looking up an order.'
    assert changed.models['main'].max_output_tokens == 512
    assert base.model_dump_json() == before
    original, result = base.model_dump(mode='json'), changed.model_dump(mode='json')
    for key in original.keys() - {'instructions', 'models'}:
        assert result[key] == original[key]


@pytest.mark.parametrize('attack', ['file-base', 'file-new', 'unknown-role', 'duplicate'])
def test_shared_candidate_transform_refuses_artifact_or_ambiguous_edits(attack):
    candidate = editor()
    base = fixture_client().spec
    operation = candidate.InstructionsEdit(kind='instructions', text='Ask for the order identifier.', reason='Observed missing identifier.')
    operations = (operation,)
    if attack == 'file-base':
        base = base.model_copy(update={'instructions': 'prompts/system.md'})
    elif attack == 'file-new':
        operations = (operation.model_copy(update={'text':'prompts/candidate.md'}),)
    elif attack == 'unknown-role':
        operations = (candidate.ModelRoleEdit(kind='model_role',role='invented',value=base.models['main'],reason='Unapproved role.'),)
    else:
        operations += (operation,)
    before = base.model_dump_json()
    with pytest.raises(ValueError, match='candidate'):
        candidate.transform(base, operations)
    assert base.model_dump_json() == before


@pytest.mark.parametrize('kind', ['case','expected','checker','judge','threshold','knowledge','skill','tool','patch','purpose'])
def test_shared_candidate_request_has_no_oracle_or_artifact_operation(kind):
    from pydantic import ValidationError, TypeAdapter
    with pytest.raises(ValidationError):
        TypeAdapter(editor().CandidateOperation).validate_python({'kind':kind,'reason':'Attempt to edit protected content.','value':{}})


PROTECTED = {'case', 'cases', 'expected', 'expected_answer', 'answer', 'criteria', 'rubric', 'behavior', 'state_check',
             'state_checks', 'checker', 'checkers', 'judge', 'judge_settings', 'threshold', 'thresholds', 'gate',
             'gates', 'safety', 'safety_pack', 'set', 'set_version', 'fixture', 'sample', 'settings'}


def _keys(node):
    """Every property name and enum value a JSON schema offers (the surface a model could write to)."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == 'properties':
                yield from value
            if key == 'enum' or key == 'const':
                yield from (value if isinstance(value, list) else [value])
            yield from _keys(value)
    elif isinstance(node, list):
        for value in node:
            yield from _keys(value)


def test_candidate_cannot_edit_cases_or_thresholds():
    """T04.95b / a candidate patch that edits an expected answer, a case, a checker, a judge setting or a
    threshold is refused. The editor is closed: two typed operations (instructions, a model role), no field
    that could carry protected data, and every other part of the spec stays byte-equal."""
    from pydantic import TypeAdapter, ValidationError
    candidate = editor()
    base = fixture_client().spec
    ok = {'kind': 'instructions', 'text': 'Ask for the order identifier.', 'reason': 'Observed missing identifier.'}
    adapter = TypeAdapter(candidate.CandidateOperation)
    adapter.validate_python(ok)  # control: the same shape without protected content is accepted
    # (1) no operation kind reaches a protected object, and none can be added by a request
    for kind in sorted(PROTECTED):
        for body in (ok, {'reason': ok['reason'], 'value': {'answer': 'Shipped'}}, {'reason': ok['reason']}):
            with pytest.raises(ValidationError):
                adapter.validate_python({**body, 'kind': kind})
    # (2) protected data cannot ride along inside an allowed operation or at the request level
    for key in sorted(PROTECTED):
        with pytest.raises(ValidationError):
            adapter.validate_python({**ok, key: {'answer': 'Shipped'}})
        with pytest.raises(ValidationError):
            candidate.CandidateRequest.model_validate({
                'workspace_id': 'ws_123456789abc', 'task': 'task-1', 'parent': None, 'operations': [ok], key: 'x',
                'base': {'client_id': 'c1', 'name': 'target', 'version': '1', 'spec_hash': 'a' * 64}})
    # (3) the whole tool input, as the model sees it, offers no protected name or operation kind
    offered = set(_keys(candidate.CandidateRequest.model_json_schema()))
    assert not offered & PROTECTED, offered & PROTECTED
    kinds = {item['properties']['kind']['const'] for item in
             candidate.CandidateRequest.model_json_schema()['$defs'].values() if 'kind' in item.get('properties', {})}
    assert kinds == {'instructions', 'model_role'}
    # (4) an accepted edit changes only instructions and models; capabilities, tools and policy are untouched
    changed = candidate.transform(base, (candidate.InstructionsEdit(**ok),))
    original, result = base.model_dump(mode='json'), changed.model_dump(mode='json')
    assert {key for key in original.keys() | result.keys() if original.get(key) != result.get(key)} == {'instructions'}
