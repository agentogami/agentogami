"""04.90: deterministic criteria are exact data, never interpreted prose."""
import importlib.util


def test_verification_criteria_only_accept_closed_canonical_gate_data():
    assert importlib.util.find_spec('agentogami.capabilities.ver') is not None, '04.90 requires deterministic criteria parsing'
    from agentogami.capabilities.ver.criteria import parse_gate
    artifact = '{"gate":"artifact","path":"report.txt","sha256":"'+'a'*64+'"}'
    assert parse_gate(artifact).model_dump() == {'gate': 'artifact', 'path': 'report.txt', 'sha256': 'a'*64}
    assert parse_gate('{"argv":["pytest","-q"],"gate":"sandbox"}').argv == ['pytest', '-q']
    assert parse_gate('{"gate":"check"}').gate == 'check'
    assert parse_gate('{"gate":"eval"}') is None      # 04.93: eval names its report; see the eval test below
    for invalid in ('tests passed', '', '{}', '[]', '{"gate":"sandbox","passed":true}',
                    '{"argv":[],"gate":"sandbox"}', '{"argv":["true"],"gate":"sandbox","passed":true}',
                    artifact.replace('report.txt', '../report.txt'), artifact.replace('a'*64, 'wrong'),
                    artifact.replace('"gate":"artifact"', '"gate":"artifact","gate":"artifact"'),
                    ' '+artifact):
        assert parse_gate(invalid) is None, invalid


def test_eval_criterion_is_closed_canonical_data_naming_the_exact_spec_ref_set_pin_and_evaluation():
    """04.93: a bare {"gate":"eval"} proves nothing and names no report; only the exact shape parses."""
    import json
    from agentogami.capabilities.ver.criteria import EvalGate, parse_gate
    gate = {'agent': {'client_id': 'c1', 'name': 'orders', 'spec_hash': 'h1', 'version': 'v1'},
            'evaluation_id': 'e1', 'gate': 'eval', 'set_sha256': 'b' * 64, 'set_version': 'a' * 64,
            'workspace_id': 'w1'}
    text = json.dumps(gate, sort_keys=True, separators=(',', ':'))
    parsed = parse_gate(text)
    assert isinstance(parsed, EvalGate) and parsed.agent.version == 'v1' and parsed.evaluation_id == 'e1'
    for invalid in ('{"gate":"eval"}', text.replace('"gate":"eval"', '"gate":"eval","passed":true'),
                    json.dumps(gate), ' ' + text, text.replace('"evaluation_id":"e1",', ''),
                    text.replace('"workspace_id":"w1"', '"workspace_id":""'),
                    json.dumps({**gate, 'agent': {**gate['agent'], 'extra': 1}}, sort_keys=True, separators=(',', ':')),
                    json.dumps({**gate, 'evaluation_id': 1}, sort_keys=True, separators=(',', ':'))):
        assert parse_gate(invalid) is None, invalid
