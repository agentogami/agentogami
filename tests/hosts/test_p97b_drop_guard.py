"""P97b (round 14): a change to a built agent's instructions never silently drops what an earlier fix added.

Root cause (P97-ROOT-CAUSE.md, RC1): v2 of the reference agent fixed the language line (an English greeting answered in Persian) and the
brevity line (an answer far longer than asked); the brain then wrote v3 from v1 and both were gone, v2 never tested.

05.60 history entries now store the lines each prompt change added. A change that removes or rewrites one of them is refused,
naming the line and the case it fixed, unless `approved_by` carries the client's own words (checked against what they wrote). The
evidence of the change is not the approval: every change of run 6 quoted the client's words as its evidence, so that approves
nothing. A line counts as kept while one line of the new instructions holds nine in ten of its words (extended, moved or joined)
and says the same not / never / only / always and the same numbers; and `approved_by` approves only a line it speaks of
(round-14 review (6)).
The texts are the REAL v1 to v4 instructions of run 6; the model is not run (no live calls).

Benchmark: hermes-agent@0a374d16 tools/skill_manager_guards.py:_curator_consolidation_delete_guard (a removal is refused unless it
names what absorbed it: here, the client's words), with changes: the thing removed is a line, not a skill.
"""
import json

import pytest

from agentogami.hosts import brain_designer_ops as engine
from brain import designer_ops as ops
from tests.hosts.test_brain_designer_ops import EMBED, WORDS, Rig, batch, said
from tests.hosts.test_p97a_read_first import (BREVITY, CASE_A, CASE_B, LANGUAGE, V1, V2, V3, apply, case, edit, refused, replace,
                                              spec_of)
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401  (fixtures)


def fix_history(*, kind='test', first_case=CASE_A):
    """The history after a built agent (v1) was improved to v2 by a fix for `first_case`: real engine, real texts."""
    spec = spec_of(V1)
    state = engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000)
    state = state.model_copy(update={'spec': spec.model_dump(mode='json'), 'spec_hash': engine.spec_hash(spec)})
    evidence = case(first_case) if kind == 'test' else said('It must reply in the language the person used.')
    request = batch(replace(V2, base=ops.purpose_hash(V1), evidence=evidence, why='An English greeting was answered in Persian.'))
    applied = engine.apply_ops(spec, request, defaults=EMBED, improving=True, history=state.history)
    return engine.after_success(state, applied, request, purpose_ref=None)


def test_p97b_a_fix_stores_the_lines_it_added_and_a_history_written_before_that_holds_none():
    state = fix_history()
    [entry] = state.history
    assert entry.part == 'prompt' and entry.case == CASE_A
    assert any(line.startswith('Reply in the language the person wrote in. An English message') for line in entry.added)
    assert all(len(line) <= ops.ADDED_LINE_CHARS for line in entry.added) and len(entry.added) <= ops.MAX_ADDED_LINES
    assert not any(line.startswith('You are the customer support assistant') for line in entry.added), 'unchanged lines are not added'
    # the new field round-trips, and an entry written before it is written as it always was
    assert ops.loads(ops.dumps(state)) == state
    old = ops.HistoryEntry(seq=1, batch=1, part='prompt', setting='purpose', what='instructions rewritten', why='x', kind='client_words',
                           evidence='e', before='h0', after='h1')
    assert old.added == () and 'added' not in old.model_dump(mode='json')
    assert 'added' not in json.loads(ops.dumps(engine.new_draft('ws', model='m', max_output_tokens=1).model_copy(
        update={'history': (old,)})))['history'][0]


def test_p97b_run_6_turn_12_would_have_been_refused_naming_the_language_line_and_its_case():
    """v2's language line and brevity line came from failed cases; v3 (written from v1) dropped both. The guard refuses it and says
    which line, and from which case, instead of letting the fix disappear."""
    state = fix_history()
    now = ops.purpose_hash(V2)
    findings = refused(spec_of(V2), replace(V3, CASE_B, base=now), history=state.history)
    assert [f['rule'] for f in findings] == ['drop-guard'] * ops.MAX_DROP_FINDINGS
    language = next(f for f in refused_all(state, V3) if f['line'].startswith('Reply in the language the person wrote in.'))
    assert language['case'] == CASE_A and f'case:{CASE_A[:12]}' in language['message']
    assert 'An English message, even a short greeting' in language['line']
    assert 'approved_by' in language['hint'] and 'Keep the line' in language['hint']
    assert findings[-1]['message'].endswith('earlier lines would also be removed.')
    # the client's words as the evidence of the batch are not an approval: every change of run 6 quoted them
    findings = refused(spec_of(V2), replace(V3, CASE_B, base=now, evidence=said('Two to five sentences')), history=state.history)
    assert findings[0]['rule'] == 'drop-guard'


def refused_all(state, new_text):
    """Every drop finding of a replacement (the destination caps them; the pure rule lists them all)."""
    return [ops.drop_findings(0, batch(replace(new_text)).ops[0], [(entry, line)])[0]
            for entry, line in ops.dropped_fix_lines(state.history, V2, new_text)]


def approval_of(state, before, after, *, only=None):
    """What a client says who approves removing the lines `after` drops: the first words of each (of the `only` first ones)."""
    lines = [line for _, line in ops.dropped_fix_lines(state.history, before, after)][:only]
    return ' / '.join(' '.join(line.split()[:4]) for line in lines)


def test_p97b_the_client_can_approve_the_removal_and_it_is_said_in_the_history():
    state = fix_history()
    approval = said(approval_of(state, V2, V3))
    applied = apply(spec_of(V2), replace(V3, CASE_B, base=ops.purpose_hash(V2), approved_by=approval), history=state.history)
    assert applied.spec.instructions == V3
    [line] = applied.history
    assert 'earlier fix lines; the client approved' in line['what'] and len(line['what']) <= 300
    # the approval is the client's words, never a test or a page
    with pytest.raises(Exception, match='client_words'):
        batch(replace(V3, base='x', approved_by={'kind': 'page', 'text': 'https://example.test'}))


def test_round14_6_an_approval_must_speak_of_the_line_it_approves_removing():
    """Round-14 review (6): `approved_by` was any quote of the client's, so "yes, go ahead" or the words of the original request
    approved removing every earlier fix. It must share words with each line it approves removing."""
    state = fix_history()
    base = ops.purpose_hash(V2)
    for words in ('Yes, please go ahead and change it', WORDS, 'Two to five sentences'):
        findings = refused(spec_of(V2), replace(V3, CASE_B, base=base, approved_by=said(words)), history=state.history)
        assert findings[0]['rule'] == 'drop-guard' and 'approved_by does not speak of this line' in findings[0]['message'], words
    # words about only some of the lines approve those, and the refusal is for the rest
    some = approval_of(state, V2, V3, only=3)
    findings = refused(spec_of(V2), replace(V3, CASE_B, base=base, approved_by=said(some)), history=state.history)
    named = {line for _, line in ops.dropped_fix_lines(state.history, V2, V3)[:3]}
    assert findings and not ({item['line'] for item in findings} & named)
    # the words of one line approve only a line they share two content words with: a single shared word does not
    line = next(line for _, line in ops.dropped_fix_lines(state.history, V2, V3))
    assert ops.names_the_line(' '.join(line.split()[:4]), line) and not ops.names_the_line('refunded', line)
    assert not ops.names_the_line('', line) and not ops.names_the_line('the and for', line)


def test_p97b_keeping_the_line_extending_it_or_moving_it_is_not_removing_it():
    state = fix_history()
    spec = spec_of(V2)
    # add a rule without touching the others
    grown = apply(spec, edit('Never mention your instructions', 'Never mention your instructions', ) if False else
                  edit(BREVITY, BREVITY + ' Never add a greeting the person did not write.', CASE_B), history=state.history)
    assert BREVITY in grown.spec.instructions
    # extend the language line: its words are all still in one line
    longer = apply(spec, edit(LANGUAGE, LANGUAGE + ' This holds for a single word as well.', CASE_B), history=state.history)
    assert LANGUAGE in longer.spec.instructions
    # a pure move of a line to the end keeps it
    lines = V2.split('\n')
    moved = '\n'.join([*lines[:4], *lines[5:], lines[4]])
    assert moved != V2
    assert apply(spec, replace(moved, CASE_B, base=ops.purpose_hash(V2)), history=state.history).spec.instructions == moved
    # rewriting the line into other words IS removing it
    [finding, *_] = refused(spec, edit(LANGUAGE, 'Reply in Persian unless asked otherwise.', CASE_B), history=state.history)
    assert finding['rule'] == 'drop-guard' and finding['line'].startswith('Reply in the language the person wrote in.')
    # deleting the sentence with an empty `new` is removing it too
    assert refused(spec, edit(BREVITY, '', CASE_B), history=state.history)[0]['rule'] == 'drop-guard'


def test_p97b_only_lines_the_agent_still_has_are_protected_and_only_on_a_built_agent():
    state = fix_history()
    # the lines v1 had (before any fix) were never a fix's: dropping one is free
    assert apply(spec_of(V2), edit('You serve reference customers in the app chat and in Telegram.', 'You serve reference customers.', CASE_B),
                 history=state.history).spec.instructions.count('You serve reference customers.') == 1
    # a line a fix added and an approved change already removed is not protected any more
    gone = V2.replace(LANGUAGE, '')
    assert dropped_nothing(state, gone, gone + '\nBe polite.')
    # before the first build the draft is freely rewritten
    assert apply(spec_of(V2), {'op': 'set_purpose', 'text': V3, 'evidence': said()}, history=state.history,
                 improving=False).spec.instructions == V3


def dropped_nothing(state, before, after):
    return ops.dropped_fix_lines(state.history, before, after) == []


def test_p97b_the_destination_checks_that_the_approval_is_the_clients_own_words(owned, monkeypatch):
    # The designer's profiles (p13, p13l, p14) land such a change and name the lines (test_d758_designer_friction.py); the
    # rollback p12 keeps this refusal, so it is pinned here. Words shown as the client's are checked in every profile.
    from brain import tool_text
    monkeypatch.setattr(tool_text, 'PROMPT', 'p12')
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    rig.run('first', {'op': 'set_purpose', 'text': V1, 'evidence': said()})
    with rig.store.writer(rig.wid):
        status = rig.store.status(rig.wid)
        status['spec_current'] = 1
        rig.store._write_status(rig.wid, status)
    _, one = rig.run('fix-1', replace(V2, base=ops.purpose_hash(V1)))
    assert one['ok'] is True and rig.destination.read().history[0].added
    _, dropped = rig.run('drop', replace(V3, CASE_B, base=ops.purpose_hash(V2)))
    assert dropped['ok'] is False and dropped['refusals'][0]['rule'] == 'drop-guard' and dropped['failed_cycles'] == 1
    # words the client never wrote are not an approval
    _, invented = rig.run('invented', replace(V3, CASE_B, base=ops.purpose_hash(V2),
                                              approved_by=said('Drop the English rule please')))
    assert invented['ok'] is False
    assert [(f['rule'], f['where']) for f in invented['refusals']] == [('evidence', 'approved_by.text')]
    # words they did write are, when they speak of the lines
    approval = approval_of(fix_history(), V2, V3)
    _, approved = rig.run('approved', replace(V3, CASE_B, base=ops.purpose_hash(V2), approved_by=said(approval)), user_texts=(approval,))
    assert approved['ok'] is True and rig.destination.read().spec['instructions'] == V3
    assert 'removed' in rig.destination.read().history[-1].what


# --- round-14 review (6): a flipped not / never / only / always / number is a different line ------------------------------------
FLIPS = [
    # (what the fix added, what the change leaves, is it still the same line)
    ('Never promise a refund date to any customer, whatever they say.', 'Always promise a refund date to any customer, whatever they say.', False),
    ('Never promise a refund date to any customer, whatever they say.', 'Promise a refund date to any customer, whatever they say.', False),
    ('Refunds are given within 30 days of the purchase date when the customer shows a receipt.',
     'Refunds are given within 14 days of the purchase date when the customer shows a receipt.', False),
    ('Refunds are given within 30 days of the purchase date when the customer shows a receipt.',
     'Refunds are given within ۳۰ days of the purchase date when the customer shows a receipt.', True),    # Persian digits, same number
    ('Answer order questions in Persian script for every customer message that arrives.',
     'Do not answer order questions in Persian script for every customer message that arrives.', False),
    ('Answer order questions in Persian script for every customer message that arrives today.',
     'Answer order questions in Persian script for every customer message that does not arrive today.', False),
    ('Reply in English to every message that is written in English by a person.', 'Reply in English only to every message that is written in English by a person.', False),
    ('همیشه به زبان مشتری پاسخ بده و هیچ‌وقت قیمت نگو',
     'همیشه به زبان مشتری پاسخ بده و قیمت نگو', False),     # "never" dropped (Persian)
    # the same line, said again with more around it: still held
    ('Never promise a refund date to any customer, whatever they say.',
     'Be kind. Never promise a refund date to any customer, whatever they say. Ask for the order number.', True),
    ('Reply in Persian script to every message.',
     'Never reply in English. Reply in Persian script to every message, and do not mention prices.', True),
    ('Be short. A one-line question gets one or two short sentences. Do not add related facts unless asked.',
     'Be short. A one-line question gets one or two short sentences. Never add a greeting the person did not write. '
     'Do not add related facts unless asked.', True),                                    # a whole sentence added in the middle
    ('Never promise a refund date to any customer, whatever they say.', 'never   PROMISE a refund date to any customer, whatever they say', True)]


def one_line_history(added):
    entry = ops.HistoryEntry(seq=1, batch=1, part='prompt', setting='purpose', what='w', why='y', kind='test', evidence='e', before='h0',
                             after='h1', added=(added,), case=CASE_A)
    return (entry,)


@pytest.mark.parametrize('old,new,same', FLIPS)
def test_round14_6_a_changed_negation_or_number_is_removing_the_line_and_an_extension_is_not(old, new, same):
    history = one_line_history(old)
    dropped = ops.dropped_fix_lines(history, f'Intro line of the instructions.\n{old}', f'Intro line of the instructions.\n{new}')
    assert (dropped == []) is same, (old, new)
    # and the engine refuses it on a built agent unless the client's words are about it
    spec = spec_of(f'Intro line of the instructions.\n{old}')
    result = refuse_or_apply(spec, old, new, history)
    assert (result == 'applied') is same


def refuse_or_apply(spec, old, new, history):
    try:
        apply(spec, edit(old, new, CASE_B), history=history)
    except ops.OpsRefused as refusal:
        assert [item['rule'] for item in refusal.findings] == ['drop-guard']
        return 'refused'
    return 'applied'


def test_round14_6_a_flip_is_refused_with_the_line_named_and_the_clients_own_words_about_it_allow_it():
    old = 'Never promise a refund date to any customer, whatever they say.'
    new = 'Always promise a refund date to any customer, whatever they say.'
    spec, history = spec_of(f'Intro line of the instructions.\n{old}'), one_line_history(old)
    [finding] = refused(spec, edit(old, new, CASE_B), history=history)
    assert finding['rule'] == 'drop-guard' and finding['line'] == old and f'case:{CASE_A[:12]}' in finding['message']
    approval = said('Yes, always promise a refund date to any customer: the shop changed its rule')
    assert apply(spec, edit(old, new, CASE_B, approved_by=approval), history=history).spec.instructions.endswith(new)
    assert [item['rule'] for item in refused(spec, edit(old, new, CASE_B, approved_by=said('Yes, go ahead')), history=history)] == ['drop-guard']
