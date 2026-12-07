"""R7b review fixes (STUDY-2026-11 6.3?, 7.1, 7.2, 10 Q8/Q11; design 10.1): the ratchet for what the review of a7b584f2 found.

The cards the brain reads are bounded by bytes and one per document; the tier counts only sources that have an anatomy; the 20-document
limit never forces an agent approved earlier under 20; the host decides the tier on every path (propose_spec cannot carry it)."""
import json

import pytest

from agentogami.buildspec_compile import CompileMeta, to_agentspec
from agentogami.buildspec_schema import BuildSpecError, resolve
from agentogami.capabilities.knowledge.structured_read import CARD_NAME, clip
from agentogami.contracts import AgentSpec, ModelRoleSpec
from agentogami.hosts import brain_designer_ops as engine
from brain import designer_ops as ops
from brain.knowledge_size import KNOWLEDGE_CARDS_BYTES, SourceFacts, count_documents, tier_for

INDEX = 'client-knowledge'
WORDS = 'Help staff answer questions about our reports'
PERSIAN = 'گزارش تحلیلی بازار کار و دستمزد در استان‌های کشور'


def said():
    return {'kind': 'client_words', 'text': WORDS}


def base():
    return AgentSpec.model_validate(engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000).spec)


def world(*entries):
    rows, facts = [], {}
    for number, (name, found) in enumerate(entries):
        source_id = f'{number:04x}' * 16
        rows.append((INDEX, source_id, name))
        if found is not None:
            facts[source_id] = found
    return ops.Defaults(embedding_model='m:embed', knowledge_sources=tuple(rows), knowledge_facts=facts)


def persian(length):
    return (PERSIAN * (length // len(PERSIAN) + 1))[:length]


def maximal_card(number=0):
    """Every card field at its own bound (structured_read.card_anatomy), in Persian: two bytes a letter."""
    return {'pages': 400, 'chars': 600_000, 'languages': {'fa': 0.93, 'en': 0.07}, 'sections': 120, 'tables': 14, 'figures': 9,
            'appendices': 3, 'removed_lines': 40, 'top': [f'{number} ' + persian(78) for _ in range(5)],
            'terms': [persian(58) + str(n) for n in range(12)], 'signals': {'ocr': 0.2, 'toc': 1.0},
            'coverage_note': persian(299), 'degraded': False}


def document(chars=10_000, chunks=10, card=None):
    return SourceFacts(kind='document', chars=chars, chunks=chunks, card=card)


def page():
    return SourceFacts(kind='page', chars=None, chunks=2, card=None)   # a web page has no anatomy


def design(defaults, base_spec=None, names=None, said=None):
    """`said`: a message of the client's own, quoted as the batch's evidence (what removes an upload of theirs)."""
    names = names or [name for _, _, name in defaults.knowledge_sources]
    evidence = {'kind': 'page', 'text': names[0][:400]} if said is None else {'kind': 'client_words', 'text': said}
    request = ops.OpsRequest.model_validate({'ops': [{'op': 'add_knowledge', 'index': INDEX, 'sources': names, 'evidence': evidence}]})
    return engine.apply_ops(base_spec or base(), request, defaults=defaults, client_texts=() if said is None else (said,))


def tools_of(applied):
    return applied.spec.capabilities['retrieval'].get('tools')


# -- 1. the cards: one per document, a byte budget, what was cut is said ------------------------------------------------------------

def test_twenty_maximal_persian_documents_fit_the_card_budget_and_the_whole_result_fits_the_ops_allowance():
    defaults = world(*[(persian(2_000) + str(n), document(card=maximal_card(n))) for n in range(20)])
    reading = design(defaults).reading
    assert reading['cards'].count('<card ') == 20, 'every document keeps its card'
    for source_id in (row[1] for row in defaults.knowledge_sources):
        assert f'ref="{source_id[:12]}"' in reading['cards']
    assert len(json.dumps(reading['cards'], ensure_ascii=False).encode()) <= KNOWLEDGE_CARDS_BYTES
    # propose_agent_ops's allowance is 40,000 bytes (max_result_tokens): the result keeps headroom beside the other keys
    assert len(json.dumps({'knowledge': reading}, ensure_ascii=False).encode()) <= KNOWLEDGE_CARDS_BYTES + 4_000
    assert reading['cards_cut'] and 'terms' in reading['cards_cut'], 'what was cut is said, terms first'


def test_a_hostile_name_that_grows_when_escaped_still_fits_the_budget_with_every_card():
    hostile = [('&<>"' * 400 + str(n), document(card=maximal_card(n))) for n in range(20)]
    reading = design(world(*hostile)).reading
    assert reading['cards'].count('<card ') == 20
    assert len(json.dumps(reading['cards'], ensure_ascii=False).encode()) <= KNOWLEDGE_CARDS_BYTES


def test_cards_that_already_fit_are_sent_whole_and_nothing_is_said_to_be_cut():
    small = {'pages': 3, 'chars': 9_000, 'languages': {'fa': 1.0}, 'top': ['Introduction'], 'terms': ['tax', 'wage']}
    reading = design(world(*[(f'r{n}.pdf', document(card=small)) for n in range(5)])).reading
    assert 'cards_cut' not in reading and '<terms>tax, wage</terms>' in reading['cards']


def test_ninety_six_pages_of_one_site_give_one_summary_card_not_ninety_six():
    # (the op takes at most 100 sources: four documents and 96 pages.) Four documents with an anatomy make the tier `full`; the 100 pages are ONE more document (GUIDE_RULES: a website is one entry)
    entries = [(f'r{n}.pdf', document(card=maximal_card(n))) for n in range(4)]
    entries += [(f'https://site.example/page-{n}', page()) for n in range(96)]
    reading = design(world(*entries)).reading
    assert reading['tier'] == 'full' and reading['documents'] == 5
    assert reading['cards'].count('<card ') == 4 and reading['cards'].count('<site ') == 1
    assert 'origin="https://site.example"' in reading['cards'] and 'pages="96"' in reading['cards'] and 'chunks="192"' in reading['cards']
    assert 'page-99' not in reading['cards']


def test_two_uploads_of_one_name_are_one_card():
    entries = [('a.pdf', document(card=maximal_card())), ('a.pdf', document(card=maximal_card())), ('b.pdf', document(card=maximal_card())),
               ('c.pdf', document(card=maximal_card())), ('d.pdf', document(card=maximal_card()))]
    reading = design(world(*entries)).reading
    assert reading['documents'] == 4 and reading['cards'].count('<card ') == 4


def test_the_card_name_is_clipped_as_list_knowledge_clips_it_so_the_brain_sees_what_the_built_agent_sees():
    name = persian(400)
    reading = design(world(*[(name + str(n), document(card=maximal_card())) for n in range(4)])).reading
    assert f'name="{clip(name + "0", CARD_NAME)}"' in reading['cards'] and CARD_NAME == 160
    assert not hasattr(engine, 'CARD_NAME_CHARS')


# -- 3. sources without an anatomy -----------------------------------------------------------------------------------------------

def test_an_agent_whose_sources_all_predate_structure_reading_gets_basic_not_full():
    old = SourceFacts(kind='document', chars=None, chunks=500, card=None)     # written before structure reading: no anatomy
    applied = design(world(*[(f'old{n}.pdf', old) for n in range(6)]))
    assert tools_of(applied) == 'basic' and applied.reading['tier'] == 'basic'


def test_only_sources_with_an_anatomy_count_toward_full():
    old = SourceFacts(kind='document', chars=None, chunks=500, card=None)
    mixed = world(('new.pdf', document(chars=10_000, card=maximal_card())), *[(f'old{n}.pdf', old) for n in range(5)])
    assert tools_of(design(mixed)) == 'basic', 'one structured document, small: basic'
    big = world(*[(f'new{n}.pdf', document(chars=100_000, card=maximal_card())) for n in range(2)], *[(f'old{n}.pdf', old) for n in range(5)])
    assert tools_of(design(big)) == 'full', 'structured sources over 150,000 characters: full'
    assert tier_for({}, {}) is None


# -- 4. the limit of 20 documents never forces an approved agent under 20 --------------------------------------------------------------

def approved(defaults, count):
    """A spec approved earlier that already reads `count` of the workspace's sources (the limit did not exist then)."""
    ids = sorted(row[1] for row in defaults.knowledge_sources)[:count]
    raw = json.loads(base().model_dump_json())
    raw['capabilities'] = {'retrieval': {'index': INDEX, 'sources': ids, 'tools': 'full'}}
    raw['models']['embedding'] = {'model': 'm:embed', 'max_output_tokens': 1}
    return AgentSpec.model_validate(raw)


def many(count):
    return world(*[(f'report-{n}.pdf', document(card=maximal_card(n))) for n in range(count)])


def test_an_agent_approved_with_25_documents_can_be_edited_without_dropping_any():
    defaults = many(26)
    names = [name for _, _, name in defaults.knowledge_sources]
    held = approved(defaults, 25)
    same = design(defaults, held, names[:25])
    assert tools_of(same) == 'full' and len(same.spec.capabilities['retrieval']['sources']) == 25


def test_adding_beyond_20_is_refused_but_only_the_adding():
    defaults = many(27)
    names = [name for _, _, name in defaults.knowledge_sources]
    held = approved(defaults, 25)
    with pytest.raises(ops.OpsRefused) as refused:
        design(defaults, held, names[:26])
    assert '26 documents' in refused.value.findings[0]['message']
    # two dropped, one added: 24, not more than it had (the two are the client's uploads, so the client names them)
    swapped = design(defaults, held, names[2:26], said='Drop report 0 and report 1, please.')
    assert len(swapped.spec.capabilities['retrieval']['sources']) == 24


def test_an_agent_with_20_approved_documents_cannot_add_a_21st_and_a_new_design_of_21_is_refused():
    defaults = many(21)
    names = [name for _, _, name in defaults.knowledge_sources]
    with pytest.raises(ops.OpsRefused):
        design(defaults, approved(defaults, 20), names)
    with pytest.raises(ops.OpsRefused):
        design(defaults, names=names)


def test_two_uploads_with_the_same_name_count_once_toward_the_limit():
    entries = [(f'report-{n}.pdf', document(card=maximal_card(n))) for n in range(15)] * 2            # 30 sources, 15 documents
    assert tools_of(design(world(*entries))) == 'full'
    twenty_one = [(f'report-{n}.pdf', document(card=maximal_card(n))) for n in range(21)] * 2       # 42 sources, 21 documents
    with pytest.raises(ops.OpsRefused) as refused:
        design(world(*twenty_one))
    assert '21 documents' in refused.value.findings[0]['message']
    assert count_documents({'a' * 64: 'x.pdf', 'b' * 64: 'x.pdf'}, {}) == 1


# -- 7. propose_spec cannot carry the tier -------------------------------------------------------------------------------------------

META = CompileMeta(name='ws', version='v', model='m:main', max_output_tokens=1000,
                   capability_configs={'retrieval': {'index': INDEX, 'sources': ['a' * 64]}},
                   embedding=ModelRoleSpec(model='m:embed', max_output_tokens=1))


@pytest.mark.parametrize('extra', [{'capabilities': {'retrieval': {'tools': 'full'}}}, {'retrieval': {'tools': 'full'}},
                                   {'tools': 'full'}])
def test_a_proposed_buildspec_cannot_name_the_retrieval_tier(extra):
    with pytest.raises(BuildSpecError):
        resolve({'v': 1, 'toggles': {'rag_quality': True}, **extra})


def test_a_proposed_buildspec_that_turns_search_on_gets_no_tier_from_itself():
    # the retrieval config is the deployment's own (meta.capability_configs); the proposal only toggles the card, so a
    # propose_spec agent keeps today's two tools and neither the host's tier rule nor the 20 limit is bypassed
    spec, _ = to_agentspec({'v': 1, 'toggles': {'rag_quality': True}, 'system_prompt': 'Help with notes.'}, META)
    assert 'tools' not in spec.capabilities['retrieval']
    with pytest.raises(BuildSpecError, match='unknown key'):      # the one block that reaches retrieval takes only the backend's address
        to_agentspec({'v': 1, 'toggles': {'rag_quality': True}, 'rag': {'tools': 'full'}, 'system_prompt': 'x'}, META)
