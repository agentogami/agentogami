"""P97a (round 14): the brain stops rebuilding the agent's instructions from a copy it did not read.

Root cause: on a built agent the brain replaced the whole
instructions without reading the current text and wrote v3 from v1: v2's language and brevity fixes were reverted, and v2 was never
tested.

T97a  a whole replacement of a built agent's instructions names the hash of the text it replaces (refused when missing or stale, with
      the current hash and the current text in the refusal, and no fix cycle spent); edit_purpose {old, new} changes only the text it
      names, exactly once; the refusal and improvement_step carry the instructions whole (never spilled to an artifact).

The fixtures are the REAL instruction texts of run 6 (tests/hosts/fixtures/p97_run6: v1 turn 6, v2 turn 11, v3 turn 12, v4 turn 22).
The model is not run (no live calls).

Benchmark: Claude Code Edit (closed source: its tool text, "read the file first", an exact old_string that occurs once; report line
325), hermes-agent@0a374d16 tools/skill_manager_guards.py:_background_review_read_before_write_guard and
tools/skill_manager_tool.py:_patch_skill, opencode@aec0b9a packages/core/src/tool/edit.ts (StaleContentError, "Could not find
oldString", "Found multiple exact matches"). Ported as the checks in brain.designer_ops (read_findings, patch_purpose).
"""
import json
from pathlib import Path

import pytest

from agentogami.contracts import AgentSpec
from agentogami.hosts import brain_designer_ops as engine
from brain import designer_ops as ops
from tests.hosts.test_brain_designer_ops import EMBED, WORDS, Rig, batch, said
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401  (fixtures)

FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'p97_run6'
V1, V2, V3, V4 = (FIXTURES.joinpath(f'instructions_v{n}.txt').read_text(encoding='utf-8') for n in (1, 2, 3, 4))
CASE_A, CASE_B = 'a' * 64, 'b' * 64
LANGUAGE = 'An English message, even a short greeting, gets an English reply.'      # v2's fix for the English greeting
BREVITY = 'A one-line question gets one or two short sentences.'                    # v2's fix for the answer far too long


def spec_of(text):
    """The draft's AgentSpec holding `text` as its instructions."""
    draft = engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000)
    return AgentSpec.model_validate({**draft.spec, 'instructions': text})


def case(sha):
    return {'kind': 'test', 'text': f'case:{sha} failed: the answer was in the wrong language'}


def replace(text, sha=CASE_A, *, base=None, evidence=None, why='An English greeting was answered in Persian.', **extra):
    return {'op': 'set_purpose', 'text': text, 'evidence': evidence or case(sha), 'why': why,
            **({} if base is None else {'base': base}), **extra}


def edit(old, new, sha=CASE_A, *, evidence=None, why='An English greeting was answered in Persian.', **extra):
    return {'op': 'edit_purpose', 'old': old, 'new': new, 'evidence': evidence or case(sha), 'why': why, **extra}


def apply(spec, *items, improving=True, **more):
    """The batch applied to `spec` as a built agent's (`improving`); `more` is what the engine takes beyond (the draft's history)."""
    return engine.apply_ops(spec, batch(*items), defaults=EMBED, improving=improving, **more)


def refused(spec, *items, **more):
    with pytest.raises(ops.OpsRefused) as raised:
        apply(spec, *items, **more)
    return raised.value.findings


# (a) read before you replace ------------------------------------------------------------------------------------------
def test_p97a_a_whole_replacement_of_a_built_agents_instructions_must_name_the_text_it_replaces():
    """Run 6 turn 12: v3 was written from v1 although the draft held v2. Without `base`, or with the hash of v1, the batch is
    refused; the refusal names the hash of v2 and shows v2, so the next batch is made from the text that is there."""
    spec = spec_of(V2)
    now = ops.purpose_hash(V2)
    assert len(now) == ops.PURPOSE_HASH_CHARS and now != ops.purpose_hash(V1)
    for wrong, said_of in ((None, 'missing'), (ops.purpose_hash(V1), 'stale')):
        [finding] = refused(spec, replace(V3, base=wrong))
        assert (finding['rule'], finding['where'], finding['kind'], finding['op']) == ('read-first', 'base', 'set_purpose', 0)
        assert now in finding['message'], said_of
        assert finding['current'] == {'hash': now, 'text': V2}, 'the text itself, not only a hash'
        assert 'edit_purpose' in finding['hint']
    # with the hash of the text it replaces, it lands
    applied = apply(spec, replace(V3, base=now, evidence=said('Two to five sentences')))
    assert applied.spec.instructions == V3 and applied.history[0]['part'] == 'prompt'


def test_p97a_the_base_is_not_asked_for_before_the_first_build_or_before_any_purpose_is_set():
    assert apply(spec_of(V2), {'op': 'set_purpose', 'text': V3, 'evidence': said()}, improving=False).spec.instructions == V3
    placeholder = spec_of(ops.NO_PURPOSE)
    assert apply(placeholder, replace(V1)).spec.instructions == V1, 'nothing was set, so there is nothing to read first'
    # a whole replacement cannot follow another change to the instructions in one batch: it could not name the text it replaces
    findings = refused(spec_of(V2), edit(LANGUAGE, LANGUAGE + ' Ask which language when it is unclear.'),
                       replace(V3, base=ops.purpose_hash(V2)))
    assert [(f['op'], f['rule']) for f in findings] == [(1, 'read-first')]
    assert 'cannot follow another change' in findings[0]['message']


def test_p97a_edit_purpose_changes_only_the_text_it_names_and_only_when_it_is_there_exactly_once():
    spec = spec_of(V2)
    new = LANGUAGE + ' Never answer an English message in Persian.'
    applied = apply(spec, edit(LANGUAGE, new))
    assert applied.spec.instructions == V2.replace(LANGUAGE, new), 'everything else is exactly as it was'
    [line] = applied.history
    assert line['what'].startswith('instructions edited:') and '\n' not in line['what'] and len(line['what']) <= 300
    assert [(e.setting, e.tile, e.value == applied.spec.instructions) for e in applied.entries] == [('purpose', 'purpose', True)]
    # a long text is shortened after a whole word, with an ellipsis: it never stops in the middle of one
    old, new_long = 'word ' * 23 + 'confirmed address first', 'text ' * 23 + 'publication of anything'   # the 120th character is inside a word
    [line] = apply(spec_of(V2 + ' ' + old), edit(old, new_long)).history
    assert line['what'] == f'instructions edited: "{"word " * 22}word…" -> "{"text " * 22}text…"'
    assert ops.history_why('word ' * 39 + 'confirmed') == 'word ' * 38 + 'word…', 'the reason too (at most 200 characters)'
    # several edits in one batch each apply to the text the one before made
    two = apply(spec, edit(LANGUAGE, 'An English message gets an English reply.'), edit(BREVITY, 'A one-line question gets one sentence.'))
    assert 'gets one sentence.' in two.spec.instructions and 'An English message gets an English reply.' in two.spec.instructions
    # not found: refused with the current text, as a read-first refusal
    [miss] = refused(spec, edit('This sentence is not in the instructions at all.', 'x'))
    assert (miss['rule'], miss['where'], miss['kind']) == ('read-first', 'old', 'edit_purpose')
    assert 'not found' in miss['message'] and miss['current'] == {'hash': ops.purpose_hash(V2), 'text': V2}
    # found twice: refused, telling it to take more context
    twice = 'Persian'
    assert V2.count(twice) > 1
    [many] = refused(spec, edit(twice, 'Farsi'))
    assert many['rule'] == 'read-first' and f'{V2.count(twice)} times' in many['message'] and 'more of the text' in many['message']
    # a miss against the text AFTER an earlier operation of the same batch still shows the draft's own text
    [later] = refused(spec, edit(LANGUAGE, 'Changed.'), edit(LANGUAGE, 'Changed again.'))
    assert later['op'] == 1 and later['current']['text'] == V2
    # nothing to change, an empty old and an unset purpose are not edits
    for bad in (edit(LANGUAGE, LANGUAGE), edit('', 'x')):
        with pytest.raises(Exception):
            batch(bad)
    [unset] = refused(spec_of(ops.NO_PURPOSE), edit('anything', 'x'))
    assert 'use set_purpose first' in unset['message'] and 'current' not in unset
    # the cap
    [big] = refused(spec_of('x' * 15990 + ' Be brief.'), edit('Be brief.', 'Be brief. ' + 'y' * 100))
    assert str(ops.PURPOSE_CHARS) in big['message']


def test_p97a_an_edit_goes_through_the_same_evidence_why_and_history_as_a_replacement():
    spec = spec_of(V2)
    no_why = edit(LANGUAGE, LANGUAGE + ' Always.')
    no_why.pop('why')
    # A missing why is no refusal (was: rule 'history', where 'why'); the history line says none was given
    [line] = apply(spec, no_why, improving=True).history
    assert line['why'] == ops.NO_WHY and line['setting'] == 'purpose'
    assert ops.part_of(batch(edit(LANGUAGE, 'x')).ops[0]) == 'prompt' and 'edit_purpose' in ops.IMPROVEMENT_OPS
    # before the first build an edit needs no why and leaves no history
    plain = apply(spec, {**edit(LANGUAGE, LANGUAGE + ' Always.'), 'why': None}, improving=False)
    assert plain.history == () and plain.spec.instructions.count('Always.') == 1


def built_rig(owned):
    """A rig on a built agent (v1 as its instructions): the draft's status says a build is current."""
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    rig.run('first', {'op': 'set_purpose', 'text': V1, 'evidence': said()})
    with rig.store.writer(rig.wid):
        status = rig.store.status(rig.wid)
        status['spec_current'] = 1
        rig.store._write_status(rig.wid, status)
    return rig


def test_p97a_the_destination_spends_no_fix_cycle_on_the_first_read_first_refusal_and_returns_the_hash_after_a_change(owned):
    rig = built_rig(owned)
    before = len(rig.destination._read_text())
    # the first read-first refusal is no failed design: no cycle, and it carries the text to copy from
    _, got = rig.run('no-base-1', replace(V2))
    assert got['ok'] is False and got['failed_cycles'] == 0 and 'ask_the_client' not in got
    assert got['refusals'][0]['rule'] == 'read-first' and got['refusals'][0]['current']['text'] == V1
    state = rig.destination.read()
    assert (state.read_first_key, state.read_first_hash) == ('no-base-1', ops.purpose_hash(V1))
    assert all(item.key != 'no-base-1' for item in state.applied) and len(rig.destination._read_text()) - before < 400, \
        'the draft\'s bounded ledger holds no copy of the text'
    # the brain's habitual first try forgets the why as well: since that is no refusal, so the one refusal is the read-first
    # one, and still spends no cycle (the call sent again after a lost response is told by its key: the same refusal, no cycle)
    no_why = {'op': 'set_purpose', 'text': V2, 'evidence': case(CASE_A)}
    _, both = rig.run('no-base-1', no_why)
    assert [item['rule'] for item in both['refusals']] == ['read-first'] and both['failed_cycles'] == 0
    assert both['refusals'][0]['current']['text'] == V1
    # a refusal of the design itself counts, and starts the read-first count again
    _, other = rig.run('bad', {'op': 'add_capability', 'capability': 'telepathy', 'config': {}, 'evidence': said()})
    assert other['failed_cycles'] == 1 and rig.destination.read().read_first_key is None
    _, free = rig.run('no-base-2', replace(V2))
    assert free['failed_cycles'] == 1 and free['refusals'][0]['current']['text'] == V1
    # the batch the refusal asked for lands, and tells the brain the hash to name next time
    _, got = rig.run('with-base', replace(V2, base=ops.purpose_hash(V1)))
    assert got['ok'] is True and got['purpose_hash'] == ops.purpose_hash(V2)
    assert rig.destination.read().read_first_key is None and rig.destination.read().failed_cycles == 0
    # the draft moved: the first batch's own hash is now stale
    _, stale = rig.run('stale', replace(V3, base=ops.purpose_hash(V1)))
    assert stale['refusals'][0]['current']['text'] == V2 and ops.purpose_hash(V2) in stale['refusals'][0]['message']
    # an edit lands without any hash and says what the instructions hash to now
    _, edited = rig.run('edit', edit(LANGUAGE, LANGUAGE + ' Never reply in Persian to it.', why='It answered in Persian.'))
    assert edited['ok'] is True and edited['purpose_hash'] == ops.purpose_hash(rig.destination.read().spec['instructions'])
    assert 'purpose_hash' not in rig.run('knowledge', {'op': 'record_setting', 'setting': 'tone', 'value': 'warm',
        'evidence': said()})[1]


def test_round14_7_a_second_read_first_refusal_in_a_row_is_a_failed_cycle_and_does_not_hand_the_text_over_again(owned):
    """Round-14 review (7): read-first refusals cost no cycle and were not remembered, so a brain that could not match the text
    (Persian letter forms, ZWNJ) looped on 16,000-character results. The first is free; each next one right after it counts, and
    while the instructions are the ones the last refusal showed it points to that refusal instead of repeating the text."""
    rig = built_rig(owned)
    hash_ = ops.purpose_hash(V1)
    _, one = rig.run('rf-1', replace(V2))
    assert one['failed_cycles'] == 0 and one['refusals'][0]['current'] == {'hash': hash_, 'text': V1}
    _, two = rig.run('rf-2', replace(V2))
    assert two['failed_cycles'] == 1 and two['cycles_left'] == 2 and 'ask_the_client' not in two
    [refusal] = two['refusals']
    assert refusal['rule'] == 'read-first' and 'text' not in refusal['current'] and refusal['current']['hash'] == hash_
    assert 'text_omitted' in refusal['current'] and 'counts as a failed fix cycle' in two['note']
    assert len(json.dumps(two)) < len(V1) // 4, 'the second refusal is small'
    # the second sent again (a lost response): the same refusal with the text this time, counted once
    _, resent = rig.run('rf-2', replace(V2))
    assert resent['failed_cycles'] == 1 and resent['refusals'][0]['current']['text'] == V1
    assert rig.destination.read().failed_cycles == 1
    _, three = rig.run('rf-3', replace(V2))
    assert three['failed_cycles'] == 2
    _, four = rig.run('rf-4', replace(V2))
    assert four['failed_cycles'] == 3 and four['cycles_left'] == 0 and 'ask_the_client' not in four
    # From the third the result states the count; read-first refusals are not in the ledger, so only this one's reasons
    assert four['refused_in_a_row']['reasons'] == [['read-first: ' + four['refusals'][0]['message']]]
    # nothing was ever written to the ledger and nothing changed in the instructions
    assert rig.destination.read().spec['instructions'] == V1
    assert not any(item.key.startswith('rf-') for item in rig.destination.read().applied)


def test_round14_7_the_text_is_handed_over_again_when_the_instructions_are_not_the_ones_it_showed(owned):
    rig = built_rig(owned)
    rig.run('rf-1', replace(V2))
    # another writer changed the instructions (a replacement with a base lands): the next refusal shows the new text
    with rig.store.writer(rig.wid):
        state = rig.destination.read().model_copy(update={'read_first_hash': ops.purpose_hash('something else')})
        rig.destination._write(state)
    _, two = rig.run('rf-2', replace(V2))
    assert two['failed_cycles'] == 1 and two['refusals'][0]['current']['text'] == V1, 'the shown text was not these instructions'


def test_p97a_the_refusal_and_the_step_that_carry_the_instructions_are_never_spilled_to_an_artifact():
    """A result over `max_result_tokens` bytes is spilled and the brain would have to open it to copy from it. The worst case is the
    cap of 16,000 characters of Persian (two bytes a letter) inside the refusal, and inside improvement_step beside the history."""
    from brain.designer_tools import propose_agent_ops
    from brain.improvement_tools import improvement_step
    from brain.tool_text import describe  # noqa: F401  (the same binding the brain is given)
    worst = 'ش' * ops.PURPOSE_CHARS
    refusal = ops.read_findings(batch(replace('x')), worst)
    refusal += ops.read_findings(batch(replace('x', base=ops.purpose_hash('other'))), worst)[1:]
    result = json.dumps({'ok': False, 'failed_cycles': 0, 'cycles_left': 3, 'refusals': refusal, 'note': 'n' * 100}, ensure_ascii=False)
    step = json.dumps({'step': {'kind': 'critique'}, 'improvement_history': 'h' * 3600,
                       'current_instructions': ops.current_purpose(worst), 'untrusted': True}, ensure_ascii=False)
    assert len(result.encode('utf-8')) < propose_agent_ops.spec.max_result_tokens
    assert len(step.encode('utf-8')) < improvement_step.spec.max_result_tokens
    assert propose_agent_ops.spec.max_result_tokens <= 50_000, 'and under the most one step\'s results may take together'


# --- round-14 review (7): Persian letter forms and the zero-width non-joiner do not make an edit miss ------------------------------
PERSIAN = 'همیشه به زبان مشتری پاسخ بده. کارمند فروش هیچ\u200cوقت قیمت نمی\u200cگوید. پاسخ کوتاه بنویس.'


@pytest.mark.parametrize('old', [
    'کارمند فروش هیچ\u200cوقت قیمت نمی\u200cگوید.',          # as written
    'کارمند فروش هیچوقت قیمت نمیگوید.',                        # without the zero-width non-joiners
    'کارمند فروش هيچ\u200cوقت قيمت نمي\u200cگويد.',          # with the Arabic yeh
    'كارمند فروش هیچ\u200cوقت قیمت نمی\u200cگوید.'])          # with the Arabic kaf
def test_round14_7_an_old_that_differs_only_in_persian_letter_forms_or_the_zwnj_is_found_and_replaces_exactly_those_characters(old):
    patched = ops.patch_purpose(PERSIAN, old, 'کارمند فروش قیمت را فقط از ابزار می\u200cگوید.')
    assert patched == 'همیشه به زبان مشتری پاسخ بده. کارمند فروش قیمت را فقط از ابزار می\u200cگوید. پاسخ کوتاه بنویس.'


def test_round14_7_the_folded_match_must_still_be_found_exactly_once_and_inside_whole_characters():
    twice = PERSIAN + ' ' + PERSIAN.replace('ي', 'ی')
    with pytest.raises(ops.PatchMiss, match='2 times'):
        ops.patch_purpose(twice, 'کارمند فروش هيچوقت قيمت نميگويد.', 'x')
    with pytest.raises(ops.PatchMiss, match='not found'):
        ops.patch_purpose(PERSIAN, 'کارمند فروش هیچوقت قیمت می‌گوید.', 'x')          # different words are still a miss
    # a ligature that folds to two letters: a match that starts inside it is no match, one around it is
    text = 'Read the \ufb01ne print. Be kind.'
    assert ops.patch_purpose(text, 'the fine print', 'the print') == 'Read the print. Be kind.'
    with pytest.raises(ops.PatchMiss):
        ops.patch_purpose(text, 'ine print', 'x')
    # an exact match is still taken as written (no folding when the text has it once)
    assert ops.patch_purpose('Be kind. Be brief.', 'Be brief.', 'Be short.') == 'Be kind. Be short.'


def test_round14_7_an_edit_purpose_with_arabic_letters_lands_through_the_engine_without_a_refusal():
    spec = spec_of(PERSIAN)
    applied = apply(spec, edit('كارمند فروش هيچوقت قيمت نميگويد.', 'کارمند فروش قیمت را از ابزار می\u200cگوید.'))
    assert applied.spec.instructions.startswith('همیشه به زبان مشتری پاسخ بده. کارمند فروش قیمت را از ابزار') and applied.history
