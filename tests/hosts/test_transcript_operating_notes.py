"""The designer's operating note about the call it makes next is not a message to the person.

Final end-to-end test (2026-12-11): after the person confirmed a removal on the Knowledge tab, the designer's first reply held the text
"Hand-off: call get_page_selection first." and then the call itself; Studio showed the text as a designer bubble. The prompt already
tells the designer that the person never sees a tool name, so text written before a call, in the same reply, that names a tool
of that reply is the designer talking to the platform: every transcript a person reads (`workspace_transcripts._wire_transcript`)
leaves it out. Words to the person before a call, and a reply that only names a tool in passing at its end, stay as they are.
"""
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, UserPromptPart

from agentogami.hosts.workspace_transcripts import _wire_transcript

HANDOFF = 'I confirmed removing opening-hours.txt from my agent’s knowledge. Please remove it.'


def _texts(rows):
    return [(message['role'], part['text']) for message in _wire_transcript(rows) for part in message['parts']
            if part['kind'] == 'text']


def test_a_note_naming_the_call_it_precedes_is_never_shown_and_the_designers_words_are():
    rows = [('r', 0, ModelRequest(parts=[UserPromptPart(content=HANDOFF)])),
            ('r', 1, ModelResponse(parts=[TextPart(content='Hand-off: call get_page_selection first.'),
                                          ToolCallPart(tool_name='get_page_selection', args={}, tool_call_id='c1')])),
            ('r', 2, ModelResponse(parts=[TextPart(content='I am taking opening-hours.txt out of what your agent reads.'),
                                          ToolCallPart(tool_name='remove_source', args={}, tool_call_id='c2')])),
            ('r', 3, ModelResponse(parts=[TextPart(content='Done: opening-hours.txt is removed.')]))]
    assert _texts(rows) == [('user', HANDOFF),
                            ('assistant', 'I am taking opening-hours.txt out of what your agent reads.'),
                            ('assistant', 'Done: opening-hours.txt is removed.')]


def test_text_after_the_call_or_in_a_reply_without_one_is_the_designers_answer_and_stays():
    rows = [('r', 1, ModelResponse(parts=[ToolCallPart(tool_name='get_page_selection', args={}, tool_call_id='c1'),
                                          TextPart(content='I read the selection with get_page_selection.')])),
            ('r', 2, ModelResponse(parts=[TextPart(content='Next I would call remove_source.')]))]
    assert _texts(rows) == [('assistant', 'I read the selection with get_page_selection.'),
                            ('assistant', 'Next I would call remove_source.')]


def test_a_blank_line_before_a_call_is_not_a_message_of_the_brain():
    """A local model can write an empty line between its thinking and each tool call; Studio showed one "Brain" with nothing under it
    for each."""
    rows = [('r', 1, ModelResponse(parts=[TextPart(content='\n\n'), ToolCallPart(tool_name='read_source', args={}, tool_call_id='c1')])),
            ('r', 2, ModelResponse(parts=[TextPart(content='I read the handbook.')]))]
    assert _texts(rows) == [('assistant', 'I read the handbook.')]
    assert [part['kind'] for message in _wire_transcript(rows) for part in message['parts']] == ['tool', 'text']
