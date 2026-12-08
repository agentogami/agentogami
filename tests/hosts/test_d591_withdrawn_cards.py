"""A credential card follows the draft.

Turn 2 the brain staged a HubSpot connector and opened its key card (`record_connection_need` ref hubspot_token); turn 3 it switched
the connector on; turn 4 the client said "Please do not ask for a HubSpot login and do not build a connection." and the brain
switched it off (`set_tool present: false`). Build v2 passed 13 of 13, but the Review card kept "Add or skip the source:
hubspot_token" in Learn, so every later phase stayed out of date and Go live stayed closed for eight turns.

Now the host derives the card's use from the draft: a key card of a staged connector the draft records as removed, that no module
still in the draft names, is WITHDRAWN (no longer part of the agent): no gate counts it, the client cannot skip it, and the brain's
status line says so. Nothing the model calls can withdraw a card for a connection the draft still uses (the attack cases below).
Pure: no database; the flow and journey tests are in test_d591_withdrawn_journey.py.
"""
import re
from dataclasses import replace

from brain import designer_ops as ops
from brain.phases import (BuildFact, DesignFact, PhaseFacts, SelfTestFact, SourceFact, evaluate, phase_fact,
                          render_phase_block, sources_ref)
from agentogami.hosts.withdrawn_cards import card_use

HUB = 'agentogami_conn_' + 'f5eb' * 16
PROPS = 'agentogami_conn_' + '85cc' * 16
REF = 'hubspot_token'
NEED = {'kind': 'http', 'ref': REF, 'service': 'HubSpot (contacts, read only)', 'scope': 'Read-only'}
STAGED = {HUB: (REF,), PROPS: ('hubspot_properties_token',)}
DECLINED = 'Please do not ask for a HubSpot login and do not build a connection.'
P1 = 'sha256:' + '1' * 64


def draft(modules=(), *, removed=(), enabled=(), **spec):
    evidence = tuple(ops.EvidenceEntry(setting=f'tools.{module}', value=value, kind='client_words', evidence=DECLINED,
                                       tile='actions')
                     for value, chosen in (('removed', removed), ('enabled', enabled)) for module in chosen)
    return ops.DraftState(spec={'tools': {'modules': list(modules)}, 'mcp': {}, 'capabilities': {}, **spec},
                          spec_hash='a' * 64, evidence=evidence)


def test_the_live_sequence_withdraws_the_card_of_the_removed_connector():
    # turn 2: staged and the card opened, not switched on yet: the card waits for the key, as before
    assert card_use(draft(), STAGED, {REF: NEED}).withdrawn == frozenset()
    # turn 3: switched on: the card waits for the key, and the designer could remove the connection instead
    on = card_use(draft([HUB], enabled=[HUB]), STAGED, {REF: NEED})
    assert on.withdrawn == frozenset() and on.in_draft == frozenset({REF})
    # turn 4: switched off at the client's word (the evidence row the draft keeps): withdrawn
    off = card_use(draft(removed=[HUB]), STAGED, {REF: NEED})
    assert off.withdrawn == frozenset({REF}) and off.in_draft == frozenset()


def test_a_connector_that_comes_back_needs_its_card_again():
    assert card_use(draft([HUB], enabled=[HUB]), STAGED, {REF: NEED}).withdrawn == frozenset()


def test_nothing_withdraws_a_card_for_a_connection_the_draft_still_uses():
    """The attack: the model may record any `set_tool present: false` (even for a module that is not in the draft) and stage more
    connectors, but a card whose ref the agent can still use stays counted."""
    # another staged connector naming the same ref is still switched on: removing its twin withdraws nothing
    twin = 'agentogami_conn_' + 'ee' * 32
    assert card_use(draft([twin], removed=[HUB]), {**STAGED, twin: (REF,)}, {REF: NEED}).withdrawn == frozenset()
    # a module in the draft whose refs this host cannot read here (a custom tool, a kept query, a deployment's own module): kept
    assert card_use(draft(['agentogami_tool_' + 'c' * 64], removed=[HUB]), STAGED, {REF: NEED}).withdrawn == frozenset()
    # an MCP server in the draft, or the ref named anywhere else in the draft's spec: kept
    assert card_use(draft(removed=[HUB], mcp={'crm': {'module': 'agentogami_mcp_x'}}), STAGED, {REF: NEED}).withdrawn == frozenset()
    assert card_use(draft(removed=[HUB], capabilities={'crm': {'key': REF}}), STAGED, {REF: NEED}).withdrawn == frozenset()
    # a card of another kind than a connector's key (a database login, a mail account) is never withdrawn by a connector's removal
    for kind in ('postgresql', 'mysql', 'ssh', 'smtp'):
        assert card_use(draft(removed=[HUB]), STAGED, {REF: {**NEED, 'kind': kind}}).withdrawn == frozenset(), kind
    # the deployment's shop keys are not the draft's to withdraw
    assert card_use(draft(removed=[HUB]), STAGED, {REF: NEED}, keep=(REF,)).withdrawn == frozenset()
    # a removal of a module this workspace never staged names no ref
    assert card_use(draft(removed=['agentogami_conn_' + '00' * 32]), STAGED, {REF: NEED}).withdrawn == frozenset()
    # no draft yet: nothing is withdrawn
    assert card_use(None, STAGED, {REF: NEED}).withdrawn == frozenset()


# --- the phase machine and the brain's status line ------------------------------------------------------------------------

def built(sources):
    design = DesignFact('typed', 'design-1', P1, None)
    return PhaseFacts(purpose=P1, purpose_confirmed=True, sources=sources, design=design, build=BuildFact('spec-1', 'design-1'),
                      selftest=SelfTestFact('spec-1', True, True), gates_eligible=True, approved_hash='spec-1')


KNOWLEDGE = SourceFact('Website and documents', 'knowledge', 'resolved')


def test_a_withdrawn_card_blocks_no_phase_and_go_live_opens():
    report = evaluate(built((KNOWLEDGE, SourceFact(REF, 'connection', 'withdrawn'))))
    assert report.state('learn').passed and report.can_enter('deliver') == (True, ())
    assert report.withdrawn == (REF,)
    # a withdrawn card is not a source the design was made with
    assert report.sources_ref == sources_ref((KNOWLEDGE,))
    line = render_phase_block(report)
    assert f'Key cards withdrawn by the platform, no longer part of the agent (they block nothing): {REF}.' in line, line
    assert 'not yet added or skipped' not in line


def test_a_missing_key_the_draft_still_uses_blocks_and_names_the_card_and_both_ways_out():
    report = evaluate(built((KNOWLEDGE, SourceFact(REF, 'connection', 'pending', removable=True))))
    reason = f'Enter the key on the card for {REF}, or ask the designer to remove that connection'
    assert report.state('learn').reasons == (reason,)
    entered, why = report.can_enter('deliver')
    assert entered is False and why[0] == reason   # the later phases only repeat that an earlier one comes first
    fact = phase_fact(reason)
    assert fact == f'key the client has yet to enter on its card, for a connection the draft uses (removing that connection also ends the wait): {REF}'
    assert fact in render_phase_block(report)
    # a pending card the designer cannot remove (the deployment's shop key, a card not switched on) keeps its words
    plain = evaluate(built((SourceFact('woo-key', 'connection', 'pending'),)))
    assert plain.state('learn').reasons == ('Add or skip the source: woo-key',)


def test_the_clients_skip_of_a_key_the_agent_uses_reaches_the_brain_as_a_fact():
    report = evaluate(built((KNOWLEDGE, SourceFact(REF, 'connection', 'waived'))))
    assert report.state('learn').passed and report.skipped == (REF,)
    line = render_phase_block(report)
    said = f' Key skipped by the client: {REF}; a tool that needs it does not work without it.'
    assert said in line, line
    # facts, never orders
    assert not re.search(r'\b(choose|open the|tell|switch|click|ask|fix)\b', said, re.IGNORECASE), said
    # a skipped document is not a key: no such line
    assert 'Key skipped' not in render_phase_block(evaluate(built((SourceFact('menu.pdf', 'knowledge', 'waived'),))))


WAITING = 'Done; current again once the step before it is settled'


def test_one_unmet_step_is_the_one_reason_and_the_done_steps_say_they_count_again():
    """addition A (live uc22 continuation): Go live's 409 listed "Ask the designer for a design; Build the design ...; Run the
    self-test ...; The tests do not pass ..." beside the one real cause, although the design, the build (v2, 13 of 13) and the self-test
    were done and current. One pending source and everything else green gives exactly one reason; the done steps stay out of date
    (they count again once it is settled) and say so, without asking for work that is done."""
    report = evaluate(built((KNOWLEDGE, SourceFact(REF, 'connection', 'pending'))))
    assert report.can_enter('deliver') == (False, (f'Add or skip the source: {REF}',))
    for phase in ('design', 'build', 'self_test', 'review'):
        assert (report.state(phase).status, report.state(phase).reasons) == ('out_of_date', (WAITING,)), phase
    assert phase_fact(WAITING) == 'done, and current again once the earlier phase passes'
    # a step that is NOT done behind the same cause still says what it needs (here: no self-test yet)
    untested = evaluate(PhaseFacts(purpose=P1, purpose_confirmed=True, sources=(SourceFact(REF, 'connection', 'pending'),),
                                   design=DesignFact('typed', 'design-1', P1, None), build=BuildFact('spec-1', 'design-1')))
    assert untested.state('self_test').reasons != (WAITING,)
    # a design that really is stale keeps its own words
    moved = evaluate(replace(built((KNOWLEDGE, SourceFact(REF, 'connection', 'pending'))), build=BuildFact('spec-1', 'design-0')))
    assert moved.state('build').reasons == ('The design changed after it was built',)
