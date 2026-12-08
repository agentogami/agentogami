"""Every named refusal of the self-test admission and of the quality drafts and publications carries a stable reason
code, as a structured field beside its unchanged sentence, so the attempts log and the loop guard group the same
failure by its cause instead of the generic `refused`. A code is never parsed out of a sentence."""
import ast
import asyncio
from pathlib import Path

import pytest

from agentogami.capabilities.quality.refusal_codes import REFUSAL_CODES, refusal_result
from agentogami.capabilities.quality.service import QualityRefused
from agentogami.contracts import OutcomeKind

ROOT = Path(__file__).resolve().parents[2]
SWEPT = ('agentogami/hosts/quality_evaluation.py', 'agentogami/capabilities/quality/service.py')
CODE = __import__('re').compile(r'[a-z][a-z0-9_]{0,47}')


def _refusals(path):
    """Every `QualityRefused(...)` call in `path`, with its line."""
    tree = ast.parse((ROOT / path).read_text(encoding='utf-8'))
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call)
            and getattr(node.func, 'id', getattr(node.func, 'attr', None)) == 'QualityRefused']


def test_the_registry_is_one_lowercase_snake_case_code_per_cause():
    assert all(CODE.fullmatch(code) for code in REFUSAL_CODES), [code for code in REFUSAL_CODES if not CODE.fullmatch(code)]
    assert len(set(REFUSAL_CODES.values())) == len(REFUSAL_CODES), 'two codes for one cause'


@pytest.mark.parametrize('path', SWEPT)
def test_every_refusal_made_in_these_modules_names_a_registered_code(path):
    """A new `QualityRefused` without `code=` (or with a code not in the registry) fails here."""
    calls = _refusals(path)
    assert calls, path
    missing = []
    for node in calls:
        named = {item.arg: item.value for item in node.keywords}
        value = named.get('code')
        if not (isinstance(value, ast.Constant) and value.value in REFUSAL_CODES):
            missing.append(node.lineno)
    assert not missing, f'{path}: refusals without a registered code at lines {missing}'


def test_a_refusal_answers_its_unchanged_sentence_and_its_code():
    sentence = "quality draft revision changed: draft 'set' is at revision 3"
    assert refusal_result(QualityRefused(sentence, code='revision_mismatch')) == {'error': sentence, 'code': 'revision_mismatch'}
    assert refusal_result(QualityRefused(sentence)) == sentence, 'a refusal elsewhere that names no code reads as before'
    assert str(QualityRefused(sentence, code='revision_mismatch')) == sentence


def test_the_tools_answer_the_structured_refusal_and_busy_its_own_code():
    from agentogami.capabilities.quality.service import LockBusy, busy_refusal
    from agentogami.capabilities.quality.tools import make_tools

    class Refusing:
        async def stage(self, action, kind):
            raise QualityRefused('quality draft revision is unavailable: no draft \'set\' exists', code='revision_mismatch')

    [stage] = [tool for tool in make_tools(Refusing(), idempotency_window_s=60.0) if tool.spec.name == 'stage_quality_set']
    outcome = asyncio.run(stage.fn(None, None))
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE
    assert outcome.model_result == {'error': "quality draft revision is unavailable: no draft 'set' exists",
                                    'code': 'revision_mismatch'}
    busy = busy_refusal(LockBusy('busy: the quality store is in use; nothing was written. Try again shortly.'))
    assert busy.model_result == {'error': 'busy: the quality store is in use; nothing was written. Try again shortly.',
                                 'code': 'busy'}


@pytest.mark.parametrize('code', sorted(REFUSAL_CODES))
def test_the_attempts_log_reads_each_code_from_a_scripted_refusal(code):
    """`brain.attempts.refusal_parts` (on the integration branch) groups by the code, with the sentence as the detail."""
    attempts = pytest.importorskip('brain.attempts')
    sentence = f'a refusal whose cause is {code}, in words'
    result = refusal_result(QualityRefused(sentence, code=code))
    assert attempts.refusal_parts(result) == (code, sentence)
    import json
    assert attempts.refusal_parts(json.dumps(result)) == (code, sentence), 'as the model reads it, as JSON text'


