"""Issue #111 / (spec copy-agent §2, §4, §6): the read side of a copied agent. Read-only: `hosts/agent_copy.py` is the one writer.

A copied agent's knowledge jobs and carried test run have no run or operation of their own (no model ran). The row in `agent_copies`
is the proof, and these are the only reads of it: they compare exact ids and never a string prefix, so a marker in text or a run id
that merely looks like a copy's grants nothing. Anything in `hosts` may import this module; the writer may not be imported elsewhere.
"""
from __future__ import annotations

import os

from sqlalchemy import Boolean, Column, DateTime, Integer, MetaData, Table, Text, func, select
from sqlalchemy.dialects.postgresql import JSONB

SWITCH = 'AGENTOGAMI_AGENT_COPY'


def copy_enabled(environ=os.environ) -> bool:
    """The copy routes exist only when the operator set the switch to exactly `1`."""
    return environ.get(SWITCH) == '1'


# Host table (migration 0053), not in the kernel's metadata; `PRIVATE_TABLE_WRITERS` names `hosts/agent_copy.py`, its one writer.
_metadata = MetaData()
agent_copies = Table('agent_copies', _metadata,
    Column('client_id', Text, primary_key=True), Column('copy_id', Text, primary_key=True),
    Column('tenant_id', Text, nullable=False), Column('state', Text, nullable=False),
    Column('attempt', Integer, nullable=False), Column('lease_owner', Text), Column('lease_until', DateTime(timezone=True)),
    Column('request_key_sha256', Text, nullable=False), Column('actor_subject_id', Text, nullable=False),
    Column('actor_role', Text, nullable=False),
    Column('source_tenant_id', Text, nullable=False), Column('source_subject_id', Text, nullable=False),
    Column('source_workspace_id', Text, nullable=False), Column('source_spec_hash', Text, nullable=False),
    Column('source_sources_digest', Text, nullable=False),
    Column('target_tenant_id', Text, nullable=False), Column('target_subject_id', Text, nullable=False),
    Column('target_workspace_id', Text, nullable=False), Column('target_spec_hash', Text),
    Column('travel_digest', Text, nullable=False), Column('job_run_id', Text, nullable=False),
    Column('quality_op_id', Text, nullable=False), Column('report_sha256', Text, nullable=False),
    Column('counts', JSONB, nullable=False), Column('refusal_code', Text), Column('published_at', DateTime(timezone=True)),
    Column('sender_consent_version', Text, nullable=False), Column('sender_consent_sha256', Text, nullable=False),
    Column('sender_consented_at', DateTime(timezone=True), nullable=False), Column('recipient_consent_version', Text),
    Column('recipient_consent_sha256', Text), Column('recipient_consented_at', DateTime(timezone=True)),
    Column('erase_reason', Text), Column('erased_at', DateTime(timezone=True)), Column('erased_by_subject_id', Text),
    Column('created_at', DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column('updated_at', DateTime(timezone=True), nullable=False, server_default=func.now()))

# Host table (migration 0054), written only by `hosts/agent_copy.py` (`PRIVATE_TABLE_WRITERS`). The recipient is a hash of an email, never the email.
agent_copy_offers = Table('agent_copy_offers', _metadata,
    Column('client_id', Text, primary_key=True), Column('offer_id', Text, primary_key=True),
    Column('tenant_id', Text, nullable=False), Column('state', Text, nullable=False),
    Column('request_key_sha256', Text, nullable=False), Column('source_tenant_id', Text, nullable=False),
    Column('source_subject_id', Text, nullable=False), Column('source_workspace_id', Text, nullable=False),
    Column('source_spec_hash', Text, nullable=False), Column('source_sources_digest', Text, nullable=False),
    Column('travel_digest', Text, nullable=False), Column('with_results', Boolean, nullable=False),
    Column('recipient_email_sha256', Text), Column('recipient_hint', Text),
    Column('agent_name', Text), Column('document_names', JSONB), Column('language', Text, nullable=False),
    Column('sender_consent_version', Text, nullable=False), Column('sender_consent_sha256', Text, nullable=False),
    Column('sender_consented_at', DateTime(timezone=True), nullable=False), Column('expires_at', DateTime(timezone=True), nullable=False),
    Column('recipient_tenant_id', Text), Column('recipient_subject_id', Text), Column('recipient_consent_version', Text),
    Column('recipient_consent_sha256', Text), Column('recipient_consented_at', DateTime(timezone=True)),
    Column('copy_id', Text), Column('refusal_code', Text),
    Column('created_at', DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column('updated_at', DateTime(timezone=True), nullable=False, server_default=func.now()))

# States in which the copy's target rows exist and belong to it.
_LANDED = ('committed', 'published')


def _exact_target(client_id, tenant_id, subject_id, workspace_id, states=_LANDED):
    return (agent_copies.c.client_id == client_id, agent_copies.c.target_tenant_id == tenant_id,
            agent_copies.c.target_subject_id == subject_id, agent_copies.c.target_workspace_id == workspace_id,
            agent_copies.c.state.in_(states))


async def copy_of_target(session, client_id, tenant_id, subject_id, workspace_id, *, states=_LANDED):
    """The `agent_copies` row of exactly this target workspace and owner, or None. There is never more than one (uq_agent_copies_target)."""
    return (await session.execute(select(agent_copies).where(
        *_exact_target(client_id, tenant_id, subject_id, workspace_id, states)))).mappings().first()


async def knowledge_origins(session, client_id, tenant_id, subject_id, workspace_id, run_ids=()):
    """`run_ids` plus the `job_run_id` of a copy of this exact target and owner (committed or published). Every reader that decides
    which knowledge a workspace owns by its runs asks here, so a copy's jobs, whose run_id names no run, are found by the same rule;
    without this the export finds nothing and a copy goes live empty."""
    copy = await copy_of_target(session, client_id, tenant_id, subject_id, workspace_id, states=(*_LANDED, 'failed'))
    # A `failed` row's jobs are the copy's only while the operator is erasing it (§4: a lost staging's landed rows are reachable for erasure and for nothing else).
    if copy is not None and copy['state'] == 'failed' and copy['erase_reason'] is None:
        copy = None
    return tuple(dict.fromkeys((*run_ids, *(() if copy is None else (copy['job_run_id'],)))))


async def is_copy_job(session, client_id, tenant_id, subject_id, workspace_id, job_run_id):
    """Whether `job_run_id` is the `job_run_id` of a copy of this exact target and owner; never a string test."""
    copy = await copy_of_target(session, client_id, tenant_id, subject_id, workspace_id)
    return copy is not None and copy['job_run_id'] == job_run_id


async def carried_report(session, client_id, tenant_id, subject_id, workspace_id):
    """The `report_sha256` of the published copy of this exact target and owner, or None: what a carried report must equal to count."""
    copy = await copy_of_target(session, client_id, tenant_id, subject_id, workspace_id, states=('published',))
    return None if copy is None else copy['report_sha256']


async def testable_copy(session, client_id, tenant_id, subject_id, workspace_id):
    """The published copy of this exact target and owner that carried no report (`report_sha256` empty): the only
    case in which the recipient's `copy-self-test` click means anything. A copy with a carried report takes the carried-report click instead."""
    copy = await copy_of_target(session, client_id, tenant_id, subject_id, workspace_id, states=('published',))
    return None if copy is None or copy['report_sha256'] != '' else copy


async def is_copy_claim(session, scope, claim):
    """Whether an evaluation claim is authorized by a copy's `copy-self-test` click rather than a build card: `claim.approval_id` is that copy's `quality_op_id`, on the row of this
    exact workspace and owner. Keyed to the row, never to a string or a prefix, so a marker elsewhere grants nothing (spec section 6)."""
    copy = await testable_copy(session, scope.client_id, scope.tenant_id, scope.subject_id, scope.workspace_id)
    return copy is not None and copy['quality_op_id'] == claim.approval_id


async def copied_workspaces(session, client_id, tenant_id, subject_id):
    """The workspace ids this person holds that were copied (published): the "Copied" label's one source."""
    rows = (await session.execute(select(agent_copies.c.target_workspace_id).where(
        agent_copies.c.client_id == client_id, agent_copies.c.target_tenant_id == tenant_id,
        agent_copies.c.target_subject_id == subject_id, agent_copies.c.state == 'published'))).scalars().all()
    return set(rows)


# The columns the admin Copies page shows: ids and hashes only, never document text or an email. Kept after either workspace is erased.
PAGE_COLUMNS = ('copy_id', 'state', 'attempt', 'actor_subject_id', 'actor_role', 'source_tenant_id', 'source_subject_id',
                'source_workspace_id', 'source_spec_hash', 'source_sources_digest', 'target_tenant_id', 'target_subject_id',
                'target_workspace_id', 'target_spec_hash', 'travel_digest', 'report_sha256', 'counts', 'refusal_code',
                'published_at', 'sender_consent_version', 'recipient_consent_version', 'erase_reason', 'erased_at', 'created_at', 'updated_at')


async def list_copies(session, client_id, *, limit=100):
    """The newest copies of this deployment, for the operator's Copies page (a client-wide read, like `developer_keys`)."""
    rows = (await session.execute(select(*(agent_copies.c[name] for name in PAGE_COLUMNS)).where(
        agent_copies.c.client_id == client_id).order_by(agent_copies.c.created_at.desc(), agent_copies.c.copy_id).limit(limit)
    )).mappings().all()
    return [dict(row) for row in rows]
