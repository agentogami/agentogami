"""04.90 / design 8.1: registered bounded cap_ver results declaration."""
from sqlalchemy import CheckConstraint, Column, Integer, MetaData, PrimaryKeyConstraint, Table, Text
from sqlalchemy.dialects.postgresql import JSONB
from agentogami.kernel.state.namespaces import StoreTable

results = Table('results', MetaData(),
    *(Column(k,Text,nullable=False) for k in ('client_id','tenant_id','result_id','owner_subject_id',
        'task_id','run_id','op_id','criteria_hash','gate','result')),
    *(Column(k,Integer,nullable=False) for k in ('revision','task_revision','files_revision')),
    Column('members',JSONB,nullable=False), Column('evidence',JSONB,nullable=False),
    Column('receipt',JSONB,nullable=False), Column('judge_attempt',Text),
    PrimaryKeyConstraint('client_id','tenant_id','result_id',name='pk_ver_results'),
    CheckConstraint("result IN ('unverified','failed','passed')",name='ck_ver_result'),
    CheckConstraint('revision >= 0 AND task_revision >= 0 AND files_revision >= 0',name='ck_ver_revisions'),
    schema='cap_ver')


def verification_tables():
    return {'results': StoreTable(results,'result_id',owner='owner_subject_id',members='members',
        immutable=('task_id','run_id','op_id','criteria_hash','gate','result','task_revision',
                   'files_revision','evidence','receipt','judge_attempt','members'))}
