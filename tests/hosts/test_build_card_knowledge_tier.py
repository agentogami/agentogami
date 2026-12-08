"""R7b (STUDY-2026-11 7.1, 9): the build card says which reading tools the agent gets and how many documents it reads.

One more field only when the spec the client approves carries `retrieval.tools` (a design from the brain after R7b); an agent without
it reads exactly as before. A website counts as one document, as it does for the tier (brain.knowledge_size).
"""
from agentogami.hosts.buildspec_destination import build_card

BASE = {'build_profile': {'profile': 'act', 'revision': 1, 'actor': None},
        'build_audience': {'audience': 'customer', 'revision': 1, 'actor': None}, 'purpose': None, 'self_test_cap': None}


def manifest(names, tools=None):
    ids = [f'{n:064x}' for n in range(len(names))]
    retrieval = {'index': 'client-knowledge', 'sources': ids, **({} if tools is None else {'tools': tools})}
    return {**BASE, 'spec': {'profile': 'act', 'audience': 'customer', 'capabilities': {'retrieval': retrieval}},
            'knowledge_sources': [{'source_id': source_id, 'name': name} for source_id, name in zip(ids, names)]}


def test_the_card_shows_the_tier_and_the_number_of_documents():
    card = build_card(manifest([f'report-{n}.pdf' for n in range(8)], 'full'))
    assert card['knowledge_tools'] == {'tier': 'full', 'documents': 8}
    assert build_card(manifest(['a.pdf', 'b.pdf'], 'basic'))['knowledge_tools'] == {'tier': 'basic', 'documents': 2}


def test_forty_pages_of_one_website_are_one_document_on_the_card():
    pages = [f'https://shop.example/page-{n}' for n in range(40)]
    assert build_card(manifest(pages, 'basic'))['knowledge_tools'] == {'tier': 'basic', 'documents': 1}


def test_an_agent_approved_without_tools_reads_exactly_as_before():
    card = build_card(manifest(['a.pdf', 'b.pdf', 'c.pdf', 'd.pdf']))
    assert 'knowledge_tools' not in card and card['knowledge_sources'] == ['a.pdf', 'b.pdf', 'c.pdf', 'd.pdf']


def pinned_manifest(names, pinned):
    found = manifest(names, 'basic')
    ids = {item['name']: item['source_id'] for item in found['knowledge_sources']}
    found['spec']['capabilities']['retrieval']['pinned'] = [{'source': ids[name], 'sha256': '1' * 64} for name in pinned]
    return found


def test_d630_the_card_names_the_pinned_documents_apart_from_the_searched_ones():
    card = build_card(pinned_manifest(['Campaign rules.md', 'Catalogue.pdf', 'Price list.csv'], ['Price list.csv', 'Campaign rules.md']))
    assert card['pinned_knowledge'] == ['Campaign rules.md', 'Price list.csv']
    assert card['knowledge_sources'] == ['Campaign rules.md', 'Catalogue.pdf', 'Price list.csv']   # pinned is searched as well


def test_d630_an_agent_with_no_pinned_document_has_no_pinned_field():
    assert 'pinned_knowledge' not in build_card(manifest(['a.pdf', 'b.pdf'], 'basic'))


def test_d630_a_rebuild_that_pins_a_document_shows_the_change():
    from agentogami.hosts.buildspec_destination import build_changes
    before = manifest(['Campaign rules.md', 'Catalogue.pdf'], 'basic')
    changes = build_changes(before, pinned_manifest(['Campaign rules.md', 'Catalogue.pdf'], ['Campaign rules.md']))
    assert {'field': 'pinned_knowledge', 'from': [], 'to': ['Campaign rules.md']} in changes, changes
    assert build_changes(before, manifest(['Campaign rules.md', 'Catalogue.pdf'], 'basic')) == []
