"""W11a (which amends (3) "brain only"; design section 10.1 and 12.2's `summarizer` row): the agents the
brain designs compact a long conversation, on by default, at their own model's window.

Compose compacts a spec that declares the governed `summarizer` role (W6). The designer's draft declares it, so every built
agent does, in every delivery door (Go live and the appliance run the exported spec through the same Composer; the export
carries the role in agent.yaml, and `tests/hosts/test_client_export_designed_knowledge.py` reads it back from the zip).

- A new draft declares it; an older draft gets it with its next edit; one the designer set itself stays.
- It follows the main role's model, so a cheaper agent does not pay the first model's price for its summaries.
- A compiled spec is never changed: a restored version must compile to the spec it was built as (rollback self-check).
- It validates in prod, on a row whose output limit is under the 10,000 tokens it asks for (the row caps it), while the main
  role's own limit over its row is still refused.
"""
import pytest

from agentogami.contracts import AgentSpec
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts.built_agent_base import SUMMARIZER_MAX_OUTPUT_TOKENS, summarizer_role, with_compaction
from agentogami.kernel.context.summary_validation import MAX_SUMMARY_TOKENS
from brain import designer_ops as ops

MODEL = ('m:main', 1000)


def _batch(*items):
    return ops.OpsRequest.model_validate({'ops': list(items)})


def _purpose(text='Answer menu questions for café staff.'):
    return {'op': 'set_purpose', 'text': text, 'evidence': {'kind': 'client_words', 'text': 'Help café staff answer questions'}}


def _model(role, model, tokens=1000):
    return {'op': 'set_model', 'role': role, 'model': model, 'max_output_tokens': tokens,
            'evidence': {'kind': 'client_words', 'text': 'Help café staff answer questions'}}


def _draft():
    return AgentSpec.model_validate(engine.new_draft('ws_000000000000', model=MODEL[0], max_output_tokens=MODEL[1]).spec)


def test_a_new_draft_declares_the_summarizer_on_the_agents_own_model():
    spec = _draft()
    assert spec.models['summarizer'].model == 'm:main'
    assert spec.models['summarizer'].max_output_tokens == SUMMARIZER_MAX_OUTPUT_TOKENS == MAX_SUMMARY_TOKENS == 10_000


def test_an_older_draft_gets_the_summarizer_with_its_next_edit():
    raw = _draft().model_dump(mode='json')
    del raw['models']['summarizer']
    older = AgentSpec.model_validate(raw)
    assert 'summarizer' not in older.models
    applied = engine.apply_ops(older, _batch(_purpose()))
    assert applied.spec.models['summarizer'] == summarizer_role(older.models['main'])


def test_the_summarizer_follows_a_new_main_model_and_a_designers_own_choice_stays():
    base = _draft()
    moved = engine.apply_ops(base, _batch(_model('main', 'm:cheap'))).spec
    assert moved.models['main'].model == 'm:cheap' and moved.models['summarizer'].model == 'm:cheap'
    # the designer chose the summarizer itself: a later main change leaves it
    own = engine.apply_ops(moved, _batch(_model('summarizer', 'm:summary', 3000))).spec
    assert own.models['summarizer'].model == 'm:summary' and own.models['summarizer'].max_output_tokens == 3000
    again = engine.apply_ops(own, _batch(_model('main', 'm:other'))).spec
    assert again.models['main'].model == 'm:other' and again.models['summarizer'] == own.models['summarizer']


def test_with_compaction_changes_nothing_that_is_already_right():
    spec = _draft()
    assert with_compaction(spec) is spec and with_compaction(spec, spec) is spec


def test_a_restored_versions_compiled_spec_is_not_given_a_summarizer():
    """`compile_typed_draft` (the build and the restore's self-check) never adds the role: a version built before W11a must
    compile to itself (rollback_service `compilation_differs`), so the role comes only from the designer's draft."""
    from types import SimpleNamespace
    from agentogami.hosts.buildspec_destination import compile_typed_draft
    raw = _draft().model_dump(mode='json')
    del raw['models']['summarizer']
    historical = AgentSpec.model_validate(raw)
    store = SimpleNamespace(build_profile=lambda wid: {'profile': 'assist'}, build_audience=lambda wid: {'audience': 'customer'})
    compiled, *_ = compile_typed_draft(store, historical.name, SimpleNamespace(spec=raw, spec_hash=historical.version), historical,
                                       override={'profile': 'assist', 'audience': 'customer'})
    assert dict(compiled.models) == dict(historical.models), 'compile left the models as the version had them'


def test_the_summary_target_stays_under_the_summarizers_own_output_limit():
    """W11a review: a summarizer capped to a 4,096 row must be asked for a summary that fits (four fifths of 4,096), or the
    summary is cut, `valid_summary` refuses it and every attempt repeats 600 s later. A roomy row keeps W6's 8,000."""
    from agentogami.kernel.context.summary_validation import SUMMARY_HEADINGS, summary_instructions, valid_summary
    from agentogami.kernel.events.estimate import estimate_tokens_rough
    transcript = "x" * 400_000
    assert "Target approximately 3276 tokens; never exceed 4096 tokens." in summary_instructions(transcript, 4096)
    assert "Target approximately 8000 tokens; never exceed 10000 tokens." in summary_instructions(transcript, 32_000)
    assert "Target approximately 8000 tokens; never exceed 10000 tokens." in summary_instructions(transcript)
    # a sparse history still gets the floor when the limit allows it, and never more than the limit allows
    assert "Target approximately 2000 tokens" in summary_instructions("short", 4096)
    assert "Target approximately 800 tokens; never exceed 1000 tokens." in summary_instructions("short", 1000)
    # the summary the target asks for fits the limit and is valid
    body = "word " * (3276 * 4 // 5 - 10)
    text = "\n\n".join(f"## {heading}\n{body if i == 0 else 'None.'}" for i, heading in enumerate(SUMMARY_HEADINGS))
    assert estimate_tokens_rough(text) <= 4096 and valid_summary(text)


def test_an_improvement_that_gives_a_built_agent_compaction_says_so_in_its_history():
    """W11a review: the role arrives with an older agent's next improvement; the history says so, in plain words."""
    raw = _draft().model_dump(mode='json')
    del raw['models']['summarizer']
    older = AgentSpec.model_validate(raw)
    change = {**_model('main', 'm:cheap'), 'why': 'The answers cost too much.'}
    applied = engine.apply_ops(older, _batch(change), improving=True)
    [model_line, line] = applied.history
    assert model_line['setting'] == 'models.main'
    assert line['setting'] == 'models.summarizer' and line['part'] == 'dial'
    assert line['what'] == 'Long conversations are now summarized so the agent can keep going.'
    # an agent that already has it says nothing more, and a first design has no history
    assert len(engine.apply_ops(applied.spec, _batch({**_model('main', 'm:other'), 'why': 'Cheaper again.'}),
                                improving=True).history) == 1
    assert engine.apply_ops(older, _batch(_purpose())).history == ()
