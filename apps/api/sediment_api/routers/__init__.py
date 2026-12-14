# SPDX-License-Identifier: AGPL-3.0-or-later
"""Ingest routers — one module per door. Routers write facts only: no
attribution, no derivation at ingest (ADR 0001)."""


def validation_error(description: str) -> dict:
    """Keep FastAPI's validation schema when a route supplies specific prose."""
    return {
        "description": description,
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/HTTPValidationError"}
            }
        },
    }


BODY_TOO_LARGE = {
    413: {
        "description": (
            "Body over 25 MiB. The cap is enforced pre-auth, on every door that reads a "
            "body."
        )
    }
}
DATABASE_UNAVAILABLE = {503: {"description": "PostgreSQL Fact store unavailable."}}
INGEST_UNAVAILABLE = {
    503: {
        "description": (
            "PostgreSQL Fact store unavailable; the request does not acknowledge "
            "successful storage."
        )
    }
}
REPOSITORY_CONFLICT = {
    409: {
        "description": (
            "Repository identity conflicts with a retained receipt; `detail.code` is "
            "`repository_identity_conflict`. No foreign Fact ID is returned."
        )
    }
}
