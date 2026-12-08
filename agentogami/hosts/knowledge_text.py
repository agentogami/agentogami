"""The text the agent reads of one knowledge source, as Studio shows it and the client corrects it.

pilot_client's clients found reading faults (a table read wrong, a scanned page read as nothing, a heading lost) only once they could see the
extracted text. This builds that view from the stored chunks only, in reading order, one item per section: the heading path the agent
reads at the top of each passage, and the section's text without the overlap that chunks repeat. Nothing is stored or recomputed.

The items' texts joined by a blank line are the document a correction replaces the source with: it is read again as Markdown,
so a section found by the structure step keeps its heading as a `#` line of its level. Copied from no one: hermes-agent has no knowledge
store or viewer (checked by search of its tools/, read only); the section text is R6's own `ingest.assemble_section`.
"""
from __future__ import annotations

from pathlib import PurePath

from agentogami.capabilities.knowledge.ingest import OVERLAP_BYTES, assemble_section, chunk_body

SECTIONS_PAGE = 20       # PROPOSED: sections per page of the text view, as a phone shows a long document in steps
MAX_SECTIONS_PAGE = 100  # PROPOSED: the most one request returns; Studio reads a whole document for a correction in such steps


def correctable(kind, name):
    """Whether a client may correct this source's text: an uploaded document that is not a CSV. A web page is read again from its
    site on the next reading, which would undo a correction; a CSV's chunks hold its rows under its column names, not its header row,
    so its text cannot be given back as the file it was. Both are corrected by uploading the file again."""
    return kind == 'document' and PurePath(name).suffix.lower() != '.csv'


def _fold(text):
    return ' '.join(text.split()).casefold()


def _marked(text, section):
    """The section's text with its heading as a Markdown line of its level, so the correction, read as Markdown, has the same sections.
    A section the structure step did not find by a heading (a `window` of a document without headings) is left as it is."""
    title, level = section.get('title'), section.get('level')
    if section.get('kind') == 'window' or not isinstance(title, str) or not title.strip() or type(level) is not int:
        return text
    marks = '#' * min(max(level, 1), 6)
    first, newline, rest = text.partition('\n')
    bare = first.lstrip('#').strip()
    if _fold(bare) == _fold(title):
        return f'{marks} {bare}{newline}{rest}'
    return f'{marks} {title.strip()}\n\n{text}'


def _header(text, body):
    return text[:len(text) - len(body)].strip().split('\n', 1)[0]


def _lines_bytes(lines):
    return sum(len(line.encode('utf-8')) + 1 for line in lines)


def _without_overlap(before, body):
    """`body` without the whole lines it repeats from the end of `before` (chunk_document carries at most OVERLAP_BYTES of them)."""
    if before is None:
        return body
    earlier, lines = before.split('\n'), body.split('\n')
    for count in range(min(len(earlier), len(lines) - 1), 0, -1):
        if _lines_bytes(lines[:count]) <= OVERLAP_BYTES and earlier[-count:] == lines[:count]:
            return '\n'.join(lines[count:]).lstrip('\n')
    return body


def source_sections(chunks, anatomy):
    """[{'heading', 'text', 'page_from', 'page_to'}] of one source's stored chunks (position order). A source cut by section (R4: every
    chunk has its span) gives one item per section, its text assembled from the spans; any other gives one item per chunk, its text the
    chunk's body without the lines carried over from the chunk before."""
    if not chunks:
        return []
    by_id = {section.get('id'): section for section in (anatomy or {}).get('sections') or () if isinstance(section, dict)}
    if all(chunk['start_char'] is not None and chunk['section_id'] for chunk in chunks):
        groups = []
        for chunk in chunks:
            if groups and groups[-1][0] == chunk['section_id']:
                groups[-1][1].append(chunk)
            else:
                groups.append((chunk['section_id'], [chunk]))
        out = []
        for section_id, members in groups:
            first = members[0]
            text = assemble_section([(c['start_char'], c['end_char'], c['text']) for c in members])
            out.append({'heading': _header(first['text'], chunk_body(first['text'], first['start_char'], first['end_char'])),
                        'text': _marked(text.rstrip('\n'), by_id.get(section_id) or {}),
                        'page_from': first['page_from'], 'page_to': members[-1]['page_to']})
        return out
    out, before = [], None
    for chunk in chunks:
        header, _, body = chunk['text'].partition('\n\n')
        out.append({'heading': header.split('\n', 1)[0], 'text': _without_overlap(before, body).rstrip('\n'),
                    'page_from': chunk['page_from'], 'page_to': chunk['page_to']})
        before = body
    return out


def ocr_pages(job):
    """{page: quality} of the pages OCR read and kept for the current content ('s record), or {} (no job, or not done)."""
    if not job or job.get('state') != 'done' or not isinstance(job.get('result'), dict):
        return {}
    return {entry['page']: entry.get('after') for entry in job['result'].get('per_page') or ()
            if isinstance(entry, dict) and entry.get('kept') and type(entry.get('page')) is int}
