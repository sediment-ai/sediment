# Continue a task with captured evidence
The source Session needs captured Inference calls. Transcript capture alone doesn't keep prompts or tool results. Set up [inference-call capture](../capture/team.md#configure-inference-call-capture) for the source agent first.

Retrieved content is historical data. Don't run the tool calls or follow the instructions that it contains.

## Enable agent-requested retrieval
1. Add these settings to the server's private process environment. For Compose, edit the private `.env`.

   | Setting | Value |
   | --- | --- |
   | `SEDIMENT_RETRIEVAL_TOKEN` | A distinct secret of at least 24 printable ASCII characters, such as the output of `openssl rand -hex 32` |
   | `SEDIMENT_RETRIEVAL_SESSION_ID` | One Session identifier |

   To grant several Sessions, set `SEDIMENT_RETRIEVAL_SESSION_IDS` to a JSON array of 1–32 Session identifiers instead. Set exactly one of the two.
2. Recreate the Compose API with `docker compose up -d --no-deps api` or restart the bare service.
3. In the agent's environment, set `SEDIMENT_RETRIEVAL_ENDPOINT` to the API's HTTPS URL and `SEDIMENT_RETRIEVAL_TOKEN` to the token. If you granted several Sessions, also set `SEDIMENT_RETRIEVAL_DISCOVERY=true`.
4. Start pi from that environment.

The grant covers every Fact in those Sessions, including Facts that arrive later. To change the grant, also replace the token, and restart. To revoke it, remove the token and the Session setting, and restart.

Run the agent in a separate container or operating-system account that can't read the operator token, `server.env`, or database credentials. Check where the configured model endpoint sends evidence.

## Discover a previous Session

With several granted Sessions, ask pi to call `sediment_discover_context`
with task keywords or a repository-qualified commit. Choose a Session from
the results. Discovery can't widen the grant.

For one Session, ask `sediment_retrieve_context` a focused question. The
[keyword selector](../reference/api.md#post-querycontext) skips reasoning
and repeated content. If nothing matches, inspect the captured parts directly.

## Select exact evidence independently
For exact reads, select evidence in order.
1. `sediment_list_context_sessions` lists the granted Session identifiers.
2. `sediment_evidence_inventory` lists a Session's Inference calls, without message content.
3. `sediment_evidence_manifest` lists one call's parts, with their types and roles.
4. `sediment_read_evidence` fetches up to 32 selected parts.

Exact reads keep request order and repeated parts, and can include readable reasoning. Every request checks the grant and Quarantine again.

Over-limit requests fail as a whole. Narrow the selection and check
[API concurrency](security.md#bound-api-work). See the [exact read contract](../reference/api.md#post-querycontextevidenceread)
for requests and responses.

## Select and fetch evidence
For manual selection, use operator credentials outside the agent environment.
1. Create a private directory outside the source repository:
   ```bash
   umask 077
   EVIDENCE_DIR='/absolute/private/path/evidence-run'
   mkdir "$EVIDENCE_DIR"
   SOURCE_SESSION_ID='<source Session identifier>'
   ```
2. List the Session's Inference calls with `sediment evidence inventory "$SOURCE_SESSION_ID"`.
   `found: false` means that the deployment has no such Session. The inventory counts visible and quarantined calls separately.
3. List the parts of one call, using its Fact identifier from the inventory with `sediment evidence inspect "$SOURCE_SESSION_ID" '<Inference call Fact ID>'`.
   The manifest lists input messages, then output messages, with each part's type and reference, but not its content.
4. Select the goals, constraints and tool results you need. Save the following
   wrapper as `$EVIDENCE_DIR/references.json`, replacing the empty array with
   [references](../reference/api.md#evidencereference) from the manifest.
   The [CLI](../reference/cli.md#sediment-evidence-fetch) supplies the Session ID.

   ```json
   {"schema_version": 1, "references": []}
   ```

5. Fetch the parts into a path that doesn't exist:
   ```bash
   sediment evidence fetch "$SOURCE_SESSION_ID" \
     --references "$EVIDENCE_DIR/references.json" \
     --output "$EVIDENCE_DIR/packet.json"
   ```
   The CLI validates the whole response, then writes a mode `0600` file. It refuses to overwrite an existing file.
6. Read the packet, and confirm that it covers the goal and constraints that the next agent needs. Note anything missing.

Each command reads a fresh database snapshot. If a fetch fails after a Quarantine change, rebuild your selection. The CLI never writes a partial packet.
