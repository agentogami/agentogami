"""The text view's sections are the stored chunks without their repeated overlap, and a section found by its heading gives the
correction (read again as Markdown) the same heading. Pure: the chunkers' own output, no database."""
from agentogami.capabilities.knowledge.ingest import chunk_document, structured_document
from agentogami.hosts.knowledge_text import correctable, source_sections


def rows(texts, spans=None):
    spans = spans or [(None, None, None, None, None)] * len(texts)
    return [{'position': n, 'text': text, 'section_id': s, 'start_char': a, 'end_char': b, 'page_from': p, 'page_to': q}
            for n, (text, (s, a, b, p, q)) in enumerate(zip(texts, spans), 1)]


def test_chunks_cut_by_size_read_back_as_the_text_once_without_the_lines_they_repeat():
    text = '\n'.join(f'Line {n}: the shop opens at nine and closes at six on weekdays.' for n in range(1, 120))
    chunks = chunk_document('hours.txt', text)
    assert len(chunks) > 3   # several chunks, each repeating the last lines of the one before
    sections = source_sections(rows(chunks), None)
    assert [section['heading'] for section in sections] == ['hours.txt'] * len(chunks)
    assert '\n'.join(section['text'] for section in sections) == text


def test_a_section_found_by_its_heading_is_given_back_under_a_markdown_heading_of_its_level():
    made = structured_document('guide.md', ['# Guide\n\nRead this first.\n\n## Returns\n\nThirty days.\n'], kind='md')
    sections = source_sections(rows([c.text for c in made.chunks], [(c.section_id, c.start_char, c.end_char, c.page_from, c.page_to)
                                                                   for c in made.chunks]), made.anatomy)
    assert [(s['heading'], s['text']) for s in sections] == [('guide.md › Guide', '# Guide\n\nRead this first.'),
                                                             ('guide.md › Guide › Returns', '## Returns\n\nThirty days.')]
    # read again as Markdown, the joined text has the same sections
    again = structured_document('guide.md', ['\n\n'.join(s['text'] for s in sections)], kind='md')
    assert [s['path'] for s in again.anatomy['sections']] == [s['path'] for s in made.anatomy['sections']]
    # a heading the structure step found without a # line (a PDF's bookmark, a DOCX heading) gets one
    plain = {'sections': [{'id': 's1', 'title': 'Returns', 'level': 2, 'kind': 'body'}]}
    body = 'Returns\nThirty days.'
    [section] = source_sections(rows([f'x.pdf › Returns\n\n{body}'], [('s1', 0, len(body), 1, 1)]), plain)
    assert section['text'] == '## Returns\nThirty days.'


def test_only_an_uploaded_document_that_is_not_a_csv_is_corrected_as_text():
    assert correctable('document', 'guide.pdf') and correctable('document', 'notes.md')
    assert not correctable('document', 'prices.CSV') and not correctable('page', 'https://shop.example/returns')


def test_a_source_shows_its_correction_only_while_no_later_file_took_its_place():
    from agentogami.hosts.brain_knowledge_cards import corrections

    def job(replaces, state='complete', chunks=2, at=None):
        return {'index_name': 'i', 'state': state, 'chunks': chunks, 'selection': {
            'kind': 'document', 'replaces': replaces, **({'corrected': {'at': at}} if at else {})}}
    newest_first = [job('a', state='failed', chunks=0, at='2026-11-25T10:00:00+00:00'),   # a correction that wrote nothing
                    job('a', at='2026-11-24T10:00:00+00:00'),                              # the correction the source holds
                    job('b'),                                                              # a file replaced b after its correction
                    job('b', at='2026-11-20T10:00:00+00:00')]
    assert corrections(newest_first) == {('i', 'a'): '2026-11-24T10:00:00+00:00', ('i', 'b'): None}
