"""The tables of migrations 0001-0005 as SQLAlchemy Core metadata (02.10-02.12, 03.01, 04.70, 04.39;
state-events.md section 4; spec 03 section 4.1; brain-growth 4.5; design section 8.1).

The repositories query these, and each table's writer (runtime, compose) writes them. The revisions
own the schema: this metadata is never used to create or alter a table, and
`tests/kernel/state/test_state_schema.py::test_the_schema_tables_match_the_migrated_database` keeps the
two in step, column by column. Column names are the contract records' field names (`Run`,
`RunSegment`, `MessageRow`, `SpecSnapshot`), so a row reads back as its record.

Every row carries `client_id`, `tenant_id` and `created_at` (state-events.md L43; design section 8.1
L796). There are no foreign keys in 0001: the spec's table names none, and an implicit lock on a parent
row would sit outside the lock order (runs, then budget scopes, then the event sequence). Migration 0002
(03.01) has one, `approvals.op_id`, because spec 03 section 4.1 names it; the revision says why it keeps
the lock order. Like the unique and CHECK constraints, it lives in the revision only.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Double,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    Text,
    UniqueConstraint,
    and_,
    func,
    literal_column,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData()

# The constraint names the unit of work maps to a `Conflict` (state-events.md L39): the request key
# seen again is `request_key_reused`, a second nonterminal run on a session is `session_busy`.
REQUEST_KEY_CONSTRAINT = "pk_run_requests"
SESSION_CONSTRAINT = "uq_runs_nonterminal_session"


# The reserved `tenant_id` of a client-wide row (state-events.md section 4 "Rules", "Client-wide rows";
# within ): a row that belongs to the whole client and to no one tenant, such as the deployment row
# of `budget_scopes`, `spec_snapshots` or `policy_revisions`, carries it. Its writer and readers filter
# it by `client_id` and its key only, never by the caller's tenant; a tenant's own rows keep their
# tenant, and no principal's tenant may be `*` (the authenticator refuses it, 02.42/02.83).
CLIENT_WIDE_TENANT = "*"


def _tenancy() -> list[Column]:
    return [Column("client_id", Text, nullable=False), Column("tenant_id", Text, nullable=False)]


def _created_at() -> Column:
    return Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now())


def _when(name: str, *, nullable: bool = False) -> Column:
    return Column(name, DateTime(timezone=True), nullable=nullable)


spec_snapshots = Table(
    "spec_snapshots",
    metadata,
    *_tenancy(),
    Column("spec_hash", Text, nullable=False),
    Column("spec", JSONB, nullable=False),
    Column("report", JSONB, nullable=False),
    Column("core_release", Text, nullable=False),
    _created_at(),
    PrimaryKeyConstraint("client_id", "spec_hash", name="pk_spec_snapshots"),
)

run_requests = Table(
    "run_requests",
    metadata,
    *_tenancy(),
    Column("subject_id", Text, nullable=False),
    Column("request_key", Text, nullable=False),
    Column("fingerprint", Text, nullable=False),
    Column("run_id", Text, nullable=False),
    _created_at(),
    PrimaryKeyConstraint("client_id", "tenant_id", "subject_id", "request_key", name=REQUEST_KEY_CONSTRAINT),
)
# Since migration 0030 `request_key` holds `request_keys.request_key_digest` of the caller's key,
# never the key: every comparison and INSERT on it goes through that helper.

# Migration 0030: runtime's erased-run receipts. Created empty; only the irreversible retirement
# transaction will write one, from a verified frozen closure. Identity and verified digests only.
erased_runs = Table(
    "erased_runs", metadata, *_tenancy(),
    *(Column(name, Text, nullable=False) for name in (
        "run_id", "workspace_id", "workspace_owner_subject_id", "root_run_id")),
    Column("parent_run_id", Text, nullable=True),
    *(Column(name, Text, nullable=False) for name in (
        "principal_kind", "principal_subject_digest", "session_digest", "status", "mode")),
    Column("generation", Integer, nullable=False),
    *(Column(name, Text, nullable=False) for name in ("spec_hash", "request_fingerprint", "provenance_digest")),
    _when("run_created_at"),
    _created_at(),
    PrimaryKeyConstraint("client_id", "tenant_id", "run_id", name="pk_erased_runs"),
)
# Migration 0035 (S9): the two lookups every erasure reader makes, by workspace and by conversation digest.
Index("ix_erased_runs_session", erased_runs.c.client_id, erased_runs.c.tenant_id, erased_runs.c.session_digest)
Index("ix_erased_runs_workspace", erased_runs.c.client_id, erased_runs.c.tenant_id, erased_runs.c.workspace_id)

workspace_lifecycle = Table(
    "workspace_lifecycle", metadata, *_tenancy(),
    Column("workspace_id", Text, nullable=False),
    Column("owner_subject_id", Text, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("state", Text, nullable=False),
    Column("contract_version", Integer, nullable=False),
    Column("retirement_id", Text, nullable=True),
    Column("manifest_digest", Text, nullable=True),
    Column("manifest", JSONB(none_as_null=True), nullable=True),
    Column("custodian_receipts", JSONB, nullable=False),
    _when("retiring_at", nullable=True),
    _when("erased_at", nullable=True),
    _created_at(),
    PrimaryKeyConstraint("client_id", "tenant_id", "workspace_id", name="pk_workspace_lifecycle"),
)

runs = Table(
    "runs",
    metadata,
    *_tenancy(),
    Column("run_id", Text, nullable=False),
    Column("session_id", Text, nullable=False),
    Column("root_run_id", Text, nullable=False),
    Column("parent_run_id", Text, nullable=True),
    Column("status", Text, nullable=False),
    Column("limit_reason", Text, nullable=True),
    Column("stop_reason", Text, nullable=True),
    Column("spec_hash", Text, nullable=False),
    Column("core_release", Text, nullable=False),
    Column("principal", JSONB, nullable=False),
    Column("scope", JSONB, nullable=False),
    _when("deadline"),
    Column("policy_revision", Integer, nullable=False),
    Column("input", Text, nullable=False),
    Column("result", JSONB(none_as_null=True), nullable=True),
    Column("active_time_s", Double, nullable=False),
    _when("active_since", nullable=True),
    Column("cancel_requested", Boolean, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("lease_owner", Text, nullable=True),
    _when("lease_expires_at", nullable=True),
    Column("revision", Integer, nullable=False),
    Column("resume_requested", Boolean, nullable=False),
    Column("policy_denials", Integer, nullable=False),
    _created_at(),
    # Migration 0002 (03.01): `work` or `chat`, `work` by default; runtime writes it once, at `start` (03.23).
    Column("mode", Text, nullable=False, server_default=text("'work'")),
    Column("contracts_version", Text, nullable=True),
    # D272: immutable private origin; both NULL means unproved legacy/unbound.
    # Canonical migration 0027 follows the reviewed 0025 -> 0026 chain.
    Column("workspace_id", Text, nullable=True),
    Column("workspace_owner_subject_id", Text, nullable=True),
    PrimaryKeyConstraint("run_id", name="pk_runs"),
)

# migration 0068: the operator's Overview page reads a whole client's runs, calls and day rows by time (`hosts/admin_overview.py`).
Index("ix_runs_client_created", runs.c.client_id, runs.c.created_at)
# migration 0073: the runs of one conversation, and the children of a run or of a tree. Few runs have a parent, so those two stay almost
# empty and a root run's write does not touch them; a query must say `parent_run_id IS NOT NULL` (or name the parent) to be answered by them.
Index("ix_runs_session", runs.c.client_id, runs.c.tenant_id, runs.c.session_id)
Index("ix_runs_child_root", runs.c.client_id, runs.c.tenant_id, runs.c.root_run_id, postgresql_where=runs.c.parent_run_id.is_not(None))
Index("ix_runs_child_parent", runs.c.client_id, runs.c.tenant_id, runs.c.parent_run_id, postgresql_where=runs.c.parent_run_id.is_not(None))

run_segments = Table(
    "run_segments",
    metadata,
    *_tenancy(),
    Column("segment_id", Text, nullable=False),
    Column("run_id", Text, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("sdk_run_id", Text, nullable=True),
    Column("worker", Text, nullable=False),
    _when("started_at"),
    _when("ended_at", nullable=True),
    Column("end_reason", Text, nullable=True),
    _created_at(),
    PrimaryKeyConstraint("segment_id", name="pk_run_segments"),
)

messages = Table(
    "messages",
    metadata,
    *_tenancy(),
    Column("run_id", Text, nullable=False),
    Column("idx", Integer, nullable=False),
    Column("session_id", Text, nullable=False),
    Column("segment_id", Text, nullable=False),
    Column("payload", JSONB, nullable=False),
    Column("sdk_version", Text, nullable=False),
    _created_at(),
    PrimaryKeyConstraint("run_id", "idx", name="pk_messages"),
)

message_tool_calls = Table(
    "message_tool_calls",
    metadata,
    *_tenancy(),
    Column("run_id", Text, nullable=False),
    Column("tool_call_id", Text, nullable=False),
    Column("message_idx", Integer, nullable=False),
    Column("tool_name", Text, nullable=False),
    _created_at(),
    PrimaryKeyConstraint("run_id", "tool_call_id", name="pk_message_tool_calls"),
)

# Context's projection ledger (04.70; brain-growth 4.5; design 8.1). Originals never change.
history_projections = Table(
    "history_projections", metadata, *_tenancy(),
    Column("subject_id", Text, nullable=False),
    Column("projection_id", Text, nullable=False),
    Column("session_id", Text, nullable=False),
    Column("run_id", Text, nullable=False),
    Column("segment_id", Text, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("source_ranges", JSONB, nullable=False),
    Column("source_hash", Text, nullable=False),
    Column("summarizer_attempt_id", Text, nullable=False),
    Column("summary", Text, nullable=False),
    Column("stated", JSONB, nullable=True),   # What the projected request stated again, sent on every reuse
    _created_at(),
    PrimaryKeyConstraint("projection_id", name="pk_history_projections"),
)

# --- part B (02.11): budget, outbox, policy ---
# Revision 0001's second half (state-events.md section 4; design sections 5, 8.1 and 9). Column names are
# the contract records' field names (`BudgetScope`, `Reservation`, `Event`, `PolicyRevision`), so a row
# reads back as its record; a `Cost` is two columns, its amount in micro-units (`BIGINT`) and the row's
# one `currency`. The writers are budget (02.60), events (02.20) and policy (02.81); no repository reads
# these yet. Every constraint is in the revision, and `tests/kernel/state/test_state_part_b.py` proves it.

budget_scopes = Table(
    "budget_scopes",
    metadata,
    *_tenancy(),
    Column("kind", Text, nullable=False),
    Column("key", Text, nullable=False),
    Column("period", Text, nullable=False),
    Column("currency", Text, nullable=False),
    Column("allowance", BigInteger, nullable=False),
    Column("settled", BigInteger, nullable=False),
    Column("held", BigInteger, nullable=False),
    Column("max_model_requests", Integer, nullable=True),
    Column("max_tool_calls", Integer, nullable=True),
    Column("model_requests", Integer, nullable=False),
    Column("tool_calls", Integer, nullable=False),
    Column("recent_fingerprints", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    _created_at(),
    PrimaryKeyConstraint("client_id", "kind", "key", "period", name="pk_budget_scopes"),
)

# migration 0068 (the Overview page): today's day rows of the people, without reading the table's run rows.
Index("ix_budget_scopes_kind_period", budget_scopes.c.client_id, budget_scopes.c.kind, budget_scopes.c.period)

# migration 0043: the caps the operator sets in the admin panel, one client-wide row (tenant `*`) per client; NULL is a
# scope the files turn off. Its writer is budget (`kernel/budget/caps.py`); the brake reads it by its primary key.
budget_caps = Table(
    "budget_caps",
    metadata,
    *_tenancy(),
    Column("currency", Text, nullable=False),
    Column("platform_day", BigInteger, nullable=True),
    Column("trial_day", BigInteger, nullable=True),
    Column("paid_day", BigInteger, nullable=True),
    Column("paid_accounts", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    # migration 0047: the accounts with an active paid subscription (the paid day cap beside `paid_accounts`); written only by
    # `kernel/budget/caps.py:set_subscribed`, never by a save.
    Column("subscribed_accounts", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    # migration 0048: the brain's per-run spend limit (micro-units of `currency`) and the background-task limit; NULL is the
    # file's value. Written only by `kernel/budget/caps.py:save_caps`, never by `set_subscribed`.
    Column("per_run", BigInteger, nullable=True),
    Column("task_runs_max", Integer, nullable=True),
    Column("revision", Integer, nullable=False),
    Column("updated_by", Text, nullable=False),
    _when("updated_at"),
    _created_at(),
    PrimaryKeyConstraint("client_id", name="pk_budget_caps"),
)

# migration 0044: the people the admin invited from the panel to sign in with Google, one client-wide row (tenant `*`) per
# person. `email` is ASCII lowercase; `account` is the deterministic id made from it (`hosts/identity_registry.py`
# `invite_account`), never the email. Nothing secret. Its writer is policy (`kernel/policy/google_invites.py`), which the admin
# routes call; the host's registry reads the rows once at start and is updated in-process after each committed write.
google_invites = Table(
    "google_invites",
    metadata,
    *_tenancy(),
    Column("email", Text, nullable=False),
    Column("account", Text, nullable=False),
    Column("admin", Boolean, nullable=False, server_default=text("false")),
    Column("invited_by", Text, nullable=False),
    _when("invited_at"),
    # migration 0047: the admin removed this person. The row is kept so open sign-up does not make them again; the admin
    # re-adding them clears it. A live person has NULL.
    Column("removed_at", DateTime(timezone=True), nullable=True),
    _created_at(),
    PrimaryKeyConstraint("client_id", "email", name="pk_google_invites"),
    UniqueConstraint("client_id", "account", name="uq_google_invites_account"),
)

# migration 0065: the people the owner of an account invited into it. `tenant_id` is the team account (never `*`), `member` the
# id made from the email (`invite_account`), `expires_at` the end of a pending invitation, `accepted_at` the person's Join,
# `removed_at`/`removed_by` a removal, cancellation or leave (both or neither), `revision` +1 per change. One live accepted membership
# per email per client (the partial unique index). Its writer is policy (`kernel/policy/account_members.py`); the host's registry reads
# the live rows once at start (only with AGENTOGAMI_TEAM_INVITES=1) and is updated in-process after each committed write.
# migration 0067: `role`, what the invitation gives: `member` (the account's live team agents) or `builder` (acts as the account);
# a row from before is a `member`.
account_members = Table(
    "account_members",
    metadata,
    *_tenancy(),
    Column("email", Text, nullable=False),
    Column("member", Text, nullable=False),
    Column("invited_by", Text, nullable=False),
    _when("invited_at"),
    _when("expires_at"),
    _when("accepted_at", nullable=True),
    _when("removed_at", nullable=True),
    Column("removed_by", Text, nullable=True),
    Column("revision", Integer, nullable=False, server_default=text("1")),
    _created_at(),
    Column("role", Text, nullable=False, server_default=text("'member'")),
    PrimaryKeyConstraint("client_id", "tenant_id", "email", name="pk_account_members"),
)
Index("uq_account_members_one_account", account_members.c.client_id, account_members.c.email, unique=True,
      postgresql_where=text("accepted_at IS NOT NULL AND removed_at IS NULL"))

# migration 0046: a live agent's public address and its developer keys, client-wide rows (tenant `*`). `agent_addresses.slug`
# is the address's path segment, unique across the platform and never reused. A `developer_keys` row holds the `alk_` key only as
# `secret_sha256`; `key_id` (12 hex) names the key everywhere else (the agent's principal is `developer-key:<key_id>`); `hint` is the
# key's last four characters. `developer_key_days` counts the requests a key served and the ones its limits refused, per UTC day.
# No foreign keys (a parent-row lock would sit outside the lock order). The writer of all three is policy
# (`kernel/policy/developer_keys.py`).
agent_addresses = Table(
    "agent_addresses",
    metadata,
    *_tenancy(),
    Column("workspace_id", Text, nullable=False),
    Column("slug", Text, nullable=False),
    _created_at(),
    _when("retired_at", nullable=True),
    # migration 0064: the public chat page and widget, off until the client's own click (addresses made before: kept on)
    Column("public_chat", Boolean, nullable=False, server_default=text("false")),
    Column("public_chat_by", Text, nullable=True),
    _when("public_chat_at", nullable=True),
    PrimaryKeyConstraint("client_id", "workspace_id", name="pk_agent_addresses"),
    UniqueConstraint("slug", name="uq_agent_addresses_slug"),
)

developer_keys = Table(
    "developer_keys",
    metadata,
    *_tenancy(),
    Column("key_id", Text, nullable=False),
    Column("workspace_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("hint", Text, nullable=False),
    Column("secret_sha256", Text, nullable=False),
    Column("created_by", Text, nullable=False),
    _created_at(),
    _when("last_used_at", nullable=True),
    Column("requests_total", BigInteger, nullable=False, server_default=text("0")),
    _when("revoked_at", nullable=True),
    Column("revoked_by", Text, nullable=True),
    PrimaryKeyConstraint("client_id", "key_id", name="pk_developer_keys"),
    UniqueConstraint("secret_sha256", name="uq_developer_keys_secret"),
)
Index("ix_developer_keys_workspace", developer_keys.c.client_id, developer_keys.c.workspace_id)

developer_key_days = Table(
    "developer_key_days",
    metadata,
    *_tenancy(),
    Column("key_id", Text, nullable=False),
    Column("day", Date, nullable=False),
    Column("requests", Integer, nullable=False, server_default=text("0")),
    Column("rate_limited", Integer, nullable=False, server_default=text("0")),
    _created_at(),
    PrimaryKeyConstraint("client_id", "key_id", "day", name="pk_developer_key_days"),
)

reservations = Table(
    "reservations",
    metadata,
    *_tenancy(),
    Column("attempt_id", Text, nullable=False),
    Column("run_id", Text, nullable=False),
    Column("root_run_id", Text, nullable=False),
    Column("segment_id", Text, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("purpose", Text, nullable=False),
    Column("role", Text, nullable=True),
    Column("model", Text, nullable=True),
    Column("currency", Text, nullable=False),
    Column("bound", BigInteger, nullable=False),
    Column("held", BigInteger, nullable=False),
    Column("actual", BigInteger, nullable=True),
    Column("scopes", JSONB, nullable=False),
    Column("status", Text, nullable=False),
    _created_at(),
    PrimaryKeyConstraint("attempt_id", name="pk_reservations"),
)

# migration 0068 (the Overview page): a whole client's reservations by time.
Index("ix_reservations_client_created", reservations.c.client_id, reservations.c.created_at)

outbox_events = Table(
    "outbox_events",
    metadata,
    *_tenancy(),
    Column("event_id", Text, nullable=False),
    Column("schema_version", Integer, nullable=False),
    Column("seq", Integer, nullable=False),
    _when("ts"),
    Column("type", Text, nullable=False),
    Column("session_id", Text, nullable=False),
    Column("run_id", Text, nullable=False),
    Column("segment_id", Text, nullable=True),
    Column("root_run_id", Text, nullable=False),
    Column("parent_run_id", Text, nullable=True),
    Column("op_id", Text, nullable=True),
    Column("attempt_id", Text, nullable=True),
    Column("payload", JSONB, nullable=False),
    _when("exported_at", nullable=True),
    _created_at(),
    PrimaryKeyConstraint("event_id", name="pk_outbox_events"),
)

# The workspace a run's admission names. Its keys are written into the statement, not bound, so that a query asks for exactly the
# expression the index below holds (SQLAlchemy's own `payload["workspace"]["workspace_id"]` is another expression to Postgres).
admitted_workspace_id = (outbox_events.c.payload.op("->", return_type=JSONB)(literal_column("'workspace'"))
                         .op("->>", return_type=Text)(literal_column("'workspace_id'")))
# migration 0073: the admissions that name a workspace, by it; the other event types, and admissions without one, are not in it.
Index("ix_outbox_events_admitted_workspace", outbox_events.c.client_id, outbox_events.c.tenant_id, admitted_workspace_id,
      postgresql_where=and_(outbox_events.c.type == "run.admitted", admitted_workspace_id.is_not(None)))

# migration 0068 (the Overview page): the settlement events of a whole client by time; the other event types are never read there.
Index("ix_outbox_events_settled_created", outbox_events.c.client_id, outbox_events.c.created_at,
      postgresql_where=outbox_events.c.type == "attempt.settled")

# Migration 0042 (Docker feature step 5): the exported rows in the order the appliance console reads them after a
# cursor (`hosts/console.py`), so its live stream never scans the outbox.
Index("ix_outbox_events_exported", outbox_events.c.client_id, outbox_events.c.tenant_id, outbox_events.c.exported_at,
      outbox_events.c.run_id, outbox_events.c.seq, postgresql_where=outbox_events.c.exported_at.is_not(None))

event_sequences = Table(
    "event_sequences",
    metadata,
    *_tenancy(),
    Column("run_id", Text, nullable=False),
    Column("last_seq", Integer, nullable=False),
    _created_at(),
    PrimaryKeyConstraint("run_id", name="pk_event_sequences"),
)

policy_revisions = Table(
    "policy_revisions",
    metadata,
    *_tenancy(),
    Column("revision", Integer, nullable=False),
    Column("content_hash", Text, nullable=False),
    Column("content", JSONB, nullable=False),
    Column("author", Text, nullable=False),
    _when("effective_at"),
    _created_at(),
    PrimaryKeyConstraint("client_id", "revision", name="pk_policy_revisions"),
)

# --- artifacts (02.12) ---
# dispatch writes it (02.75), and the store's sweep reads the names it holds (`ArtifactRepository`). The
# columns are the `Artifact` record's fields, so a row reads back as one.
artifacts = Table(
    "artifacts",
    metadata,
    *_tenancy(),
    Column("artifact_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("size", BigInteger, nullable=False),
    Column("media_type", Text, nullable=False),
    Column("data_class", Text, nullable=False),
    Column("owner", Text, nullable=False),
    Column("run_id", Text, nullable=True),
    Column("tool_call_id", Text, nullable=True),
    _created_at(),
    PrimaryKeyConstraint("artifact_id", name="pk_artifacts"),
)

# 04.39 / dispatch owns these conversation associations. Original artifact
# metadata remains unchanged; converted text and the versioned index are artifacts.
attachment_sources = Table(
    "attachment_sources", metadata, *_tenancy(),
    *(Column(name, Text, nullable=False) for name in (
        "session_id", "owner", "artifact_id", "text_artifact_id", "index_artifact_id",
        "display_name", "source_key", "converter_version")),
    Column("tokens", BigInteger, nullable=False), _created_at(),
    PrimaryKeyConstraint("artifact_id", name="pk_attachment_sources"),
)

# Migration 0030: dispatch's private pending-write ownership, never a published Artifact. Created
# empty; the owned write path will commit one before the first final/temporary byte.
artifact_write_intents = Table(
    "artifact_write_intents", metadata, *_tenancy(),
    Column("intent_id", Text, nullable=False),
    Column("owner_subject_id", Text, nullable=False),
    *(Column(name, Text, nullable=True) for name in (
        "workspace_id", "workspace_owner_subject_id", "run_id", "session_digest")),
    *(Column(name, Text, nullable=False) for name in ("blob_name", "temporary_name", "sha256")),
    Column("size", BigInteger, nullable=False),
    Column("state", Text, nullable=False),
    _created_at(),
    _when("published_at", nullable=True),
    PrimaryKeyConstraint("client_id", "tenant_id", "intent_id", name="pk_artifact_write_intents"),
)

# --- migration 0002 (03.01): operations, approvals, session grants ---
# Spec 03 section 4.1. dispatch writes `operations` (`agentogami.kernel.dispatch.operation_rows`), policy writes
# `approvals` and `session_grants` (`agentogami.kernel.policy.approval_rows`, `grant_rows`), and the scoped
# repositories read them (`OperationRepository`, `ApprovalRepository`, `SessionGrantRepository`). The columns
# of `operations` and `session_grants` are the `Operation` and `SessionGrant` records' fields; `approvals`
# holds the `Approval` record's fields and the request's and decision's details beside them (`run_id`,
# `tool`, `note`, `status_reason`, `decided_at`, `consumed_at`).

operations = Table(
    "operations",
    metadata,
    *_tenancy(),
    Column("op_id", Text, nullable=False),
    Column("run_id", Text, nullable=False),
    Column("tool_call_id", Text, nullable=False),
    Column("tool", Text, nullable=False),
    Column("tool_version", Text, nullable=False),
    Column("effect", Text, nullable=False),
    Column("args", JSONB, nullable=False),
    Column("resource_key", Text, nullable=True),
    Column("preconditions", JSONB, nullable=False),
    Column("description", Text, nullable=False),
    Column("digest", Text, nullable=False),
    Column("idempotency_key", Text, nullable=True),
    Column("status", Text, nullable=False),
    Column("approval_id", Text, nullable=True),
    Column("grant_id", Text, nullable=True),
    Column("generation", Integer, nullable=True),
    Column("receipt", JSONB(none_as_null=True), nullable=True),
    Column("result_ref", Text, nullable=True),
    Column("reason", Text, nullable=True),
    Column("resolution", Text, nullable=True),
    Column("evidence", JSONB(none_as_null=True), nullable=True),
    Column("resolved_by", Text, nullable=True),
    _when("admitted_at", nullable=True),
    _when("completed_at", nullable=True),
    _when("resolved_at", nullable=True),
    _created_at(),
    PrimaryKeyConstraint("op_id", name="pk_operations"),
)

approvals = Table(
    "approvals",
    metadata,
    *_tenancy(),
    Column("approval_id", Text, nullable=False),
    Column("op_id", Text, nullable=False),
    Column("run_id", Text, nullable=False),
    Column("tool", Text, nullable=False),
    Column("tool_version", Text, nullable=False),
    Column("digest", Text, nullable=False),
    Column("requested_by", Text, nullable=False),
    Column("reviewers", JSONB, nullable=False),
    Column("decided_by", Text, nullable=True),
    Column("note", Text, nullable=True),
    Column("policy_revision", Integer, nullable=False),
    _when("expires_at"),
    Column("revision", Integer, nullable=False),
    Column("status", Text, nullable=False),
    Column("status_reason", Text, nullable=True),
    _when("decided_at", nullable=True),
    _when("consumed_at", nullable=True),
    _created_at(),
    PrimaryKeyConstraint("approval_id", name="pk_approvals"),
)

session_grants = Table(
    "session_grants",
    metadata,
    *_tenancy(),
    Column("grant_id", Text, nullable=False),
    Column("session_id", Text, nullable=False),
    Column("tool", Text, nullable=False),
    Column("tool_version", Text, nullable=False),
    Column("policy_revision", Integer, nullable=False),
    Column("granted_by", Text, nullable=False),
    Column("approval_id", Text, nullable=False),
    _created_at(),
    _when("ended_at", nullable=True),
    Column("end_reason", Text, nullable=True),
    PrimaryKeyConstraint("grant_id", name="pk_session_grants"),
)

# migration 0058: the rules the client's staff set so dispatch approves a live agent's matching write by code
# (`kernel/policy/approval_rules.py`). One row per rule, in the tenant of the deployment's staff identity; a deleted rule's row is
# removed. Its limits are counted from the approvals it decided and their operations, never kept here. Admission locks the row
# before it counts. Its writer is policy (`kernel/policy/approval_rule_rows.py`).
approval_rules = Table(
    "approval_rules",
    metadata,
    *_tenancy(),
    Column("rule_id", Text, nullable=False),
    Column("tool", Text, nullable=False),
    Column("tool_version", Text, nullable=False),
    Column("conditions", JSONB, nullable=False),
    Column("max_per_day", Integer, nullable=False),
    Column("amount_arg", Text, nullable=True),
    Column("max_amount_per_day", Double, nullable=True),
    _when("expires_at", nullable=True),
    Column("set_by", Text, nullable=False),
    Column("staff_subject", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("revision", Integer, nullable=False),
    _created_at(),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("rule_id", name="pk_approval_rules"),
)
Index("ix_approval_rules_tool", approval_rules.c.client_id, approval_rules.c.tenant_id, approval_rules.c.tool)
