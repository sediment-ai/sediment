# Fact-store playbook — `packages/core`

Fact shapes live in `sediment_core/models.py`; this playbook covers the remaining storage invariants.

## Module map

| Module | Purpose |
|---|---|
| `models.py` | All persisted Fact shapes + enums; `NonEmptyId`; `QuarantineRecord` |
| `redaction.py` | Fixed Basic redaction patterns + counted `RedactionReason` vocabulary |
| `store.py` | PostgreSQL FactStore, projected reads, repeatable-read snapshots; UTC instants determine insertion receipts and batch Session bounds |
| `postgres_*.py` + `alembic/` | Physical schema, pooled engine, and migrations; see [`postgresql.md`](postgresql.md) |
| `evidence.py` | Frozen evidence/source shapes, exact references, pure projections, bounded strict JSON encoding, and fixed limits; [ADR 0021](../adr/0021-bounded-evidence-access.md) |
| `org.py` | `normalize_org_id` — the only tenant-boundary normalizer |

Everything public re-exports flat from `sediment_core`. PostgreSQL is required at runtime. `SEDIMENT_DATABASE_URL` is the sole Fact-store setting, and public `sediment_core.FactStore` names its concrete implementation. Sediment has no backend interface, selector, dual-write path, or legacy importer.

## Dedup

UNIQUE indexes own Fact identity. The frozen inventory is
`packages/core/tests/test_unique_index_inventory.py` (Alembic +
`postgres_schema.metadata`). [ADR 0003](../adr/0003-database-enforced-fact-identity.md)
and [ADR 0019](../adr/0019-repository-identity-and-renames.md) state the judgment.

## Quarantine

- Latest-wins follows `quarantine_revision`, the database-owned identity.
  `recorded_at` remains audit metadata and never decides visibility.
- `quarantine_revision()` returns the greatest identity for the organization,
  or `0` when clean. Derivations fold that monotone revision into Provenance.
  `read_quarantine_log` omits `limit` for full ascending history; a positive
  `limit` selects newest rows with SQL `DESC LIMIT` (returns ascending).
  `count_quarantine_log` counts without materializing; no `OFFSET`.
- Reads and `count_facts` exclude quarantined Facts **by default**. Pass
  `include_quarantined=True` from audit tooling only, never from a Derivation.
- `quarantine_inference_calls_where` filters inference-call Facts. It rejects
  naive datetimes and validates `reason`
  before dry-run, and rolls back failed batches. Quarantining a nonexistent
  Fact id is legal. Sessions are metadata and cannot be quarantined. Quarantine, release, and bulk apply require the schema at head to prevent pre-migration descriptive-text double encoding; bulk dry-run only counts matches and doesn't certify legacy-schema read compatibility.

## Model-layer rules

`packages/core/tests/test_models.py` enforces validated types (or an explicit
`WAIVED` entry) for every Fact and inference-message part field. Capture
parsers normalize commit SHAs and skip-and-warn; identity types reject
placeholder user ids. Enum members with no adapter stay envelope-valid so
ingest returns a clean 400 rather than a 422.
