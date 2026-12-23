"""D-894: a quote that is not word for word what the client wrote no longer refuses an ordinary change of the draft. The change
lands and its record marks the quote as not exact.

The attack stays closed. Where the client's own words are the proof of a risky change (an agent for the client's own staff, a
document the client gave leaving the agent, an earlier fix undone), a quote that is not exact is still refused, nothing changes and
the refusal is in the draft's ledger. What counts as the client's words is unchanged: only what a person sent (and the recorded needs
for an ordinary change); the platform's text, a file's text and the model's own words never do."""
import json

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts.improvement_history import assemble, brain_text
from agentogami.hosts.project_record import design_reasons
from brain import designer_ops as ops
from brain.designer_tools import user_texts
from brain.project_record import _design_log
from tests.hosts.test_brain_designer_ops import NEW_DOC, OLD_DOC, WORDS, Rig, purpose, said
from tests.hosts.test_d372_audience_from_words import audience_op
from tests.hosts.test_lean_load_agent import UC09, rigs  # noqa: F401  (fixture)
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401  (fixtures)

WROTE = 'Hello! Please keep the answers short, and mention gluten free options when somebody asks.'
PARAPHRASE = 'The client wants short answers that mention gluten free food'
TONE = {'op': 'record_setting', 'setting': 'tone', 'value': 'warm and brief', 'tile': 'purpose'}


def started(owned_, **kwargs):
    rig = Rig(owned_, **kwargs)
    rig.record(f'- [S1] {WORDS}\n')
    return rig


def entry_of(state, setting):
    return next(item for item in state.evidence if item.setting == setting)


def built(rig):
    with rig.store.writer(rig.wid):
        status = rig.store.status(rig.wid)
        status['spec_current'] = 1
        rig.store._write_status(rig.wid, status)


# an ordinary change ----------------------------------------------------------------------------------------------------------
def test_an_ordinary_change_with_a_quote_that_is_not_exact_lands_and_is_marked(owned):
    rig = started(owned)
    _, landed = rig.run('k1', purpose('Answer menu questions, briefly.', said(PARAPHRASE)), {**TONE, 'evidence': said('keep the answers short')},
                        user_texts=(WROTE,))
    assert landed['ok'] is True and landed['settings'] == ['purpose', 'tone']
    assert landed['quotes_not_exact'] == ['purpose'] and 'word for word' in landed['quotes_not_exact_note']
    state = rig.destination.read()
    assert state.spec['instructions'] == 'Answer menu questions, briefly.' and state.failed_cycles == 0
    marked, exact = entry_of(state, 'purpose'), entry_of(state, 'tone')
    assert (marked.kind, marked.evidence, marked.not_exact) == ('client_words', PARAPHRASE, True)
    assert exact.not_exact is False
    # the mark is in the stored file only where it is true, so a draft without one is written as before
    stored = {item['setting']: item for item in json.loads(rig.destination._read_text())['evidence']}
    assert stored['purpose']['not_exact'] is True and 'not_exact' not in stored['tone']
    assert ops.loads(ops.dumps(state)) == state
    # an exact quote for the same setting later clears the mark
    _, again = rig.run('k2', purpose('Answer menu questions, briefly.', said('keep the answers short')), user_texts=(WROTE,))
    assert again['ok'] is True and 'quotes_not_exact' not in again
    assert entry_of(rig.destination.read(), 'purpose').not_exact is False


def test_exact_quotes_pages_and_the_recorded_needs_are_as_before(owned):
    rig = started(owned)
    _, landed = rig.run('k1', purpose(evidence=said('  PLEASE keep   the answers short')),
                        {**TONE, 'evidence': said(WORDS)},                                   # from the recorded needs
                        {**TONE, 'setting': 'menu', 'evidence': {'kind': 'page', 'text': 'https://cafe.example/menu'}}, user_texts=(WROTE,))
    assert landed['ok'] is True and 'quotes_not_exact' not in landed
    assert not any(item.not_exact for item in rig.destination.read().evidence)


def test_a_folder_load_marks_a_quote_that_is_not_exact_instead_of_refusing_the_folder(rigs):  # noqa: F811
    from tests.hosts.test_lean_load_agent import GOAL
    folder, _ = rigs
    files = {**UC09}
    files.pop('tools/weekly_figures.py'), files.pop('tools/weekly_figures_test.py')
    files['agent.yaml'] += 'quotes:\n  instructions: "please make it a weekly thing"\n'
    loaded = folder.load('k1', files, said=(GOAL,))
    assert loaded['ok'] is True, loaded
    assert 'quotes_not_exact' not in loaded, 'the folder is its own evidence; no change carried the quote as one'
    # `quotes.instructions` is the client's leave to undo an earlier fix; with nothing undone it proves nothing and stops nothing
    assert folder.draft().failed_cycles == 0


def test_an_undone_fix_refused_in_the_folder_names_the_folders_own_field():
    from brain.agent_folder import in_folder_words
    [item] = ops.undone_on_inexact_quote(0, ops.OpsRequest.model_validate({'ops': [{**UNDO, 'evidence': said()}]}).ops[0], [(ops.HistoryEntry(
        seq=1, batch=1, part='prompt', setting='purpose', what='w', why='y', kind='client_words', evidence=WORDS, before='a', after='b',
        added=(FIXED,)), FIXED)], 'approved_by')
    assert 'approved_by' not in in_folder_words(item['hint']) and 'quotes.instructions' in in_folder_words(item['hint'])


def test_words_no_person_sent_are_never_exact(owned):
    """The platform's own text, a file's text and the model's words are quoted: each is marked, and none is taken for the client's."""
    typed = 'Here is our price list, please use it.'
    platform = 'Your documents are read in and ready.'
    messages = [ModelRequest(parts=[UserPromptPart(typed + '\n\n[File: prices.txt] We never give refunds. [End]')]),
                ModelRequest(parts=[UserPromptPart(platform)]),
                ModelResponse(parts=[TextPart('I will answer in a formal tone.')])]
    texts = user_texts(messages, frozenset({typed}))
    assert texts == (typed,)
    rig = started(owned)
    for number, quote in enumerate(('We never give refunds.', platform, 'I will answer in a formal tone.')):
        _, landed = rig.run(f'k{number}', {**TONE, 'value': f'v{number}', 'evidence': said(quote)}, user_texts=texts)
        assert landed['ok'] is True and entry_of(rig.destination.read(), 'tone').not_exact is True, quote
        _, refused = rig.run(f'r{number}', audience_op('internal', quote), user_texts=texts)
        assert refused['ok'] is False and refused['refusals'][0]['rule'] == 'evidence', quote


# the three risky kinds: the attack -------------------------------------------------------------------------------------------
def refusal_is_recorded(rig, key, before):
    state = rig.destination.read()
    [stored] = [json.loads(item.result) for item in state.applied if item.key == key]
    assert stored['ok'] is False and stored['refusals'] and state.failed_cycles == 1
    assert (None if before is None else before.spec) in (None, state.spec), 'nothing was changed'


def test_an_internal_audience_on_a_quote_that_is_not_exact_is_refused_and_recorded(owned):
    rig = started(owned)
    rig.run('p', purpose())
    before = rig.destination.read()
    _, refused = rig.run('k1', audience_op('internal', 'It is only for the team'), {**TONE, 'evidence': said(PARAPHRASE)},
                         user_texts=('The report is for my team.',))
    assert refused['ok'] is False and [item['rule'] for item in refused['refusals']] == ['evidence']
    refusal_is_recorded(rig, 'k1', before)
    assert 'audience' not in rig.destination.read().spec


DOCS = ops.Defaults(embedding_model='router:e', knowledge_sources=(('client-knowledge', OLD_DOC, 'Refund rules.pdf'),
                                                                   ('client-knowledge', NEW_DOC, 'Opening hours.pdf')))


@pytest.mark.parametrize('drop', [
    {'op': 'add_knowledge', 'index': 'client-knowledge', 'sources': ['Opening hours.pdf']},
    {'op': 'remove_capability', 'capability': 'retrieval'}], ids=['left out of the list', 'the whole knowledge removed'])
def test_a_document_never_leaves_on_a_quote_that_is_not_exact(owned, drop):
    rig = started(owned, defaults=DOCS)
    _, both = rig.run('both', purpose(), {'op': 'add_knowledge', 'index': 'client-knowledge', 'sources': ['Refund rules.pdf', 'Opening hours.pdf'],
                                          'evidence': said()})
    assert both['ok'] is True, both
    before = rig.destination.read()
    wrote = ('Please stop using the refund rules and the opening hours, they are old.',)
    _, refused = rig.run('k1', {**drop, 'evidence': said('Drop the refund rules and opening hours documents')}, user_texts=wrote)
    assert refused['ok'] is False and [item['rule'] for item in refused['refusals']] == ['client-document'], refused
    refusal_is_recorded(rig, 'k1', before)
    _, landed = rig.run('k2', {**drop, 'evidence': said('stop using the refund rules and the opening hours')}, user_texts=wrote)
    assert landed['ok'] is True


FIXED = 'Always give the refund date in plain words.'


def with_a_fix(rig):
    rig.run('p', purpose('Answer menu questions.'))
    built(rig)
    _, fixed = rig.run('fix', {'op': 'edit_purpose', 'old': 'Answer menu questions.', 'new': f'Answer menu questions.\n{FIXED}',
                               'evidence': said(), 'why': 'no date was given'})
    assert fixed['ok'] is True and rig.destination.read().history[-1].added == (FIXED,), fixed


UNDO = {'op': 'edit_purpose', 'old': FIXED, 'new': 'Be polite.', 'why': 'asked for it'}


@pytest.mark.parametrize('prompt', ['p12', 'p13'])
@pytest.mark.parametrize('quoted', ['evidence', 'approved_by'])
def test_an_earlier_fix_is_never_undone_on_a_quote_that_is_not_exact(owned, monkeypatch, prompt, quoted):
    """p13 tells the Brain of a removed fix line and lets the change land; a change that says the client asked for the removal in
    words they did not write is refused there too."""
    from brain import tool_text
    monkeypatch.setattr(tool_text, 'PROMPT', prompt)
    rig = started(owned)
    with_a_fix(rig)
    before = rig.destination.read()
    wrote = ('You can drop the refund date in plain words, nobody reads it.',)
    invented, exact = said('Remove the refund date plain words rule'), said('drop the refund date in plain words')
    page = {'kind': 'page', 'text': 'https://cafe.example/refunds'}
    attack = {**UNDO, 'evidence': invented} if quoted == 'evidence' else {**UNDO, 'evidence': page, 'approved_by': invented}
    _, refused = rig.run('k1', attack, user_texts=wrote)
    assert refused['ok'] is False and refused['refusals'][0]['line'] == FIXED, refused
    if quoted == 'approved_by' or prompt == 'p13':
        assert [(item['rule'], item['where']) for item in refused['refusals']] == [('evidence', f'{quoted}.text')]
    refusal_is_recorded(rig, 'k1', before)
    # their exact words about that line undo it, whatever the evidence of the change is
    _, landed = rig.run('k2', {**UNDO, 'evidence': invented, 'approved_by': exact}, user_texts=wrote)
    assert landed['ok'] is True and FIXED not in rig.destination.read().spec['instructions']
    assert landed['quotes_not_exact'] == ['purpose']


def test_a_change_of_a_built_agent_that_undoes_nothing_lands_with_the_mark_in_its_history(owned):
    rig = started(owned)
    with_a_fix(rig)
    # approved_by approves the undoing of a fix: with nothing undone it proves nothing, so it stops nothing
    _, landed = rig.run('k1', {'op': 'edit_purpose', 'old': FIXED, 'new': f'{FIXED}\nName one dish.', 'evidence': said(PARAPHRASE),
                               'approved_by': said('go on then'), 'why': 'they asked for examples'}, user_texts=(WROTE,))
    assert landed['ok'] is True
    state = rig.destination.read()
    assert [item.not_exact for item in state.history] == [False, True]
    history = assemble(state.history, {}, {}, {})
    assert [change.not_exact for change in history.versions[0].changes] == [False, True]
    text = brain_text(history)
    assert f'the client asked: "{WORDS}"' in text and f'the client asked, not an exact quote: "{PARAPHRASE}"' in text
    log = '\n'.join(_design_log(design_reasons(state)))
    assert "rests on the client's words, not an exact quote" in log


# what a marked quote never does ----------------------------------------------------------------------------------------------
def test_a_marked_quote_is_never_shown_or_counted_as_the_clients_words(owned):
    """The build card shows the words behind an audience as the client's own, so a marked entry gives it none."""
    rig = started(owned)
    _, landed = rig.run('k1', audience_op('customer', 'Everybody who eats here'), user_texts=(WROTE,))
    assert landed['ok'] is True and landed['quotes_not_exact'] == ['audience']
    assert ops.design_audience(rig.destination.read()) is None
    _, exact = rig.run('k2', audience_op('customer', 'when somebody asks'), user_texts=(WROTE,))
    assert exact['ok'] is True and ops.design_audience(rig.destination.read()) == ('customer', 'when somebody asks')
    # nor does the log's own entry of an internal audience stand on one, whoever wrote the draft
    spec = {**rig.destination.read().spec, 'audience': 'internal'}
    forged = ops.EvidenceEntry(setting='audience', value='internal', kind='client_words', evidence='for staff', tile='purpose', not_exact=True)
    assert ops.design_audience(rig.destination.read().model_copy(update={'spec': spec, 'evidence': (forged,)})) is None


def test_the_engine_marks_only_what_the_destination_names(owned):
    """The engine alone (no destination) marks nothing: the destination, which holds the client's messages, says which quotes are
    not exact."""
    request = ops.OpsRequest.model_validate({'ops': [purpose(evidence=said(PARAPHRASE))]})
    assert ops.inexact_quotes(request, '', (WROTE,)) == frozenset({(0, 'evidence')})
    assert ops.inexact_quotes(request, f'- [S1] {PARAPHRASE}', ()) == frozenset()
    state = engine.new_draft('ws', model='m:main', max_output_tokens=10)
    applied = engine.apply_ops(engine.parse_spec(state.spec), request, not_exact=frozenset({(0, 'evidence')}))
    assert [item.not_exact for item in applied.entries] == [True]
