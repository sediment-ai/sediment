# SPDX-License-Identifier: AGPL-3.0-or-later
"""Index selected Session observations through the report boundary."""

from alembic import op

revision = "0017_session_commit_lookup"
down_revision = "0016_require_repository_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_session_commit_observations_org_session_time",
        "session_commit_observations",
        ["org_id", "session_id", "captured_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_session_commit_observations_org_session_time",
        table_name="session_commit_observations",
    )
