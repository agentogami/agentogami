"""A connection card opened before any draft exists holds nothing back.

Live: the client's opening offered access ("I can give you access when you ask"), so the designer opened two connection cards in its
first turn, before any draft. The test client never filled them. Every later request read "Phase: Learn, open: source not yet added
or skipped by the client: the connection card ..." (request 45702) and the review card showed design blocked, so the designer waited
on the cards instead of designing. The cause: `withdrawn_cards.card_use` returned an empty `CardUse()` when there was no draft, so no
card was "unused" and (a card no part of the design uses holds nothing back) never applied.

Now, as does for a card the draft does not use: with no draft, no part of a design uses any card, so every open card holds
nothing back. It stays open and pending for the client to fill in or skip. A card the deployment keeps (the shop's keys) still counts,
and a draft that comes to use a card makes it count again ('s own tests).
"""
from brain import designer_ops as ops
from brain.phases import PhaseFacts, SourceFact, evaluate, render_facts_block
from agentogami.hosts.brain_designer_facts import read_card_use
from agentogami.hosts.withdrawn_cards import card_use
from clients.brain.host_states import P1
from tests.hosts.test_d778_go_live_one_truth import READ_CODE, READ_TOOL, draft
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401  (fixtures)

REF, SERVICE = 'hollin_mail', 'Hollin & Reeve campaign mail tool'
NEED = {'kind': 'smtp', 'ref': REF, 'service': SERVICE}
HUB = {'kind': 'http', 'ref': 'hubspot_key', 'service': 'HubSpot'}


def test_with_no_draft_every_open_card_is_unused_except_the_deployments_own():
    found = card_use(None, {}, {REF: NEED, 'hubspot_key': HUB})
    assert found.unused == {REF, 'hubspot_key'} and found.withdrawn == frozenset() and found.in_draft == frozenset()
    assert card_use(None, {}, {REF: NEED}, module_refs={}).unused == {REF}
    assert card_use(None, {}, {REF: NEED}, keep=(REF,)).unused == frozenset(), 'the shop\'s keys are not the draft\'s'


def test_the_hosts_read_before_any_draft_names_the_card_unused_and_a_draft_that_uses_nothing_keeps_it_so(owned, tmp_path):
    from agentogami.hosts.custom_tools import stage
    products, store, wid, alice = owned
    assert store._proposal_path(wid, ops.DRAFT_PATH).exists() is False, 'fixture: no draft yet'
    assert read_card_use(store, wid, {REF: NEED}, client_root=tmp_path).unused == {REF}
    assert read_card_use(store, wid, {REF: NEED}).unused == {REF}
    # the first draft: a read-only tool that names no key; 's proof takes over and still finds the card unused
    report = stage(tmp_path, READ_TOOL, READ_CODE, 'sha256:' + 'a' * 64, None)
    path = store._proposal_path(wid, ops.DRAFT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(ops.dumps(draft(report)), encoding='utf-8')
    assert read_card_use(store, wid, {REF: NEED}, client_root=tmp_path).unused == {REF}


def test_the_facts_before_any_draft_say_the_card_holds_nothing_back_and_learn_does_not_wait_for_it(owned, tmp_path):
    """The facts line of request 45702, as the host now renders it: the card is still named, as open and holding nothing back, and
    the phase line no longer says Learn waits for it."""
    products, store, wid, alice = owned
    use = read_card_use(store, wid, {REF: NEED}, client_root=tmp_path)
    card = SourceFact(REF, 'connection', 'pending', service=SERVICE, in_use=REF not in use.unused)
    said = render_facts_block(evaluate(PhaseFacts(purpose=P1, purpose_confirmed=True, sources=(card,))))
    assert 'source not yet added or skipped by the client' not in said, said
    assert ('Connection cards still open that no part of the current design uses (they hold back nothing): '
            f'"{SERVICE}".') in said, said
