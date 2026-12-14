# Maintain a deployment
Use the supervisor or [EC2 service commands](deploy-ec2.md#manage-the-services). Run `sediment db`, `sediment facts`, and Quarantine commands in the [EC2](deploy-ec2.md#set-up-an-operator-shell) or [own-host](deploy.md#set-up-an-operator-shell) operator shell.

## Upgrade Sediment
Upgrade the server first. Never run an older release against a migrated database.
1. Read the release's entry in the [changelog](../../CHANGELOG.md). Optional: check the release with [Verify a release](security.md#verify-a-release).
2. [Back up the database](#back-up-and-restore). If the release changes the schema, test the restore, and time the migration on the restored copy. Index builds can block reads and writes, so schedule a maintenance window for a large database.
3. Ask developers to end active agent Sessions.
4. Stop Sediment.
5. Rerun the install command from your deploy page with the target version. Keep `~/.sediment/server`.
6. If the server's environment sets `SEDIMENT_BOOTSTRAP_DATABASE_URL`, [move off the bootstrap URL](#move-off-the-bootstrap-url) first. Then start Sediment. On start, it applies any migrations. After a migration, don't start an older version against the database.
7. Check `/health`, and check that `sediment db status` shows `at_head` and `sediment facts` shows the earlier counts.
8. On each developer machine, stop any sender replay worker. Then rerun the capture install command from [Enroll your team](run-pilot.md#install-sediment-on-each-machine) with the same version, rerun `sediment install` with the same options, and restart the worker.

For version warnings, run the suggested `uv tool install` command. For `pip` or `pipx`, repeat the installer with the same `--method` and server version. With installers through 0.5.0, run `pipx install --force 'sediment-cli==<version>'`.

### Move off the bootstrap URL
Stop Sediment. Install the target release. Never pass administrator credentials to the server.
1. Copy the three role passwords that the server generated into a private file. On EC2, run this from `~/sediment-deploy`; on your own host, from `~/.sediment`:
   ```bash
   (
     umask 077
     set -o noclobber
     grep -E '^SEDIMENT_(MIGRATOR|RUNTIME|OPERATOR)_PASSWORD=' \
       ~/.sediment/server/server.env > database-roles.env
   )
   ```
2. Provision once as administrator using [EC2](deploy-ec2.md#configure-postgresql-and-traefik) or [own-host provisioning](deploy.md#create-the-database-roles).
3. Replace `SEDIMENT_BOOTSTRAP_DATABASE_URL` with `SEDIMENT_MIGRATOR_DATABASE_URL` and `SEDIMENT_DATABASE_URL`. On EC2, run this in `~/sediment-deploy`.
   ```bash
   (
     set -eu
     umask 077
     . ./database-roles.env
     grep -v '^SEDIMENT_BOOTSTRAP_DATABASE_URL=' server.env > server.env.new
     cat >> server.env.new <<EOF_URLS
   SEDIMENT_MIGRATOR_DATABASE_URL=postgresql+psycopg://sediment_migrator:$SEDIMENT_MIGRATOR_PASSWORD@127.0.0.1:5432/sediment
   SEDIMENT_DATABASE_URL=postgresql+psycopg://sediment_runtime:$SEDIMENT_RUNTIME_PASSWORD@127.0.0.1:5432/sediment
   EOF_URLS
     mv server.env.new server.env
   )
   ```
   On your own host, set the two variables as in [Configure the server](deploy.md#configure-the-server).

### Prepare for migration 0016
Migration `0016_require_repository_identity` requires schema version 2 and complete forge identities, including pull request heads. Any pre-identity row blocks the upgrade.
1. Back up the database with [Back up and restore](#back-up-and-restore).
2. Connect with `psql` as the operator or migrator role and count unmigrated rows across the five repository-scoped Fact tables:
   ```sql
   SELECT 'pushes' AS table_name, count(*) FROM pushes
     WHERE schema_version <> 2 OR repository_provider IS NULL OR repository_host IS NULL OR repository_id IS NULL
   UNION ALL
   SELECT 'ci_outcomes', count(*) FROM ci_outcomes
     WHERE schema_version <> 2 OR repository_provider IS NULL OR repository_host IS NULL OR repository_id IS NULL
   UNION ALL
   SELECT 'pull_request_merges', count(*) FROM pull_request_merges
     WHERE schema_version <> 2 OR repository_provider IS NULL OR repository_host IS NULL OR repository_id IS NULL
        OR head_repository_provider IS NULL OR head_repository_host IS NULL OR head_repository_id IS NULL
   UNION ALL
   SELECT 'pull_request_revisions', count(*) FROM pull_request_revisions
     WHERE schema_version <> 2 OR repository_provider IS NULL OR repository_host IS NULL OR repository_id IS NULL
        OR head_repository_provider IS NULL OR head_repository_host IS NULL OR head_repository_id IS NULL
   UNION ALL
   SELECT 'session_commit_observations', count(*) FROM session_commit_observations
     WHERE schema_version <> 2 OR repository_provider IS NULL OR repository_host IS NULL OR repository_id IS NULL;
   ```
3. If any count exceeds zero, stop. Archive the original database. Prepare a separate copy using only verified forge identities. Never infer IDs from names or URLs.
4. When all counts reach zero, run `sediment db upgrade`.
5. For `sediment stamp`, check `sediment.repositoryProvider`, `sediment.repositoryHost`, and `sediment.repositoryId` in each checkout.

## Rotate credentials
`~/.sediment/server/server.env` holds the generated API credentials, and the server's private environment holds the database URLs. Stop Sediment before you edit either, keep `server.env` at mode `0600`, and start Sediment after you save it.

| Credential | To rotate it |
| --- | --- |
| A developer's capture token | Replace that entry in `SEDIMENT_INGEST_TOKENS`. The developer reruns `sediment login --capture` and `sediment install`, and restarts the agents. |
| `SEDIMENT_OPERATOR_TOKEN` | Replace the value. Rerun `sediment login` for each operator. |

After migrating all clients to named tokens, remove `SEDIMENT_API_BEARER_TOKEN` from `server.env`.

To revoke a developer, remove their entry from `SEDIMENT_INGEST_TOKENS`.

To rotate a database role password:
1. Stop Sediment.
2. Change the password in one of two ways:
   - If you hold the administrator connection, replace the value in `database-roles.env`. Then rerun the provisioning command: step 5 of [Configure PostgreSQL and Traefik](deploy-ec2.md#configure-postgresql-and-traefik) on EC2, or [Create the database roles](deploy.md#create-the-database-roles) on your own host.
   - If you don't, connect with psql as that role, and run `\password`. Each role can change its own password. Record the replacement password in `database-roles.env`, so that a later provisioning keeps it.
3. Update `SEDIMENT_MIGRATOR_DATABASE_URL` or `SEDIMENT_DATABASE_URL` in the server's environment, and your operator shell.
4. Start Sediment.

## Back up and restore
Back up PostgreSQL with `pg_dump` and save credentials, configuration, and Mirrors. Never copy a live data directory.

On EC2, encrypt both parts with [age](https://github.com/FiloSottile/age):
1. On a separate machine, generate an age identity. Keep its private key off the server.
2. On the server, install `age`, and set `BACKUP_RECIPIENT` to the identity's public recipient.
3. From `~/sediment-deploy`, run the backup:
   ```bash
   (
     set -euo pipefail
     umask 077
     install -d -m 700 "$HOME/sediment-backups"
     stamp="$(date -u +%Y%m%dT%H%M%SZ)"
     dump="$HOME/sediment-backups/sediment-$stamp.dump.age"
     files="$HOME/sediment-backups/sediment-$stamp.files.tar.age"
     set -o noclobber
     docker compose exec -T postgres sh -ec \
       'PGPASSWORD="$POSTGRES_PASSWORD" exec pg_dump -U sediment -d sediment --format=custom' \
       | age --recipient "${BACKUP_RECIPIENT:?Set the recovery public recipient}" > "$dump"
     tar -C "$HOME" --exclude=sediment-deploy/certificates \
       -cf - .sediment/server sediment-deploy \
       | age --recipient "$BACKUP_RECIPIENT" > "$files"
     test -s "$dump" && test -s "$files"
     ls -l "$dump" "$files"
   )
   ```
   The archive includes `~/.sediment/server` and `~/sediment-deploy`. Traefik replaces the omitted certificates.
4. Copy both encrypted files off the server. If the command fails, delete the partial files and rerun it. `tar` fails when a mirror changes while it reads it.

Elsewhere, save `~/.sediment` and the private environment. Use a consistent snapshot or `pg_dump --format=custom` as `sediment_migrator`. The operator lacks dump access.

For replacement hosts, extract files into the operator home. Apply `sediment db provision --print-sql` as administrator with saved role passwords. `sediment db provision` creates a conflicting schema. Restore as `sediment_migrator` with the flags in the restore test. Start Sediment before redirecting DNS.

Test before production and after schema changes. On EC2, use `docker compose cp` for the dump and `docker compose exec -it postgres` for `psql` and `pg_restore`.
1. As the database administrator, create a separate, empty database. Don't touch the original.
2. Give the copy its own roles, so that the live roles gain no access to it. Set `SEDIMENT_MIGRATOR_ROLE`, `SEDIMENT_RUNTIME_ROLE`, and `SEDIMENT_OPERATOR_ROLE` to test names, such as `restore_migrator`, run `sediment db provision --print-sql --database <copy>`, and apply the output as the administrator. Set a password for each test role.
3. As the test migrator, restore the dump with [`pg_restore`](https://www.postgresql.org/docs/17/app-pgrestore.html) `--exit-on-error --no-owner --no-privileges`. The migrator owns every restored object.
4. With the same Sediment version and the test role names, set `SEDIMENT_MIGRATOR_DATABASE_URL` to the copy as the test migrator and run `sediment db upgrade`. It prints `grants applied and roles validated`.
5. Point an operator shell at the copy as the test operator. Check that `sediment db status` shows `at_head`, and compare `sediment facts` and `sediment quarantine-log` with the original.
6. Record how long recovery took. Then drop the test database and the test roles.

## Monitor the deployment
Facts and mirrors never expire. Watch these signals:

- Service restarts and API errors in the supervisor log
- Free space for PostgreSQL and `~/.sediment/server`. Alert before storage fills. The mirror worker needs 1 GiB free, but doesn't enforce a quota.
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
3. To review the audit trail, run `sediment quarantine-log`. It shows the newest 20 rows by default. Pass `--tail N` for a different window, or `--all` for the full history.

To quarantine or release one Fact of any kind, use `sediment quarantine` and `sediment release`. See the [CLI reference](../reference/cli.md#sediment-quarantine).

If you quarantine only some Edit observations for a file in a Session, leave that file and Session out of external-change comparisons. Recomputing doesn't restore the missing windows. See [External edit windows](../explanation/how-capture-works.md#external-edit-windows).

## Troubleshoot
| Symptom | Action |
| --- | --- |
| Installation fails | Check access to the package index and the host-library prerequisites. |
| The API doesn't start | Read the supervisor log. Check database reachability, then run `SEDIMENT_DATABASE_URL="$SEDIMENT_MIGRATOR_DATABASE_URL" sediment db check`, which names each failed role or grant check and its fix. |
| Ingest returns `503 database_unavailable` | Restore database access. Clients with a sender buffer replay their payloads. Sediment can't recover an event that a client never retained. |
| `/health` works, but no capture arrives | Run the agent's Session check in [Verify capture](run-pilot.md#verify-capture). Check webhook deliveries and the API log for mirror errors. |

For problems on a developer machine, see [Repair or recover capture](../capture/local-capture.md#repair-or-recover-capture).

## Tear down the deployment
**Warning:** Deleting the database permanently removes its Facts and quarantine history. Keep any backups and exports that you need first.
1. On each developer machine, [uninstall capture](../capture/local-capture.md#uninstall-capture).
2. [Remove managed capture](../capture/managed-capture.md#remove-managed-capture): webhooks, gateway callbacks, and fleet hooks.
3. Stop and disable Sediment in its supervisor, and remove its HTTPS route.
4. Delete the database. On EC2, run `docker compose down --volumes` from `~/sediment-deploy`.
5. Delete `~/.sediment`, exports, and any backups that your retention policy doesn't require. On your own host, also drop the three database roles.
