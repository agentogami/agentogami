"""The words a person typed count as their words when they attached a file to the same message;
the file's text never does.

The runtime sends a message that carries files as one prompt, the typed text, a blank line and the rendered attachment blocks
(`Runtime` at the first request, `run.input + "\\n\\n" + render_attachment_blocks(...)`). The designer's evidence check
(`brain.designer_tools.user_texts`) kept a prompt only when it equalled one of the person's run inputs, so nothing typed in an
opening message with a file could be quoted (live uc09 batch 58010: four quotes refused; uc22 batch 58228: three). Both packs
quote through `user_texts`: p13's `propose_agent_ops` and p14's `load_agent`.

The attack: a quote taken from the attached file's text is still refused, in both packs, and the refusal is recorded (a counted
fix cycle).
"""
import json
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelRequest, UserPromptPart

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_tail_resume import GOOD, NEEDS, _run
from test_brain_designer_tools_native import WORDS

from agentogami.kernel.dispatch.attachment_rendering import render_attachment_blocks
from agentogami.testing.census.models import Text, ToolCall
from brain.designer_tools import user_texts
from tests.hosts.test_lean_load_agent import QUERY, UC08, rigs  # noqa: F401  (fixture)
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401  (fixtures)

STAFF = 'Only our own staff will use it at the counter, never guests.'
FROM_FILE = 'This assistant is for our staff only and never for guests.'
FILE_TEXT = f'House rules for the counter.\n{FROM_FILE}\nOpening hours are 8 to 6 on weekdays.\n'


def joined(typed, text=FILE_TEXT):
    """The prompt the runtime sends for `typed` with one attached file (`lifecycle` at the first request), rendered by the real
    attachment renderer."""
    catalog = SimpleNamespace(name='rules.txt', tokens=60, artifact_ref='art_' + '0' * 32, converter_version=None)
    return typed + '\n\n' + render_attachment_blocks([(catalog, text)], 200_000)


def test_the_typed_words_of_a_message_with_a_file_are_the_persons_and_the_files_text_is_not():
    typed = f'{WORDS}. {STAFF}'
    prompt = joined(typed)
    assert FROM_FILE in prompt and prompt != typed, 'fixture: the prompt carries the file'
    texts = user_texts([ModelRequest(parts=[UserPromptPart(prompt)])], frozenset({typed}))
    assert texts == (typed,), 'only what the person typed, never the file block'
    # a prompt the person did not send is still nobody's words, file or not
    assert user_texts([ModelRequest(parts=[UserPromptPart(joined('the platform wrote this'))])], frozenset({typed})) == ()


@pytest.mark.parametrize('quote,lands', [(STAFF, True), (FROM_FILE, False)])
def test_p14_load_agent_takes_an_internal_audience_from_the_typed_words_and_never_from_the_file(rigs, quote, lands):
    folder, _ = rigs
    typed = f'Write the weekly sales report. {STAFF}'
    said = user_texts([ModelRequest(parts=[UserPromptPart(joined(typed))])], frozenset({typed}))
    files = {**UC08, 'agent.yaml': f'name: Counter helper\naudience: internal\nquotes:\n  audience: "{quote}"\n'}
    loaded = folder.load('k1', files, said=said, queries={'run_sql': QUERY})
    if lands:
        assert loaded['ok'] is True, loaded
        assert folder.draft().spec['audience'] == 'internal'
    else:
        assert loaded['ok'] is False and loaded['failed_cycles'] == 1, loaded
        assert [item['rule'] for item in loaded['findings'] if item.get('rule') == 'evidence'] == ['evidence']
        assert 'audience' not in folder.draft().spec, 'the refusal is recorded and nothing is set'


def _tool_results(body):
    found = []
    for message in json.loads(body)['messages']:
        for block in message['content'] if isinstance(message['content'], list) else []:
            if block.get('type') == 'tool_result':
                content = block.get('content')
                found.append(content if isinstance(content, str) else json.dumps(content))
    return found


def _audience(text):
    return {'op': 'set_audience', 'audience': 'internal', 'evidence': {'kind': 'client_words', 'text': text}}


@pytest.mark.postgres
def test_p13_the_opening_message_with_a_file_is_quotable_through_the_real_runtime(brain_api_db, brain_client, tmp_path,
                                                                                    monkeypatch):
    """The packaged brain at p13, the real runtime joining the upload into the prompt, a scripted model: a batch quoting the file's
    sentence as the client's words is refused (the attack), then the same batch quoting the typed sentence lands."""
    script = [ToolCall('record_needs', {'statements': NEEDS}),
              ToolCall('propose_agent_ops', {'ops': [GOOD[0], _audience(FROM_FILE)]}),
              ToolCall('propose_agent_ops', {'ops': [GOOD[0], _audience(STAFF)]}),
              Text('Done: the purpose and the audience are set.')]
    turns = [(f'{WORDS}. {STAFF}', 'file-1', False, [('rules.txt', FILE_TEXT.encode('utf-8'))])]
    bodies, rows, *_ = _run(brain_api_db, brain_client, tmp_path, monkeypatch, 'p13', script, turns)
    assert [row['status'] for row in rows] == ['completed']
    assert FROM_FILE in bodies[0][0], 'fixture: the attachment reached the model in the opening prompt'
    proposed = [result for result in _tool_results(bodies[0][-1]) if 'failed_cycles' in result or '\\"ok\\"' in result]
    assert len(proposed) == 2, proposed
    assert '\\"ok\\": false' in proposed[0] and 'An internal audience (staff only) needs' in proposed[0], proposed[0]
    assert '\\"ok\\": true' in proposed[1], proposed[1]
