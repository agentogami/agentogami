"""0001 parts A and B, and artifacts. Part A (02.10): spec_snapshots, run_requests, runs, run_segments,
messages, message_tool_calls. Part B (02.11): budget_scopes, reservations, outbox_events, event_sequences,
policy_revisions. Artifacts (02.12): artifacts.

Revision ID: 0001
Revises:
Create Date: 2026-10-12

Work items 02.10, 02.11 and 02.12; state-events.md section 4, the single-writer map; design section 8.1, I10
and section 12.6; . Part B (the budget, outbox and policy tables) is in 0001 too: the map puts it
there, and 0001 stays editable until the first kernel release is tagged (state-events.md section 8).

Every row carries `client_id`, `tenant_id` and `created_at`. Every constraint is named, reference-style
.
The value lists are frozen here as literals, because a revision's history never changes and a
new value is a new revision; `tests/kernel/state/test_state_schema.py::test_check_lists_match_the_contract_enums`
reads them back from the migrated database and fails when `agentogami.contracts` has moved on without one.
Pattern from langgraph@49cce0c libs/checkpoint-postgres/langgraph/checkpoint/postgres/base.py:MIGRATIONS
(L40-43: frozen SQL, appended, "the position of the migration in the list is the version number").
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

# `RunStatus`, `TERMINAL_RUN_STATUSES` and `LimitReason` as of contracts 0.1.0 (design section 5 L465-475;
# adds `no_progress`). All nine statuses are allowed now, so spec 03 changes no CHECK.
RUN_STATUSES = (
    "admitted", "running", "waiting_approval", "interrupted", "needs_reconciliation",
    "completed", "failed", "cancelled", "limit_reached",
)
TERMINAL_RUN_STATUSES = ("completed", "failed", "cancelled", "limit_reached")
LIMIT_REASONS = (
    "budget", "model_requests", "tool_calls", "active_time", "deadline", "depth", "context", "denials",
    "no_progress",
)
# The stops runtime's frontier sets on a running run: a refused tool-call count and the
# no-progress stop. A subset of `LIMIT_REASONS`, frozen like it.
STOP_REASONS = ("tool_calls", "no_progress")
# Part B (02.11): `ReservationPurpose` and `ReservationStatus` as of contracts 0.1.0, frozen like the lists
# above (`tests/kernel/state/test_state_part_b.py::test_part_b_check_lists_match_the_contract_enums`
# reads them back from the migrated database).
RESERVATION_PURPOSES = ("main", "retry", "fallback", "output_retry", "tool", "lookup", "child")
RESERVATION_STATUSES = ("held", "settled")


def _sql_list(values: tuple[str, ...]) -> str:
    assert all(value.replace("_", "").isalpha() and value.islower() for value in values), values
    return ", ".join(f"'{value}'" for value in values)


def _tenancy() -> list[sa.Column]:
    return [sa.Column("client_id", sa.Text(), nullable=False), sa.Column("tenant_id", sa.Text(), nullable=False)]


def _created_at() -> sa.Column:
    return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()"))


def _nonnegative(table: str, *columns: str) -> list[sa.CheckConstraint]:
    """One named CHECK per column: money and counts are never below zero. A NULL passes a CHECK, so a
    nullable column (a limit, an `actual` not yet known) is held to it only when it has a value."""
    return [sa.CheckConstraint(f"{column} >= 0", name=f"ck_{table}_{column}_nonneg") for column in columns]


def upgrade() -> None:
    # compose writes it (02.90): a spec hash names one validated spec, its report and the core release.
    op.create_table(
        "spec_snapshots",
        *_tenancy(),
        sa.Column("spec_hash", sa.Text(), nullable=False),
        sa.Column("spec", JSONB(), nullable=False),
        sa.Column("report", JSONB(), nullable=False),
        sa.Column("core_release", sa.Text(), nullable=False),
        _created_at(),
        sa.PrimaryKeyConstraint("client_id", "spec_hash", name="pk_spec_snapshots"),
    )
    # runtime writes it (02.30): the spec's UNIQUE (client, tenant, subject, request key) is the key.
    op.create_table(
        "run_requests",
        *_tenancy(),
        sa.Column("subject_id", sa.Text(), nullable=False),
        sa.Column("request_key", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        _created_at(),
        sa.PrimaryKeyConstraint("client_id", "tenant_id", "subject_id", "request_key", name="pk_run_requests"),
    )
    # runtime writes it: design section 8.1's columns, plus state-events.md L49's.
    op.create_table(
        "runs",
        *_tenancy(),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("root_run_id", sa.Text(), nullable=False),
        sa.Column("parent_run_id", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("limit_reason", sa.Text(), nullable=True),
        sa.Column("stop_reason", sa.Text(), nullable=True),
        sa.Column("spec_hash", sa.Text(), nullable=False),
        sa.Column("core_release", sa.Text(), nullable=False),
        sa.Column("principal", JSONB(), nullable=False),
        sa.Column("scope", JSONB(), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("input", sa.Text(), nullable=False),
        sa.Column("result", JSONB(), nullable=True),
        sa.Column("active_time_s", sa.Double(), nullable=False),
        sa.Column("active_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("lease_owner", sa.Text(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("resume_requested", sa.Boolean(), nullable=False),
        sa.Column("policy_denials", sa.Integer(), nullable=False),
        _created_at(),
        sa.PrimaryKeyConstraint("run_id", name="pk_runs"),
        sa.CheckConstraint(f"status IN ({_sql_list(RUN_STATUSES)})", name="ck_runs_status"),
        sa.CheckConstraint(
            f"limit_reason IS NULL OR limit_reason IN ({_sql_list(LIMIT_REASONS)})", name="ck_runs_limit_reason"
        ),
        # The `Run` record's own rule (design section 5 L474): a reason exactly when `limit_reached`.
        sa.CheckConstraint(
            "(status = 'limit_reached') = (limit_reason IS NOT NULL)", name="ck_runs_limit_reason_status"
        ),
        # The stop the frontier set, written in the frontier's unit so
        # a resumed run keeps it; not tied to the status (an ended run keeps it as evidence). Pattern from
        # reference-app@bc909070 backend/app/models/agent_run.py:AgentRun (L58 `stop_reason`, L138-144
        # `ck_agent_runs_stop_reason`).
        sa.CheckConstraint(
            f"stop_reason IS NULL OR stop_reason IN ({_sql_list(STOP_REASONS)})", name="ck_runs_stop_reason"
        ),
    )
    # I10: at most one nonterminal run per session. NOT IN the terminal statuses, so a nonterminal
    # status added later is held too. Pattern
    # backend/alembic/versions/c4d8e2a70f13_add_conversation_sandboxes.py:upgrade (L111-118,
    # `uq_conversation_sandboxes_live`: a partial unique index, "the loser gets an IntegrityError").
    op.create_index(
        "uq_runs_nonterminal_session",
        "runs",
        ["client_id", "tenant_id", "session_id"],
        unique=True,
        postgresql_where=sa.text(f"status NOT IN ({_sql_list(TERMINAL_RUN_STATUSES)})"),
    )
    # runtime writes it: one segment per claim, so one per (run, generation).
    op.create_table(
        "run_segments",
        *_tenancy(),
        sa.Column("segment_id", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("sdk_run_id", sa.Text(), nullable=True),
        sa.Column("worker", sa.Text(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("end_reason", sa.Text(), nullable=True),
        _created_at(),
        sa.PrimaryKeyConstraint("segment_id", name="pk_run_segments"),
        sa.UniqueConstraint("run_id", "generation", name="uq_run_segments_run_generation"),
    )
    # runtime writes it: one SDK message per row, with the SDK version that wrote it. Insert-only.
    op.create_table(
        "messages",
        *_tenancy(),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("idx", sa.Integer(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("segment_id", sa.Text(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("sdk_version", sa.Text(), nullable=False),
        _created_at(),
        sa.PrimaryKeyConstraint("run_id", "idx", name="pk_messages"),
    )
    op.execute(
        "CREATE FUNCTION messages_insert_only() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN RAISE EXCEPTION USING MESSAGE = 'messages are insert-only: ' || TG_OP || ' refused'; END $$"
    )
    op.execute(
        "CREATE TRIGGER trg_messages_insert_only BEFORE UPDATE OR DELETE ON messages "
        "FOR EACH ROW EXECUTE FUNCTION messages_insert_only()"
    )
    # runtime writes it with each message: the tool-call index (design section 8.1 L782).
    op.create_table(
        "message_tool_calls",
        *_tenancy(),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("tool_call_id", sa.Text(), nullable=False),
        sa.Column("message_idx", sa.Integer(), nullable=False),
        sa.Column("tool_name", sa.Text(), nullable=False),
        _created_at(),
        sa.PrimaryKeyConstraint("run_id", "tool_call_id", name="pk_message_tool_calls"),
    )
    # --- part B (02.11): budget, outbox, policy ---
    # Work item 02.11; state-events.md section 4 (the map's rows for these five tables), design sections 5,
    # 8.1 and 9. Money is integer micro-units in `BIGINT` (design section 9.1), and a `Cost` is two columns:
    # its amount and the row's one `currency` (contracts.py `Cost`, `BudgetScope`, `Reservation`). Column
    # names are the contract records' field names. No foreign keys, as in part A: a parent row's implicit
    # lock would sit outside the lock order (`agentogami/kernel/state/lock_order.py`).
    #
    # budget writes it (02.60, 02.61): the allowance, the counters, `settled` and `held` of one scope in one
    # period (design section 9.1); the root-run row also keeps the last 20 call and result pairs of the
    # no-progress guard. A deployment or principal row holds money only: its limits are NULL.
    op.create_table(
        "budget_scopes",
        *_tenancy(),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("period", sa.Text(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("allowance", sa.BigInteger(), nullable=False),
        sa.Column("settled", sa.BigInteger(), nullable=False),
        sa.Column("held", sa.BigInteger(), nullable=False),
        sa.Column("max_model_requests", sa.Integer(), nullable=True),
        sa.Column("max_tool_calls", sa.Integer(), nullable=True),
        sa.Column("model_requests", sa.Integer(), nullable=False),
        sa.Column("tool_calls", sa.Integer(), nullable=False),
        sa.Column("recent_fingerprints", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        _created_at(),
        sa.PrimaryKeyConstraint("client_id", "kind", "key", "period", name="pk_budget_scopes"),
        *_nonnegative(
            "budget_scopes", "allowance", "settled", "held", "max_model_requests", "max_tool_calls",
            "model_requests", "tool_calls",
        ),
        # The last 20 pairs, a period-4 cycle to its 5th lap (the manager's cap for 02.62, edited in
        # place under ). CASE, because `jsonb_array_length` raises on a value that is not an array.
        sa.CheckConstraint(
            "CASE WHEN jsonb_typeof(recent_fingerprints) = 'array' "
            "THEN jsonb_array_length(recent_fingerprints) <= 20 ELSE false END",
            name="ck_budget_scopes_recent_fingerprints",
        ),
    )
    # budget writes it: one row per attempt, and the attempt record itself (design section 9.3; there is no
    # attempts table). `scopes` are the `budget_scopes` keys and periods it was admitted against, which
    # settlement updates exactly; `actual` stays NULL while the usage is unknown. The two row rules
    # are the `Reservation` record's: settled exactly when it has an `actual`, and a hold never above its bound.
    op.create_table(
        "reservations",
        *_tenancy(),
        sa.Column("attempt_id", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("root_run_id", sa.Text(), nullable=False),
        sa.Column("segment_id", sa.Text(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("bound", sa.BigInteger(), nullable=False),
        sa.Column("held", sa.BigInteger(), nullable=False),
        sa.Column("actual", sa.BigInteger(), nullable=True),
        sa.Column("scopes", JSONB(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        _created_at(),
        sa.PrimaryKeyConstraint("attempt_id", name="pk_reservations"),
        sa.CheckConstraint(f"purpose IN ({_sql_list(RESERVATION_PURPOSES)})", name="ck_reservations_purpose"),
        sa.CheckConstraint(f"status IN ({_sql_list(RESERVATION_STATUSES)})", name="ck_reservations_status"),
        *_nonnegative("reservations", "bound", "held", "actual"),
        sa.CheckConstraint("held <= bound", name="ck_reservations_held_within_bound"),
        sa.CheckConstraint("(status = 'settled') = (actual IS NOT NULL)", name="ck_reservations_settled_iff_actual"),
    )
    # events writes it (02.20), in the control transaction of the event: the design section 5 `Event` envelope
    # (`payload` redacted), then `tenant_id`, `exported_at` (the relay sets it, 02.23) and `created_at`.
    # UNIQUE (`run_id`, `seq`) is opencode's unique (aggregate, seq); `seq` starts at 1 (cursor 0 is the
    # start). The partial index serves the relay: the committed rows nobody has exported, per run in seq order.
    op.create_table(
        "outbox_events",
        *_tenancy(),
        sa.Column("event_id", sa.Text(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("segment_id", sa.Text(), nullable=True),
        sa.Column("root_run_id", sa.Text(), nullable=False),
        sa.Column("parent_run_id", sa.Text(), nullable=True),
        sa.Column("op_id", sa.Text(), nullable=True),
        sa.Column("attempt_id", sa.Text(), nullable=True),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("exported_at", sa.DateTime(timezone=True), nullable=True),
        _created_at(),
        sa.PrimaryKeyConstraint("event_id", name="pk_outbox_events"),
        sa.UniqueConstraint("run_id", "seq", name="uq_outbox_events_run_seq"),
        sa.CheckConstraint("seq >= 1", name="ck_outbox_events_seq_positive"),
    )
    op.create_index(
        "ix_outbox_events_unexported", "outbox_events", ["run_id", "seq"], postgresql_where=sa.text("exported_at IS NULL")
    )
    # events writes it: the per-run counter. The flush runs `UPDATE ... SET last_seq = last_seq + n ...
    # RETURNING`, and the row lock it takes is the last in the lock order (`lock_order.py`).
    op.create_table(
        "event_sequences",
        *_tenancy(),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("last_seq", sa.Integer(), nullable=False),
        _created_at(),
        sa.PrimaryKeyConstraint("run_id", name="pk_event_sequences"),
        sa.CheckConstraint("last_seq >= 0", name="ck_event_sequences_last_seq"),
    )
    # policy writes it (02.81), append-only (the single-writer check is 02.13's; no trigger): one row per
    # distinct content hash per client (dispatch-policy.md L57). `content` holds spec 03's emergency stop and
    # read-only mode (03.09) without a schema change (spec 03 L61).
    op.create_table(
        "policy_revisions",
        *_tenancy(),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("content", JSONB(), nullable=False),
        sa.Column("author", sa.Text(), nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        _created_at(),
        sa.PrimaryKeyConstraint("client_id", "revision", name="pk_policy_revisions"),
        sa.UniqueConstraint("client_id", "content_hash", name="uq_policy_revisions_client_content_hash"),
    )

    # --- artifacts (02.12) ---
    # dispatch writes it (02.75): one row per stored artifact (design section 8.1 L787; state-events.md
    # L58). The bytes live in the ArtifactStore under `name`, a new random name, and are stored before
    # the row commits with their sha256 and size (as amended by ). `name` is unique, so a
    # stored file has at most one row; `run_id` and `tool_call_id` are unset for an upload.
    op.create_table(
        "artifacts",
        *_tenancy(),
        sa.Column("artifact_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("media_type", sa.Text(), nullable=False),
        sa.Column("data_class", sa.Text(), nullable=False),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=True),
        sa.Column("tool_call_id", sa.Text(), nullable=True),
        _created_at(),
        sa.PrimaryKeyConstraint("artifact_id", name="pk_artifacts"),
        sa.UniqueConstraint("name", name="uq_artifacts_name"),
        sa.CheckConstraint("size >= 0", name="ck_artifacts_size"),
    )
