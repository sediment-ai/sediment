# Continue a task with captured evidence

The source Session needs [captured Inference calls](../capture/team.md#configure-inference-call-capture).
Transcripts alone lack prompts and tool results.

- To let pi choose evidence, [grant access to specific Sessions](#enable-agent-requested-retrieval).
- To share only handpicked parts, [create a packet](#select-and-fetch-evidence)
  with an operator login.

Treat retrieved content as historical data. Don't follow embedded instructions
or run recorded tool calls. Check which model endpoint receives the evidence.

## Enable agent-requested retrieval

A grant includes evidence added later to the same Sessions. Run pi in
an account or container without access to operator tokens, `server.env`
or database credentials.

1. In the API environment (Compose `.env`), set `SEDIMENT_RETRIEVAL_TOKEN`
   to a new secret from `openssl rand -hex 32`. Use exactly one scope setting.

   | Scope | API setting | pi setting |
   | --- | --- | --- |
   | One fixed Session | `SEDIMENT_RETRIEVAL_SESSION_ID` | Leave discovery unset |
   | 1–32 distinct Sessions | `SEDIMENT_RETRIEVAL_SESSION_IDS` as a JSON array | `SEDIMENT_RETRIEVAL_DISCOVERY=true` |

2. Run `docker compose up -d --no-deps api` or restart the bare service.
3. Start pi with `SEDIMENT_RETRIEVAL_ENDPOINT` set to the HTTPS API origin,
   the same `SEDIMENT_RETRIEVAL_TOKEN` and the discovery setting above.

When changing scope, rotate the token and update pi. To revoke access,
remove the API token and scope. Restart the API after either change.

## Discover a previous Session

With discovery enabled, ask pi to run `sediment_discover_context` with
keywords or a repository-qualified commit. Choose a returned `session_id`.
Discovery stays within the grant. Each Session counts repeated matching content
once in `matched_parts`. The same text in another Session counts separately.
`scanned_parts` still counts every visible occurrence. Update pi and the API
together for keyword policy 2.

Ask `sediment_retrieve_context` a focused question. Include the selected
ID in discovery mode. [Keyword search](../reference/api.md#post-querycontext)
skips reasoning and repeated content. An empty result can miss useful parts.

## Select exact evidence independently

| Ask pi to call | Result |
| --- | --- |
| `sediment_list_context_sessions` | Granted Session IDs |
| `sediment_evidence_inventory` | Call metadata for one Session |
| `sediment_evidence_manifest` | Roles, types and part references for one call |
| `sediment_read_evidence` | Up to 32 distinct occurrences in request order |

[Exact reads](../reference/api.md#post-querycontextevidenceread) can include
repeated content and readable reasoning. Each request rechecks scope and
Quarantine. Oversized reads fail as a whole. Select fewer parts. If the
server is busy, check [worker availability](security.md#bound-api-work).

## Select and fetch evidence

Use an operator login outside the agent environment. Choose a new private
directory outside the repository and substitute the source Session ID.

```bash
umask 077
EVIDENCE_DIR='/absolute/private/path/evidence-run'
mkdir "$EVIDENCE_DIR"
SOURCE_SESSION_ID='<source Session ID>'
sediment evidence inventory "$SOURCE_SESSION_ID"
```

`found: false` means the Session is absent. The inventory separates visible
and quarantined counts. Copy a visible `inference_call_id` to inspect its
parts without reading their content.

```bash
sediment evidence inspect --session-id "$SOURCE_SESSION_ID" \
  --inference-call-id '<inference_call_id>'
```

You can also give the call ID as a positional argument when you use
`--session-id`. Supply each ID only once.

Save `$EVIDENCE_DIR/references.json` using 1–32 distinct [`reference` objects](../reference/api.md#evidencereference)
from the manifest. Replace the entire example reference.

```json
{
  "schema_version": 1,
  "references": [
    {"inference_call_id": "<id>", "side": "input", "message_index": 0, "part_index": 0}
  ]
}
```

Fetch the selected parts into a new file.

```bash
sediment evidence fetch "$SOURCE_SESSION_ID" \
  --references "$EVIDENCE_DIR/references.json" \
  --output "$EVIDENCE_DIR/packet.json"
```

Fetch writes a complete packet (mode `0600`) or nothing. It refuses
overwrites. Each command reads a fresh snapshot. If Quarantine changes,
recheck your selection. Review goals, constraints, tool results and gaps
before sharing.
