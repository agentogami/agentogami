"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
Create Date: ${create_date}

Forward-only: expand before the new code deploys, contract only once no older release runs
(design section 12.6); change a CHECK with NOT VALID, then VALIDATE.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
${imports if imports else ""}
revision = ${repr(up_revision)}
down_revision = ${repr(down_revision)}
branch_labels = ${repr(branch_labels)}
depends_on = ${repr(depends_on)}
migration_kind = "expand"  # Set to "contract" for a destructive compatibility boundary.


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}
