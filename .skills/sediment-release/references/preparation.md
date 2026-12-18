# Preparation and verification

Run from the isolated release worktree with the repository's Python 3.12 and uv
versions. Put logs and artifacts outside the checkout.

## Version surfaces

| Surface | Action |
| --- | --- |
| Root, CLI, API, and four package `pyproject.toml` files | Update seven project versions and all exact `sediment-*` pins. The root project isn't published. |
| `apps/api/sediment_api/__init__.py` | Update `__version__`. |
| `uv.lock` | Run `uv lock`, then `uv sync --locked`. Inspect for unintended dependency changes. |
| `apps/api/tests/test_v1.py` | Update the release-specific response assertion if it remains literal. |
| `openapi.yaml` and API reference | Run `dump_openapi.py` and `gen_api_docs.py`; don't hand-edit generated files. |
| CLI help golden | Run `uv run pytest -q cli/tests/test_cli_help.py --update-goldens`; inspect the diff. |
| `CHANGELOG.md` | Insert `## VERSION — YYYY-MM-DD` after an empty `## Unreleased`. Preserve release entries. |
| Operator docs | Update installation pins and health examples. Remove release caveats only when the source satisfies them. |
| `README.md` PyPI badge | Keep the dynamic `https://img.shields.io/pypi/v/sediment-cli` image linked to `https://pypi.org/project/sediment-cli/`. After stable publication, update its `release=VERSION` query parameter and verify the displayed version as described in [Publication and recovery](publication.md#verify-the-readme-badge). Don't advance the parameter before PyPI publication succeeds. |

Search tracked files for the old version. CDEvents protocol values, historical
changelog entries, and arbitrary installer-test versions aren't release values.

## Security checks

Use the pinned tools in the [security workflow](../../../.github/workflows/security.yml).
Require strict pip-audit on dependencies resolved from the exact release wheels,
npm audit on pi production dependencies and Trivy on both architectures of each
image. Review any changes to `security/vex.json` against the affected packages.
A manual security run produces the same four image SBOMs as a tag build.
Verify each report identifies its Docker image. Release preparation rejects
duplicate image IDs, unexpected files and distributions for a different tag.

## Checks

Use disposable PostgreSQL 17 with an administrative connection that can create
and drop scratch databases. Set `SEDIMENT_TEST_DATABASE_URL` to that connection.
Don't read deployment credentials. On macOS the managed PostgreSQL binaries
can run a separate `initdb` cluster on an unused loopback port. Stop only that
owned cluster after validation.

```sh
uv run ruff check .
uv run ruff format --check .
uv run python scripts/add_spdx.py --check
uv run python scripts/check_docs.py --base origin/main
uv run python scripts/dump_openapi.py --check
uv run python scripts/gen_cli_docs.py --check
uv run python scripts/gen_api_docs.py --check
uv run python scripts/gen_schema_docs.py --check --compatibility-base origin/main
uv run python scripts/gen_compatibility_docs.py --check
uv run python scripts/check_commit_msg.py --title "chore(deps): release version $RELEASE_VERSION"
git diff --check
```

Focused coverage includes `apps/api/tests/test_v1.py`,
`cli/tests/test_cli_help.py`, and the release rehearsal and CI preflight
tests under `scripts/tests/`. Include documentation
contract tests when changing guides. Don't add tests that only mirror version edits.

## Run the no-publish rehearsal

For a local check, run `uv run python scripts/release_rehearsal.py` from the
repository root. On macOS, install libpq with `brew install libpq`. The
rehearsal creates and drops its own database on the disposable server.

For a release, set `RELEASE_VERSION` to the version without the leading `v`.
Point `RELEASE_ARTIFACTS` at an absent or empty directory outside the checkout.

```sh
uv run python scripts/release_rehearsal.py \
  --tag "v$RELEASE_VERSION" --out-dir "$RELEASE_ARTIFACTS"
```

It validates six wheels and six source distributions, rebuilds wheels from
source archives, installs outside the checkout, and exercises the synthetic
pipeline in a scratch database. Retain the `pipeline acceptance:` JSON and
final pass message. `--tag` validates version equality; it doesn't require
creating the Git tag before merge.

The output directory can also contain uv's hidden `.gitignore`. Count and hash
the six `*.whl` and six `*.tar.gz` files, rather than every directory entry.

Full repository tests, installed pi-helper coverage, native platform checks,
and artifact security use the maintained workflows. Record local and hosted
results separately. Synthetic acceptance doesn't verify live agents, model
quality, public HTTPS, or a production deployment.

### Record a revision-bound rehearsal

If you need an acceptance record for a source revision, use the disposable
PostgreSQL instance from [Checks](#checks). In a clean checkout, replace the
example revision and database URL before running the following block.

```bash
SEDIMENT_REVISION='<approved full commit hash>'
export SEDIMENT_TEST_DATABASE_URL='postgresql+psycopg://postgres:postgres@localhost:5432/postgres'
ACCEPTANCE_DIR="$HOME/sediment-acceptance"
ACCEPTANCE_LOG="$ACCEPTANCE_DIR/pipeline-acceptance-$SEDIMENT_REVISION.log"
ACCEPTANCE_TMP="$ACCEPTANCE_LOG.tmp"

mkdir -p "$ACCEPTANCE_DIR"
rm -f "$ACCEPTANCE_TMP"
if {
  test "${#SEDIMENT_REVISION}" -eq 40 &&
  test "$(git rev-parse HEAD)" = "$SEDIMENT_REVISION" &&
  test -z "$(git status --porcelain=v1 --untracked-files=all)" &&
  printf 'sediment_revision=%s\nworktree=clean\n' "$SEDIMENT_REVISION" &&
  uv run python scripts/release_rehearsal.py
} >"$ACCEPTANCE_TMP" 2>&1
then
  mv "$ACCEPTANCE_TMP" "$ACCEPTANCE_LOG"
else
  cat "$ACCEPTANCE_TMP"
  rm -f "$ACCEPTANCE_TMP"
  exit 1
fi
cat "$ACCEPTANCE_LOG"
```

Retain the pass message, `pipeline acceptance:` record, revision, and
`worktree=clean` line. This synthetic rehearsal doesn't replace live harness,
gateway, or forge verification.

## Write the GitHub release notes

Include a Markdown file in `.github/release-notes/` named after the tag.
Use [v1.2.0](../../../.github/release-notes/v1.2.0.md) as an example.
The publication workflow uses the file named after the exact tag. Without
a nonempty file it keeps GitHub's generated notes.

- Open with `## Changelog` and a concrete task readers can try.
- Put upgrade actions first. Call out breaking changes, security fixes,
  database migrations, bundle compatibility and effects on scripts when relevant.
- Group features by developer or operator task. Link changes to their pull
  requests. Give fixes, documentation and performance their own sections
  when there is something to report.
- Link the previous and new tags in a comparison. Finish with installation
  and upgrade instructions linked to the tagged guides.
- Check the published body against the reviewed file.
