# Model report history

A Session with an accepted Developer decision and no Inference call contributes
to historical accounting. It produces no model row in either report.

## Sub-features

- `model-report-history` compares history with a one-day window.

## How to get to it (user POV)

- Run `sediment report model --org <org> --json` with and without `--since-days 1`.

## Driving it with verify-sediment

Preconditions: Run `uv sync --locked` from the checkout root. Use a non-root
account with libpq (libpq5 on Debian or Ubuntu), Homebrew openssl@3 on macOS
and network access to download managed PostgreSQL. Skip Launch and Doctor here.

- **Run.** `.skills/verify-sediment/bin/prove model-report-history` starts a
  private server, checks health, logs in and posts one decision to `/v1/events`.
  `sediment facts` must show one decision and zero calls.
- **Compare.** Require exit 0. Open `assertions.json` in the printed directory.
  Both row lists must be empty. Only history counts one
  `session_commit_unobserved` under `abandonment.derivation_skipped`.

## Gotchas

Login supplies HTTP credentials. The command also provisions a private database
for the reports and removes it on exit. A failed run can leave partial evidence.
