# Measure agent work

Use the [operator shell](deploy.md#set-up-an-operator-shell) and replace
`acme` with your organization. Check [agent coverage](../capture/local.md#compare-integrations)
before comparing groups. Missing evidence leaves an outcome unknown.

See [report options](../reference/cli.md#sediment-report) and
[artifact definitions](../reference/schema.md) for the detailed contracts.

## Compare model outcomes

For each model, the report counts captured and attributed Inference calls, explicit Developer decisions, CI outcomes, and final Fate. Each repository commit contributes at most one CI trial per model, even when multiple files or calls link to it. A trial requires a Session-to-commit observation and a resolved CI verdict.
```bash
sediment report model \
  --org acme \
  --since-days 30 \
  --compare model-a model-b
```
Check sample sizes and compare within repositories. A trend can reverse
when you pool repositories. Use the adjusted significance result for the
two metrics. Repeated tests across windows can still produce false positives.

## Find where accepted work stops
Run `sediment report lifecycle --org acme --json > lifecycle.json`.
The lifecycle report follows accepted work from decision to commit, pull request, CI, and merge. Each part has its own unit and denominator, so don't add one part's counts to another's.

- Cursor and pi accepts, and automatic Codex approvals, are implicit. They don't enter `accepted_work`. Investigate them through `session_attrition`.
- `session_commit_unobserved` counts accepted work with no observed commit. Missing commit evidence doesn't prove abandonment.
- External line counts in `edit_retention` show that something other than the agent changed the file. They don't identify who.
- If `merge_durability` carries `partial_pull_request_history`, use it to investigate, not to rank repositories, models, or agents.

## Find accepted Sessions without a commit
Run `sediment report abandonment --org acme`.
`accepted_session_outcomes` marks a Session committed when capture observed a commit. A Session without that evidence stays `attribution_unavailable`. It isn't counted as abandoned.

## Check Attribution coverage
Run `sediment report attribution-share --org acme --target-margin 0.1`.
Check the share of `git_notes` evidence by repository. A drop can indicate missing [Session-to-commit observations](../architecture.md#attribution).

## Measure retention through merge
After the deployment has received pull-request merge webhooks, run `sediment report merge-retention --org acme`.
Compare retained additions at final head and merge. Review skips and membership first. Rebases can remove ancestry. Low retention identifies neither an error nor its author.

## Measure whether more compute shortens Sessions
Compare CPU and memory allocations within the same workload. Run `sediment report compute --org acme --since-days 30`.

Group Sessions by final allocation, including resizes. Compare elapsed time
and model latency separately. Gaps between calls can include human waiting.
A negative median difference means the second group finished sooner.
An interval crossing zero leaves the direction uncertain.

Only randomized assignments support causal comparisons. Check whether later
resizes moved Sessions out of their assigned groups. An agent may request
more compute because the task is harder.

## Investigate a failed CI run
These HTTP routes require the operator token. Capture tokens can't read them.
1. List failures for a repository and time window:
   ```bash
   curl --get \
     --header "Authorization: Bearer $SEDIMENT_OPERATOR_TOKEN" \
     --data-urlencode "repo=acme/backend" \
     --data-urlencode "captured_after=2026-09-05T11:00:00Z" \
     --data-urlencode "captured_before=2026-09-05T13:00:00Z" \
     "https://sediment.example.com/query/ci/failures"
   ```
2. Follow the returned commit query to inspect attributed calls and decisions.
3. Check the Session's commit observations, Pushes and CI outcomes in the
   [query API](../reference/api.md). Attribution alone can't establish causation.

## Query reports over HTTP
Two report routes serve bounded windows without shell access: [`GET /v1/reports/model-outcomes`](../reference/api.md#get-v1reportsmodel-outcomes) and [`GET /v1/reports/accepted-work-lifecycle`](../reference/api.md#get-v1reportsaccepted-work-lifecycle). Use an operator token. HTTP cohorts include the start and exclude the end.
Later evidence through the report cutoff can still resolve outcomes.

Scoped reports select decisions and edits for the selected Sessions. Earlier
calls can still make a decision ambiguous. CI resolution includes every visible
attempt through the cutoff for each relevant run, even if an attempt names a
different commit. CI skip counts still describe the organization. An unrelated
run can change these counts without changing the selected model's verdicts.

When the evidence cutoff follows the cohort, attribution only needs Pushes
within reach of the selected calls. Model attribution share uses a separate
window ending at the cutoff and the preceding 28-day baseline. Only repositories
with a current share row need baseline Pushes. Scoring uses organization
activity in the Jaccard window and calls from linked Sessions for the longer
git-notes window. Both stop at the cutoff. Historical reports rebuild repository evidence at the cutoff even
when given a previous report's context. A late CI retry remains eligible
even in the gap between these windows.

A report can still exceed its evidence limit if a selected Session, the
attribution share baseline or the required repository witnesses are too large.
Narrow the cohort and check the evidence cutoff before retrying.

## Keep a result reproducible
With each result, keep the command, its window and `as_of`, the Sediment version, and the result's policy, Provenance, quarantine revision, and skip counts. To reproduce it later, you also need the database backup and the mirrors from that time.
