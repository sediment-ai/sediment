# Maintain a deployment

Run Compose commands from the deployment checkout. Use the
[operator shell](deploy.md#set-up-an-operator-shell) for database reads
and Quarantine. See the [CLI reference](../reference/cli.md) for options.

## Upgrade Sediment

1. Review the [changelog](../../CHANGELOG.md) and [verify the release](security.md#verify-a-release).
2. [Back up and restore](#back-up-and-restore) on an isolated copy. Time the migration there. Index builds can block reads and writes. Check [repository identities](#prepare-for-migration-0016) before migration 0016.
3. Pause capture, drain replay workers and stop API and gateway services. Preserve `.env` and all volumes. For legacy bare hosts, [move off the bootstrap URL](#move-off-the-bootstrap-url).
4. Check out the approved commit and repeat the [build and verification](deploy.md#start-the-api-and-database). Never start an older API against a migrated database.
5. Compare Fact counts, restart the gateway, then [update clients](../capture/local.md#install-capture) with their existing options. Resume replay and verify a real Session.

### Move off the bootstrap URL

For a legacy bare service, save the three generated role passwords privately.
[Provision separate roles](deploy.md#bare-hosts-and-ec2) with the administrator
connection. Replace `SEDIMENT_BOOTSTRAP_DATABASE_URL` in the service environment
with the migrator and runtime URLs before restarting.

### Prepare for migration 0017

Migration 0017 indexes Session-to-commit observations by organization,
Session and capture time. Schedule a maintenance window for the index build.
It blocks writes to that table until the upgrade transaction commits.

### Prepare for migration 0016

Check Pushes, CI outcomes, pull request merges and revisions, and Session-to-commit
observations for schema version 2 and complete Repository identities. Include
pull request head identities. If any are missing, stop and archive the database.
Prepare a separate copy with verified forge IDs. Never infer IDs from names or URLs.

## Rotate credentials

Edit the private Compose `.env` or the stopped bare service's `server.env`.
Replace only the affected machine entry in `SEDIMENT_INGEST_TOKENS` or
remove it to revoke access. Retire `SEDIMENT_API_BEARER_TOKEN` once all
legacy clients migrate. Rotate `SEDIMENT_OPERATOR_TOKEN` separately.

Recreate the API with `docker compose up -d --no-deps api` or restart the
service. Repeat login on affected machines. For capture, reinstall with
the original options and restart agents. Refresh affected gateways too.

For database passwords, stop writers, update role secrets and rerun provisioning
before restarting clients. On a bare host update the corresponding connection
URLs. Changing `POSTGRES_PASSWORD` in a file alone can't rotate an initialized
database.

## Back up and restore

On a separate recovery machine, generate an [age identity](https://github.com/FiloSottile/age). Keep its private key off the deployment host. Put only its public recipient in `BACKUP_RECIPIENT` on that host. In Bash, stream a PostgreSQL custom archive directly into encryption:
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
    echo 'Backup failed; inspect and remove the incomplete encrypted file.' >&2
    exit 1
  fi
  test -s "$backup"
  ls -l "$backup"
)
```
Keep the mode-0600 encrypted backup off-host. Reject incomplete pipelines. `pg_dump` excludes Mirrors and exports.
Save a separate encrypted copy of credentials, configuration, Mirrors and
required exports. On bare hosts use `pg_dump --format=custom` as the migrator.
Never copy a running PostgreSQL data directory.

Test on a separate recovery host using the original revision. Decrypt the
archive there. Keep recovery credentials separate from production.

1. As the database administrator, create a separate, empty database. Don't touch the original.
2. Give the copy its own roles, so that the live roles gain no access to it. Set `SEDIMENT_MIGRATOR_ROLE`, `SEDIMENT_RUNTIME_ROLE`, and `SEDIMENT_OPERATOR_ROLE` to test names, such as `restore_migrator`, run `sediment db provision --print-sql --database <copy>`, and apply the output as the administrator. Set a password for each test role.
3. As the test migrator, restore the dump with [`pg_restore`](https://www.postgresql.org/docs/17/app-pgrestore.html) `--exit-on-error --no-owner --no-privileges`. The migrator owns every restored object.
4. With the same Sediment version and the test role names, set `SEDIMENT_MIGRATOR_DATABASE_URL` to the copy as the test migrator and run `sediment db upgrade`. It prints `grants applied and roles validated`.
5. Point an operator shell at the copy as the test operator. Check that `sediment db status` shows `at_head`, and compare `sediment facts` and `sediment quarantine-log` with the original.
6. Record how long recovery took. Then drop the test database and the test roles.

## Monitor the deployment
Facts and mirrors never expire. Watch these signals:

- Service restarts and API errors in the supervisor log
- Free space for PostgreSQL and the Mirror and staging volumes. Alert before storage fills. The mirror worker needs 1 GiB free, but doesn't enforce a quota.
- Backup results
- Fact growth and model outcomes: `sediment facts` and `sediment report model`

## Quarantine captured data
Quarantine excludes Facts without erasing them. Rotate leaked credentials immediately. Basic redaction can miss secrets.
1. Preview the Inference calls to quarantine:
   ```bash
   sediment quarantine-inference-calls --session-id '<Session identifier>' \
     --reason '<reason>'
   ```
2. Review the selection. Then run the same command with `--apply`.
3. To review the audit trail, run `sediment quarantine-log`.

To quarantine or release one Fact of any kind, use `sediment quarantine` and `sediment release`. See the [CLI reference](../reference/cli.md#sediment-quarantine).

If you quarantine only some Edit observations for a file in a Session, leave that file and Session out of external-change comparisons. Recomputing doesn't restore the missing windows.

## Troubleshoot

Check `docker compose logs postgres migrate api` for startup or database errors.
If health passes but evidence is missing, [check a Session](../capture/local.md#verify-capture)
and inspect webhook deliveries. For offline machines, [check replay](../capture/local.md#preserve-prepared-payloads-through-outages).

## Tear down the deployment

[Remove managed capture](../capture/team.md#remove-managed-capture) and
[uninstall local hooks](../capture/local.md#uninstall-capture). Disable ingress.
Stop the stack with `docker compose --profile https --profile operator down`.

**Permanent deletion** removes Facts, Quarantine history and other volume
contents. Only after securing required backups and confirming the project,
add `--volumes` to that command. On bare hosts stop the supervisor before
dropping the dedicated database and roles. Apply your retention policy to
files, exports and backups separately.
