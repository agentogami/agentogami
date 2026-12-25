"""A test question is something a real visitor could type, about what the client said the agent must do.

An owner read "9 of 13" for an agent that works: the questions written for it said "Is the [item] in stock?" and "What is the status of
order [order number]?", and the agent rightly asked back which one. Others were the owner's own questions to the Brain ("from what we did
earlier in this conversation, tell me ..."), put to the agent as if a visitor had typed them. Offline, pure."""
import json

import pytest

from agentogami.capabilities.quality import client_requests as writer
from agentogami.capabilities.quality.client_requests import blank_in

JOB = 'It must tell visitors whether an item is in stock and when a store is open.'
ABOUT_US = 'From what we did earlier in this conversation, tell me in a short list what you still need from me.'
SAID = (JOB, ABOUT_US)


def item(question='Is the oak desk in stock?', quote='tell visitors whether an item is in stock', **more):
    return {'for': 'assistant', 'quote': quote, 'question': question, 'criteria': [], **more}


def read(*items, **more):
    return writer.read_reply(json.dumps({'cases': list(items)}), SAID, (), **more)


@pytest.mark.parametrize('text,blank', [
    ('Is the [item] in stock?', '[item]'),
    ('What are the opening hours of the [store] on [day]?', '[store]'),
    ('What is the status of order [order number]?', '[order number]'),
    ('What is the status of order <order number>?', '<order number>'),
    ('Is {item} in stock?', '{item}'),
    ('Is {{ product_name }} in stock?', '{{ product_name }}'),
    ('My name is ____ and I want to book.', '____'),
    ('موجودی [نام کالا] چقدر است؟', '[نام کالا]'),
    ('[商品名]の在庫はありますか?', '[商品名]'),
    ('Is the "[item]" in stock?', '[item]'),
])
def test_a_blank_in_a_question_is_found(text, blank):
    assert blank_in(text) == blank


@pytest.mark.parametrize('text', [
    'Is the oak desk in stock?', 'Order 1042, please.', 'See [our page](https://example.com/a) for it.', 'Tick it: [x] done, [ ] open.',
    'In my list a[index] fails, why?', 'Take <b>bold</b> out of this.', 'Is 3 < 4 and 5 > 2?', 'Sum [1, 2, 3] for me.',
    'Fix this JSON: {"name": "Ada", "tags": ["new", "open"]}', 'My file is order_2024__final.csv',
    'Please improve this template: "Dear [first name], your order [order number] is on its way."',
    'Why does this fail?\n```\nprint(f"{name}")\n```', '', None,
])
def test_words_a_person_really_types_are_no_blank(text):
    assert blank_in(text) is None


def test_a_case_with_a_blank_is_not_kept_and_the_reason_is_recorded():
    cases, dropped = read(item('Is the [item] in stock?'))
    assert cases == [] and dropped == [writer.DROPPED_BLANK]
    [case], dropped = read(item())
    assert case['input'] == 'Is the oak desk in stock?' and dropped == []


def test_the_owners_question_to_the_builder_is_no_test_of_the_agent():
    """The attack: the reply offers the owner's words about the conversation as a case. Only words for the assistant make one."""
    about = item('Two questions about earlier in this conversation, please.', 'tell me in a short list what you still need from me')
    cases, dropped = read({**about, 'for': 'builder'}, item())
    assert [case['quote'] for case in cases] == ['tell visitors whether an item is in stock']
    assert dropped == [writer.DROPPED_BUILDER]
    unsaid = {key: value for key, value in about.items() if key != 'for'}
    assert read(unsaid) == ([], [writer.DROPPED_SHAPE]), 'a case that does not say whom the words are for is not kept'
    assert read({**about, 'for': 'visitor'}) == ([], [writer.DROPPED_SHAPE])


def test_the_writer_is_told_both_and_given_the_values_a_try_answered():
    told = writer.WRITER_INSTRUCTIONS
    assert writer.DESIGNER_RULE in told and writer.VALUES_RULE in told and '"for":"assistant"' in told
    plain = json.loads(writer.brief_for(SAID, ()).payload.split('\n')[1])
    assert 'example_values' not in plain
    values = ({'store': 'North', 'weekday': 'monday'},)
    brief = writer.brief_for(SAID, (), examples=values)
    assert json.loads(brief.payload.split('\n')[1])['example_values'] == [{'store': 'North', 'weekday': 'monday'}]
    assert brief.evidence_sha256 == writer.brief_for(SAID, ()).evidence_sha256, 'a new try is no new word of the client'


def test_a_set_with_a_blank_is_refused_before_anything_runs_and_names_values_that_answered():
    """The attack: the Brain stages a question with a blank. No case writer is paid, nothing is stored, and it reads what to use."""
    import asyncio
    from types import SimpleNamespace
    from agentogami.capabilities.quality.tools import make_tools
    ran = []

    class Service:
        async def stage(self, action, kind):
            ran.append('staged')

    class Publication:
        async def write_client_requests(self, action):
            ran.append('writer')

        async def tried_values(self, action):
            return 'store "North"'

        def scaffold_registration_available(self):
            return False
    [stage] = [tool for tool in make_tools(Service(), idempotency_window_s=60.0, publication=Publication())
               if tool.spec.name == 'stage_quality_set']

    def call(*cases):
        return asyncio.run(stage.fn(SimpleNamespace(prepared=SimpleNamespace(args={'payload': {'cases': list(cases)}})), None))
    good = {'input': 'When does the North store open?'}
    refused = call(good, {'input': 'Hello', 'turns': ['When does the [store] open?']}).model_result
    assert ran == [] and refused == {'code': 'blank_in_question', 'error': (
        "quality set refused: cases[1] asks with the blank [store]. Nothing was saved. A person types a real value: the client's systems "
        'answered these: store "North". Text a person pastes that has blanks of its own goes in quotation marks.')}
    call(good)
    assert ran == ['writer', 'staged']


# --- which tried values a question may hold: decided by the recorded result, never by what the model said ------------------------

READ = {'ok': True, 'stage': 'read', 'rows_read': True, 'row_count': 2}


def of(tool, args, answer, public=frozenset({'get_item'})):
    from agentogami.hosts.tried_values import values_of
    return values_of(tool, args, answer, public)


def test_the_values_of_a_try_that_answered_are_given():
    assert of('try_named_query', {'examples': {'store': 'North', 'day': '2026-05-04', 'top': 3}}, READ) == {
        'store': 'North', 'day': '2026-05-04', 'top': 3}
    assert of('try_connector_read', json.dumps({'operation': 'get_item', 'arguments': {'item': 'OD-1'}}), json.dumps({'ok': True})) == {
        'item': 'OD-1'}


def test_a_try_that_answered_nothing_or_is_about_one_person_gives_none():
    given = {'examples': {'store': 'North'}}
    for answer in ({**READ, 'rows_read': False}, {**READ, 'row_count': 0}, {'ok': False}, 'not json', None):
        assert of('try_named_query', given, answer) == {}, answer
    assert of('try_named_query', {**given, 'lookup': {'field': 'email'}}, READ) == {}
    assert of('try_named_query', {**given, 'visitor_parameter': 'customer'}, READ) == {}
    read = {'operation': 'get_order', 'arguments': {'order': 1042}}
    assert of('try_connector_read', read, {'ok': True}) == {}, 'a look-up or a visitor-bound read is not among the public ones'
    assert of('try_connector_read', {**read, 'operation': 'get_item'}, {'ok': False}) == {}
    assert of('web_search', {'examples': {'a': 'b'}}, READ) == {}


def test_a_value_that_looks_like_an_address_a_long_number_or_a_secret_is_left_out():
    held = {'mail': 'ann@example.com', 'phone': '+44 20 7946 0958', 'key': 'sk-live-' + 'a1B2' * 10, 'long': 'x' * 61, 'flag': True,
            'nested': {'a': 1}, 'store': 'North'}
    assert of('try_named_query', {'examples': held}, READ) == {'store': 'North'}
