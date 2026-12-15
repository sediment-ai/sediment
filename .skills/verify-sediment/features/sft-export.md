# Curated SFT export

Fresh curated exports follow Quarantine while the first bundle stays frozen.

## Sub-features

- `sft-export` checks explicit accepts, target membership, schema and Provenance.

## How to get to it (user POV)

- [Build a bundle](../../../docs/exports/training-data.md#build-a-bundle) with `sediment derive --out BUNDLE`.
- Run `sediment export sft --from BUNDLE --recipe sft_curated --out OUT` for each new bundle.

## Driving it with verify-sediment

Preconditions: Use the [history proof prerequisites](./model-report-history.md#driving-it-with-verify-sediment) and Git. Skip Launch and Doctor.

- **Run.** From the checkout root, run `.skills/verify-sediment/bin/prove sft-export`. Require exit 0. The private server uses development mode to mirror local synthetic commits.
- **Inspect.** In the printed directory, check `assertions.json` for 2, 1, 2 schema-valid rows at revisions 0, 1, 2. In `digests.json`, the original bundle hash stays fixed. The control row hash excludes only the changing Quarantine revision.

## Gotchas

Reusing a bundle also reuses its visibility. Check fresh destinations in `commands.log` and the checkout revision in `manifest.json`. Exports run without database credentials. Before cleanup removes the raw files, the proof rechecks all three bundle and export fingerprints.
