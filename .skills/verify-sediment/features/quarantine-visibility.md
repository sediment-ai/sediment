# Quarantine visibility

Quarantine hides one Inference call while preserving both stored Facts and the control Session.

## Sub-features

- `quarantine-visibility` checks preview, exclusion, release and audit history.

## How to get to it (user POV)

- Follow [Quarantine captured data](../../../docs/operate/maintain.md#quarantine-captured-data).
- Read `sediment facts`, `sediment evidence inventory SESSION` and `sediment quarantine-log --all`.

## Driving it with verify-sediment

Preconditions: Use the [history proof prerequisites](./model-report-history.md#driving-it-with-verify-sediment). Skip Launch and Doctor.

- **Run.** From the checkout root, run `.skills/verify-sediment/bin/prove quarantine-visibility`. Require exit 0.
- **Inspect.** Open `assertions.json` in the printed directory. Before preview, after preview, after exclusion and after release, expect two stored calls and 2, 2, 1, 2 visible. Only the target leaves the inventory. The log grows from zero to two actions.

## Gotchas

A preview must select one call and leave revision zero. Check `commands.log` for the exact commands, `manifest.json` for the revision and runtime, and `digests.json` for membership hashes. Failed runs can leave partial evidence.
