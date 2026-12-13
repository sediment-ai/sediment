# Statistics semantics

`sediment report model` prints rates, Wilson confidence intervals, and two-arm
comparison p-values. `sediment report compute` prints median duration
differences with fixed-seed bootstrap intervals. This playbook is authoritative
for what each statistic does and doesn't license a reader to conclude. Change a
statistic's behavior and you change a claim on this page, so update both in the
same pull request.

Calibration, sensitivity, and dataset diagnostics partition rows by
`recipe_id`, integer `recipe_version`, and label or eligibility source. A
pooled result would misdescribe heterogeneous evidence, so these tools never
produce one. Consumers must preserve the strata for statistics or weights.

## The caveat that outranks every number

**This is observational, not a controlled experiment — and statistical
significance doesn't change that.** Nothing holds task difficulty,
developer, repo, or time-of-day constant across the arms. The report
can't warn you when one arm skews harder.

A p-value from `--compare` answers one question: is this gap larger than pure
sampling noise predicts? The null hypothesis has nothing to say about
confounding. A p<0.001 on a badly confounded comparison is at most evidence
that *some* difference between the arms is real.

Read a gap as "a difference existed under these real, uncontrolled conditions,"
and a low p-value as "worth investigating further" — check traffic
comparability, read the Attribution-share section, and consider a longer or
re-randomized window. Never read it as "the model caused this and the math
proves it."

Assignment is per-request, not per-user. LiteLLM's weighted router picks a
deployment on every request, so one developer's — or one Session's —
completions can land on either model. Sediment reports whichever model served
each completion. If mid-task switching confounds the comparison you want, pin
assignment upstream.

Factual CI comparisons use qualified Session-to-commit observations through the
boundary. A model label identifies calls inferred within that Session, not
causal effects on CI. `session_commit_unobserved` counts missing edges. Direct
decisions and labeled Attribution coverage remain available
([ADR 0014](../adr/0014-factual-outcomes-and-training-evidence.md)). Repository
trial keys include organization and provider identity. Renames retain one trial;
reused names never pool lifetimes. Complete CI run qualification precedes
cohort, model, and commit selection, so omitted early failures can't make a
retry look clean. The report preserves source, run, and commit skip counts as
separate units.

## What the Attribution rate under-counts

`attribution_rate` is a lower bound. A completion that genuinely shipped but
was heavily hand-edited before commit can fall under the jaccard threshold and
never become an Attributed completion, even though the work landed.

The under-count runs the same direction for every model, which is why the
number works for an A/B comparison and not as an absolute retention figure. The
report's git-notes Attribution share sizes the Jaccard fallback. A lower share
means more token-overlap matches carry a similarity discount in downstream
Confidence.

Attributed inference calls cluster within Sessions. The denominator is
per-completion. A Session's completions aren't independent — developer style,
task difficulty, and repo carry across them. The report applies no
cluster-aware correction, so treat p-values and intervals over attribution
counts as somewhat optimistic. The commit grain fixes `ci_pass_rate`'s
pseudo-replication. Commit-level trials cluster within Sessions too.

## The z-test, Cohen's h, and the interval

Stdlib only (`math`, `statistics.NormalDist`; no scipy). Per metric,
`difference = p_a - p_b`, positive meaning MODEL_A's rate is higher. Cohen's h
is the standardized effect size for two proportions — `|h|` near 0.2/0.5/0.8
reads small/medium/large as interpretation aids rather than product thresholds.

Two standard errors appear deliberately. The null estimates one shared
proportion, so the z-statistic and its two-tailed p-value use the **pooled** SE.
The 95% confidence interval isn't conditioned on the null, so it uses the
**unpooled** SE. Both formulas live in
`packages/export/sediment_export/significance.py`.

The report handles two edges rather than hiding them. **n=0 in either group**
reports "insufficient data" explicitly — a model with no window traffic isn't
an error. **n below 30** runs the same z-test, annotated "small n, less
reliable." When both arms share a boundary outcome (all pass or all fail),
the pooled SE collapses to zero and the test returns `z=0.0, p=1.0`.

## Corrections, and the one you make yourself

Within one `--compare` call, the report judges its two-test family (CI pass
rate and Attribution rate) against nominal alpha=0.05 and Bonferroni-adjusted
0.025 alongside the raw p-value: `sig=corrected` clears both, `sig=raw_only`
clears only raw 0.05.

**Across time, correction is on you.** Bonferroni controls the family inside
one call, not the practice of re-running the same comparison as more
completions arrive. Re-running until a p-value crosses a threshold inflates the
false-positive rate beyond nominal alpha. Pre-commit the sample size or time
window, run the comparison once, and read that result.

## Where this is implemented

`sediment_export.significance` (`cohens_h`, `two_proportion_z_test`,
`compare_models`, `bootstrap_median_difference`) and
`sediment_export.outcome_report` (`wilson_score_interval`,
`build_stratification_checks`).

`bootstrap_median_difference` serves the compute report's durations, which are
continuous and skewed, so neither a two-proportion test nor a mean fits. It
sorts its inputs before a fixed-seed percentile bootstrap, flags `small_n`
below 30 per arm, and returns no interval below two observations. Compute
comparisons stay within one Allocation source. Only `randomized` assignment
supports a causal reading, because an agent asks for more compute on harder
tasks ([ADR 0029](../adr/0029-compute-allocation-facts.md)).
