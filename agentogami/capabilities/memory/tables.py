"""/ design 8.1: the memory capability's own Postgres tables (schema `cap_memory`, migration 0045), inert on import.

One writer: `pg_store.py` in this package (`kernel/state/writers.py:NAMESPACE_WRITERS`). A row belongs to
(client, tenant, agent, folder, owner): `owner` is the person's subject for the `user` folder and '' for the agent-wide
`tenant` folder; `agent` is the designed agent's workspace id in the brain's try-out and '' in a served or exported
agent's own database. No model argument ever reaches these columns: the host derives them from the run's principal.
"""
from sqlalchemy import (BigInteger, CheckConstraint, Column, DateTime, MetaData, PrimaryKeyConstraint, Table, Text, func)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData(schema='cap_memory')

_ROOT = ('client_id', 'tenant_id', 'agent', 'folder', 'owner')


def _root_columns():
    return [Column('client_id', Text, nullable=False), Column('tenant_id', Text, nullable=False),
            Column('agent', Text, nullable=False, server_default=''), Column('folder', Text, nullable=False),
            Column('owner', Text, nullable=False)]


files = Table('files', metadata, *_root_columns(),
    Column('path_key', Text, nullable=False), Column('path', Text, nullable=False),
    Column('version', Text, nullable=False), Column('sha256', Text, nullable=False),
    Column('size', BigInteger, nullable=False), Column('content', Text, nullable=False),
    Column('run_id', Text, nullable=False), Column('person', Text, nullable=False), Column('previous', Text),
    Column('updated_at', DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint(*_ROOT, 'path_key', name='pk_memory_files'),
    CheckConstraint("folder IN ('user', 'tenant')", name='ck_memory_files_folder'),
    CheckConstraint("(folder = 'user' AND owner <> '') OR (folder = 'tenant' AND owner = '')", name='ck_memory_files_owner'),
    CheckConstraint('size >= 0', name='ck_memory_files_size'))

receipts = Table('receipts', metadata, *_root_columns(),
    Column('key', Text, nullable=False), Column('fingerprint', Text, nullable=False),
    Column('result', JSONB, nullable=False),
    Column('created_at', DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint(*_ROOT, 'key', name='pk_memory_receipts'),
    CheckConstraint("folder IN ('user', 'tenant')", name='ck_memory_receipts_folder'))

# The frozen snapshot of one conversation (04.66): the person's root, the session, and the checksummed index.
session_indexes = Table('session_indexes', metadata,
    Column('client_id', Text, nullable=False), Column('tenant_id', Text, nullable=False),
    Column('agent', Text, nullable=False, server_default=''), Column('owner', Text, nullable=False),
    Column('session_id', Text, nullable=False), Column('snapshot', JSONB, nullable=False),
    Column('snapshot_sha256', Text, nullable=False),
    Column('created_at', DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint('client_id', 'tenant_id', 'agent', 'owner', 'session_id', name='pk_memory_session_indexes'))
