"""Each knowledge source belongs to the workspace it was ingested in.

Additive and forward-only, like 0023 and 0027: `cap_knowledge.sources` gains a nullable `workspace_id` and an index for
the search filter (client, tenant, index, workspace). No row is deleted, no chunk is touched and no other column changes.

Backfill, for legacy rows only (`workspace_id IS NULL`), from the evidence the existing run provenance gives
(`runs.workspace_id`, set at admission from verified attribution, 0027), joined through the ingest jobs whose selection
named the source under the legacy key sha256(kind + ':' + source) (`hosts/knowledge.py:_publish` before 0037):

- every job that named the source ran in a run with a recorded origin, and all those runs name one workspace: that
  workspace;
- some job named it but no single owner is proved (two workspaces selected the same page, a run without an origin
  selected it, or the job's run is gone): the residue marker '' (`store.UNPROVED_WORKSPACE`). No run reads it, with or
  without a workspace: it is residue, as treats a legacy workspace whose origin is unrecorded, and erasure lists it;
- no job names it: it stays NULL, what a delivered project's `agentogami knowledge load` writes, read only by a run
  without a workspace (that project's own chat).

No ownership is inferred from a session spelling or any caller-controlled identifier (0027's rule).
"""
from alembic import op
import sqlalchemy as sa

revision = '0037'
down_revision = '0036'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    # As in 0023: Alembic DDL and raw SQL do not apply SQLAlchemy's schema map, so use the same logical->physical lookup.
    bind = op.get_bind()
    schema = bind.get_execution_options().get('schema_translate_map', {}).get('cap_knowledge', 'cap_knowledge')
    op.add_column('sources', sa.Column('workspace_id', sa.Text, nullable=True), schema=schema)
    op.create_index('ix_knowledge_sources_workspace', 'sources',
                    ['client_id', 'tenant_id', 'index_name', 'workspace_id'], schema=schema)
    knowledge = bind.dialect.identifier_preparer.quote(schema)
    bind.execute(sa.text(f'''
WITH claims AS (
    SELECT j.client_id, j.tenant_id, j.index_name,
           encode(sha256(convert_to((j.selection->>'kind') || ':' || picked.source, 'UTF8')), 'hex') AS source_id,
           r.workspace_id
    FROM {knowledge}.ingest_results j
    CROSS JOIN LATERAL jsonb_array_elements_text(CASE WHEN jsonb_typeof(j.selection->'sources') = 'array'
        THEN j.selection->'sources' ELSE '[]'::jsonb END) AS picked(source)
    LEFT JOIN runs r ON r.client_id = j.client_id AND r.tenant_id = j.tenant_id AND r.run_id = j.run_id
    WHERE j.state <> 'legacy' AND jsonb_typeof(j.selection->'kind') = 'string'
), verdicts AS (
    SELECT client_id, tenant_id, index_name, source_id,
           CASE WHEN count(*) = count(workspace_id) AND count(DISTINCT workspace_id) = 1 THEN min(workspace_id)
                ELSE '' END AS workspace_id
    FROM claims
    GROUP BY client_id, tenant_id, index_name, source_id
)
UPDATE {knowledge}.sources AS s SET workspace_id = o.workspace_id
FROM verdicts o
WHERE s.client_id = o.client_id AND s.tenant_id = o.tenant_id AND s.index_name = o.index_name
  AND s.source_id = o.source_id AND s.workspace_id IS NULL'''))
