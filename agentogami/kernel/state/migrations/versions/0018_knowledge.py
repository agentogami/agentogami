"""04.84 / connections-knowledge 4-6, design 8.1/10.2.

Native knowledge tables in the one forward-only history. The extension belongs
to public, independently of a deployment or test's isolated capability schemas.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.types import UserDefinedType

revision = '0018'
down_revision = '0017'
branch_labels = None
depends_on = None
migration_kind = 'expand'


class Vector(UserDefinedType):
    cache_ok = True

    def get_col_spec(self, **kw):
        return 'public.vector'


def common():
    return [sa.Column('client_id', sa.Text, nullable=False),
            sa.Column('tenant_id', sa.Text, nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())]


def upgrade():
    # Ported from langgraph@49cce0c libs/checkpoint-postgres/langgraph/store/postgres/base.py:VECTOR_MIGRATIONS
    # with changes: one Alembic transaction, serialize first install, stable public
    # type/operator namespace (test search_path intentionally excludes public).
    op.execute("SELECT pg_advisory_xact_lock(hashtext('agentogami:vector-extension'))")
    op.execute('CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public')
    namespace = op.get_bind().execute(sa.text(
        "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace WHERE e.extname='vector'"
    )).scalar_one()
    if namespace != 'public':
        raise RuntimeError('knowledge requires vector in the stable public schema')
    op.execute('CREATE SCHEMA IF NOT EXISTS cap_knowledge')
    op.create_table('indexes', *common(), sa.Column('name', sa.Text, nullable=False),
        sa.Column('model_id', sa.Text, nullable=False), sa.Column('dimensions', sa.Integer, nullable=False),
        sa.Column('text_config', sa.Text, nullable=False, server_default='simple'),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', 'name', name='pk_knowledge_indexes'),
        sa.UniqueConstraint('client_id', 'tenant_id', 'name', 'model_id', 'dimensions', name='uq_knowledge_model'),
        sa.CheckConstraint("dimensions > 0 AND text_config = 'simple'", name='ck_knowledge_index_config'),
        schema='cap_knowledge')
    op.create_table('sources', *common(), sa.Column('index_name', sa.Text, nullable=False),
        sa.Column('source_id', sa.Text, nullable=False), sa.Column('kind', sa.Text, nullable=False),
        sa.Column('source', sa.Text, nullable=False), sa.Column('content_sha256', sa.Text, nullable=False),
        sa.Column('status', sa.Text, nullable=False, server_default='ready'),
        sa.Column('fetched_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', 'index_name', 'source_id', name='pk_knowledge_sources'),
        sa.ForeignKeyConstraint(['client_id', 'tenant_id', 'index_name'],
            ['cap_knowledge.indexes.client_id', 'cap_knowledge.indexes.tenant_id', 'cap_knowledge.indexes.name'],
            name='fk_knowledge_source_index'),
        sa.CheckConstraint("kind IN ('page', 'document') AND length(source)>0 AND content_sha256 ~ '^[a-f0-9]{64}$'",
            name='ck_knowledge_source'), schema='cap_knowledge')
    op.create_table('chunks', *common(), sa.Column('index_name', sa.Text, nullable=False),
        sa.Column('chunk_id', sa.Text, nullable=False), sa.Column('source_id', sa.Text, nullable=False),
        sa.Column('position', sa.Integer, nullable=False), sa.Column('total', sa.Integer, nullable=False),
        sa.Column('text', sa.Text, nullable=False), sa.Column('model_id', sa.Text, nullable=False),
        sa.Column('dimensions', sa.Integer, nullable=False), sa.Column('embedding', Vector(), nullable=False),
        sa.Column('text_vector', TSVECTOR, sa.Computed("to_tsvector('simple'::regconfig, text)", persisted=True)),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', 'index_name', 'chunk_id', name='pk_knowledge_chunks'),
        sa.ForeignKeyConstraint(['client_id', 'tenant_id', 'index_name', 'source_id'],
            ['cap_knowledge.sources.client_id', 'cap_knowledge.sources.tenant_id',
             'cap_knowledge.sources.index_name', 'cap_knowledge.sources.source_id'], name='fk_knowledge_chunk_source'),
        sa.ForeignKeyConstraint(['client_id', 'tenant_id', 'index_name', 'model_id', 'dimensions'],
            ['cap_knowledge.indexes.client_id', 'cap_knowledge.indexes.tenant_id',
             'cap_knowledge.indexes.name', 'cap_knowledge.indexes.model_id', 'cap_knowledge.indexes.dimensions'],
            name='fk_knowledge_chunk_model'),
        sa.UniqueConstraint('client_id', 'tenant_id', 'index_name', 'source_id', 'position', name='uq_knowledge_position'),
        sa.CheckConstraint('position >= 1 AND total >= position', name='ck_knowledge_chunk_position'),
        sa.CheckConstraint('public.vector_dims(embedding) = dimensions AND public.vector_norm(embedding)>0',
            name='ck_knowledge_vector_dimensions'), schema='cap_knowledge')
    op.create_index('ix_knowledge_text', 'chunks', ['text_vector'], schema='cap_knowledge', postgresql_using='gin')
    op.create_table('ingest_results', *common(), sa.Column('job_id', sa.Text, nullable=False),
        sa.Column('index_name', sa.Text, nullable=False), sa.Column('pages_read', sa.Integer, nullable=False),
        sa.Column('pages_skipped', JSONB, nullable=False), sa.Column('chunks', sa.Integer, nullable=False),
        sa.Column('tokens', sa.Integer, nullable=False), sa.Column('cost', JSONB, nullable=False),
        sa.PrimaryKeyConstraint('client_id', 'tenant_id', 'job_id', name='pk_knowledge_ingest_results'),
        sa.ForeignKeyConstraint(['client_id', 'tenant_id', 'index_name'],
            ['cap_knowledge.indexes.client_id', 'cap_knowledge.indexes.tenant_id', 'cap_knowledge.indexes.name'],
            name='fk_knowledge_ingest_index'),
        sa.CheckConstraint('pages_read>=0 AND chunks>=0 AND tokens>=0', name='ck_knowledge_ingest_counts'),
        schema='cap_knowledge')
    bind = op.get_bind()
    physical = bind.get_execution_options().get('schema_translate_map', {}).get('cap_knowledge', 'cap_knowledge')
    qualified = bind.dialect.identifier_preparer.quote(physical)
    op.execute(sa.text(f'''CREATE FUNCTION {qualified}.keep_index_identity() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.client_id,NEW.tenant_id,NEW.name,NEW.model_id,NEW.dimensions,NEW.text_config)
       IS DISTINCT FROM (OLD.client_id,OLD.tenant_id,OLD.name,OLD.model_id,OLD.dimensions,OLD.text_config) THEN
        RAISE EXCEPTION 'knowledge index identity is immutable; re-embed a new index' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$'''))
    op.execute(sa.text(f'''CREATE TRIGGER keep_index_identity BEFORE UPDATE ON {qualified}.indexes
FOR EACH ROW EXECUTE FUNCTION {qualified}.keep_index_identity()'''))
