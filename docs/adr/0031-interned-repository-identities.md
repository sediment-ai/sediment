# ADR 0031 — Interned repository identities and evidence-based labels

Status: accepted; [ADR 0032](0032-fact-clocks-attestation-and-native-json.md) removes the observation's source Push.

Supersedes [ADR 0019](0019-repository-identity-and-renames.md). Amends
[ADR 0001](0001-facts-not-derived-state.md),
[ADR 0003](0003-database-enforced-fact-identity.md),
[ADR 0024](0024-targeted-commit-investigations.md),
[ADR 0027](0027-postgresql-without-superuser.md) and
[ADR 0030](0030-scoped-training-evidence.md).

## Context

ADR 0019 made a forge's repository ID the join key, so evidence survives a
rename. Six Fact tables each stored that identity as three text columns, or six
for pull requests. Three problems followed:

- Every identity question unioned seven table roles and grouped the whole
  organization. A 50,000-row cap then refused large organizations, even for one
  commit or one repository.
- The label was the smallest name in the alphabet. A rename from `acme/api` to
  `acme/web` kept showing `acme/api` forever.
- A pull request from a deleted fork has no head repository. The schema required
  one, so capture dropped the merge.

## Decision

### Select the forge from its signature

Each configured webhook secret binds one forge host. Verify it before reading
the payload and check nested identity URLs against that host (ADR 0018).
The same repository number on two hosts names two Repository identities.
A deleted fork leaves the head identity absent in merges and revisions.

### Store each identity once

`repositories` holds one immutable row per
`(org_id, provider, host, provider_repository_id)`. Its `repository_pk` is a
physical key. Push, CIOutcome, SessionCommitObservation, PullRequestMerge,
PullRequestRevision and RepositoryRename rows reference it through
`(org_id, repository_pk)`, so a Fact can't point to another organization's row.
Pull requests have a second, nullable reference for the head repository.

The writer inserts with `ON CONFLICT DO NOTHING`. After a conflict, a second
statement selects the row that won. Nothing updates an interned row. The insert
and the Fact share one transaction, so a refused Fact interns nothing.

A CI run or a rename delivery ID belongs to one repository within its forge
instance. The UNIQUE index covers one `repository_pk`, so it can't detect a
second repository that claims the same ID. Writers of one forge-scoped ID take a
transaction advisory lock and compare the retained Fact. A contradiction still
raises an identity conflict.

An interned row proves nothing by itself. Repository membership requires a
visible Fact at the read boundary, after Quarantine.

### Keep the key private

`repository_pk` depends on insertion order. It never leaves `FactStore`. Fact
models, Mirror paths, sort order, Policy inputs, reports and bundles use
`(org_id, provider, host, repository_id)`. Two databases with the same visible
Facts therefore produce the same bytes.

### Allow absent names and heads

`Push.repo` and `CIOutcome.repo` are null when the source sent no name. The
empty-string sentinel is gone. An explicit `head.repo: null` from GitHub leaves
all four head fields null and keeps the Fact. An omitted or malformed head still
declines. When a delivery repeats after the fork's deletion, the missing head
doesn't contradict the retained one.

### Read the evidence that a question needs

A scoped read starts from selected Facts, repositories or names. It follows
each repository to its visible names, and each name to every repository that
claims it, until nothing new appears. One Fact represents each repeated name.
The answer is complete for the selection, so a reused name stays ambiguous and
an unsafe Mirror refresh still declines. Unrelated repositories cost nothing,
and no cap applies.

A Derivation over the whole organization reads every visible source, because it
also counts the sources that it declines. It has no identity cap either. Bundles
keep a 50,000-row limit on both the writer and the reader against untrusted input.

### Label a repository from its renames

The label is for display. It never attaches evidence or selects a Mirror.

| Visible evidence | Label |
| --- | --- |
| One name | That name. |
| Renames that form one chain | The end of the chain. |
| Renames with distinct forge event times | The new name of the latest rename. |
| Both, and they disagree | Ambiguous. |
| Anything else, such as two names and no rename | Ambiguous. |

Capture time never orders names: a delayed Push with the old name can arrive
after the rename. An ambiguous label is the smallest name.
`RepositoryContext.ambiguous_labels` records these repositories, and the reader
logs the count.

### Carried forward from ADR 0019

These rules keep their meaning:

- Capture reads identity from the signed payload or the authenticated sender. It
  never infers identity from a clone URL, name, commit or Session.
- Different identities stay distinct when their names or Git objects match.
- Stable Mirror paths use the public identity. A path doesn't prove what a remote
  URL serves, so a competing claim on the name declines the refresh.
- A Session-to-commit observation carries its own identity. [ADR 0032](0032-fact-clocks-attestation-and-native-json.md)
  removed its source Push.
- Consumers qualify a complete CI run before they select commits.
- Missing or conflicting identity declines under a closed, counted reason.

### Require a fresh database

Migration `0018_repository_interning` recreates the six tables and moves no
data. It refuses a database that holds any Fact, Session or Quarantine record,
before any pending migration changes the schema. See
[Start fresh for migration 0018](../operate/maintain.md#start-fresh-for-migrations-0018-through-0022).

## Consequences

- Bundle v6 declares `scoped-repository-witnesses-v1`: the identities that its
  records name, and every claim on those names. It no longer lists unrelated
  repositories. Rebuild older bundles from Facts.
- Push, CIOutcome, pull request, Attributed completion, Rollout and RLVR schemas
  get new major versions. Published versions stay available.
- Reports can show a different repository name after a rename. Joins, scores and
  eligibility don't change.
- A scoped read still groups every Fact of a selected repository to find its
  names. An index that leads with `repository_pk` and the name can bound that
  work if one repository grows too large.

## Alternatives

- **Hash the identity into the key.** It avoids the second read, but it exposes a
  derived key that callers could start to depend on.
- **Update a current-name column.** It makes a mutable verdict out of arrival
  order, which ADR 0001 forbids.
- **Backfill existing databases.** No production deployment needs it before the
  schema stabilizes (#607).
