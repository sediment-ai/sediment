# SPDX-License-Identifier: AGPL-3.0-or-later
"""Hot-path evidence boundary without loading the repository population."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import sediment_core as core

ORG = "acme"
T0 = datetime(2025, 1, 2, 12, 0, tzinfo=UTC)
T1 = T0 + timedelta(seconds=30)
IDENTITY = {
    "repository_provider": "github",
    "repository_host": "github.com",
    "repository_id": "12345",
}


def _ci(**overrides) -> core.CIOutcome:
    return core.CIOutcome(
        **{
            "org_id": ORG,
            "provider": "jenkins",
            "run_id": "run-1",
            "run_attempt": 1,
            "repo": "acme/app",
            "commit_sha": "a" * 40,
            "branch": "main",
            "result": "passed",
            "workflow_name": "ci",
            "captured_at": T0,
            **IDENTITY,
            **overrides,
        }
    )


def test_repository_context_as_of_tracks_newest_identity_evidence(postgres_store):
    postgres_store.store_ci_outcome(_ci(captured_at=T0, run_id="run-a"))
    postgres_store.store_ci_outcome(
        _ci(captured_at=T1, run_id="run-b", repository_id="67890")
    )
    with postgres_store.read_snapshot() as snapshot:
        assert snapshot.repository_context_as_of(ORG) == T1


def test_repository_context_as_of_empty_org_is_datetime_min(postgres_store):
    with postgres_store.read_snapshot() as snapshot:
        assert snapshot.repository_context_as_of("missing-org") == datetime.min.replace(
            tzinfo=UTC
        )
