"""A designed tool whose result is the finished reply says so with its return annotation, `-> Reply`.

The grammar (as `File`): the declaration gains `reply: true` only when the code says `-> Reply`, so every tool registered
before keeps its declaration and module name; a tool that changes things cannot be one; a declaration edited to say what its code
does not is refused. The tool is a `ToolSpec` with `reply`, its description tells the model how to place the result, and the
runners define `Reply` (a str) as they define `File`. The host answers with the text as `result`, the shape the run's end places."""
import pytest

from agentogami import custom_tools
from agentogami.contracts import OutcomeKind
from agentogami.hosts import custom_tools as host_tools
from agentogami.hosts import scaffold_execution
from agentogami.testing.db import run_async

HASH = 'sha256:' + 'c' * 64
MANIFEST = {'name': 'weekly_report', 'version': 1, 'purpose': 'The weekly report, ready to send', 'side_effects': False,
            'secret_refs': [], 'egress': [], 'dependencies': [], 'reads': [], 'writes': [], 'traces_to': []}
CODE = ('def weekly_report(week: str) -> Reply:\n'
        '    """The weekly report, ready to send."""\n'
        '    return "Weekly report, " + week + "\\n\\nRevenue: 579.75\\n"\n')


@pytest.fixture(autouse=True)
def _unconfined_runner(monkeypatch):
    from agentogami.testing.custom_tools_local import allow_unconfined
    allow_unconfined(monkeypatch)


def test_a_reply_tool_is_declared_by_its_return_annotation_and_tells_the_model_how_to_place_its_text():
    declaration = custom_tools.declaration_of(MANIFEST, CODE, HASH)
    assert declaration['reply'] is True
    assert custom_tools.read_declaration(custom_tools.module_name(declaration), custom_tools.source_of(declaration)) == declaration
    [tool] = custom_tools.custom_tool(declaration)
    assert tool.spec.reply is True
    assert '[[result:weekly_report]]' in tool.fn.__doc__
    # Two drafts are two calls and two markers; the model is told the markers follow the calls
    assert 'After several calls, write one marker per call, in call order.' in tool.fn.__doc__
    # without the annotation nothing changes: no field, so every registered tool keeps its module name
    plain = custom_tools.declaration_of(MANIFEST, CODE.replace('-> Reply', '-> str'), HASH)
    assert 'reply' not in plain
    [plain_tool] = custom_tools.custom_tool(plain)
    assert plain_tool.spec.reply is False and '[[result:' not in plain_tool.fn.__doc__


def test_a_tool_that_changes_things_cannot_be_a_reply_tool():
    manifest = {**MANIFEST, 'side_effects': True, 'egress': ['api.example.com']}
    with pytest.raises(ValueError, match='Reply'):
        custom_tools.declaration_of(manifest, CODE, HASH)


def test_a_declaration_edited_to_say_reply_when_its_code_does_not_is_refused():
    declaration = custom_tools.declaration_of(MANIFEST, CODE, HASH)
    plain = custom_tools.declaration_of(MANIFEST, CODE.replace('-> Reply', '-> str'), HASH)
    for edited in ({**plain, 'reply': True}, {**declaration, 'reply': False}, {**declaration, 'reply': 'yes'}):
        with pytest.raises(ValueError):
            custom_tools.check(edited)
    no_reply = dict(declaration)
    del no_reply['reply']
    with pytest.raises(ValueError):
        custom_tools.check(no_reply)


def test_the_runners_define_reply_and_the_host_answers_with_the_text_as_result():
    assert "'Reply': Reply" in scaffold_execution._DRIVER
    declaration = custom_tools.declaration_of(MANIFEST, CODE, HASH)
    outcome = run_async(host_tools.CustomTools().call(declaration, {'week': '27 July'}))
    assert outcome.kind is OutcomeKind.SUCCESS, outcome.model_result
    assert outcome.model_result == {'result': 'Weekly report, 27 July\n\nRevenue: 579.75\n'}


def test_the_designer_is_told_in_p13_and_p14_and_the_frozen_rollbacks_keep_their_text():
    """One sentence where the tool format is described: p13's (and p13l's) propose_domain_tool description and p14's folder
    format. p11 and p12 are frozen rollbacks: their texts are byte for byte as before (tests/clients/brain/test_prompt_p12.py pins
    p11's by digest); a runtime marker works in every pack, only the designer's knowledge of `-> Reply` differs."""
    from brain import agent_folder, tool_text
    # (new, 2026-11-27) p13's words now say why and when (tests/clients/brain/test_p13_domain_tool_text.py)
    assert 'is -> Reply, not str: the platform places it in the answer' in tool_text.P13_DESCRIPTIONS['propose_domain_tool']
    assert '`-> Reply` marks finished text the\nagent places instead of retyping' in agent_folder.FORMAT
    # And a File argument's pasted-data reference, in both packs
    assert "or of the person's message (message) when they paste it" in tool_text.P13_DESCRIPTIONS['propose_domain_tool']
    assert "or of the person's message (`message`) for pasted data" in agent_folder.FORMAT
    assert 'message' not in tool_text.P12_DESCRIPTIONS['propose_domain_tool']
    assert 'Reply' not in tool_text.P12_DESCRIPTIONS['propose_domain_tool']
    assert 'propose_domain_tool' not in tool_text.P14_DESCRIPTIONS
