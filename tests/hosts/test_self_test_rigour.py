"""P116 (owner request 2026-10-23; quality.md §4): the self-test rigour on the build card.

Standard is the default and stores nothing. Thorough comes only from the client's own words, recorded by the designer with
record_setting `self_test_rigour` (evidence kind client_words), and goes on the build card the client approves once, so
no question is added. Under thorough every build's self-test runs the whole set (hosts/quality_recheck.py).
"""
from types import SimpleNamespace

from agentogami.hosts.buildspec_destination import build_card
from brain import designer_ops as ops

WORDS = 'I want it tested very thoroughly before my team sees it'
CARD = {'build_profile': {'profile': 'assist', 'revision': 0, 'actor': None},
        'build_audience': {'audience': 'customer', 'revision': 0, 'actor': None},
        'spec': {'profile': 'assist', 'audience': 'customer'}, 'purpose': None, 'self_test_cap': None}


def _entry(value='thorough', kind='client_words', setting='self_test_rigour'):
    return ops.EvidenceEntry(setting=setting, value=value, kind=kind, evidence=WORDS, tile='purpose')


def test_thorough_stands_only_on_the_clients_own_words():
    assert ops.design_rigour(SimpleNamespace(evidence=(_entry(),))) == ('thorough', WORDS)
    for other in ((), (_entry(kind='page'),), (_entry(value='standard'),), (_entry(value='extreme'),),
                  (_entry(), _entry(value='standard'))):                     # the latest entry wins: back to standard
        assert ops.design_rigour(SimpleNamespace(evidence=other)) is None
    assert ops.design_rigour(None) is None


def test_the_rigour_setting_is_not_reported_as_an_untested_agent_setting():
    state = SimpleNamespace(evidence=(_entry(),))
    settings, _ = ops.coverage_inputs(state)
    assert 'self_test_rigour' not in settings


def test_the_card_shows_thorough_with_the_clients_words_and_standard_shows_nothing_new(monkeypatch):
    from agentogami.hosts import buildspec_destination as module
    monkeypatch.setattr(module, 'design_summary', lambda manifest: {'knowledge_sources': [], 'connections': []})
    card = build_card({**CARD, 'self_test_rigour': 'thorough', 'self_test_rigour_words': WORDS})
    assert card['self_test_rigour'] == {'value': 'thorough', 'from_words': WORDS}
    assert 'self_test_rigour' not in build_card(CARD), 'a standard card is exactly as before'


# review of P116 (3): the brain cannot drop the client's "thorough" ----------------------------------------------------------
import pytest  # noqa: E402

from brain.designer_destination import BrainDesignerDestination  # noqa: E402


def _op(value, kind='client_words', words=WORDS):
    return {'op': 'record_setting', 'setting': 'self_test_rigour', 'value': value, 'tile': 'purpose',
            'evidence': {'kind': kind, 'text': words}}


def _findings(*items, user=(WORDS,)):
    request = ops.OpsRequest.model_validate({'ops': list(items)})
    return BrainDesignerDestination._evidence_findings(request, '', user)


def test_only_the_clients_own_words_count_for_the_rigour_a_later_brain_entry_changes_nothing():
    state = lambda *entries: SimpleNamespace(evidence=entries)   # noqa: E731
    assert ops.design_rigour(state(_entry(), _entry(value='standard', kind='page'))) == ('thorough', WORDS)
    assert ops.design_rigour(state(_entry(), _entry(value='standard', kind='test'))) == ('thorough', WORDS)
    assert ops.design_rigour(state(_entry(), _entry(value='junk', kind='page'))) == ('thorough', WORDS)
    # the client taking it back in their own words still works: the latest of THEIR entries wins
    assert ops.design_rigour(state(_entry(), _entry(value='standard'))) is None


@pytest.mark.parametrize('item,fragment', [
    (_op('thorough', kind='page'), 'client'), (_op('thorough', kind='test'), 'client'),
    (_op('standard', kind='page'), 'client'), (_op('standard', kind='test'), 'client'),
    (_op('extreme'), 'thorough'), (_op('Thorough'), 'thorough'), (_op('0'), 'thorough')])
def test_the_destination_refuses_a_rigour_the_client_did_not_say_or_a_junk_value(item, fragment):
    [finding] = _findings(item)
    assert (finding['rule'], finding['op']) == ('rigour', 0) and fragment in finding['message'], finding
    assert finding['hint']


def test_thorough_needs_words_the_client_wrote_themselves_and_standard_needs_only_their_words():
    assert _findings(_op('thorough')) == []
    # Any verbatim words of their own message (no longer a whole sentence or six words); words not theirs are refused
    assert _findings(_op('thorough', words='tested very thoroughly'), user=(f'{WORDS}.',)) == [], 'a few words of theirs'
    assert _findings(_op('thorough', words='I never said this at all today ok'), user=(WORDS,)) != [], 'not in what they wrote'
    assert _findings(_op('standard', words='no need for that'), user=('No need for that, thanks',)) == []
    # the setting is the only one with this rule: another record_setting stands on its usual evidence
    other = {'op': 'record_setting', 'setting': 'tone', 'value': 'warm', 'tile': 'purpose',
             'evidence': {'kind': 'page', 'text': 'about us'}}
    assert _findings(other) == []
