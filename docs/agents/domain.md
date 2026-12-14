# Domain rules

If a change conflicts with a [decision](../adr/), identify the conflict before
implementation. Record the replacement decision and update the [glossary](../../CONTEXT.md).

## Storage

- Bind tenancy to `SEDIMENT_ORG_ID`. Keep repository joins on the tenant and
  `RepositoryIdentity(provider, host, repository_id)` across renames.
- Preserve order-independent Session metadata. Conflicting known users clear
  the identity permanently. Observation timestamps bound the Session.
- Keep `postgres_schema` natural keys aligned with migrations. Keyless rows
  can repeat. Don't turn an absent key into a shared sentinel.
- `postgres_engine` owns connections. Serialize `postgres_migrations` with
  the advisory lock in `postgres_roles.py::migrate_database`.
  Run `postgres_roles.py::validate_runtime_privileges` after revision checks.
  A successful connection says nothing about excess grants.
- Reserve `include_quarantined=True` for audit. A Mirror without visible Pushes
  can have quarantined history. Preserve it.
  Coordinate Mirror garbage collection with readers. Never schedule independent
  deletion of objects that a Derivation can still reach.

## Capture and reads

- [First-party clients](capture-clients.md) send typed events. For vendor logs,
  extend `otlp.py::_TRANSLATORS` and add frozen fixtures without replacing
  existing samples. Document source drift in the fixture README.
- In `otlp.py::parse_otlp_logs`, count a record as translated only when it emits
  a Fact. Preserve batch joins and original positions. Count malformed containers
  separately. Isolate bad records but roll back storage failures.
- Scrub `otlp.py::_ACCOUNT_IDENTITY_ATTRS` from copies of joined records.
  Tool arguments can contain code even when transcript capture stays off.
- Keep retrieval scope independent of ingest credentials. In
  `context_retrieval.py::retrieve_context`, suppress duplicates only in the
  response. Compare streaming selectors with eager results. On a state limit,
  decline the read without partial totals.

## Derivations

- Resolve repository scope in `repository_context`. Apply `Unique-or-drop`
  before narrowing candidates, except for Session-scoped Rollout attachment.
- Tune `attribution.py::AttributionPolicy` alongside Confidence thresholds.
  `similarity.py::tokenize` returns a set. Changes affect retrieval too.
  `mirror.py::list_push_commits` keeps the newest commits under the cap.
- Use `diff.py::parse_diff_sections` for Git quoting and hunk boundaries.
  Inside a hunk, `+++counter;` adds `++counter;`.
- `survival_scoring` measures retained edits. `attribution_share` measures
  coverage. Use `precision_harness` and `precision_report` for independent
  judgments of admitted edges. None measures correctness of all proposed work.
- Share `derived_bundle.py::DerivationPolicy` across artifacts.
  `rollout.py::project_session_turns` requires the full declared call population.
  Preserve typed parts and Segment breaks when checking replay.

## Exports and comparisons

- Keep `schema_identity` and `schema_contracts` separate from recipe versions.
  Validate emitted values with `trainer.py::validate_training_representation`.
  `bounded_training` and `staged_rows` must preserve decline units across chunks.
- `compatibility.py::PROFILES` limits support to tested versions.
  `consumer_rlvr.py::ConsumerSettings` requires operator evidence for runtime
  details. Keep `environment_manifest` and `verifier_commands` out of Facts.
- Review `label_confidence_inspection` and `label_confidence_sensitivity`
  together. Check `calibration` against independent labels and `interrater`
  for disagreement. Inspect `dataset_diagnostics` before publication.
- Keep `operational_scope` consistent across comparisons. In `outcome_report`,
  report denominators with `outcome_report.py::wilson_score_interval`.
  Check repository strata for reversals. Shared commits violate independence.
- Separate `decision_latency` from `compute_timing`. Gaps include human waits.
  For `compute_report`, compare like workloads and record the `price_manifest`.
- `accepted_work_lifecycle` and `merge_retention_report` describe observed work.
  Missing follow-up evidence doesn't imply rejection or deletion.
