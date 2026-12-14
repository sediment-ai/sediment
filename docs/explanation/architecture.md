# Architecture

Sediment separates capture, evidence reads, Derivations, and exports inside the deployment boundary.

## Component and data flow

<!-- render: beautiful-mermaid -->

```mermaid
flowchart TB
  SRC(["EVIDENCE SOURCES<br/>Agents · gateways · forges · CI"])

  subgraph network["YOUR NETWORK"]
    CAP["CAPTURE<br/>Authenticate, validate, normalize"]
    FACTS["IMMUTABLE FACTS<br/>PostgreSQL Fact store"]
    READ["EVIDENCE READS<br/>Selected source parts<br/>for agent context"]
    DER["DERIVATIONS<br/>Facts, mirrors, policy<br/>Reports and training"]
  end

  SRC --> CAP --> FACTS
  FACTS --> READ
  FACTS --> DER
```

The [interactive architecture diagram](https://sediment.so/diagrams/architecture.html) shows the components that implement this flow. Each component links to its source code.

## Capture path

[Capture](how-capture-works.md) authenticates native events at `POST /v1/events`, vendor logs at `POST /v1/logs`, gateway callbacks, and forge deliveries. The model request travels through the gateway independently.

First-party zipapp hooks can queue prepared HTTP bodies in a private [SQLite delivery buffer](../capture/local-capture.md#preserve-prepared-payloads-through-outages). The buffer holds transport data only.

## Stored evidence

PostgreSQL stores append-only Facts. Each deployment scopes joins by `SEDIMENT_ORG_ID`. A single `RepositoryIdentity(provider, host, repository_id)` identifies the repository across renames. Names and shared commits cannot establish identity.

Git Mirrors supply branch and pull request history. A Push records a ref change. The Mirror supplies its diff.

## Derivation path

[Derivations](how-derivation-works.md) read visible Facts and stable Mirror inputs under a resolved Policy. The CLI runs local reports against the operator database connection. The API serves a [bounded subset](../operate/measure-agent-work.md#query-reports-over-http) through in-process thread pools.

## Export path

The [training guides](../exports/training-exports.md) map Attributed completions and Rollouts to consumer formats. Recovery derives commit pairs directly from Facts and Git evidence.

## Operational evidence reads

Operators can inspect exact parts of Inference calls. Retrieval tokens restrict [agent reads](../operate/resume-with-evidence.md) to granted Sessions. Neither path computes a training label.

Read and Mirror jobs have separate [execution limits](../operate/security.md#bound-api-work). A deadline can end a request while work still holds a slot.

## Network and trust boundaries

The API, PostgreSQL Fact store, git mirrors, Derivations, and exporters run inside your network. Developer machines, gateways, forges, and CI systems need an authenticated route to the capture endpoints.

Capture validates evidence at the ingest boundary. Basic redaction replaces high-confidence API keys and bearer credentials before PostgreSQL writes a Fact. Quarantine excludes an unsafe or incorrect Fact from later Derivations without mutating or deleting the Fact.

Sediment has no phone-home path. During installation, the installer and managed local PostgreSQL setup can download packages, host libraries, and PostgreSQL binaries. Operation without public network access requires dependencies prepared inside the perimeter. See [Limit network exposure](../operate/security.md#limit-network-exposure) for runtime network exposure.

During operation, optional repository mirrors connect to configured Git remotes. Internal forges, gateways, and CI systems can keep capture and mirror traffic inside your network. Evidence reads make no model call and add no outbound connection. If an agent sends captured content or an evidence packet to a model, its configured endpoint determines whether the content crosses the perimeter. Keeping the entire workflow internal also requires an internal model endpoint.
