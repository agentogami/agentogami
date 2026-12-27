"""A way to reach people that an agent's instructions state, and nobody gave: the build card says so under "I assumed".

The comparison is by code, so both ways are tested: the same contact written differently is not listed, one digit off is; and what only
looks like a contact (an order number, a date, opening times, a tool's own address, a secret reference) never makes a line."""
import json
from pathlib import Path

import pytest

from agentogami.hosts import assumed_contacts
from agentogami.hosts.assumed_contacts import contacts_in, not_in


def found(text):
    return [(item['kind'], item['value']) for item in contacts_in(text)]


def missing(instructions, said):
    return [item['value'] for item in not_in(contacts_in(instructions), said)]


@pytest.mark.parametrize('text, contacts', [
    ('For anything else, tell them to call 020 7946 0123.', [('phone', '020 7946 0123')]),
    ('Give +44 (0)20 7946 0123 when asked.', [('phone', '+44 (0)20 7946 0123')]),
    ('Phone: 8005550199 (24 hours a day)', [('phone', '8005550199')]),
    ('Call 020 7946 0123 24/7 or 020 7946 0456.', [('phone', '020 7946 0123'), ('phone', '020 7946 0456')]),
    ('Call 020 7946 0123 / 020 7946 0456.', [('phone', '020 7946 0123'), ('phone', '020 7946 0456')]),
    ('با شماره تلفن ۰۲۱-۸۸۸۸۱۲۳۴ تماس بگیرند.', [('phone', '۰۲۱-۸۸۸۸۱۲۳۴')]),
    ('اتصل على ٠٢٠ ٧٩٤٦ ٠١٢٣.', [('phone', '٠٢٠ ٧٩٤٦ ٠١٢٣')]),
    ('Llame al 912 345 678.', [('phone', '912 345 678')]),
    ('お電話は03-1234-5678まで。', [('phone', '03-1234-5678')]),
    ('전화 02-1234-5678로 문의하세요.', [('phone', '02-1234-5678')]),
    ('请致电13812345678。', [('phone', '13812345678')]),
    ('WhatsApp: https://wa.me/442079460123', [('phone', '+442079460123')]),
    ('Write to Help@Shop.example, or visit https://www.shop.example/returns/.',
     [('email', 'Help@Shop.example'), ('web', 'https://www.shop.example/returns/')]),
    ('Opening hours are on www.shop.example, prices on oursite.com/prices.', [('web', 'www.shop.example'), ('web', 'oursite.com/prices')]),
    ('Show https://shop.example/orders/{number} for an order.', [('web', 'https://shop.example/orders/')]),
    ('Free to call (0800 123 4567).', [('phone', '0800 123 4567')]),
    ('Call (020) 7946 0123.', [('phone', '(020) 7946 0123')]),
    ('Call 020 7946 0123. Repeat: call (020) 7946-0123.', [('phone', '020 7946 0123')]),
])
def test_the_contacts_of_a_text_are_found_as_it_writes_them_each_once(text, contacts):
    assert found(text) == contacts


@pytest.mark.parametrize('text', [
    'If they call about order 1002345, ask for the postcode.',
    'When someone calls, ask for the order number 4500012345.',
    'Call the tool on 2026-12-24 10:00 or 24.12.2026.',
    'People can call Mon to Fri 10.00-18.00 and 0900-1700 on Saturday.',
    'Contact us about budgets over 1 000 000 or 1.000.000.',
    'The office was open in 2024-2025; call later.',
    'Look up item SKU-100-2345-678 when they call.',
    'An order number looks like 100-23456, call the lookup with it.',
    'Read the key from vault:shop/020-7946-0123, never call it out.',
    'An address such as name@shop.com is an email address.',
    'Mail to name@example.com is a sample.',
    'Call it once (2026-12-24, 10:00).',
    'Use the tool orders.add.store and the setting owner.key.shop.',
    'The site runs on Booking.com and ASP.NET.',
    'Answer in two sentences. Never promise a refund.',
])
def test_what_only_looks_like_a_contact_is_not_taken_for_one(text):
    assert found(text) == []


@pytest.mark.parametrize('instructions, said', [
    ('Call 020 7946 0123.', 'our number is +44 (0) 20-7946-0123'),
    ('Call +44 20 7946 0123.', 'our number is 02079460123, thanks'),
    ('Call 0044 20 7946 0123.', 'ring us: (020) 7946 0123'),
    ('Call +1 (800) 555-0199.', '800.555.0199'),
    ('Call 1-800-555-0199.', 'phone 800 555 0199'),
    ('Call 020 7946 0123 10 lines are open.', 'It is 020 7946 0123.'),
    ('Call 021-88881234.', 'شماره ما ۰۲۱ ۸۸۸۸ ۱۲۳۴ است'),
    ('با تلفن ۰۲۱-۸۸۸۸۱۲۳۴ تماس بگیرند.', 'call us on 021 8888 1234'),
    ('Write to help@shop.example.', 'mail goes to HELP@Shop.Example.'),
    ('Visit https://www.shop.example/.', 'our site is shop.example'),
    ('Visit www.shop.example/returns.', 'see HTTPS://Shop.example/Returns/'),
    ('Visit http://shop.example', 'https://shop.example/about has it all'),
])
def test_the_same_contact_written_another_way_was_given(instructions, said):
    assert missing(instructions, said) == []


@pytest.mark.parametrize('instructions, said', [
    ('Call 020 7946 0123.', 'our number is 020 7946 0124'),
    ('Call 020 7946 0123.', 'our number is 020 7946 01234'),
    ('Call 020 7946 0123.', 'our number is 020 7947 0123'),
    ('Call 020 7946 0123.', 'our order numbers look like 7946 0123'),
    ('Call 020 7946 0123.', ''),
    ('Write to help@shop.example.', 'hello@shop.example'),
    ('Write to help@shop.example.', 'help@shop.example.net'),
    ('Write to help@shop.example.', 'nohelp@shop.example'),
    ('Visit www.shop.example.', 'myshop.example'),
    ('Visit www.shop.example.', 'mail help@shop.example'),
    ('Visit www.shop.example/returns.', 'our site is www.shop.example'),
])
def test_a_contact_that_differs_was_not_given(instructions, said):
    assert len(missing(instructions, said)) == 1


def test_the_card_and_the_checker_say_the_same_sentence():
    words = json.loads((Path(assumed_contacts.__file__).parents[2] / 'ui/src/i18n/messages/en.json').read_text())
    for kind in ('phone', 'email', 'web'):
        [sentence] = assumed_contacts.sentences([{'kind': kind, 'value': 'X'}])
        assert sentence == words[f'buildcard.assumed.{kind}'].replace('{contact}', 'X')
    assert assumed_contacts.sentences(None) == () == assumed_contacts.sentences([{'kind': 'other', 'value': 'X'}, 'planted'])


def test_an_address_a_tool_of_the_agent_is_connected_to_and_a_contact_already_listed_make_no_line(monkeypatch):
    """The words and the knowledge are asked only for what is left; a host is enough for a tool's address, never for a contact of the client."""
    from agentogami.kernel.compose import kept_queries
    from agentogami.testing.db import run_async
    left = []

    async def said(*args):
        return ()

    async def knowledge(routes, principal, workspace_id, manifest, contacts):
        left.extend(contacts)
        return contacts
    monkeypatch.setattr('agentogami.hosts.quality_client_requests.typed_until', said)
    monkeypatch.setattr(assumed_contacts, '_not_in_the_knowledge', knowledge)
    monkeypatch.setattr(kept_queries, 'module_text', lambda root, module: {'conn_1': '{"base_url":"https://api.stock.example/v1"}'}[module])
    manifest = {'assumed': ['Visitors call 020 7946 0123.'], 'spec': {
        'instructions': 'Call 020-7946-0123, or 020 7946 0456. Read stock from https://api.stock.example/v1/items, orders from https://orders.example/x, '
                        'and alert ops@shop.example. More on https://www.shop.example.',
        'tools': {'modules': ['conn_1', 'packaged']}, 'mcp': {'orders': {'server': 'https://orders.example/mcp'}},
        'capabilities': {'send_email': {'to': 'ops@shop.example'}, 'retrieval': {'index': 'https://www.shop.example'}}}}
    found = run_async(assumed_contacts.unsaid_contacts(None, None, None, 'ws', manifest, '/nowhere'))
    assert [item['value'] for item in found] == ['020 7946 0456', 'https://www.shop.example'] and left == found


def test_instructions_without_a_contact_read_nothing():
    from agentogami.testing.db import run_async
    assert run_async(assumed_contacts.unsaid_contacts(None, None, None, 'ws', {'spec': {'instructions': 'Be brief.'}}, '/nowhere')) == []
