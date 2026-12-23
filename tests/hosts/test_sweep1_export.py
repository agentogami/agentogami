"""Bug-class sweep 1, P64: an export that must refuse names every source it refuses in one answer, not the first of them.

Two of three sources held a secret-shaped literal; the refusal named only the first, the client removed it, exported again and
met the second. The diagnostic stays fixed (positions, never a source name, address or text: `KnowledgeExportRefused`), and
the export is still refused whole (the exported digest covers every source).

What refuses now is a source's label (a page address with a credential): a key-shaped literal in chunk text is hidden, not refused
(test_knowledge_export_hides_keys.py), so the key line below rides along in a source that exports."""
import pytest

from agentogami.hosts.client_export_knowledge import KnowledgeExport, KnowledgeExportRefused, render_index

KEY_LINE = 'Set api_key = sk-' + 'a1' * 20 + ' in your config.'


def _export(leaking, count=4):
    sources, chunks = [], []
    for number in range(1, count + 1):
        source_id = f'src{number}'
        page = 'https://user:hunter2pw@shop.example/help' if number in leaking else f'https://shop.example/p{number}'
        sources.append({'source_id': source_id, 'kind': 'page', 'source': page, 'content_sha256': 'a' * 63 + str(number)})
        text = KEY_LINE if number % 2 == 1 else f'Fine text {number}.'
        chunks.append({'chunk_id': f'{source_id}-1', 'source_id': source_id, 'position': 1, 'total': 1, 'text': text})
    return KnowledgeExport('site', 'embed-test', 1536, tuple(sources), tuple(chunks))


def test_every_source_that_leaks_is_named_in_one_refusal_without_echoing_what_leaked():
    with pytest.raises(KnowledgeExportRefused) as refused:
        render_index(_export({1, 2, 3}))
    text = str(refused.value)
    assert text == ("knowledge: sources 1, 2, 3 of index 'site' hold a secret-shaped literal; remove it and ingest again")
    assert 'sk-' not in text and 'hunter2' not in text and 'shop.example' not in text


def test_one_leaking_source_keeps_the_single_source_sentence_and_clean_exports_still_render():
    with pytest.raises(KnowledgeExportRefused, match=r"^knowledge: source 3 of index 'site' holds a secret-shaped literal; "):
        render_index(_export({3}))
    files = render_index(_export(set()))
    assert sorted(files) == ['knowledge/site/chunks.jsonl', 'knowledge/site/manifest.json']
    assert 'sk-' + 'a1' * 20 not in files['knowledge/site/chunks.jsonl'], 'the key line exports hidden'


def test_a_long_list_of_leaking_sources_says_how_many_more():
    with pytest.raises(KnowledgeExportRefused) as refused:
        render_index(_export(set(range(1, 31)), count=30))
    assert str(refused.value).startswith("knowledge: sources 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20 and 10 more of index 'site' hold")
