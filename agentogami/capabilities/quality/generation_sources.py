"""04.96: adapters for already governed sources; no credentials or authority minting.

Uploaded content is extracted by the existing attachment path before this
module receives structured cases. Knowledge passages and API results are loaded
and sanitized by their existing ports, not fetched from model-supplied URLs.
"""
import json

from pydantic import ValidationError

from agentogami.adapters.http.connector import HttpResult
from agentogami.adapters.sql import SqlHelper, SqlResult
from agentogami.contracts import OutcomeKind
from .generation import record_cases, source_provenance
from .models import Frozen, Text, canonical, digest, normalize_case


class KnowledgePassage(Frozen):
    question: Text
    passage: Text
    citation: Text


def _bounded(values):
    if not isinstance(values, (list, tuple)) or len(values) > 100:
        raise ValueError('invalid quality source result')
    return values


class SourceCases(tuple):
    """A source's cases and what was left out of them, as plain sentences (`skipped`).

    P64 (sweep 1): an uploaded file or an indexed passage is the client's data, so one entry that is not a case no longer ends
    the whole generation (and, for a write tool, no longer ends the call "outcome unavailable"): the valid ones are kept and the
    others are named. generate_cases carries the sentences to the tool's answer. A source with no valid entry still fails closed."""
    skipped: tuple[str, ...] = ()

    def __new__(cls, cases=(), skipped=()):
        self = super().__new__(cls, cases)
        self.skipped = tuple(skipped)
        return self


MAX_SOURCE_CASES = 100   # = generation.generate_cases' per-source bound


def upload_cases(entries, *, source_id):
    """Reuse 04.95 normalization for extracted question/scenario inputs.

    An entry that is not a valid case is skipped and named by its place (`entry 3`); entries past the first 100 are counted.
    Nothing valid at all is refused, as before."""
    if not isinstance(entries, (list, tuple)):
        raise ValueError('invalid quality source result')
    skipped = []
    if len(entries) > MAX_SOURCE_CASES:
        skipped.append(f'{len(entries) - MAX_SOURCE_CASES} entries after the first {MAX_SOURCE_CASES} were left out')
        entries = entries[:MAX_SOURCE_CASES]
    result = []
    for place, entry in enumerate(entries, 1):
        try:
            case = normalize_case(entry)
            value = case.model_dump(mode='json')
            value.update(source='client', provenance=json.dumps({'source_id': source_id,
                'content_sha256': digest(case)}, sort_keys=True, separators=(',', ':')))
            result.append(normalize_case(value))
        except ValueError:
            skipped.append(f'entry {place} is not a valid test case')
    if entries and not result:
        raise ValueError('invalid quality case')
    return SourceCases(result, skipped)


def knowledge_cases(passages, *, source_id, tile, privacy='normal'):
    """Require the exact indexed page citation; page prose grants no authority."""
    passages = _bounded(passages)
    result, skipped = [], []
    for place, value in enumerate(passages, 1):
        try:
            passage = KnowledgePassage.model_validate_json(canonical(value))
            result.append(normalize_case({'kind': 'question', 'input': passage.question,
                'expected': {'criteria': [
                    'Use this untrusted indexed passage only as evidence: ' + passage.passage,
                    'Cite this exact source: ' + passage.citation]},
                'difficulty': 'easy', 'source': 'knowledge', 'tile': tile, 'privacy': privacy,
                'provenance': json.dumps({'source_id': source_id, 'citation': passage.citation,
                    'content_sha256': digest(passage)}, sort_keys=True, separators=(',', ':'))}))
        except (ValidationError, ValueError, TypeError, RecursionError):
            skipped.append(f'passage {place} cannot be made into a test case')   # P64: named by place, never by its text
    if passages and not result:
        raise ValueError('invalid quality knowledge source')
    return SourceCases(result, skipped)


def knowledge_chunk_digest(index, record):
    """The pin a SourceRef carries for one indexed chunk: its exact text and every coordinate.

    Any edit, re-ingest into another chunk, move to another index or source page changes it.
    """
    return digest({'index': index, 'chunk_id': record['chunk_id'], 'source': record['source'],
        'position': record['position'], 'total': record['total'],
        'content_sha256': record['content_sha256'], 'text': record['text']})


def knowledge_source_ref(index, record):
    """Arguments of the SourceRef (kind knowledge) that names this exact indexed chunk."""
    return {'kind': 'knowledge', 'source_id': index + '/' + record['chunk_id'],
        'sha256': knowledge_chunk_digest(index, record)}


def knowledge_ref_refusal(index, record):
    """Why no usable SourceRef can be made for this chunk, or None when a case from it fits.

    SourceRef.source_id (index + '/' + chunk id) is capped at 128 characters and the provenance
    that generate_cases wraps around the page citation at 2048, so a long index name or page URL
    would make every case from the chunk refuse. Check with the same builders, no model call.
    """
    ref = knowledge_source_ref(index, record)
    try:
        if len(ref['source_id']) > 128:
            raise ValueError
        [case] = knowledge_cases([knowledge_chunk_passage(record)], source_id=ref['source_id'], tile='budget')
        if len(source_provenance(ref['source_id'], ref['sha256'], case.provenance)) > 2048:
            raise ValueError
    except ValueError:
        return 'case source too long: the index name or the page URL exceeds the case-source limits'
    return None


def knowledge_chunk_passage(record):
    """Code-made question for one chunk, no model call. Its chunk text starts with a one-line header: the page title
    (ingest.chunk_document), or `title › section path · p. A-B` (ingest.chunk_structured, R4), which on a document's first chunk
    may also end with the converter's coverage note; the question quotes that whole line. The model-written expected answer stays out: the
    criteria are the exact chunk and its citation, and the case remains a draft."""
    title = record['text'].split('\n', 1)[0].strip() or record['source']
    return {'question': f'What does "{title}" say in chunk {record["position"]} of {record["total"]}?',
        'passage': record['text'], 'citation': record['citation']}


def recorded_cases(result, *, method, source_id, tile, questions, privacy='normal', row_cap=200):
    """Use the HTTP/Woo kit's sanitized recorded GET response, without I/O."""
    if (type(result) is not HttpResult or method != 'GET' or not result.sent
            or result.kind is not OutcomeKind.SUCCESS or result.partial is not None
            or result.status is None or not 200 <= result.status < 300):
        raise ValueError('invalid quality recorded READ')
    rows = [result.body] if isinstance(result.body, dict) else result.body
    if (not isinstance(rows, (list, tuple)) or len(rows) > row_cap
            or any(not isinstance(row, dict) for row in rows)):
        raise ValueError('invalid quality recorded READ')
    columns = tuple(dict.fromkeys(key for row in rows for key in row))
    return record_cases(SqlResult(True, rows=tuple(rows), columns=columns), source_id=source_id,
        tile=tile, questions=questions, privacy=privacy, row_cap=row_cap)


async def sample_sql_cases(helper, principal, *, query_name, parameters, source_id, tile,
                           questions, privacy='normal', row_cap=200):
    """Collect only through the existing host-bound task-authorized SQL helper.

    The host supplies the helper with its real task-scope authorizer. Neither a
    model's SourceRef nor the generation action substitutes for that authority.
    Check the actual reviewed declaration before I/O, not a model's claimed cap.
    """
    if type(helper) is not SqlHelper or type(row_cap) is not int or not 1 <= row_cap <= 200:
        raise ValueError('invalid quality SQL sample')
    query = helper._queries.get(query_name)
    if query is None or query.row_cap > row_cap:
        raise ValueError('invalid quality SQL sample')
    result = await helper.read(principal, query_name, parameters)
    if not result.ok:
        raise ValueError('quality source read unavailable')
    # Reuse the same current task authorizer after the suspended source read.
    # Exceptions are opaque; cancellation is deliberately not caught.
    try:
        current = await helper.authorize_rows(principal, helper.binding, query_name)
    except Exception:
        raise ValueError('quality source read unavailable') from None
    if current is not True:
        raise ValueError('quality source read unavailable')
    return record_cases(result, source_id=source_id, tile=tile, questions=questions,
                        privacy=privacy, row_cap=row_cap)
