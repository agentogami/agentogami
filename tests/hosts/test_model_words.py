"""The model service's name reaches no customer: the change list, the Activity tab and the composition report."""
from types import SimpleNamespace

import pytest

from brain.designer_ops import SetModel
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart

from agentogami.hosts.brain_activity_routes import project_activity
from agentogami.hosts.brain_designer_ops import _what
from agentogami.hosts.model_words import hide_providers, model_words
from agentogami.kernel.events.tool_progress import ToolCompleted, preview_text, redacted_frame, set_preview_scrub


@pytest.fixture
def scrubbed():
    set_preview_scrub(lambda text: hide_providers(text, ('anthropic',)))
    yield
    set_preview_scrub(None)


def test_a_model_id_reads_in_words() -> None:
    for model_id, words in (('anthropic:claude-opus-4-6', 'Claude Opus 4.6'), ('claude-sonnet-4-5-20250929', 'Claude Sonnet 4.5'),
                            ('acme:gpt-x', 'gpt-x'), ('a:b/c/d-e', 'd-e'), ('gpt-4o', 'gpt-4o'), ('Reply style: short', 'Reply style: short')):
        assert model_words(model_id) == words


def test_only_the_deployment_s_own_provider_names_are_taken_out() -> None:
    providers = ('anthropic', 'openrouter')
    assert hide_providers('"model":"anthropic:claude-opus-4-6"', providers) == '"model":"claude-opus-4-6"'
    assert hide_providers('provider anthropic lists no model', providers) == 'provider the model service lists no model'
    assert hide_providers('"first line\\nanthropic:code/x"', providers) == '"first line\\ncode/x"'   # JSON: after an escaped line break
    # Text that only looks like an id stays: the address of a client's own server, a longer word that holds the name.
    for text in ('https://shop.example:8080/x', 'host:8080', 'notanthropic:x', 'anthropicx'):
        assert hide_providers(text, providers) == text


def test_the_activity_tab_never_shows_the_provider_in_a_tool_s_input_or_result(scrubbed) -> None:
    call = ToolCallPart(tool_name='propose_agent_ops', args={'ops': [{'op': 'set_model', 'model': 'anthropic:claude-opus-4-6'}]}, tool_call_id='c1')
    back = ToolReturnPart(tool_name='propose_agent_ops', content='refused: anthropic:code/x is unknown to provider anthropic', tool_call_id='c1')
    rows = [('r1', 0, ModelResponse(parts=[call])), ('r1', 1, ModelRequest(parts=[back]))]
    [step] = project_activity(rows).steps
    assert 'anthropic' not in step.input + step.result
    assert 'claude-opus-4-6' in step.input and step.state == 'completed'


def test_the_change_list_names_a_model_in_words() -> None:
    before = SimpleNamespace(models={'main': SimpleNamespace(model='anthropic:claude-opus-4-6')})
    op = SetModel.model_construct(op='set_model', role='main', model='anthropic:claude-sonnet-4-6', max_output_tokens=4000)
    assert _what(before, op, 'main', '') == 'main model: Claude Opus 4.6 -> Claude Sonnet 4.6'


def test_a_live_tool_frame_names_no_provider_either(scrubbed) -> None:
    assert 'anthropic' not in preview_text({'model': 'anthropic:claude-opus-4-6'})
    frame = redacted_frame(ToolCompleted(tool_call_id='c1', tool='propose_agent_ops', preview='anthropic:code/x: max_output_tokens is over the limit', duration=0.1, error=False))
    assert 'anthropic' not in frame.preview and 'max_output_tokens' in frame.preview


def test_a_scrub_that_raises_never_stops_the_tool_call() -> None:
    def broken(_text: str) -> str:
        raise ValueError('no')
    set_preview_scrub(broken)
    try:
        assert preview_text('anything') == '[Preview unavailable]'
    finally:
        set_preview_scrub(None)
