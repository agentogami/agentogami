"""Whose words let an action through, and how much of them the client sees on the card.

The Brain only points at the client's words. The host finds them in what he typed, keeps his whole sentence, and with a short reply the
Brain's message it answered. The attacks: a quote that leaves out the "never", a letter, a "yes" to nothing, one "yes" used twice, a
brief the Brain wrote, another person's words, a key typed in the chat. The first half is pure; the second reads the real tables."""
import pytest
from sqlalchemy import update
from types import SimpleNamespace

from clients.brain.test_asgi_brain import _headers, brain_api_db, brain_client  # noqa: F401
from test_api import no_network  # noqa: F401
from test_home_conversation import drive, home_api, person
from agentogami.hosts.client_words import picked
from agentogami.hosts.delivery_widget import question_text
from agentogami.kernel.state import tables
from agentogami.testing.census.models import Text
from agentogami.testing.db import run_async
from brain.client_words import MAX_SAID_CHARS, QUESTION_CHARS, Said, answered, answers, own_answer, question_in, whose
from brain.connector_drafts import RunsAnswer
from tests.hosts.test_client_word_staging import RUNS, drafts
from tests.hosts.test_lean_plugins import WITH_API, owned, page, principal, rigs  # noqa: F401  (fixtures)

NEVER = 'Please never cancel orders at once, always ask me first'
FILLER = 'We sell bread and cakes in two shops. ' * 10


def answer(action, quote, *messages, at_once=True, held=None):
    return answered({action: RunsAnswer(at_once=at_once, said=quote)}, messages, held)


def test_attack_a_quote_that_leaves_out_the_never_is_stored_with_it():
    kept, _ = answer('cancel_order', 'cancel orders at once', Said(NEVER))
    assert kept == {'cancel_order': {'at_once': True, 'said': NEVER}}, 'the card shows him his own sentence'


@pytest.mark.parametrize('sentence', [
    'Never for order no. 7 cancel it at once.', 'Should it cancel it at once? No, always ask me.',
    'NEVER DO THIS FOR ME: cancel it at once.', 'Never at once:\n\n- cancel it at once\n- refunds.'])
def test_attack_of_a_long_message_the_whole_sentence_is_kept(sentence):
    kept, _ = answer('cancel_order', 'cancel it at once', Said(FILLER + sentence + ' ' + FILLER))
    assert kept['cancel_order']['said'] == sentence


@pytest.mark.parametrize('quote', ['e', 'cancel orders at onc', 'ancel orders', '...', 'cancel all orders at once'])
def test_attack_a_quote_that_is_not_whole_words_of_one_message_is_refused(quote):
    kept, why = answer('cancel_order', quote, Said(NEVER), Said('all orders'))
    assert kept == {} and 'not in what the client wrote' in why and 'naming the action' in why


def test_the_same_words_in_other_letters_are_still_his():
    persian = 'سفارش‌ها را فوري لغو كن، شماره ۷ هم'
    assert answer('cancel_order', 'سفارشها را فوری لغو کن', Said(persian, 'At once?'))[0]['cancel_order'] == {
        'at_once': True, 'said': persian, 'asked': 'At once?'}
    assert answer('cancel_order', '直接取消订单', Said('客人要求时可以直接取消订单', 'At once?'))[1] is None


def test_a_sentence_too_long_for_the_card_is_not_cut():
    kept, why = answer('cancel_order', 'cancel at once', Said('never ' + 'and so on ' * (MAX_SAID_CHARS // 10) + 'cancel at once'))
    assert kept == {} and 'too long to show whole' in why


def test_a_short_reply_is_kept_with_the_question_it_answered_and_alone_it_is_refused():
    question = 'Should I delete a customer at once when they ask, or do you confirm each one?'
    kept, _ = answer('delete_customer', 'yes', Said('Yes, at once', question))
    assert kept == {'delete_customer': {'at_once': True, 'said': 'Yes, at once', 'asked': question}}
    for reply in ('yes', 'ok, do that'):
        kept, why = answer('delete_customer', reply, Said(reply))
        assert kept == {} and 'short reply to no question of yours' in why and 'naming the action' in why
    # a short message that names the action itself needs no question
    assert answer('delete_customer', 'delete customers at once', Said('delete customers at once'))[1] is None


def test_attack_a_yes_used_for_an_action_added_later_stands_beside_the_old_question():
    """Not refused: whether the question is about this action is for the client to see, and the card shows him both."""
    asked = 'Should cancellations go through at once?'
    messages = (Said('yes', asked), Said('Please also let it delete customers for us when somebody writes to us about their data and so on', 'Ok.'))
    kept, _ = answer('delete_customer', 'yes', *messages)
    assert kept['delete_customer'] == {'at_once': True, 'said': 'yes', 'asked': asked}
    # the newest "yes" stands for a new answer; the one already held stays as it is, so the same folder loads as before
    more = (*messages, Said('yes', 'Shall the logo be blue?'))
    assert answer('delete_customer', 'yes', *more)[0]['delete_customer']['asked'] == 'Shall the logo be blue?'
    assert answer('delete_customer', 'yes', *more, held=kept)[0] == kept
    assert answer('delete_customer', 'yes', *more, at_once=False, held=kept)[0]['delete_customer']['asked'] == 'Shall the logo be blue?'


def test_attack_a_stored_answer_is_the_clients_only_whole_and_with_its_own_question():
    messages = (Said(NEVER), Said('yes', 'Shall the logo be blue?'))
    assert own_answer('cancel_order', {'at_once': True, 'said': NEVER}, messages)
    for stored in ({'said': 'cancel orders at once'}, {'said': 'yes'}, {'said': 'yes', 'asked': 'Cancel orders at once?'},
                   {'said': NEVER, 'asked': 'Cancel orders at once?'}, {'said': 'Always cancel at once'}):
        assert not own_answer('cancel_order', {'at_once': True, **stored}, messages), stored
    assert answers('cancel_order', 'yes', ()) == ([], 'not_said')


# Which question a short reply answered ------------------------------------------------------------------------------------------------

REPORT = """**Tasks passed 9 of 12 self-test cases.** The demo is built but not live.

- **Account lookup:** It showed only the name and company. Was the email asked for? It was not.
- **Deletion:** The test expected an approval request right away.

I recommend clarifying the two replies before publishing. **Would you like me to make those fixes?**"""
LATER = 'From now on deleting a task can also go through at once.'


def test_attack_a_reply_that_says_what_it_is_about_is_not_shown_as_the_answer_to_an_unrelated_question():
    """The self-test report asked about fixes; the client wrote about deleting. Only his own sentence is his answer."""
    message = Said(LATER, REPORT)
    kept, _ = answer('delete_sample_task', LATER, message)
    assert kept == {'delete_sample_task': {'at_once': True, 'said': LATER}}
    assert own_answer('delete_sample_task', kept['delete_sample_task'], (message,)), 'the build finds the same answer'


def test_a_bare_yes_shows_the_question_alone_as_plain_text_and_not_the_report_before_it():
    kept, _ = answer('delete_sample_task', 'yes', Said('yes', REPORT))
    assert kept['delete_sample_task'] == {'at_once': True, 'said': 'yes', 'asked':
        'I recommend clarifying the two replies before publishing. Would you like me to make those fixes?'}
    assert own_answer('delete_sample_task', kept['delete_sample_task'], (Said('yes', REPORT),))


def test_attack_a_yes_after_a_message_that_asks_nothing_is_refused():
    for said in ('It is built.', 'It is built. See https://example.com/tasks?page=2 for more.', 'You wrote "at once?" and I noted it.'):
        kept, why = answer('delete_sample_task', 'yes', Said('yes', said))
        assert kept == {} and 'short reply to no question of yours' in why, said


def test_the_refusal_of_a_yes_to_no_question_tells_the_brain_to_ask_a_real_question():
    """A Brain that wrote "Can you confirm: it may delete at once." asked with no question mark, so a "yes" to it is refused; the
    refusal has to say what makes its next message a question, or the client is asked a third time."""
    kept, why = answer('delete_sample_task', 'Yes, I confirm.', Said('Yes, I confirm.', 'Can you confirm: it may delete a task at once.'))
    assert kept == {} and 'ending in a question mark' in why and 'naming the action' in why
    asked = 'May it delete a task at once, without waiting for you?'
    assert answer('delete_sample_task', 'Yes, I confirm.', Said('Yes, I confirm.', asked))[0]['delete_sample_task'] == {
        'at_once': True, 'said': 'Yes, I confirm.', 'asked': asked}


def test_attack_a_reply_that_names_the_action_keeps_a_question_about_the_same_action():
    """"Yes, every task" to "do I ask you first?" means the opposite of at once, and the card has to show it."""
    asked = 'Should I ask you before I delete a task?'
    assert answer('delete_sample_task', 'yes, every task', Said('Yes, every task', asked))[0]['delete_sample_task'] == {
        'at_once': True, 'said': 'Yes, every task', 'asked': asked}


@pytest.mark.parametrize(('text', 'question'), [
    ('Done.\n\n### Next\nShould `cancel_order` go through [at once](https://example.com)?\n\nI recommend it.', 'Should cancel_order go through at once?'),
    ('Shall I cancel at once?\n\n1. Ask me each time\n2. At once', 'Shall I cancel at once? 1. Ask me each time; 2. At once'),
    ('Shall I cancel at once?\n- **Ask** me each time\n- At once', 'Shall I cancel at once? Ask me each time; At once'),
    ('I looked.\n\nCancel at once?\n\n1. Yes\n2. No\n\nWhich hours?\n\n1. Day\n2. Night', 'Cancel at once? 1. Yes; 2. No Which hours? 1. Day; 2. Night'),
    ('آماده است. لغو سفارش فوراً انجام شود؟', 'آماده است. لغو سفارش فوراً انجام شود؟'),
    ('已完成。\n\n取消订单要立即执行吗？', '取消订单要立即执行吗？')])
def test_the_question_is_read_from_the_brains_message_with_its_choices(text, question):
    assert question_in(text) == question


def test_a_long_paragraph_leaves_the_question_with_the_sentences_that_fit_before_it():
    long = 'The first test looked at the opening hours of both shops. ' * 20 + 'It is about orders. Shall I cancel at once?'
    found = question_in(long)
    assert found.endswith('shops. It is about orders. Shall I cancel at once?') and found.startswith('The first') and len(found) <= QUESTION_CHARS
    run_on = question_in('and so on ' * 60 + 'at once?')
    assert run_on.startswith('\u2026') and run_on.endswith('at once?') and len(run_on) == QUESTION_CHARS


def test_an_answer_stored_with_the_whole_message_is_not_the_clients_and_the_same_words_replace_it():
    """A draft from before holds the Brain's whole message: the build refuses it in words, and naming the same words again mends it."""
    old = {'delete_sample_task': {'at_once': True, 'said': 'yes', 'asked': REPORT}}
    messages = (Said('yes', REPORT),)
    assert not own_answer('delete_sample_task', old['delete_sample_task'], messages)
    kept, why = answer('delete_sample_task', 'yes', *messages, held=old)
    assert why is None and '**' not in kept['delete_sample_task']['asked'] and own_answer('delete_sample_task', kept['delete_sample_task'], messages)


# Whose question stands beside his words on the card ----------------------------------------------------------------------------------

UNRELATED = 'The self-test passed 8 of 11. Would you like me to make those changes and check whether demo tasks can be filed, or keep this build?'


def on_card(quote, message, *, at_once, action='file_demo_task'):
    """One action's line of the build card for `quote` of `message`, as the card's payload carries it."""
    from agentogami.hosts.buildspec_destination import with_own_words
    kept, why = answer(action, quote, message, at_once=at_once)
    assert why is None
    item = {'name': action, 'runs': 'at_once' if at_once else 'asks', **{key: kept[action][key] for key in ('said', 'asked') if key in kept[action]}}
    return with_own_words(item, action, kept[action], (message,))


def test_a_message_of_its_own_after_an_unrelated_question_is_shown_as_what_the_client_said():
    """The Brain's report ended on a question that names the tasks too; days later the client asked for something else."""
    wrote = 'Filing a task should wait for my confirmation after all.'
    assert on_card(wrote, Said(wrote, UNRELATED), at_once=False) == {
        'name': 'file_demo_task', 'runs': 'asks', 'said': wrote, 'own_words': True}


def test_attack_words_that_let_an_action_through_keep_the_question_before_them_and_do_not_call_it_answered():
    """"Yes, every task" to "do I ask you first?" means the opposite, so what came before stays on the card; that he answered it is not known."""
    line = on_card('Yes, every task', Said('Yes, every task', 'Should I ask you before I file a task?'), at_once=True)
    assert line['asked'] == 'Should I ask you before I file a task?' and line['answered'] is False


def test_an_answer_to_a_question_card_and_a_bare_yes_stay_beside_their_question():
    question = 'Should filing a task go through at once?'
    for message, at_once in ((Said('Yes, file a task at once', question, card=True), True), (Said('Ask me before each task', question, card=True), False),
                             (Said('File a task at once', question, chose=True, card=True), True), (Said('yes', question), True), (Said('no', question), False)):
        line = on_card(message.text, message, at_once=at_once)
        assert line['asked'] == question and 'answered' not in line and line['own_words'] is True, message
        assert line.get('chose', False) is message.chose


def test_what_the_client_wrote_with_request_changes_has_no_question():
    note = 'Filing a task may go through at once, I do not need to confirm it.'
    assert on_card(note, Said(note), at_once=True) == {'name': 'file_demo_task', 'runs': 'at_once', 'said': note, 'own_words': True}


# A choice he clicked on a question card ----------------------------------------------------------------------------------------------

AT_ONCE = 'Task deletion can go through at once, without waiting for my approval.'
CARD = {'questions': [{'question': 'How should deleting a task run?', 'choices': [f'{AT_ONCE} (Recommended)', 'Ask me each time'], 'multi_select': False}]}
TWO = {'questions': [*CARD['questions'], {'question': 'Which channels?', 'choices': ['Email', 'Chat, also by phone', 'Post'], 'multi_select': True},
                     {'question': 'Which hours?', 'multi_select': False}]}


@pytest.mark.parametrize(('text', 'card', 'chose'), [
    (AT_ONCE, CARD, True), ('Ask me each time', CARD, True), (f'{AT_ONCE} (Recommended)', CARD, False),
    (f'{AT_ONCE} But only mine.', CARD, False), (AT_ONCE[:-1], CARD, False), ('', CARD, False), (AT_ONCE, None, False), (AT_ONCE, AT_ONCE, False),
    (AT_ONCE, {'questions': []}, False), (f'{AT_ONCE}\nEmail, Chat, also by phone', {'questions': TWO['questions'][:2]}, True),
    (f'{AT_ONCE}\nEmail, by letter', {'questions': TWO['questions'][:2]}, False), (AT_ONCE, {'questions': TWO['questions'][:2]}, False),
    (f'{AT_ONCE}\nEmail\nDay and night', TWO, False)],
    ids=['click', 'other', 'with the mark', 'and more', 'part', 'empty', 'no card', 'a text', 'no question', 'several', 'one typed', 'one missing', 'free text'])
def test_a_reply_is_a_choice_only_when_every_part_of_it_is_an_option_of_the_card_before_it(text, card, chose):
    assert picked(text, card) is chose


def test_a_stored_answer_is_the_message_it_came_from_so_a_choice_is_never_said_to_be_typed():
    clicked, typed = Said(AT_ONCE, question_text(CARD), chose=True), Said('Delete a task at once, yes.')
    kept, _ = answer('delete_task', AT_ONCE, typed, clicked)
    assert whose('delete_task', kept['delete_task'], (typed, clicked)).chose is True
    own, _ = answer('delete_task', 'Delete a task at once', typed, clicked)
    assert whose('delete_task', own['delete_task'], (typed, clicked)).chose is False
    assert whose('delete_task', {'at_once': True, 'said': 'never said'}, (typed, clicked)) is None


@pytest.mark.postgres
def test_attack_only_the_persons_own_click_is_a_choice(brain_api_db, brain_client, tmp_path):  # noqa: F811
    """The card is the stored result of the run before. The same words sent by Studio's own text, by a run no person started, or with no card
    before them are not his choice."""
    from sqlalchemy import cast
    from sqlalchemy.dialects.postgresql import JSONB
    from agentogami.hosts.client_words import client_said
    from agentogami.hosts.quality_client_requests import platform_marks

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('Ok.') for _ in range(6)]) as (api, kernel, products, _, s):
            alice = person(s.client_id)
            wid = products.create(alice)
            runs = []

            async def sends(**body):
                started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers('alice'), json={**body, 'request_key': f'k-{len(runs)}'})
                assert started.status_code == 202, started.text
                runs.append(started.json()['run_id'])
                await drive(kernel)

            async def asks():
                async with kernel.host.engine.begin() as connection:
                    await connection.execute(update(tables.runs).where(tables.runs.c.run_id == runs[-1]).values(result=cast(CARD, JSONB)))
            await sends(input=AT_ONCE)
            await asks()
            await sends(input=AT_ONCE)
            await asks()
            await sends(input=AT_ONCE, platform_text=AT_ONCE)
            await asks()
            await sends(input='Ask me each time')
            await sends(input='Ask me each time')
            async def read():
                marks = platform_marks(products.owned(alice, wid), wid)
                return [(item.text, item.chose, item.card) for item in await client_said(kernel.host.units, alice, wid, marks)]
            before = await read()
            async with kernel.host.engine.begin() as connection:     # a run the platform started: its admission names another origin
                await connection.execute(update(tables.outbox_events).where(tables.outbox_events.c.run_id == runs[1],
                    tables.outbox_events.c.type == 'run.admitted').values(payload=tables.outbox_events.c.payload.op('||')(cast({'origin': 'platform'}, JSONB))))
            return before, await read()
    before, after = run_async(scenario())
    assert before == [(AT_ONCE, False, False), (AT_ONCE, True, True), ('Ask me each time', True, True), ('Ask me each time', False, False)]
    assert after == [(AT_ONCE, False, False), ('Ask me each time', True, True), ('Ask me each time', False, False)]


@pytest.mark.postgres
def test_what_the_client_typed_is_read_with_the_message_before_it_also_after_the_conversation_went_on_in_a_new_session(
        brain_api_db, brain_client, tmp_path, rigs):  # noqa: F811
    from agentogami.hosts.brain_designer_tools import client_texts, typed_messages
    question, secret = 'Should cancellations go through at once?', 'sk-' + 'a1b2c3d4e5f6' * 4
    home, brief = 'I run a shop and people write to us all day to cancel, so close a ticket at once when they ask us for that', 'It cancels orders at once.'

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [
                Text('Nice.'), Text('Other.'), Text('I read your brief. ' * 80 + question), Text('Good.'), Text('Ok.'), Text('Done.')]) as (
                    api, kernel, products, _, s):
            alice = person(s.client_id)
            wid = products.create(alice)
            here = f'/api/sessions/brain:{wid}/runs'
            runs = []
            for who, path, body in (('alice', '/api/home/runs', {'input': home}), ('bob', '/api/home/runs', {'input': 'Bob says cancel at once.'}),
                                    ('alice', here, {'input': brief, 'platform_text': brief}), ('alice', here, {'input': 'yes'}),
                                    ('alice', here, {'input': f'the key is {secret} and bookings wait for me'})):
                started = await api.post(path, headers=_headers(who), json={**body, 'request_key': f'k-{len(runs)}'})
                assert started.status_code == 202, started.text
                runs.append(started.json()['run_id'])
                await drive(kernel)
            async with kernel.host.engine.begin() as connection:     # the conversation is full: the next message goes on in a new one
                await connection.execute(update(tables.runs).where(tables.runs.c.run_id == runs[-1]).values(
                    status='limit_reached', limit_reason='context'))
            fresh = (await api.post(here, headers=_headers(), json={'input': 'go on', 'request_key': 'k-9'})).json()['run_id']
            await drive(kernel)
            async with kernel.host.units(_scope(alice)) as uow:
                session = (await uow.runs.get(fresh)).session_id
            assert session.startswith('session_'), session
            identity = SimpleNamespace(principal=alice, session_id=session)
            target = SimpleNamespace(store=products.owned(alice, wid), workspace_id=wid)
            return (await client_texts(kernel.host.units, identity)(), await typed_messages(kernel.host.units, identity, target)())
    one_session, said = run_async(scenario())
    assert [item.text for item in said if secret[3:] not in item.text] == [home, 'yes', said[2].text, 'go on'], said
    assert 'bookings wait for me' in said[2].text
    # the whole message: which part of it is the question is read where the answer is kept, so staging and the build read it alike
    assert said[0].asked is None and said[1].asked.startswith('I read your brief.') and said[1].asked.endswith(question)
    assert len(question_in(said[1].asked)) <= QUESTION_CHARS and question_in(said[1].asked).endswith(question)
    assert said[2].asked == 'Good.' and said[3].asked == 'Ok.', 'one conversation, also over the change of session'
    assert not any('close a ticket' in item for item in one_session), 'the reader of one session finds none of the earlier words'
    # a plugin file written before with his words still loads there
    folder, _ = rigs
    files = {**WITH_API, 'plugins/orders_api.yaml': WITH_API['plugins/orders_api.yaml'] + (RUNS % 'set_status').replace('Close', 'close')}
    loaded = folder.load('k1', files, said=said)
    assert loaded['ok'] is True and drafts(folder)['orders_api']['staged']['runs']['set_status']['said'] == home, loaded


def _scope(principal):
    from agentogami.kernel.policy import scope_of
    return scope_of(principal)
