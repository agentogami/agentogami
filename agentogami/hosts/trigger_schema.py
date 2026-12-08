"""04.80 / brain-growth4.6: trusted declarations for cap_trg's single writer."""
from sqlalchemy import CheckConstraint, Column, ForeignKeyConstraint, Integer, MetaData, PrimaryKeyConstraint, Table, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from agentogami.kernel.state.namespaces import StoreTable

metadata = MetaData()


def common():
    return [Column('client_id', Text, nullable=False), Column('tenant_id', Text, nullable=False),
            Column('revision', Integer, nullable=False)]


schedules = Table('schedules', metadata, *common(), Column('schedule_id', Text, nullable=False),
    Column('subject_id', Text, nullable=False), Column('creator', JSONB, nullable=False),
    Column('trigger_principal', JSONB, nullable=False), Column('cadence', JSONB, nullable=False),
    Column('timezone', Text, nullable=False), Column('task', Text), Column('prompt', Text),
    Column('allowed_tools', JSONB, nullable=False), Column('missed_policy', Text, nullable=False),
    Column('expires_at', Text, nullable=False), Column('state', Text, nullable=False),
    Column('creation_key', Text, nullable=False), Column('fingerprint', Text, nullable=False),
    PrimaryKeyConstraint('client_id', 'tenant_id', 'schedule_id', name='pk_trg_schedules'),
    UniqueConstraint('client_id', 'tenant_id', 'creation_key', name='uq_trg_creation'),
    CheckConstraint("revision >= 0 AND state IN ('active','paused','cancelled') AND missed_policy IN ('skip','run_once')", name='ck_trg_state'),
    CheckConstraint('(task IS NULL) <> (prompt IS NULL)', name='ck_trg_target'), schema='cap_trg')

receipts = Table('receipts', metadata, *common(), Column('receipt_id', Text, nullable=False),
    Column('schedule_id', Text, nullable=False), Column('tool', Text, nullable=False),
    Column('mutation_key', Text, nullable=False), Column('fingerprint', Text, nullable=False),
    Column('result', JSONB, nullable=False),
    PrimaryKeyConstraint('client_id', 'tenant_id', 'receipt_id', name='pk_trg_receipts'),
    UniqueConstraint('client_id', 'tenant_id', 'schedule_id', 'tool', 'mutation_key', name='uq_trg_receipt_key'),
    ForeignKeyConstraint(['client_id','tenant_id','schedule_id'],
        ['cap_trg.schedules.client_id','cap_trg.schedules.tenant_id','cap_trg.schedules.schedule_id'], name='fk_trg_receipt_schedule'),
    CheckConstraint('revision >= 0', name='ck_trg_receipt_revision'), schema='cap_trg')

# 04.81 owns claiming, firing and delivery; this item adds only its durable shape.
occurrences = Table('occurrences', metadata, *common(), Column('occurrence_id', Text, nullable=False),
    Column('schedule_id', Text, nullable=False), Column('scheduled_for', Text, nullable=False),
    Column('request_key', Text, nullable=False), Column('run_id', Text),
    Column('status', Text, nullable=False), Column('delivery_status', Text, nullable=False),
    PrimaryKeyConstraint('client_id','tenant_id','occurrence_id', name='pk_trg_occurrences'),
    UniqueConstraint('client_id','tenant_id','schedule_id','scheduled_for', name='uq_trg_occurrence_slot'),
    UniqueConstraint('client_id','tenant_id','request_key', name='uq_trg_request_key'),
    ForeignKeyConstraint(['client_id','tenant_id','schedule_id'],
        ['cap_trg.schedules.client_id','cap_trg.schedules.tenant_id','cap_trg.schedules.schedule_id'], name='fk_trg_occurrence_schedule'),
    CheckConstraint('revision >= 0', name='ck_trg_occurrence_revision'), schema='cap_trg')


def trigger_tables():
    return {'schedules': StoreTable(schedules, 'schedule_id', immutable=('creator','trigger_principal',
                'cadence','timezone','task','prompt','allowed_tools','missed_policy','expires_at','creation_key','fingerprint')),
            'receipts': StoreTable(receipts, 'receipt_id', root='schedules', root_key='schedule_id',
                immutable=('tool','mutation_key','fingerprint','result')),
            'occurrences': StoreTable(occurrences, 'occurrence_id', root='schedules', root_key='schedule_id',
                immutable=('scheduled_for','request_key'))}
