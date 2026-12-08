"""04.97 fixed, bounded knowledge snapshot from approved source/hash pins.

Only existing indexes/sources/chunks/ocr_jobs tables and declared vector dimensions are
copied. No live mutable reference, provider client, HNSW or vector index is made.
"""
import re

from sqlalchemy import MetaData, func, insert, select

from agentogami.capabilities.knowledge.store import indexes, sources, chunk_rows, ocr_jobs, SUPPORTED_DIMENSIONS
from agentogami.adapters.sql.results import _NODES
from agentogami.kernel.dispatch.attachment_conversion import MAX_INPUT_BYTES


# The knowledge tables a world clones into its `quality_<id>` schema (`copy_knowledge` below clones and copies exactly these, literally).
# `hosts/test_world._prepare_serial` refuses a fixture whose own table takes one of these names when knowledge is pinned. A test
# (tests/hosts/test_test_world_knowledge_reads_pg.py) fails when this set and the tables the world really holds differ.
WORLD_KNOWLEDGE_TABLES = ('indexes', 'sources', 'chunks', 'ocr_jobs')


def validate_refs(refs):
    if len(refs) > 100:  # existing FixturePayload bounded reference count
        raise ValueError('invalid_world_knowledge')
    selected, chunks, size = {}, 0, 0
    for ref in refs:
        if (set(ref) != {'index_name', 'source_id', 'content_sha256', 'chunk_count', 'byte_count'}
                or type(ref['index_name']) is not str or not ref['index_name']
                or type(ref['source_id']) is not str or not ref['source_id']
                or type(ref['content_sha256']) is not str
                or not re.fullmatch(r'[0-9a-f]{64}', ref['content_sha256'])
                or type(ref['chunk_count']) is not int or ref['chunk_count'] < 0
                or type(ref['byte_count']) is not int or ref['byte_count'] < 0):
            raise ValueError('invalid_world_knowledge')
        key = ref['index_name'], ref['source_id']
        if key in selected:
            raise ValueError('invalid_world_knowledge')
        selected[key] = dict(ref)
        chunks += ref['chunk_count']
        size += ref['byte_count']
    # Reuse existing structured-result node and attachment byte ceilings.
    # Exact approved counts/bytes are checked; overflow never truncates a world.
    if chunks > _NODES or size > MAX_INPUT_BYTES:
        raise ValueError('world_knowledge_bounds_exceeded')
    return tuple(selected[key] for key in sorted(selected))


# R1: the world copy below also carries `chunks.lexical` (it copies every column that is not computed), so a search of the pinned
# world finds the same BM25 hits. The approved pin bytes measured here deliberately exclude `lexical` (text and embedding only),
# so every pin recorded before R1 stays valid and a copy matches its pin byte for byte.
# R4: the same holds for `chunks.section_id/start_char/end_char/page_from/page_to` and `sources.anatomy`: the copy below carries them (it copies
# every column that is not computed), and the pin bytes measured here stay text and embedding only, so a pin recorded before R4 still
# matches its copy and the world's byte bound is unchanged (the raised bound ships separately, Q9).
def knowledge_bytes_expression():
    """Capture96 and copy97 share this exact trusted PG storage-byte measure."""
    return func.coalesce(func.sum(func.octet_length(chunk_rows.c.text)
        + func.pg_column_size(chunk_rows.c.embedding)), 0)


# Live round 2 (2026-11-18): `ocr_jobs` (0052) is read by every `list_knowledge` card (the source's OCR state), and the world's
# retriever maps the whole `cap_knowledge` namespace to this schema, so a world without it failed every list_knowledge call with
# `relation "quality_<id>.ocr_jobs" does not exist`. The world copies the pinned sources' job rows (a card shows what production shows).
# `ingest_results` (the ingest's own write-path record) is the one knowledge table a world never reads; a test
# (tests/hosts/test_test_world_knowledge_reads_pg.py) fails when a table of the capability is neither copied nor declared unread.
#
# Copy exactly the pinned sources into the world. review M1: a pin names a source of THIS world's workspace only
# (`workspace_id`, the world's own QualityScope workspace; stamps each source with the workspace it was ingested
# in): another workspace's source of the same tenant is refused like a changed pin, before any DDL. (A comment, not a
# docstring: the single-writer scan's audit pins this function's statement order, tests/kernel/state/single_writer_scan.)
async def copy_knowledge(connection, target_schema, scope, refs, *, workspace_id):
    if not refs:
        return
    if not re.fullmatch(r'quality_[0-9a-f]{32}', target_schema):
        raise ValueError('invalid_world_knowledge')
    refs = validate_refs(refs)
    def scoped(table):
        return (table.c.client_id == scope.client_id, table.c.tenant_id == scope.tenant_id)
    # Ingest.replace_source holds the same index row FOR UPDATE. Hold every
    # selected parent FOR SHARE, in a fixed order, through the copy COMMIT.
    selected_indexes = {}
    for index in sorted({ref['index_name'] for ref in refs}):
        row = (await connection.execute(select(indexes).where(*scoped(indexes),
            indexes.c.name == index).with_for_update(read=True))).mappings().first()
        if row is None or row['dimensions'] not in SUPPORTED_DIMENSIONS:
            raise ValueError('world_knowledge_pin_unavailable')
        selected_indexes[index] = row
    for ref in refs:
        source = (await connection.execute(select(sources).where(*scoped(sources),
            sources.c.index_name == ref['index_name'], sources.c.source_id == ref['source_id'],
            sources.c.workspace_id.is_not_distinct_from(workspace_id)))).mappings().first()
        if source is None or source['content_sha256'] != ref['content_sha256'] or source['status'] != 'ready':
            raise ValueError('world_knowledge_pin_unavailable')
        count, size = (await connection.execute(select(func.count(), knowledge_bytes_expression()).select_from(chunk_rows)
            .where(*scoped(chunk_rows), chunk_rows.c.index_name == ref['index_name'],
                chunk_rows.c.source_id == ref['source_id']))).one()
        if (count, size) != (ref['chunk_count'], ref['byte_count']):
            raise ValueError('world_knowledge_pin_unavailable')
    metadata, translated = MetaData(), {}
    for original in (indexes, sources, chunk_rows, ocr_jobs):
        clone = original.to_metadata(metadata, schema=target_schema,
            referred_schema_fn=lambda table, schema, constraint, referred: target_schema)
        clone.indexes.clear()  # no runtime HNSW/vector/text index policy
        translated[original.name] = clone
    await connection.run_sync(lambda sync: metadata.create_all(sync))
    for index in sorted(selected_indexes):
        await connection.execute(insert(translated['indexes']).from_select(
            tuple(indexes.c.keys()), select(*indexes.c).where(*scoped(indexes), indexes.c.name == index)))
    for ref in refs:
        for original in (sources, chunk_rows, ocr_jobs):
            columns = [column for column in original.c if column.computed is None]
            await connection.execute(insert(translated[original.name]).from_select(
                [column.name for column in columns], select(*columns).where(*scoped(original),
                    original.c.index_name == ref['index_name'], original.c.source_id == ref['source_id'])))
