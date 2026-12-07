"""04.95/quality-owned table definitions, inert on import."""
from sqlalchemy import (Boolean, CheckConstraint, Column, DateTime, Float, ForeignKeyConstraint, Index, Integer, MetaData, Table, Text,
    UniqueConstraint, func, text)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData(schema='cap_quality')


def scope_columns():
    return [Column('client_id',Text,primary_key=True),Column('tenant_id',Text,primary_key=True)]


workspaces = Table('workspaces',metadata,*scope_columns(),Column('workspace_id',Text,primary_key=True),
    Column('owner_subject_id',Text,nullable=False),Column('revision',Integer,nullable=False),
    Column('state',Text,nullable=False),CheckConstraint("state IN ('active','deleting')"),
    CheckConstraint('revision >= 0'))


def root_fk():
    return ForeignKeyConstraint(['client_id','tenant_id','workspace_id'],
        ['cap_quality.workspaces.client_id','cap_quality.workspaces.tenant_id','cap_quality.workspaces.workspace_id'])


drafts = Table('drafts',metadata,*scope_columns(),Column('draft_key',Text,primary_key=True),
    Column('workspace_id',Text,nullable=False),Column('draft_id',Text,nullable=False),
    Column('revision',Integer,nullable=False),Column('payload',JSONB,nullable=False),
    Column('sha256',Text,nullable=False),Column('state',Text,nullable=False),root_fk(),
    CheckConstraint('revision >= 0'),CheckConstraint("state IN ('draft','approved','quarantined','retired')"))

versions = Table('versions',metadata,*scope_columns(),Column('version_key',Text,primary_key=True),
    Column('workspace_id',Text,nullable=False),Column('version_id',Text,nullable=False),
    Column('revision',Integer,nullable=False),Column('kind',Text,nullable=False),
    Column('payload',JSONB,nullable=False),Column('sha256',Text,nullable=False),
    Column('approval_id',Text,nullable=False),Column('op_id',Text,nullable=False),
    Column('state',Text,nullable=False),root_fk(),CheckConstraint('revision >= 0'),
    CheckConstraint("kind IN ('case','set','fixture')"),
    CheckConstraint("state IN ('approved','quarantined','retired')"))

worlds = Table('worlds',metadata,*scope_columns(),Column('world_id',Text,primary_key=True),
    Column('workspace_id',Text,nullable=False),Column('revision',Integer,nullable=False),
    Column('agent_spec_ref',JSONB,nullable=False),Column('run_id',Text,nullable=False),
    Column('generation',Integer,nullable=False),Column('fixture_version_id',Text,nullable=False),
    Column('fixture_sha256',Text,nullable=False),Column('resource_name',Text,nullable=False),
    Column('phase',Text,nullable=False),root_fk(),UniqueConstraint('resource_name'),
    CheckConstraint('revision >= 0 AND generation >= 0'),
    CheckConstraint("phase IN ('reserved','ready','cleanup_pending','dropped')"))

# Private host journal. These tables are deliberately not registered in the
# public NamespaceStore; draft tools and tested agents cannot read these payloads.
source_captures = Table('source_captures',metadata,*scope_columns(),
    Column('capture_id',Text,primary_key=True),Column('workspace_id',Text,nullable=False),
    Column('owner_subject_id',Text,nullable=False),Column('kind',Text,nullable=False),
    Column('metadata',JSONB,nullable=False),Column('payload',JSONB,nullable=False),
    Column('sha256',Text,nullable=False),root_fk(),
    CheckConstraint("kind IN ('sql','http','woocommerce')"))

# 04.99 private immutable candidate specs (canonical migration 0029). Not registered in the public
# NamespaceStore; the editor host appends and reads them under the locked workspace root.
candidates = Table('candidates',metadata,*scope_columns(),
    Column('candidate_id',Text,primary_key=True),Column('workspace_id',Text,nullable=False),
    Column('parent_id',Text),Column('op_id',Text,nullable=False),
    Column('idempotency_key',Text,nullable=False),Column('payload',JSONB,nullable=False),
    Column('sha256',Text,nullable=False),root_fk(),
    UniqueConstraint('client_id','tenant_id','op_id'),
    UniqueConstraint('client_id','tenant_id','idempotency_key'),
    UniqueConstraint('client_id','tenant_id','workspace_id','candidate_id'),
    ForeignKeyConstraint(['client_id','tenant_id','workspace_id','parent_id'],
        ['cap_quality.candidates.client_id','cap_quality.candidates.tenant_id',
         'cap_quality.candidates.workspace_id','cap_quality.candidates.candidate_id']))

evaluation_jobs = Table('evaluation_jobs',metadata,*scope_columns(),
    Column('op_id',Text,primary_key=True),Column('workspace_id',Text,nullable=False),
    Column('evaluation_id',Text,nullable=False),Column('idempotency_key',Text,nullable=False),
    Column('digest',Text,nullable=False),Column('claim',JSONB,nullable=False),
    Column('claim_sha256',Text,nullable=False),Column('revision',Integer,nullable=False),
    Column('phase',Text,nullable=False),root_fk(),
    UniqueConstraint('client_id','tenant_id','idempotency_key'),UniqueConstraint('evaluation_id'),
    CheckConstraint('revision >= 0'),
    CheckConstraint("phase IN ('admitted','running','incomplete','completed')"))

evaluation_attempts = Table('evaluation_attempts',metadata,*scope_columns(),
    Column('attempt_id',Text,primary_key=True),Column('op_id',Text,nullable=False),
    Column('workspace_id',Text,nullable=False),Column('evaluation_id',Text,nullable=False),
    Column('job_sha256',Text,nullable=False),Column('job_revision',Integer,nullable=False),
    Column('claim',JSONB,nullable=False),Column('claim_sha256',Text,nullable=False),
    Column('session_id',Text,nullable=False),Column('request_key',Text,nullable=False),
    Column('phase',Text,nullable=False),root_fk(),
    ForeignKeyConstraint(['client_id','tenant_id','op_id'],
        ['cap_quality.evaluation_jobs.client_id','cap_quality.evaluation_jobs.tenant_id','cap_quality.evaluation_jobs.op_id']),
    UniqueConstraint('client_id','tenant_id','session_id'),
    UniqueConstraint('client_id','tenant_id','request_key'),
    CheckConstraint('job_revision >= 0'),CheckConstraint("phase = 'pending'"))

# 04.98-J evaluation journal v2 (INERT proposal 0031, not yet canonical). A reservation row above is
# written once and never changes; its progress lives here, one row per attempt, created at start (or at
# an invalid finish that never had a run). Keyed (job, case_index, role, retry) so a retry cannot repeat.
# W2 (0041): retry = 2 x trial + rerun, trials 0-2 of a confirmed case (evaluation.TRIALS), so the same key holds each trial's
# attempt and its one rerun once; the check is widened from (0, 1) to 0-5.
evaluation_attempt_states = Table('evaluation_attempt_states',metadata,*scope_columns(),
    Column('attempt_id',Text,primary_key=True),Column('op_id',Text,nullable=False),
    Column('workspace_id',Text,nullable=False),Column('evaluation_id',Text,nullable=False),
    Column('case_index',Integer,nullable=False),Column('role',Text,nullable=False),
    Column('retry',Integer,nullable=False),Column('phase',Text,nullable=False),
    Column('run_id',Text),Column('outcome',JSONB),Column('outcome_sha256',Text),
    Column('usage',JSONB),Column('active_time_s',Float),root_fk(),
    ForeignKeyConstraint(['client_id','tenant_id','attempt_id'],
        ['cap_quality.evaluation_attempts.client_id','cap_quality.evaluation_attempts.tenant_id',
         'cap_quality.evaluation_attempts.attempt_id']),
    ForeignKeyConstraint(['client_id','tenant_id','op_id'],
        ['cap_quality.evaluation_jobs.client_id','cap_quality.evaluation_jobs.tenant_id','cap_quality.evaluation_jobs.op_id']),
    UniqueConstraint('client_id','tenant_id','op_id','case_index','role','retry'),
    UniqueConstraint('client_id','tenant_id','run_id'),
    CheckConstraint('case_index >= 0'),CheckConstraint("role IN ('case','judge')"),
    CheckConstraint('retry >= 0 AND retry <= 5',name='evaluation_attempt_states_retry_check'),
    CheckConstraint("phase IN ('started','finished')"),
    CheckConstraint("phase <> 'started' OR (run_id IS NOT NULL AND outcome IS NULL)"),
    CheckConstraint("phase <> 'finished' OR (outcome IS NOT NULL AND outcome_sha256 IS NOT NULL "
        "AND usage IS NOT NULL AND active_time_s IS NOT NULL)"))

# One immutable terminal report per job (build_report output plus its digest).
evaluation_reports = Table('evaluation_reports',metadata,*scope_columns(),
    Column('op_id',Text,primary_key=True),Column('workspace_id',Text,nullable=False),
    Column('evaluation_id',Text,nullable=False),Column('phase',Text,nullable=False),
    Column('report',JSONB,nullable=False),Column('report_sha256',Text,nullable=False),root_fk(),
    ForeignKeyConstraint(['client_id','tenant_id','op_id'],
        ['cap_quality.evaluation_jobs.client_id','cap_quality.evaluation_jobs.tenant_id','cap_quality.evaluation_jobs.op_id']),
    UniqueConstraint('evaluation_id'),CheckConstraint("phase IN ('completed','incomplete')"))

# 04.93 build-task marker (canonical migration 0033): the host binds a task to one workspace and one candidate
# SpecRef, once. Private like candidates: not registered in the public NamespaceStore, so no tool, task argument
# or criterion can write or read it; quality's purge erases it with the workspace.
build_tasks = Table('build_tasks',metadata,*scope_columns(),Column('task_id',Text,primary_key=True),
    Column('workspace_id',Text,nullable=False),Column('candidate',JSONB,nullable=False),
    Column('sha256',Text,nullable=False),root_fk())

# 05.55 feedback (canonical migration 0034): one rating of one answer by one giver, and the per-agent switch. Private like
# build_tasks: not registered in the public NamespaceStore, written by a host row module only. `workspace_id` and
# `workspace_owner_subject_id` are the run's 0027 origin pair (both NULL for a delivered agent's customer chat), so the
# feedback custodian proves custody the way the runtime's does. The foreign key to the root holds only when the
# workspace is set (MATCH SIMPLE); there is none to `runs`, whose rows the runtime purge deletes under a receipt.
feedback = Table('feedback',metadata,*scope_columns(),Column('feedback_id',Text,primary_key=True),
    Column('run_id',Text,nullable=False),Column('spec_hash',Text,nullable=False),
    Column('subject_id',Text,nullable=False),Column('giver_kind',Text,nullable=False),
    Column('rating',Text,nullable=False),Column('comment',Text),
    Column('state',Text,nullable=False,server_default='new'),Column('draft_id',Text),Column('case_ref',Text),
    Column('workspace_id',Text),Column('workspace_owner_subject_id',Text),
    Column('revision',Integer,nullable=False,server_default='0'),
    Column('created_at',DateTime(timezone=True),nullable=False,server_default=func.now()),
    Column('updated_at',DateTime(timezone=True),nullable=False,server_default=func.now()),
    # 0039 (05.58): the provenance and the one exchange of an item imported from a LIVE conversation; NULL for the rest.
    Column('origin',JSONB(none_as_null=True)),
    ForeignKeyConstraint(['client_id','tenant_id','workspace_id'],
        ['cap_quality.workspaces.client_id','cap_quality.workspaces.tenant_id','cap_quality.workspaces.workspace_id'],
        name='fk_feedback_workspace'),
    CheckConstraint("origin IS NULL OR jsonb_typeof(origin) = 'object'",name='ck_feedback_origin'),
    CheckConstraint("rating IN ('up', 'down', 'flag')",name='ck_feedback_rating'),
    CheckConstraint("giver_kind IN ('end_user', 'staff')",name='ck_feedback_giver'),
    CheckConstraint("state IN ('new', 'drafted', 'promoted', 'dropped')",name='ck_feedback_state'),
    CheckConstraint('comment IS NULL OR char_length(comment) <= 2000',name='ck_feedback_comment'),
    CheckConstraint('revision >= 0',name='ck_feedback_revision'),
    CheckConstraint('(workspace_id IS NULL) = (workspace_owner_subject_id IS NULL)',name='ck_feedback_origin_pair'),
    CheckConstraint("(state IN ('drafted', 'promoted')) = (draft_id IS NOT NULL)",name='ck_feedback_draft'),
    CheckConstraint("(state = 'promoted') = (case_ref IS NOT NULL)",name='ck_feedback_case'),
    UniqueConstraint('client_id','tenant_id','run_id','subject_id',name='uq_feedback_run_giver'))
Index('ix_feedback_review',feedback.c.client_id,feedback.c.tenant_id,feedback.c.state,feedback.c.created_at,
    postgresql_where=text("rating IN ('down', 'flag')"))
Index('ix_feedback_workspace',feedback.c.client_id,feedback.c.tenant_id,feedback.c.workspace_id,
    postgresql_where=text('workspace_id IS NOT NULL'))

feedback_settings = Table('feedback_settings',metadata,*scope_columns(),Column('scope_key',Text,primary_key=True),
    Column('enabled',Boolean,nullable=False),Column('updated_by',Text,nullable=False),
    Column('revision',Integer,nullable=False,server_default='0'),
    Column('updated_at',DateTime(timezone=True),nullable=False,server_default=func.now()),
    CheckConstraint("scope_key = 'deployment' OR scope_key ~ '^workspace:ws_[0-9a-f]{12}$'",name='ck_feedback_settings_scope'),
    CheckConstraint('revision >= 0',name='ck_feedback_settings_revision'))
