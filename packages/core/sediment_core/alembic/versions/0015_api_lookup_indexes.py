# SPDX-License-Identifier: AGPL-3.0-or-later
"""Index commit and org-time lookups used by slow API reads.

Revision ID: 0015_api_lookup_indexes
Revises: 0014_edit_obs_part_index

``/query/commit/{sha}`` filters ``session_commit_observations`` by
``(org_id, commit_sha)``. ``ci_outcomes`` already has ``ix_ci_org_commit`` for
that shape; observations only had the repo-leading UNIQUE edge and the
``as_of`` historical-read index, so Postgres fell back to a sequential scan.

Session dossiers, CI investigation, and operational reports also populate
repository identity by scanning ``pushes`` and ``ci_outcomes`` with
``org_id`` plus ``captured_at <=`` ordered by capture time. Those tables
lacked an org-time index; identity population therefore scanned the heap.

Alembic runs each revision inside one transaction, so this revision cannot
use ``CREATE INDEX CONCURRENTLY`` (same constraint as ``0010``). On a
history-heavy deployment, run the upgrade in a maintenance window; see
"Upgrade Sediment" in ``docs/operate/maintain.md``.
"""

from __future__ import annotations

from alembic import op

revision = "0015_api_lookup_indexes"
down_revision = "0014_edit_obs_part_index"
branch_labels = None
depends_on = None

_INDEXES = (
    (
        "ix_session_commit_observations_org_commit",
        "session_commit_observations",
        ["org_id", "commit_sha"],
    ),
    (
        "ix_pushes_org_time",
        "pushes",
        ["org_id", "captured_at", "push_id"],
    ),
    (
        "ix_ci_outcomes_org_time",
        "ci_outcomes",
        ["org_id", "captured_at", "outcome_id"],
    ),
)


def upgrade() -> None:
    for name, table, columns in _INDEXES:
        op.create_index(name, table, columns, unique=False)


def downgrade() -> None:
    for name, table, _columns in reversed(_INDEXES):
        op.drop_index(name, table_name=table)
