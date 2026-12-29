"""Whether the documents of a self-test are still the ones it was put together with.

The approved test data (a fixture's `knowledge_refs`) names each document by content hash, and `test_world_knowledge.copy_knowledge` copies
exactly those contents. A replacement keeps the document's id and changes its content, so no question of such a test could be asked: each
one ended after its wait without a result. The start now reads the documents first (`problem_text`, `quality_evaluation._admission`) and
says by name what changed and what to do, before a run is spent.

Also when the owner confirmed the new file for the live agent: the questions and their expected answers were written from the earlier file,
so a run on the new one would fail an agent that answers right. A new build gets a test of its own.

Another workspace's document is never read, and says no more than one that is gone."""
from __future__ import annotations

from sqlalchemy import func, select

from agentogami.capabilities.knowledge.store import SOURCE_READY, chunk_rows, ocr_jobs, sources
from agentogami.hosts.test_world_knowledge import knowledge_bytes_expression, validate_refs

PIN_UNAVAILABLE = 'world_knowledge_pin_unavailable'     # what `copy_knowledge` raises when a document is not the approved one
NO_NAME = 'a document without a name'
NAMES_SHOWN = 3   # NET-NEW: the documents one sentence names
GONE, NO_TEXT, REPLACED, READING = 'gone', 'no_text', 'replaced', 'reading'   # one kind is said, in this order: waiting helps only the last
_AGAIN = ' Ask the Brain to build the agent again, with a test for the documents it has now.'
_TEXT = {
    REPLACED: 'The self-test was not started, because this was replaced after the test was put together: {names}. The questions of the test '
              'were made for the earlier file.' + _AGAIN,
    GONE: 'The self-test was not started, because the agent no longer has a document the test was put together with: {names}.' + _AGAIN,
    NO_TEXT: 'The self-test was not started, because there is no readable text at the moment in: {names}. Replace the file with one that has '
             'text.' + _AGAIN,
    READING: 'The self-test was not started, because this is still being read: {names}. Try again in a moment.'}


def changed_after_start(error) -> bool:
    """Whether the test world of a question could not be made because a document changed after the start had read it."""
    return type(error) is ValueError and error.args == (PIN_UNAVAILABLE,)


async def problem_text(connection, scope, refs, *, workspace_id, names) -> str | None:
    """What the person reads when a document of the approved `refs` is not what the test was put together with, else None. `names`: {source
    id: name} of the build, for a document that is gone. Reads only and no lock: `copy_knowledge` checks each again under its own."""
    refs = validate_refs(refs)
    if not refs:
        return None
    wanted, mine = [ref['source_id'] for ref in refs], (scope.client_id, scope.tenant_id)
    stored = {(row.index_name, row.source_id): row for row in (await connection.execute(select(sources.c.index_name, sources.c.source_id,
        sources.c.source, sources.c.content_sha256, sources.c.status).where(sources.c.client_id == mine[0], sources.c.tenant_id == mine[1],
        sources.c.workspace_id.is_not_distinct_from(workspace_id), sources.c.source_id.in_(wanted)))).all()}
    sizes = {(row[0], row[1]): (int(row[2]), int(row[3])) for row in (await connection.execute(select(chunk_rows.c.index_name,
        chunk_rows.c.source_id, func.count(), knowledge_bytes_expression()).where(chunk_rows.c.client_id == mine[0],
        chunk_rows.c.tenant_id == mine[1], chunk_rows.c.source_id.in_(wanted)).group_by(chunk_rows.c.index_name,
        chunk_rows.c.source_id))).all()}
    # a scan is stored without text at once and read afterwards (OCR); with OCR switched off its job waits for nobody
    reading = {(row[0], row[1], row[2]) for row in (await connection.execute(select(ocr_jobs.c.index_name, ocr_jobs.c.source_id,
        ocr_jobs.c.content_sha256).where(ocr_jobs.c.client_id == mine[0], ocr_jobs.c.tenant_id == mine[1], ocr_jobs.c.source_id.in_(wanted),
        ocr_jobs.c.state.in_(('pending', 'running')), ocr_jobs.c.reason.is_distinct_from('ocr-off')))).all()}
    found = {}
    for ref in refs:
        key = (ref['index_name'], ref['source_id'])
        row = stored.get(key)
        kind = (GONE if row is None else (READING if (*key, row.content_sha256) in reading else NO_TEXT) if row.status != SOURCE_READY
                else None if row.content_sha256 == ref['content_sha256'] and sizes.get(key, (0, 0)) == (ref['chunk_count'], ref['byte_count']) else REPLACED)
        if kind is not None:
            found.setdefault(kind, {})[(row.source if row is not None else names.get(key[1])) or NO_NAME] = None
    kind = next((kind for kind in (GONE, NO_TEXT, REPLACED, READING) if kind in found), None)
    if kind is None:
        return None
    named = list(found[kind])
    return _TEXT[kind].format(names=', '.join(named[:NAMES_SHOWN]) + (', …' if len(named) > NAMES_SHOWN else ''))
