# How Sediment works

Sediment connects coding-agent activity to later changes and continuous integration (CI) outcomes. One capture supports three tasks.

- [Evaluate agent work](../operate/measure-agent-work.md) through model outcomes, code retention, and rework reports.
- [Provide context to an agent](../operate/resume-with-evidence.md) by selecting captured Inference-call parts for a task continuation.
- [Build training datasets](../exports/training-exports.md) with evidence and Provenance attached to each row.

## Facts and Derivations

A Fact records an observation, such as an Inference call or a Developer decision. Developer Facts belong to a Session. PostgreSQL preserves the original evidence.

A Derivation interprets Facts under a Policy. Recomputing with the same inputs gives the same result. Changing a threshold can change the interpretation of past work without changing a Fact.

```mermaid
flowchart TB
  subgraph facts["Facts — stored, immutable"]
    direction TB
    C[inference calls]
    D[decisions]
    E["Edit observations<br/>+ external line counts"]
    R[Retry linkages]
    P[Pushes + commits]
    CI[CI outcomes]
  end
  subgraph derived["Derivations — computed, never stored"]
    direction TB
    COR[Attribution]
    SUR[edit retention scoring]
    LC[Attributed completions]
    RO[Rollouts]
  end
  C --> COR
  P --> COR
  E --> SUR
  SUR --> LC
  COR --> LC
  D --> LC
  CI --> LC
  C --> RO
  CI --> RO
  LC --> B[Derived bundle]
  RO --> B
  B --> X[DPO / SFT / diff-SFT rows]
  B --> Y[RLVR tasks + trajectories]
  CI -. "Recovery · ADR 0004" .-> Z[Recovery rows]
```

A late CI outcome changes which evidence a run can see. The arrival order of the same Facts cannot change the verdict.

[Quarantine](../operate/maintain.md#quarantine-captured-data) appends an exclusion or release. The Fact remains available for audit.

## Attribution between inference calls and commits

[Attribution](attribution.md) estimates which call produced a file change. An observed Session narrows the candidates. A similarity match alone offers weaker evidence.

## Edit retention before commit

An accepted edit can disappear before commit. [Edit retention](how-capture-works.md#edit-retention-and-external-deltas) compares the applied text with a later observation. A lower score can reflect another agent edit.

## Canonical artifacts

An **Attributed completion** groups one Inference call with resolved evidence such as decisions, retention, and CI results.

A **Rollout** preserves the ordered Turns of a Session. A break in conversation continuity starts a separate Segment.

`sediment derive` freezes both artifacts in a [bundle](how-derivation-works.md#the-canonical-bundle). Reports and exports leave the Fact store unchanged.

[Recovery](../exports/recovery.md) uses a pair of commits. Neither canonical artifact represents that unit.

## Evidence by training objective

A developer can approve a change that fails CI. A passing check can cover unrelated code. Each [training objective](../exports/training-exports.md) chooses a versioned Evidence recipe and records the evidence that supports each row.

A CI pass establishes only that a particular Verifier passed. Missing evidence stays absent. Skip counts explain exclusions.

See [architecture](architecture.md) for system boundaries and [capture](how-capture-works.md) for privacy limits.

## Where the design is written down

The [architectural decision records](../adr/) contain the binding decisions and record what we rejected. The [domain context](../../CONTEXT.md) defines Sediment's vocabulary.
