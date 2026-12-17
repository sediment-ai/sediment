# Inference call storage

## Decision criteria

Require 30% lower total schema growth for a new codec or table, at most
15% lower ingest throughput, 10% higher metadata p95 and 20% higher
point p95 against the same fresh control. Investigate any backup or
restore regression. Require bounded memory, equivalent evidence and
durability and no new service. Treat noisy microbenchmarks as screening
evidence only. Require representative replication before adoption.
