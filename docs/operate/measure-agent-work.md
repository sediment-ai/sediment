# Measure agent work

For [CLI reports](../reference/cli.md#sediment-report), use the
[operator shell](deploy.md#set-up-an-operator-shell) and replace `acme`
with your organization. For [HTTP reports](#query-reports-over-http),
use an operator token. Check [agent coverage](../capture/local.md#compare-integrations)
before comparing groups.

## Compare model outcomes

Substitute two captured model names.

```bash
sediment report model --org acme --since-days 30 --compare model-a model-b
```

The terminal summary shows counts for each model. A dash in the CI
column means there were no resolved trials. An empty report exits 0.
If `rows` is empty, check the organization, visible Inference calls and
`--since-days` window. Sessions with only decisions have no model row.

Use `--json` or `-j` for pipelines. This example prints the model count.

```bash
sediment report model --org acme --json | jq '.rows | length'
```

| Metric | What counts |
| --- | --- |
| Attribution rate | Attributed calls divided by captured calls. Missing evidence makes this a lower bound. |
| CI pass rate | Passed trials divided by resolved trials. Each attributed repository commit with a Session observation and resolved verdict counts once per model. |

Check sample sizes, explicit decisions and edit Fate. Compare within
repositories before pooling them. An overall trend can reverse within
groups. Use adjusted significance for the two metrics. Testing many
windows still risks false positives.

## Find where accepted work stops

```bash
sediment report lifecycle --org acme --json
```

Follow decisions through commit, pull request, CI and merge. Each stage
has its own denominator. Never sum counts across stages.

| Field | Interpretation |
| --- | --- |
| `accepted_work` | Explicit accepts. For Cursor, pi and automatic Codex approvals, check `session_attrition`. |
| `session_commit_unobserved` | No observed commit. The work may still have shipped. |
| `edit_retention` | External line changes can include formatters. You can't infer authorship. |
| `merge_durability` | Use results flagged `partial_pull_request_history` for investigation only. Avoid ranking groups. |

## Interpret edit retention

Read `edit_retention` per edit part. The report scores the latest visible
reading by source time. A dated reading takes precedence over an undated
one. Quarantine can expose an older reading. Releasing the newer Fact
restores its place in the timeline.

For a deletion, a score of 1 means the gap remained at the original site.
A score of 0 means the removed text returned there. An identical line
somewhere else can coexist with a retained deletion. An empty Write scores
1 only while the observed file stays empty.

Check `skips.ambiguous_snapshot` for conflicting readings at the same time
and `skips.unknown_edit` for missing, changed or truncated evidence.
Neither contributes a Fate. If a part lacks a score, the decision cannot
qualify for curated SFT through retention. Vendor measurements cannot fill
the gap. Known part scores and vendor scores can still lower the label
confidence of an automatic apply.

External counts cover one window per call and file, even for MultiEdit.
Notebook cells don't participate in file windows. A gap in coverage leaves
the cumulative count unknown for earlier edits to that file.

## Find accepted Sessions without a commit

Run `sediment report abandonment --org acme`. In `accepted_session_outcomes`,
only Sessions with an observed commit count as committed. The rest stay
`attribution_unavailable`. Missing evidence doesn't prove abandonment.

## Check Attribution coverage

Run `sediment report attribution-share --org acme --target-margin 0.1`.
A drop in the share of `session_commit_observation` matches can indicate missing [commit observations](../architecture.md#attribution).
Check hooks and delivery in the affected repository.

## Measure retention through merge

After receiving merge webhooks, run `sediment report merge-retention --org acme`.
Check skips and commit membership first. Rebases can break ancestry.
Compare retained additions at final head and merge. Low retention alone
can't tell you whether the code was wrong or who changed it.

## Measure whether more compute shortens Sessions

Run `sediment report compute --org acme --since-days 30`.
Compare similar workloads by final CPU and memory allocation, including resizes.
Separate elapsed time from model latency. Gaps can include human waiting.

A negative median difference means the second group finished sooner.
An interval crossing zero leaves direction uncertain. For causal claims,
require randomized assignment and check whether resizes changed groups.
Harder tasks can prompt requests for more compute.

## Investigate a failed CI run

With an operator token, substitute your API host, repository and time window.

```bash
curl -fsS --get \
  --header "Authorization: Bearer $SEDIMENT_OPERATOR_TOKEN" \
  --data-urlencode "repo=acme/backend" \
  --data-urlencode "captured_after=2026-09-05T11:00:00Z" \
  --data-urlencode "captured_before=2026-09-05T13:00:00Z" \
  "https://sediment.example.com/query/ci/failures"
```

Follow the returned commit query to inspect attributed calls and decisions.
Check [Session observations, Pushes and CI outcomes](../reference/api.md#endpoints)
before drawing conclusions. Attribution alone can't establish causation.

## Query reports over HTTP

Request [model outcomes](../reference/api.md#get-v1reportsmodel-outcomes)
or [accepted work](../reference/api.md#get-v1reportsaccepted-work-lifecycle).
The cohort includes the start and excludes the end. Evidence through the
cutoff can still resolve earlier outcomes.

- Decisions and edits come from selected Sessions. Earlier calls can
  make a decision ambiguous.
- CI includes all visible attempts for relevant runs through the cutoff,
  even across commits and time windows. CI skip counts cover the organization.
- Attribution scores eligible Pushes against organization calls in the
  Jaccard window and linked Sessions in the longer `session_commit_observation` window.
  Both stop at the cutoff. Attribution share requires a Session observed on
  a selected commit in the same repository lifetime. The report applies
  the requested cohort to Pushes and calls, then compares the preceding
  28 days. A missing row can mean missing observations. Check
  `push_membership_unknown` before interpreting declines.

Historical reports rebuild repository evidence at the cutoff. If a report
exceeds its limits, narrow the cohort and check the cutoff. A single Session,
baseline or repository history can still exceed the budget.

## Keep a result reproducible

Reports recompute from visible Facts. Quarantine changes the next report;
it does not rewrite a prior saved file. Save the command, window, `as_of`,
version, Policy, [Provenance](../reference/schema.md), Quarantine revision
and skip counts with the report. Preserve a matching database backup and
Mirrors.
