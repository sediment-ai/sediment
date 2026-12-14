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

Follow [the contributor checks](../../../CONTRIBUTING.md#security-verification-and-release-policy).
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
`cli/tests/test_cli_help.py`, and the release rehearsal, CI preflight and
local security rule tests under `scripts/tests/`. Include documentation
contract tests when changing guides. Don't add tests that only mirror version edits.

Run the complete rehearsal with an absent or empty output directory:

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
