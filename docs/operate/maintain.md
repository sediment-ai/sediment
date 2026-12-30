# Maintain a deployment

Run Compose from the deployment checkout. For database checks and Quarantine,
use the [operator shell](deploy.md#set-up-an-operator-shell).

## Upgrade Sediment

1. Check the [changelog](../../CHANGELOG.md) and [verify the release](security.md#verify-a-release).
2. [Restore a backup](#back-up-and-restore) in isolation. Rehearse and time
   the migration. Index builds can block reads and writes. Check the
   versions below before scheduling downtime.
3. Pause capture, drain replay workers and stop the API and gateway.
   Record `sediment facts` in the operator shell. Preserve `.env` and volumes.
4. Check out the approved commit. [Rebuild](deploy.md#start-the-api-and-database)
   and [verify](deploy.md#verify-the-deployment). Never run an older API
   against the migrated database.
5. Compare Fact counts. Restart the gateway, [update clients](../capture/local.md#install-capture)
   with their original options, resume replay and verify a real Session.

### Move off the bootstrap URL

Before restarting a legacy bare service, [provision separate roles](deploy.md#bare-hosts-and-ec2)
with the administrator connection. Save the three role passwords privately.
Replace `SEDIMENT_BOOTSTRAP_DATABASE_URL` in the service environment with
the migrator and runtime URLs.

### Start fresh for migrations 0018 through 0022

Migration 0018 changes how Sediment stores Repository identities. Migration 0019
adds receipt times and verified sources that earlier Facts never recorded.
Migration 0020 retains only Session identities and removes runtime update grants.
Migration 0021 records whether a call reference names a model call or a tool
call, and who refused an edit. Earlier Facts never recorded either.
Migration 0022 separates gateway identities and preserves rejected edit context.
All five migrations require an empty database. `sediment db upgrade` refuses a
database that holds Facts, Sessions or Quarantine records, and changes nothing.

Upgrade the server and every capture client together. The server skips
decisions, edits and refusals from earlier clients as `invalid_event`.

1. [Back up](#back-up-and-restore) the database. Keep the earlier release to
   read it.
2. Create an empty PostgreSQL 17 database. On bare hosts, create one and
   [provision its roles](deploy.md#bare-hosts-and-ec2). With Compose, stop the
   stack and set a new `COMPOSE_PROJECT_NAME`. Compose then creates new volumes
   and keeps the earlier ones.
3. [Start the new release](deploy.md#start-the-api-and-database). Expect zero
   counts from `sediment facts`.

Rebuild bundles after new capture. This release refuses bundles before v10.

### Upgrade to migration 0023

Migration 0023 adds `tool_call_observations` and keeps existing Facts. An earlier
API holds unmatched tool decisions in memory and loses them when it stops. Let
running Claude Code and Codex tool calls finish before you upgrade. Downgrading
isn't supported.

## Rotate credentials

Edit the private Compose `.env` or the stopped bare service's `server.env`.

- **Machine** — Replace the `token` in its `ingest:client` entry in `SEDIMENT_INGEST_TOKENS` or remove it
  to revoke access. Retire `SEDIMENT_API_BEARER_TOKEN` after legacy clients migrate.
- **Gateway** — Keep the `gateway` entry’s `token` and `SEDIMENT_GATEWAY_INGEST_TOKEN`
  in sync. Update the callback and replay worker.
- **Operator** — Rotate `SEDIMENT_OPERATOR_TOKEN` separately.

Run `docker compose up -d --no-deps api` or restart the bare service.
On affected machines, clear stale `SEDIMENT_INGEST_TOKEN` or
`SEDIMENT_SESSION_TOKEN` overrides before logging in again. For capture,
[reinstall](../capture/local.md#install-capture) with the same options
and restart agents.

**Database passwords** require stopping writers, changing role secrets and
rerunning provisioning before restart. Update bare-host connection URLs.
Editing `POSTGRES_PASSWORD` alone won't change an initialized database.

## Back up and restore

Generate an [age identity](https://github.com/FiloSottile/age) on a separate
recovery machine. Keep the private key there. On the deployment host, set
`BACKUP_RECIPIENT` to the public recipient. Stream the dump into encryption.

```bash
(
  set -euo pipefail
  umask 077
  install -d -m 700 "$HOME/sediment-backups"
  backup="$HOME/sediment-backups/sediment-$(date -u +%Y%m%dT%H%M%SZ).dump.age"
  set -o noclobber
  if ! docker compose exec -T postgres sh -ec \
    'PGPASSWORD="$POSTGRES_PASSWORD" exec pg_dump -U sediment -d sediment --format=custom' \
    | age --recipient "${BACKUP_RECIPIENT:?Set the recovery public recipient}" > "$backup"; then
    echo 'Backup failed. Inspect and remove the incomplete encrypted file.' >&2
    exit 1
  fi
  test -s "$backup"
  ls -l "$backup"
)
```

Discard incomplete dumps. Store the archive off-host (mode `0600`). Separately
encrypt configuration, credentials, Mirrors and required exports. On bare
hosts, use `pg_dump --format=custom` as the migrator. Never copy a running
PostgreSQL data directory.

### Test the restore

On the recovery host, use the original Sediment revision. Decrypt there.
Keep test roles and credentials off production. Don't touch the original
database — live roles gain no access to the copy.

1. As administrator, create an empty database. Set `SEDIMENT_MIGRATOR_ROLE`,
   `SEDIMENT_RUNTIME_ROLE` and `SEDIMENT_OPERATOR_ROLE` to distinct test
   names. Run `sediment db provision --print-sql --database <copy>`, apply
   the SQL and set each test role's password.
2. As the test migrator, run [`pg_restore`](https://www.postgresql.org/docs/17/app-pgrestore.html)
   with `--exit-on-error --no-owner --no-privileges` against the copy.
3. Keep the test role names. Point `SEDIMENT_MIGRATOR_DATABASE_URL` at the
   copy. Run `sediment db upgrade` and expect
   `grants applied and roles validated`.
4. In the test operator shell, point `SEDIMENT_DATABASE_URL` at the copy
   and set `SEDIMENT_ORG_ID` to the original organization. Check
   `sediment db status` for `at_head`. Compare `sediment facts` and
   `sediment quarantine-log --all` with the original.
5. Record recovery time. Drop only the test database and test roles.

## Monitor the deployment

Check service restarts, API errors, backup results, `sediment facts` and
`sediment report model`. Alert before PostgreSQL, Mirror or staging storage
fills. Facts and Mirrors never expire. The Mirror worker needs 1 GiB free
and enforces no quota.

### Plan for tool-call growth

Claude Code edits and Codex edits or shell commands each add up to two rows to
`tool_call_observations`. In a synthetic PostgreSQL 17 sample with short inputs, a
shell command took about 2.1 KB and an edit about 2.9 KB, including indexes. Patch
and file text adds to that. Rows never expire, so watch the table with your volume.

A bounded report or bundle stops at 200,000 halves in its Sessions. The decision
limit applies as each verdict expands into files. A read of selected tool inputs
and raw records stops at 256 MiB. If a read exceeds a limit, narrow its scope.

## Quarantine captured data

**Rotate exposed secrets immediately.** Basic redaction can miss secrets.
Quarantine hides Facts from new reports, evidence reads, Recovery exports
and fresh `sediment derive`. Rows stay on disk. Existing bundles and
`--from` exports stay unchanged until you rebuild.

Preview the affected calls before applying any change.

```bash
sediment quarantine-inference-calls --session-id '<Session ID>' --reason '<reason>'
```

Check the count, organization and filters. Repeat with `--apply`, then check
`sediment quarantine-log` and `sediment facts`. Newly hidden calls reduce
the visible count while the total stays fixed. For one Fact,
[`sediment quarantine`](../reference/cli.md#sediment-quarantine) and
[`sediment release`](../reference/cli.md#sediment-release) take effect
immediately. Use `--table` and `--fact-id` to label their inputs. Give a
reason without sensitive content. The audit log retains it even if the
Fact is missing. Set `FACT_ID` to a verified Inference call ID and `REASON`
to your audit reason before using the examples in command help. If you
name the table with `--table`, a single positional argument supplies the
Fact ID.

If you hide only some Edit observations for a file in a Session, exclude
that file and Session from external-change comparisons. Missing windows
can't be reconstructed.

## Preview Mirror cleanup

In the [operator shell](deploy.md#set-up-an-operator-shell), confirm the
organization and Mirror path. Substitute your organization for `acme`.

```bash
sediment mirror-gc --org acme --retention-days 90
```

Review each `would remove` row. Check for quarantined recent Pushes,
which can make a Mirror look older. **Adding `--apply` deletes eligible
Mirror directories.** It checks eligibility again. Run the preview again
afterward to verify the remaining Mirrors.

For `--json`, check `dry_run` on each row. An action of `removed` means
eligible when `dry_run` is true. An empty array means no Mirrors were found.

## Troubleshoot

For startup failures, check `docker compose logs postgres migrate api`.
If `/health` passes but data is missing, [check a Session](../capture/local.md#verify-capture),
webhook deliveries and [queued payloads](../capture/local.md#preserve-prepared-payloads-through-outages).

## Tear down the deployment

[Remove managed capture](../capture/team.md#remove-managed-capture) and
[local hooks](../capture/local.md#uninstall-capture). Disable ingress.
Stop Compose with `docker compose --profile https --profile operator down`.

**Adding `--volumes` permanently deletes Facts, Quarantine history and
other volume contents.** Verify the project and secure backups first.
On bare hosts, stop the supervisor before dropping the dedicated database
and roles. Apply retention rules to files, exports and backups separately.
