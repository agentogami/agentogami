"""0002: durable actions. operations, approvals, session_grants, and runs.mode (03.01).

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-13

Work item 03.01; spec 03 section 4.1 (the table of changes) and section 8 ("Migration 0002 is additive and
forward-only"); state-events.md section 4, the single-writer map (L59); (session grants).

Forward-only: expand before the new code deploys, contract only once no older release runs
(design section 12.6). It is additive: three new tables and one column with a default, so every row a
stage-2 release wrote stays valid and every stage-2 run is a `work` run (state-events.md L146). There is
no downgrade; rollback follows the expand/contract rule (spec 03 section 8).

Every row carries `client_id`, `tenant_id` and `created_at`, and every constraint is named, as in 0001.
The value lists are frozen here as literals (a new value is a new revision);
`tests/kernel/state/test_state_migration_0002.py::test_migration_0002_check_lists_match_the_contract_enums`
reads them back and fails when `agentogami.contracts` has moved on without one.

One foreign key, where 0001 has none: spec 03 section 4.1 makes `approvals.op_id` a unique foreign key to
`operations`. Inserting an approval takes FOR KEY SHARE on its operation, which no update of an operation's
other columns waits for (FOR NO KEY UPDATE), and both rows are written in one transaction (the ask path,
03.03), so the lock order (`lock_order.py`) is unchanged.

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

# `OperationStatus`, `EffectClass`, `OperationResolution`, `ApprovalStatus` and `GrantEndReason` as of
# contracts 0.10.0, and the two modes of (`Run.mode`).
OPERATION_STATUSES = ("awaiting_approval", "admitted", "succeeded", "failed", "unknown", "resolved", "rejected")
# The live statuses: an operation that may still act on its resource (spec 03 section 4.1, the partial
# unique index), so a second write to the same key waits or is refused (design section 8.3).
LIVE_OPERATION_STATUSES = ("admitted", "unknown")
# Before admission an operation has no idempotency key, generation or admission time (contracts
# `Operation`, rule (3); design section 7.3 L648-661).
BEFORE_ADMISSION = ("awaiting_approval", "rejected")
EFFECTS = ("read", "write_idempotent", "write_reconcilable", "write_unsafe", "execute", "unknown")
# The writes, which declare a resource key (design section 7.3 L636; contracts `_KEYED_EFFECTS`).
KEYED_EFFECTS = ("write_idempotent", "write_reconcilable", "write_unsafe", "execute")
RESOLUTIONS = ("applied", "not_applied", "compensated")
APPROVAL_STATUSES = ("pending", "approved", "denied", "expired", "superseded", "consumed")
GRANT_END_REASONS = ("session_ended", "policy_revision", "tool_version", "authority_lost")
MODES = ("chat", "work")


def _sql_list(values: tuple[str, ...]) -> str:
    assert all(value.replace("_", "").isalpha() and value.islower() for value in values), values
    return ", ".join(f"'{value}'" for value in values)


def _tenancy() -> list[sa.Column]:
    return [sa.Column("client_id", sa.Text(), nullable=False), sa.Column("tenant_id", sa.Text(), nullable=False)]


def _created_at() -> sa.Column:
    return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()"))


def _when(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


def upgrade() -> None:
    # dispatch writes it: a write, or a read that needed approval (design section 8.1 L786, section 5
    # L453-458). The columns are the contract `Operation`'s fields, so a row reads back as one.
    op.create_table(
        "operations",
        *_tenancy(),
        sa.Column("op_id", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("tool_call_id", sa.Text(), nullable=False),
        sa.Column("tool", sa.Text(), nullable=False),
        sa.Column("tool_version", sa.Text(), nullable=False),
        sa.Column("effect", sa.Text(), nullable=False),
        sa.Column("args", JSONB(), nullable=False),
        sa.Column("resource_key", sa.Text(), nullable=True),
        sa.Column("preconditions", JSONB(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("approval_id", sa.Text(), nullable=True),
        sa.Column("grant_id", sa.Text(), nullable=True),
        sa.Column("generation", sa.Integer(), nullable=True),
        sa.Column("receipt", JSONB(), nullable=True),
        sa.Column("result_ref", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("resolution", sa.Text(), nullable=True),
        sa.Column("evidence", JSONB(), nullable=True),
        sa.Column("resolved_by", sa.Text(), nullable=True),
        _when("admitted_at"),
        _when("completed_at"),
        _when("resolved_at"),
        _created_at(),
        sa.PrimaryKeyConstraint("op_id", name="pk_operations"),
        # The call key (`PreparedAction.call_key`): one operation per tool call of a run.
        sa.UniqueConstraint("run_id", "tool_call_id", name="uq_operations_run_tool_call"),
        sa.CheckConstraint(f"status IN ({_sql_list(OPERATION_STATUSES)})", name="ck_operations_status"),
        sa.CheckConstraint(f"effect IN ({_sql_list(EFFECTS)})", name="ck_operations_effect"),
        # "CHECK that a write's key is not empty" (spec 03 section 4.1): a write has a key with a character
        # that is not white space (contracts `_Name`, r"\S"); a read or an `unknown` call may have none.
        # CASE, because a CHECK passes when its expression is NULL.
        sa.CheckConstraint(
            f"CASE WHEN resource_key IS NULL THEN effect NOT IN ({_sql_list(KEYED_EFFECTS)}) "
            "ELSE resource_key ~ '\\S' END",
            name="ck_operations_write_key",
        ),
        # The `Operation` record's rules (2) and (3), which spec 01 says this DDL repeats: an approval or a
        # session grant, never both; from `admitted` on, the idempotency key, generation and
        # admission time.
        sa.CheckConstraint("approval_id IS NULL OR grant_id IS NULL", name="ck_operations_one_authorization"),
        sa.CheckConstraint(
            f"status IN ({_sql_list(BEFORE_ADMISSION)}) "
            "OR (idempotency_key IS NOT NULL AND generation IS NOT NULL AND admitted_at IS NOT NULL)",
            name="ck_operations_admission",
        ),
        sa.CheckConstraint(
            f"resolution IS NULL OR resolution IN ({_sql_list(RESOLUTIONS)})", name="ck_operations_resolution"
        ),
    )
    # One live write per resource key in a tenant (spec 03 section 4.1; design section 8.3). Pattern from
    # reference-app@bc909070 backend/alembic/versions/f1a2b3c4d5e6_add_mcp_pending_approvals.py:upgrade (L61-67).
    op.create_index(
        "uq_operations_live_resource_key",
        "operations",
        ["client_id", "tenant_id", "resource_key"],
        unique=True,
        postgresql_where=sa.text(f"status IN ({_sql_list(LIVE_OPERATION_STATUSES)})"),
    )
    # The fence's read: a run's operations by status (spec 03 section 4.1; design section 7.3 check 1).
    op.create_index("ix_operations_run_status", "operations", ["run_id", "status"])
    # The operator queue: a tenant's `unknown` operations, oldest first (spec 03 03.15).
    op.create_index(
        "ix_operations_unknown",
        "operations",
        ["client_id", "tenant_id", "created_at"],
        postgresql_where=sa.text("status = 'unknown'"),
    )

    # policy writes it: an approval request and its decision, bound to one operation (design section 5
    # L446-451, section 7.4). `revision` is the optimistic concurrency token a decision names.
    op.create_table(
        "approvals",
        *_tenancy(),
        sa.Column("approval_id", sa.Text(), nullable=False),
        sa.Column("op_id", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("tool", sa.Text(), nullable=False),
        sa.Column("tool_version", sa.Text(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("requested_by", sa.Text(), nullable=False),
        sa.Column("reviewers", JSONB(), nullable=False),
        sa.Column("decided_by", sa.Text(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("status_reason", sa.Text(), nullable=True),
        _when("decided_at"),
        _when("consumed_at"),
        _created_at(),
        sa.PrimaryKeyConstraint("approval_id", name="pk_approvals"),
        sa.UniqueConstraint("op_id", name="uq_approvals_op_id"),
        sa.ForeignKeyConstraint(["op_id"], ["operations.op_id"], name="fk_approvals_op_id_operations"),
        sa.CheckConstraint(f"status IN ({_sql_list(APPROVAL_STATUSES)})", name="ck_approvals_status"),
    )
    # The pending approvals: by expiry for the reviewers' list and the expiry sweep (03.04, 03.08), and by
    # run for `supersede_pending` (03.08, 03.13).
    op.create_index(
        "ix_approvals_pending_expires",
        "approvals",
        ["client_id", "tenant_id", "expires_at"],
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index("ix_approvals_pending_run", "approvals", ["run_id"], postgresql_where=sa.text("status = 'pending'"))

    # policy writes it: one classified write tool allowed for the rest of a session. Live while
    # `ended_at` is NULL; it ends with its time and its reason, and is never deleted.
    op.create_table(
        "session_grants",
        *_tenancy(),
        sa.Column("grant_id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("tool", sa.Text(), nullable=False),
        sa.Column("tool_version", sa.Text(), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("granted_by", sa.Text(), nullable=False),
        sa.Column("approval_id", sa.Text(), nullable=False),
        _created_at(),
        _when("ended_at"),
        sa.Column("end_reason", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("grant_id", name="pk_session_grants"),
        sa.CheckConstraint(
            f"end_reason IS NULL OR end_reason IN ({_sql_list(GRANT_END_REASONS)})", name="ck_session_grants_end_reason"
        ),
        sa.CheckConstraint("(ended_at IS NULL) = (end_reason IS NULL)", name="ck_session_grants_ended"),
    )
    # One live grant per session and tool (spec 03 section 4.1), as above.
    op.create_index(
        "uq_session_grants_live",
        "session_grants",
        ["client_id", "tenant_id", "session_id", "tool"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL"),
    )

    # runtime writes it, once, at `start` (03.23). A constant default, so the column is added
    # without rewriting the table, and every existing run is `work`.
    op.add_column("runs", sa.Column("mode", sa.Text(), nullable=False, server_default=sa.text("'work'")))
    op.create_check_constraint("ck_runs_mode", "runs", f"mode IN ({_sql_list(MODES)})")
