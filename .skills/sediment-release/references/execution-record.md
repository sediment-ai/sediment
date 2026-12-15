# Execution record

**Archive / append-only log.** Not standing agent doctrine. Do not read this
file to learn how to cut a release — follow `SKILL.md`, `references/preparation.md`,
`references/publication.md`, and `CONTRIBUTING.md` instead. Append after a
publication when you need a durable SHA / run URL record.

## 1.0.0 publication — 2026-12-15

- [Release issue](https://github.com/sediment-ai/sediment/issues/496) and
  [preparation pull request](https://github.com/sediment-ai/sediment/pull/497).
  Squash-merge commit `1cfbae8eebfc8bbe7d11e3b9f9af6cf769b22bc3` on `main`.
- Decision: cut the requested 1.0.0 major release after completing the Wave 1
  and Wave 2 architectural simplifications (SQLite WAL delivery buffer, native
  `POST /v1/events`, zipapp hooks retiring Git notes, bounded in-process API
  execution, Pydantic JSONL bundles and JSON Schema generation, canonical
  repository identity migration `0016`, Click CLI, unified report rendering,
  native Trivy/pip-audit/npm-audit security gates, sharded CI, and consolidated
  12-page end-user docs + concise `CONTRIBUTING.md`).
- `uv.lock` differs from `main` only in the seven first-party version labels
  (`0.8.0` → `1.0.0`), preserving lockfile `revision = 5`.
- Local checks pass: release check list, 196 focused tests across CLI help,
  CI preflight, docs, API v1, and release rehearsal, plus the complete
  no-publish rehearsal for `v1.0.0` against disposable PostgreSQL 17.12.
  All 30 hosted preparation checks on PR #497 pass.
- Annotated tag `v1.0.0` pushed to `1cfbae8eebfc8bbe7d11e3b9f9af6cf769b22bc3`.
- [Publication workflow](https://github.com/sediment-ai/sediment/actions/runs/49492615264)
  succeeds across build, compatibility, security, prepare-release, `publish-pypi`,
  and `publish-github`.
- [v1.0.0](https://github.com/sediment-ai/sediment/releases/tag/v1.0.0) is the
  latest immutable release, published at `2026-12-15T08:02:12Z`, with upgrade
  notes prepended to the generated release notes. All 20 GitHub assets download;
  `SHA256SUMS` verifies 18/18 files (`SHA256SUMS.sigstore.json` present; local
  `cosign` binary not installed). All twelve Python distribution SHA-256 hashes
  match across GitHub Release assets and all six PyPI project records (0 yanked).
- Fresh isolated Python 3.12.16 installation from public PyPI (`uv pip install sediment-cli==1.0.0`)
  installs all six distributions at `1.0.0`; `sediment --version` (`sediment 1.0.0`)
  and `sediment --help` pass.
- Shields endpoint `?release=1.0.0` reports `aria-label="pypi: v1.0.0"`.

## 0.8.0 publication — 2026-12-06

- [Release issue](https://github.com/sediment-ai/sediment/issues/403) and
  [preparation pull request](https://github.com/sediment-ai/sediment/pull/404).
  Squash-merge commit `799cf4982e54bd23284126d55eceb5d69428394b` on `main`.
- Decision: publish the requested 0.8.0 minor for the post-quantum crypto
  migration on main since v0.7.1 (OpenSSL 3.5 / Trixie images, Traefik hybrid
  TLS + EC384 ACME leaves, SSH hybrid KEX + ML-DSA guidance, Sigstore cosign
  on release SHA256SUMS), plus Edit observation multi-file/multi-part capture,
  compute report windowing, API lookup indexes, and related maintenance. Open
  PRs #380, #381, #382, Dependabot, and #372 stayed out of this cut. Forward-only
  migrations `0013`–`0015` require `sediment db upgrade`.
- Parsed lockfiles differ only in seven first-party version labels. All 35
  dispositions match the base review digest
  `e1437d3b688bfbaffcb6e975cc2fff57b9352e9aa8269735c4baf4cee2ed938e` and bind to
  `7a7c042003996171168f9e3c3149e89e13d170a242d808a44da613148fa732d6`.
  Dates, expiry, targets, predicates, evidence, and decisions stay unchanged.
- Local checks pass: release check list, 175 focused tests (2 skipped), and the
  complete no-publish rehearsal for `v0.8.0`. Hosted preparation checks on the
  release PR pass.
- The cloud-agent token can't create release tags (maintainer-creation ruleset).
  The maintainer pushes annotated tag `v0.8.0` over SSH to
  `799cf4982e54bd23284126d55eceb5d69428394b`.
- [Publication workflow](https://github.com/sediment-ai/sediment/actions/runs/47668955700)
  succeeds. The maintainer approves the waiting `pypi` deployment. This session
  can't approve that environment (`current_user_can_approve: false`).
- [v0.8.0](https://github.com/sediment-ai/sediment/releases/tag/v0.8.0) is the
  latest immutable release, published at `2026-12-06T15:52:14Z`. GitHub assets
  download; `SHA256SUMS` verifies. The twelve distribution hashes match GitHub
  assets and six PyPI version records. None is yanked. `SHA256SUMS.sigstore.json`
  is present beside the checksums.
- A fresh Python 3.12.3 installation from public PyPI reports all six
  distributions at 0.8.0. Version and command help pass.
- After publication, the README refresh uses `release=0.8.0` on the dynamic
  Shields endpoint.

## 0.7.1 publication — 2026-11-15

- [Preparation pull request](https://github.com/sediment-ai/sediment/pull/358).
  Squash-merge commit `a8d1b859415c960f99d523e0857bce4ea24071d6` on `main`.
- Decision: publish the requested 0.7.1 patch. OpenAPI ingest envelopes,
  runtime dependency and image review updates, pi-coding-agent 1.5.1, and
  contributor-check / docs / test maintenance. No database migration.
- Parsed lockfiles differ only in seven first-party version labels. All 87
  dispositions match the base review digest
  `f6eb52782c69eab952555bf98e649bdc8174dbb7b4253b9a1a4e236d2e9dde13` and bind to
  `a8cea733b6f626b4169f4f692548bddf8195157c3b31612d4b7f01c49317878b`.
  Dates, expiry, targets, predicates, evidence, and decisions stay unchanged.
  FastAPI 0.163.1 is added to the maintenance catalog after the unlocked client
  resolution installs it; PyPI and OSV list no vulnerability.
- Local checks pass: release check list, focused tests, and the complete
  no-publish rehearsal for `v0.7.1`. Hosted preparation checks on the release
  PR pass after the disposition rebind and FastAPI catalog entry.
- The cloud-agent token can't create release tags (maintainer-creation ruleset).
  The maintainer pushes annotated tag `v0.7.1` over SSH to
  `a8d1b859415c960f99d523e0857bce4ea24071d6`.
- [Publication workflow](https://github.com/sediment-ai/sediment/actions/runs/43723909923)
  succeeds. The maintainer approves the waiting `pypi` deployment. This session
  can't approve that environment (`current_user_can_approve: false`).
- [v0.7.1](https://github.com/sediment-ai/sediment/releases/tag/v0.7.1) is the
  latest immutable release, published at `2026-11-15T14:31:02Z`. All 69 GitHub
  assets download; `SHA256SUMS` verifies. The twelve distribution hashes match
  GitHub assets and six PyPI version records. None is yanked.
- A fresh Python 3.12.16 installation from public PyPI with source builds
  disabled reports all six distributions at 0.7.1. Version and command help
  pass.
- After publication, the README refresh uses `release=0.7.1` on the dynamic
  Shields endpoint. PyPI reports `0.7.1`; Shields reports `pypi: v0.7.1`.


## 0.7.0 publication — 2026-11-03

- [Release issue](https://github.com/sediment-ai/sediment/issues/333) and
  [preparation pull request](https://github.com/sediment-ai/sediment/pull/334).
  The maintainer requests preparation, blocker fixes, and publication. Work
  uses an isolated worktree from `a31d56e4c013f6fc90642ba4fe9c1f7c1a41238a`.
- Decision: publish the requested 0.7.0 version. It includes Compute allocation
  capture and reporting, shell hook fixes, Basic redaction improvements, and
  dependency updates. The changelog and release page require
  `sediment db upgrade` before startup for forward-only migration
  `0012_compute_allocations`. The quarantine record contract moves to version 8.
- Parsed lockfiles differ only in seven first-party version labels. All 44
  dispositions match the base review digest
  `ad9dd3e4fca50e918f70a542793afe7688289beca9956a47783cd997d294bdbb` and bind to
  `40087cc3d52826aca5f3fa1b941b29bf65126c91818686dcb20ca46bc0203e4c`.
  Dates, expiry, targets, predicates, evidence, owners, and decisions stay
  unchanged. Fresh hosted scans validate every artifact.
- Local checks pass: the release check list, 182 focused tests, and the complete
  no-publish rehearsal on disposable PostgreSQL 17.11 with Python 3.12.16 and
  uv 0.13.6. The clean preparation commit is
  `923ab9d6990c4944832d33aed8011e42de7f8308`. The output directory also contains
  uv's hidden `.gitignore`; distribution counts and hashes use wheel and
  source-archive globs.
- [Hosted preparation tests](https://github.com/sediment-ai/sediment/actions/runs/41732081118)
  pass 6,665 tests across three partitions, Compose acceptance, the installed
  release rehearsal, and four native platforms.
  [Hosted security](https://github.com/sediment-ai/sediment/actions/runs/41732081137)
  validates all six inventories. The four consumer profiles and shims pass.
  Manual source review and Bugbot find no blocker. The optional separate review
  can't run because the installed Codex CLI doesn't support its configured
  `gpt-6-astra` model; it doesn't count as a clean review.
- The preparation merge is `9fe4e49ef0fee260bc3c83a031dea2361621d3d1`.
  Its tree matches the rehearsed preparation commit. This session pushes
  annotated tag `v0.7.0` over SSH through the configured maintainer-creation
  permission. Immutable-tag protections stay unchanged.
- [Publication workflow](https://github.com/sediment-ai/sediment/actions/runs/41734241339)
  succeeds. After build, compatibility, security, and asset preparation pass,
  the session approves that run's waiting `pypi` deployment under the
  maintainer's release authorization. No environment settings change.
- [v0.7.0](https://github.com/sediment-ai/sediment/releases/tag/v0.7.0) is the
  latest immutable release, published at `2026-11-03T22:56:13Z`. All 69 GitHub
  assets download; `SHA256SUMS` verifies the other 68. The maintained
  `rescan_releases.verify_release` validates all six security inventories and
  their source commit. The support window ends on `2027-02-01`.
- The twelve distribution hashes match byte for byte across the local
  rehearsal, workflow artifacts, GitHub assets, and six PyPI version records.
  Each project has one wheel and one source distribution; none is yanked.
- A fresh Python 3.12.16 installation from public PyPI with source builds
  disabled reports all six distributions at 0.7.0. Version, command help, and
  server help pass. Bundled pi entry point, library, manifest, license, and
  README files are present. The check doesn't register a harness extension.
- After publication, the README refresh uses `release=0.7.0` on the dynamic
  Shields endpoint. PyPI reports `0.7.0`; both Shields and GitHub's rendered
  README image on the closeout branch report `pypi: v0.7.0`. The image link
  remains the `sediment-cli` PyPI project. No cache purge is needed.

## 0.6.1 publication — 2026-10-19

- [Release issue](https://github.com/sediment-ai/sediment/issues/310) and
  [preparation pull request](https://github.com/sediment-ai/sediment/pull/312).
  The maintainer requested the release with the dependency consolidation
  (#309), which merged first as `bb358847`. Work used an isolated worktree
  stacked on #309; after that merge, the rebased preparation commit kept the
  rehearsed tree `e40b7739`.
- Decision: 0.6.1, a patch release, because every change since 0.6.0 is a fix,
  a documentation change, or a dependency update. No database schema changed.
- uv 0.13.1 raised the lockfile `revision` from 3 to 5; restoring 3 passed
  `uv lock --check`. The parsed lockfile then differed from `main` only in seven
  first-party version labels. All 53 dispositions matched `main`'s digest
  `ca2532c19a50552a994a944584bee11f29a3e274333f1863ac2bca8f7a23799c` and are
  bound to `1e63da24b5835bd69600567f97175b39f4f2ddbea313c7e41b1ea9992fffffca`
  with dates, expiry, targets, predicates, and decisions unchanged.
- Local checks pass: the release check list, 183 focused tests, and the
  complete no-publish rehearsal on disposable PostgreSQL 17.11 with Python
  3.12.13 and uv 0.13.1. Hosted preparation checks pass on `1cd89fe0`.
- The preparation merge is `ca79321df33ccaf6b35d06768b6e864dbb43c16e`; its tree
  matches the rehearsed tree. This session pushed annotated tag `v0.6.1` over
  SSH; GitHub printed the expected maintainer-creation bypass notice.
- [Publication workflow](https://github.com/sediment-ai/sediment/actions/runs/39286192826)
  succeeds. A GitHub Actions incident delayed queueing. During it, the `pypi`
  deployment showed as waiting with `current_user_can_approve: false` before
  its required jobs finished. After the security gate passed, the session
  approved that deployment through the API, as the maintainer authorized.
- [v0.6.1](https://github.com/sediment-ai/sediment/releases/tag/v0.6.1) is the
  latest immutable release, published at `2026-10-19T16:47:33Z`. All 69 GitHub
  assets download; `SHA256SUMS` verifies the other 68. The maintained
  `rescan_releases.verify_release` validates all six security inventories.
- The twelve distribution hashes match byte for byte across the local
  rehearsal, the workflow's `python-distributions` artifact, the GitHub Release
  assets, and the six PyPI version records. Each project has one wheel and one
  source distribution; none is yanked.
- A fresh Python 3.12.13 installation from PyPI with source builds disabled
  reports all six distributions at 0.6.1, with FastAPI 0.148.0 and Starlette
  1.9.0. Version, command help, and server help pass, and bundled pi resources
  are present.
- The README uses `release=0.6.1` on the dynamic Shields endpoint, whose SVG
  reports `pypi: v0.6.1`. The task-owned PostgreSQL 17 container stops after
  verification.

## 0.6.0 publication — 2026-10-04

- [Release issue](https://github.com/sediment-ai/sediment/issues/269) and
  [preparation pull request](https://github.com/sediment-ai/sediment/pull/270).
  The maintainer requested the release. Work used an isolated worktree from
  `dcd95c6`; `main` gained #256 during review, so the branch merged
  `1521c1a` before its final hosted checks.
- Decision: 0.6.0, a minor release, because the Compose `gateway` profile runs
  the upstream LiteLLM image instead of building `docker/gateway/Dockerfile`
  (#252). No database schema changed since 0.5.0.
- Local `uv lock` raised the lockfile `revision` from 3 to 5 with the pinned
  uv 0.12.23. Restoring 3 passed `uv lock --check`, and the parsed lockfile then
  differed from `main` only in seven first-party version labels. All 61
  dispositions matched `main`'s digest
  `fc40f8b35b3384159ab81d43ce7a972a3f64989ee79c5448a725ce69c9d9db41` and are
  bound to `55d975317019d8d1013a0292a717e486c88870949dac0f3e93fb325df708a262`
  with dates, expiry, targets, predicates, and decisions unchanged.
- The changelog's two gateway Security entries described the patched gateway
  image that #252 removed; the release entry states the shipped pin instead.
- Local checks pass: the release check list, 396 focused tests, and the
  complete no-publish rehearsal on disposable PostgreSQL 17.11 with Python
  3.12.15. Hosted preparation checks pass on `b4c1637`.
- The preparation merge is `cc6a0c5ecfb476fb0ca74e4384386932e5118b07`; its tree
  matches `b4c1637`. This session's git proxy refused the tag push with HTTP
  403 again. The maintainer's GitHub account rejects password authentication,
  so the maintainer pushed annotated tag `v0.6.0` over SSH or the GitHub CLI.
- [Publication workflow](https://github.com/sediment-ai/sediment/actions/runs/37239202706)
  succeeds. The maintainer approved the waiting `pypi` deployment.
- [v0.6.0](https://github.com/sediment-ai/sediment/releases/tag/v0.6.0) is the
  latest immutable release, published at `2026-10-04T22:18:50Z`. All 69 GitHub
  assets download; `SHA256SUMS` verifies the other 68. The maintained
  `rescan_releases.verify_release` validates all six security inventories.
- The twelve distribution hashes match byte for byte across the local
  rehearsal, the GitHub Release assets, and the six PyPI version records. Each
  project has one wheel and one source distribution; none is yanked.
- A fresh Python 3.12.15 installation from PyPI with source builds disabled
  reports all six distributions at 0.6.0. Version, command help, and server help
  pass, and bundled pi resources are present. PyPI shows the `sediment-cli`
  project description as Markdown for the first time.
- The README uses `release=0.6.0` on the dynamic Shields endpoint, whose SVG
  reports `pypi: v0.6.0`. The task-owned PostgreSQL 17 container stopped after
  local verification.

## 0.5.0 publication — 2026-10-03

- [Release issue](https://github.com/sediment-ai/sediment/issues/243) and
  [preparation pull request](https://github.com/sediment-ai/sediment/pull/244).
  The maintainer requested the release. Work used an isolated worktree from
  `c2265005c3a9bde7a7e43618ac43a9993bcff69d` on `origin/main`.
- Decision: 0.5.0, a minor release, because removing context pruning and the
  erode package (#241) breaks operators who set `SEDIMENT_CONTEXT_PRUNE`. It
  also carries the gateway's CPython 3.13.16 and dependency security updates
  (#242). No database schema changed; a 0.4.0 database upgraded to head on a
  scratch database before the release.
- Parsed lockfiles differ only in seven first-party version labels. All 66
  dispositions matched `main`'s digest
  `bb6421cfbb425b55ca5ebca563a97b82dc5327adb2a0e002296fff03d9f44d79` and are
  bound to `237259d7a70b037bbea6f9c2c63beec03c3e23914315ff3aee424bf431b652e0`
  with dates, expiry, targets, predicates, evidence, and decisions unchanged.
- Local checks pass: the release check list, 168 focused API, help, release,
  security, and docs tests, and the complete no-publish rehearsal on disposable
  PostgreSQL 17.11 at `3892bca`. Hosted preparation checks pass, including the
  full test suite, all eight security inventories, four native platforms, and
  four consumer profiles.
- The preparation merge is `3209703c2ea82285eb1f821cbf911182f2131203`. Its tree
  matches the validated `3892bca`. This agent session's git proxy refused the
  tag push with HTTP 403, so the maintainer created and pushed annotated tag
  `v0.5.0` at that merge; GitHub reported the expected maintainer-creation
  bypass notice. Before that push, the maintainer's shell needed
  `security unlock-keychain` because git couldn't read the credential from a
  locked macOS keychain over SSH.
- [Publication workflow](https://github.com/sediment-ai/sediment/actions/runs/37141090523)
  succeeds. The session's permission classifier blocked its own approval of the
  waiting `pypi` deployment, so the maintainer approved that deployment.
- [v0.5.0](https://github.com/sediment-ai/sediment/releases/tag/v0.5.0) is the
  latest immutable release, published at `2026-10-03T17:47:06Z`. All 87 GitHub
  assets download; `SHA256SUMS` verifies the other 86. The maintained
  `rescan_releases.verify_release` validates all eight security inventories.
- The twelve distribution hashes match byte for byte across the local
  rehearsal, the GitHub Release assets, and the six PyPI version records. Each
  project has one wheel and one source distribution; none is yanked.
- A fresh Python 3.12.14 installation from PyPI with source builds disabled
  reports all six distributions at 0.5.0. Version, command help, and server help
  pass; bundled pi resources are present, and `erode` is absent.
- The README uses `release=0.5.0` on the dynamic Shields endpoint, whose SVG
  reports `pypi: v0.5.0`. The task-owned PostgreSQL 17 container stops after
  verification.

## 0.4.0 publication — 2026-09-30

- [Release issue](https://github.com/sediment-ai/sediment/issues/228) and
  [preparation pull request](https://github.com/sediment-ai/sediment/pull/229).
  The maintainer requested assessment and publication. Work used an isolated
  worktree from `086cd11f3b6a3c9500a6523a7eef516b06cd864a`.
- Decision: 0.4.0 includes PostgreSQL role management, the agent guide,
  context pruning, installer changes, and dependency fixes since 0.3.0.
  The changelog and release notes preserve external-database migration steps
  and removal of the two gateway installer flags.
- Parsed lockfiles differ only in seven first-party version labels.
  Initial security validation then found that cryptography 50.0.1 had lost
  upstream support after 50.0.2 shipped on 2026-09-30. The gateway pin and
  maintenance review moved to 50.0.2, whose wheels bundle OpenSSL 4.0.3.
- Both gateway inventories show that sole package change. Deployment
  predicates, reviewed LiteLLM/SAML caller hashes, and tarfile patch evidence
  remain identical on each architecture. All 65 dispositions preserve dates,
  expiry, targets, predicates, evidence, and decisions. Their final binding is
  `cc4870333c074f7a64d0ce80b31751c0f64d5508047169efc327ec370429e145`.
- Local checks pass: 28 help tests, 142 focused API/release/security/docs tests,
  and 94 gateway policy/assurance tests with 22 external-tool/image skips.
  The complete no-publish rehearsal passes at clean preparation commit
  `452239ba0d33ccd709e3b0b290e9b2fbbe37d949`. Twelve distributions, their hashes,
  and the synthetic acceptance record are retained by the release operator.
- The final separate review against `origin/main` reports no findings.
  [Hosted tests](https://github.com/sediment-ai/sediment/actions/runs/36744353962)
  pass 6,744 tests, Compose acceptance, and release rehearsal.
  [Hosted security](https://github.com/sediment-ai/sediment/actions/runs/36744353474)
  passes all eight inventories, including 13 gateway runtime tests on each
  architecture. Native platforms, shims, and all four consumer profiles pass.
- The preparation merge is `70a97bcb80c31c7e3ae8aa113a4a8fc3b09cbe08`.
  Its tree matches the validated preparation commit. Annotated tag `v0.4.0`
  targets that merge. The ordinary tag push uses the configured maintainer
  creation permission; immutable-tag protections remain unchanged.
- [Publication workflow](https://github.com/sediment-ai/sediment/actions/runs/36746963143)
  succeeds. The permitted maintainer approval targets only its waiting `pypi`
  deployment. No environment or reviewer settings change.
- [v0.4.0](https://github.com/sediment-ai/sediment/releases/tag/v0.4.0) becomes
  the latest immutable release at `2026-09-30T16:57:12Z`. All 87 GitHub assets
  pass checksum coverage, and all eight inventories bind to the tagged commit.
  Twelve distribution hashes match the workflow files, GitHub assets, and six
  PyPI version records. Each project has one wheel and one source distribution;
  none is yanked.
- A fresh Python 3.12.14 installation from PyPI reports all six distributions
  at 0.4.0. Version, command help, server help, release-pinned guide links, and
  bundled pi resources pass. The check doesn't register a harness extension.
- After publication, the README refresh uses `release=0.4.0` on the dynamic
  Shields endpoint. Its SVG reports `pypi: v0.4.0`; the link remains the
  `sediment-cli` PyPI project. The release issue records final display checks.
- The owned PostgreSQL cluster stops after local verification. Historical
  artifact findings remain in #225, and the independent pi development
  dependency finding remains in #227. No support period or release gate changes.

## 0.3.0 preparation — 2026-09-27

- Base: `c745b6bb44412b3cbb6e65e6a1bd3e226a28365f` on `origin/main`.
- Previous release: `v0.2.0`.
- [Tracking issue](https://github.com/sediment-ai/sediment/issues/155).
- Work used an isolated `codex/release-v0.3.0` worktree because the original
  checkout contained unrelated uncommitted changes.
- Parsed lockfile comparison verified that only seven first-party version
  labels changed. All other lockfile fields were identical.
- Sixty-three dispositions preserved dates, predicates, targets, and decisions.
  Their review binding changed from
  `d6601ebbe9258d2ae9634cc32846063dbbedc1f8c95ff4305688b271d45767e6` to
  `81cd505a1387d92dae6d574caf792fbd8553fb058058618abbf60fb9f9be88dd`.
- Local rehearsal on disposable PostgreSQL 17.11 passed: six wheels, six source
  distributions, and the installed synthetic pipeline. Help checks: 28 passed.
- Focused API, release, security, and documentation checks: 132 passed.
- Lint, format, SPDX, docs, generated references, review-binding, and title
  checks passed.
- [Release preparation pull request](https://github.com/sediment-ai/sediment/pull/156)
  at `829d1bff8479d62f17fdc703701436eb18070896`.
- [Hosted validation](https://github.com/sediment-ai/sediment/actions/runs/36347962363)
  and [security scans](https://github.com/sediment-ai/sediment/actions/runs/36347962174).

- All hosted preparation checks passed. The Python suite reported 6,433 passed
  and 29 skipped across its three partitions. Compose acceptance passed.
  The complete installed rehearsal passed, as did all four native platforms,
  four consumer profiles, the shim check, and all artifact security scans.
- The release pull request merged as
  `bb6ab804fa5e67c3d9702f0ab485072899150757`. Its tree matches the validated
  preparation commit byte for byte.
- The release operator retained local acceptance JSON and logs. The linked
  hosted validation and publishing workflows provide the shared evidence.
- Annotated tag `v0.3.0` targets that merge commit.
  [Publishing workflow](https://github.com/sediment-ai/sediment/actions/runs/36348941884).
- The ordinary tag push used the configured maintainer-creation role permission.
  GitHub reported it as a ruleset bypass. The separate immutable-tag rule had
  no bypass actors; no protection setting changed.

- The tagged workflow passed its build, four consumer profiles, source scan,
  client and pi scans, six image scans, runtime checks, and asset preparation.
- The protected `pypi` environment reported `current_user_can_approve: true`.
  The requested release authorized approval of that exact waiting deployment.
  No environment or reviewer configuration changed.
- The workflow completed successfully. [Sediment v0.3.0](https://github.com/sediment-ai/sediment/releases/tag/v0.3.0)
  became the latest immutable release at `2026-09-27T20:48:24Z`.
- All 87 GitHub assets passed checksum coverage checks. The maintained verifier
  validated all eight security inventories and their exact source commit.
- All twelve distribution files matched across the retained workflow artifacts,
  GitHub Release assets, and six PyPI version records. Each project had one wheel
  and one source distribution; no file was yanked.
- A fresh Python 3.12.14 installation from PyPI with source builds disabled
  reported all six distributions at 0.3.0. Command version and help passed.
  The installed pi extension included its entry point, library, manifest,
  license, and README. The check didn't register it in a user's harness.
- The release operator retained the machine-readable publication verification.
- README badge verification on 2026-09-27 confirmed PyPI's latest version is
  `0.3.0`; both the Shields source SVG and GitHub's cached README image report
  `pypi: v0.3.0`. The dynamic image and its PyPI project link were correct, so
  no README edit or cache purge was needed.
- A subsequent stale-badge report required a README update: add
  `release=0.3.0` to the dynamic image URL so readers request a distinct image.
  The refreshed Shields URL reports `pypi: v0.3.0`.
- The owned local PostgreSQL cluster stopped after local checks. The original
  checkout and its uncommitted changes were preserved.
