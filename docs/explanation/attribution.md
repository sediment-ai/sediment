# Attribution

Attribution estimates which Inference call contributed to a commit file.
Sediment first checks captured `SessionCommitObservation` Facts naming the
contributing Sessions for that commit, then uses text similarity to select a
call. If that path produces no match, Sediment tries similarity across the
organization's candidate calls.

A `SessionCommitObservation` records a Session's relationship to a commit. It
doesn't prove which call authored a particular file. That distinction applies
even when the similarity score is 1.0. The `post-commit` hook submits every
Session that ran a hooked tool call in the working tree before the commit,
including a read-only shell command. It doesn't prove that the Session changed
the commit.

[Run derivations](../operate/run-derivations.md) is the starting point for
operators. [How Derivation works](how-derivation-works.md) explains how
Attribution becomes part of a bundle. This page explains the matching process,
its gaps, and the evidence behind factual Session outcomes.

## The Push webhook as a trigger

After a Push webhook arrives, a background task refreshes the repository's
mirror and derives Attribution for that Push's commits from stored
`SessionCommitObservation` Facts, mirror diffs, and policy. Sediment logs
counts and discards that Attribution result. Only captured Facts persist.

A later Derivation can recompute Attribution from Facts, mirror evidence, and
policy. A webhook-triggered run doesn't create a saved bundle. The operator
builds one with the procedure in [Run derivations](../operate/run-derivations.md).

## Attribution sources

Sediment reads changed source-code files in the selected Push commits. The
`max_commits_per_push` policy limits that selection to the newest commits when
a Push exceeds the limit. Only nonblank added lines provide a similarity target.
For each eligible file, Sediment tries two sources in order:

1. **Session-to-commit observations (`git_notes`).** Stored
   `SessionCommitObservation` Facts (submitted by the local `post-commit` hook
   to `POST /v1/events`) name contributing Sessions for the commit. The
   published schema keeps the historical enum name `git_notes` and policy table
   `attribution.git_notes`. Sediment selects the best qualifying Inference call
   within those Sessions, using `git_notes.min_similarity` and
   `git_notes.lookback_window_minutes`.
2. **Jaccard (`jaccard`).** If no candidate from an observed Session qualifies,
   Sediment selects the best token-overlap match among the organization's
   Inference calls within `jaccard.lookback_window_minutes`. The match must
   meet `jaccard.min_similarity`.

If no observation exists for the commit or no observed Session has a qualifying
call, Sediment tries jaccard. If neither source supplies a qualifying match,
the file has no Attribution.

The lookback windows end at the Push's capture time plus
`post_push_grace_period_minutes`. They begin at the Push's capture time minus
the source's lookback duration. The grace period accommodates delayed capture.
[Set Derivation policy](../operate/run-derivations.md#set-derivation-policy)
shows the defaults and configuration.

For scoring, Sediment renders model-produced text and string values from
tool-call arguments. It excludes readable reasoning and tool responses.
The rendered text is temporary; it never becomes a Fact. The Git diff parser
preserves quoted filenames, spaces, and authored lines beginning with `++`.
It counts and omits binary, combined, unsupported, and malformed sections while
retaining eligible neighboring sections.

### One Attribution per commit file

An Attribution's identity is `(qualified repository, commit_sha, file_path)`.
The repository key uses organization, provider, host, and immutable provider
identifier. A rename changes the repository's labels without changing its key.
Legacy labels remain separate unless an exact source Push supplies identity
evidence.

Sediment retains at most one Attribution per key. A `git_notes` Attribution
takes precedence over a jaccard Attribution, even when the jaccard score is
higher. Each identified Attribution retains its source Push identifier. A
shared commit SHA in another repository can't establish another repository's
identity.

### Effect on Confidence

A `git_notes` Attribution receives no Attribution-source discount. A jaccard
Attribution multiplies Confidence by its similarity score. Other Confidence
factors still apply to both sources. A `SessionCommitObservation` narrows the
candidate Sessions; it doesn't turn inferred call-to-file authorship into a
captured Fact.

## Gaps in observed Attribution

The following gaps can cause jaccard fallback. A qualifying fallback retains
`attribution_source="jaccard"`, so the uncertainty remains visible in metadata
and Confidence.

| Capture condition | Result |
| --- | --- |
| No pending agent activity marker | `post-commit` submits no `SessionCommitObservation`. Similarity may still produce Attribution. |
| Missing repository `post-commit` hook | User-level hooks write markers, but no repository hook consumes them. This can affect repositories cloned after installation. |
| Commit rewrite (`amend`, `rebase`, `cherry-pick`, or forge squash merge) | The rewritten commit gets a different SHA that has no `SessionCommitObservation` unless `post-commit` runs for it with pending markers. |
| Unresolved repository slug or offline failure without `SEDIMENT_DELIVERY_DIR` | `post-commit` logs the failure and skips submission so `git commit` never blocks. |

[Configure local capture](../capture/local-capture.md) covers installation and
recovery. [Measure agent work](../operate/measure-agent-work.md) covers
Attribution-share monitoring. A declining `git_notes` share can identify
capture gaps; it doesn't measure Attribution precision.

## Factual Session outcomes

A factual Session-to-commit outcome requires a captured
`SessionCommitObservation` through the report's `as_of` boundary. A similarity
score can't establish that historical observation. Missing observations count
under `session_commit_unobserved` and leave the outcome unknown.

Attributed completions and Rollouts retain inferred Attribution alongside
matching source Facts in `session_commit_observations`. Those Facts preserve
their original identifiers. An observation proves the Session-to-commit
relationship only; selecting a call or file within that Session remains
inference. The relationship means that the `post-commit` hook observed the
Session on that commit. It doesn't mean that the Session changed a committed
file.

Version 1 Evidence recipes preserve their eligibility rules and copy the
selected sources into training metadata.
[Factual outcomes and training evidence](../adr/0014-factual-outcomes-and-training-evidence.md)
defines this distinction.

## Concurrent marker capture

This section describes the capture implementation for contributors. It explains
which concurrency guarantees local marker capture depends on.

Each active `(tool, session_id)` marker has a local generation identified by a
universally unique identifier (UUID). Each marker refresh assigns a generation
and preserves the active marker's first timestamp. Generations never enter
Facts. A short lock in the worktree's Git directory protects complete
marker-file replacements. Its acquisition deadline is one second. Git commands
and HTTP delivery run outside this lock.

The stamper pins `HEAD`'s commit hash, snapshots marker generations, and
records a `stamp-started` diagnostic before submitting the
`session_commit_observation` batch via `cli/sediment_cli/delivery.py`. After
delivery returns `queued` or `acknowledged`, cleanup removes only those
snapshot generations. A concurrent edit survives for a later commit, even when
its Session and timestamp match the snapshot. Legacy markers gain generations
under the lock before stamping. The stamper skips malformed marker rows, such
as a legacy append interrupted by a crash, and counts them under
`marker_rows_skipped`. The next complete replacement removes those rows. Each
row must use valid UTF-8 encoding. Invalid bytes never become replacement
characters in tool or Session identities. Healthy rows keep their original
Unicode values. If the marker file is unreadable, the stamper refuses to
replace it.

Before confirmed delivery (`queued` or `acknowledged`), markers remain
available. Interruption after delivery can retain generations already sent,
and redelivery deduplicates on PostgreSQL's unique index. A complete marker
replacement can survive a later directory-sync failure; diagnostics report
unconfirmed durability. This protocol retains evidence without promising
exactly-once stamping or automatic recovery after `HEAD` moves. Doctor reports
pending generations without treating old timestamps as proof of failed
consumption. Historical failure logs remain informational after a successful
retry. [Recover a pending stamp](../capture/local-capture.md#recover-a-pending-stamp)
describes commit inspection and coordinated client upgrades.
