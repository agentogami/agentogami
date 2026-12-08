"""0003: allow policy content to recur in append-only revision history (03.09).

Design section 7.4 L704-709 and section 8.1 L785 require a new effective revision
when an operator engages a previously lifted pause. 0001's historical content-hash
uniqueness prevents that cycle. Drop only that constraint; the client/revision
primary key stays. Compose retains its existing hash dedupe under the per-client
advisory transaction lock in policy.revisions.record_revision.

Forward-only. No rows, content hashes or table columns change.
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("uq_policy_revisions_client_content_hash", "policy_revisions", type_="unique")
