# Demo ingest

Demo posts one synthetic inference call and one developer decision through the
same ingest doors clients use, then prints Fact counts so the quickstart ends
on captured Facts rather than empty tables.

## Sub-features

- `demo-post` posts an Inference call to `/ingest/gateway` and a native
  `developer_decision` to `/v1/events`.
- `demo-counts` prints org Fact table totals after the post.
- `demo-session` leaves Facts under the demo session id for a follow-up read.
- `demo-dedup` collapses a repeated demo on UNIQUE indexes.

## How to get to it (user POV)

- Run `sediment demo` while logged in to a loopback server.
- Pass `sediment demo --force` only when intentionally seeding a non-loopback server.

## Driving it with verify-sediment

Preconditions:

- Launch, Doctor, and Login have passed for this run.
- The logged-in URL is loopback (`127.0.0.1` or `localhost`).

- **Baseline.** On a fresh server, run `.skills/verify-sediment/bin/cli -- facts`.
  Require zero Sessions, Inference calls and Developer decisions.
- **Plant Facts.** Run `.skills/verify-sediment/bin/cli -- demo`. Exit code `0`. Stdout includes `posted 1 inference call and 1 decision` and reports `Verified both synthetic Facts. Agent settings are unchanged.` after the Session read.
- **Confirm counts.** Run `.skills/verify-sediment/bin/cli -- facts`. Exit code `0`. The `sessions`, `inference_calls` and `developer_decisions` totals must each be `1`.
- **Dedup.** Run `.skills/verify-sediment/bin/cli -- demo` again. Exit code `0`. Run
  `.skills/verify-sediment/bin/cli -- facts` again. Require `Both Facts were duplicates.` on the second demo. All totals must be unchanged.
- **Check the routes.** Run
  `grep -E 'POST /ingest/gateway|POST /v1/events|events_received|GET /v1/facts/session/sediment-demo' "$SEDIMENT_VERIFY_LOG"`.
  Require HTTP 200 for both POSTs and the Session read on each run.
  In the native batch logs, `developer_decisions` must show one stored
  decision first, then zero stored and one duplicate, with no skips.
- **Proof.** Save the matching log lines and all CLI transcripts under `$SEDIMENT_VERIFY_EVIDENCE/demo-ingest/`. Require the success sentence and non-zero inference and decision counts.

## Gotchas

- Demo refuses a non-loopback URL without `--force`. That guard is intentional: synthetic Facts are real once stored.
- A success line without a follow-up `facts` read is incomplete proof.
- Repeating demo must not grow counts; growth means dedup failed.
- These Facts are synthetic. Do not treat them as agent capture proof.
