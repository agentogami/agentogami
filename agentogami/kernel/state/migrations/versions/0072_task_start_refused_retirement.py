"""migration 0072: a never-admitted task claim may also be retired because the host's start gate refused its run.

A self-test attempt claims its run (a `starts` row, `pending`) before the run starts. When the host's start gate then refuses
the run for payment (the account is out of credits), no run exists for the claim, and a pending claim blocks every later claim of
the task. The claim is retired at once with the reason `start_refused` (hosts/quality_starter.py `_settle_unpaid`), by the same
evidence rule as a stale one: no run request for its key and no run of its session.

Forward-only and an expand step: `ck_task_start_retirement` is replaced under the same name by one that accepts every row the old
one did, plus the new reason, in this revision's one transaction; no stored row is read, moved or rewritten, and an older binary
writes only `stale_task_revision`, which stays valid.
"""
from alembic import op

revision = "0072"
down_revision = "0071"
branch_labels = None
depends_on = None
migration_kind = "expand"

REASONS = ("stale_task_revision", "start_refused")


def upgrade():
    physical = op.get_bind().get_execution_options().get("schema_translate_map", {}).get("cap_tasks", "cap_tasks")
    listed = ", ".join(f"'{reason}'" for reason in REASONS)
    op.drop_constraint("ck_task_start_retirement", "starts", schema=physical, type_="check")
    op.create_check_constraint("ck_task_start_retirement", "starts",
        "(status = 'retired' AND retired_by IS NOT NULL AND retired_at IS NOT NULL AND retirement_reason IS NOT NULL AND "
        f"retirement_reason IN ({listed})) OR (status != 'retired' AND retired_by IS NULL AND retired_at IS NULL AND "
        "retirement_reason IS NULL)", schema=physical)
