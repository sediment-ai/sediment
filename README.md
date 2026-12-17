<p align="left">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/sediment-logo-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset=".github/assets/sediment-logo-light.svg">
    <img alt="Sediment" src=".github/assets/sediment-logo-light.svg" width="320">
  </picture>
</p>

[![Continuous integration](https://github.com/sediment-ai/sediment/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/sediment-ai/sediment/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/sediment-cli?release=1.1.0)](https://pypi.org/project/sediment-cli/)
[![Python 3.12](https://img.shields.io/badge/python-3.12-blue)](CONTRIBUTING.md)
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue)](LICENSE)
[![Follow @sedimentai on X](https://img.shields.io/badge/Follow-%40sedimentai-000000?logo=x&logoColor=white)](https://x.com/sedimentai)
[![Join Discord](https://img.shields.io/badge/Discord-Join-5865F2?logo=discord&logoColor=white)](https://discord.gg/ZJPePGGuma)

[Website](https://sediment.so) |
[Documentation](https://docs.sediment.so) |
[Changelog](CHANGELOG.md)

<!-- docs-home:start -->

Sediment is an open-source, self-hosted evidence store for coding agents.

Record model calls, code changes, developer decisions, and check results on
your own infrastructure. Connect them to measure agent performance, recover
context, and build training datasets.

## Why Sediment?

- [Compare model outcomes](docs/operate/measure-agent-work.md) by repository and CI pass rate.
- [Track accepted edits](docs/operate/measure-agent-work.md#measure-retention-through-merge) through review and merge.
- [Find rework](docs/operate/measure-agent-work.md#find-where-accepted-work-stops) in rejected proposals, retries and rewritten edits.
- [Resume a task](docs/operate/resume-with-evidence.md) with exact evidence from a previous Session.
- [Build training datasets](docs/exports/training-data.md) from reviewed responses, patches and CI outcomes.

<!-- docs-home:end -->

## Example

Comparing two models on synthetic data, 30 calls each:

```text
$ sediment report model --org acme --compare claude-sonnet-4-5 gpt-5-codex
...
compare: claude-sonnet-4-5 vs gpt-5-codex
metric           prop_a   prop_b     diff       h   ci_low  ci_high       z   p_value        sig    n_a    n_b
ci_pass_rate      87.5%    72.2%   +15.3%  +0.388    -9.3%   +39.8%    1.25    0.2121         no     24     18  small n, less reliable
attribution_rate    80.0%    60.0%   +20.0%  +0.442    -2.6%   +42.6%    1.69    0.0910         no     30     30
```

## Get started

Install the CLI from PyPI with Python 3.12.

```sh
pipx install sediment-cli    # or: uv tool install sediment-cli
```

Or use the [installer](install.sh) to set up the CLI and its dependencies.

```sh
curl -fsSL https://sediment.so/install.sh | sh
```

Start the local server.

```sh
sediment server
```

- [Run the five-minute demo](docs/quickstart.md).
- [Set up local capture](docs/capture/local.md) for Claude Code, Codex, Cursor, pi or Copilot Chat.
- [Deploy Sediment](docs/operate/deploy.md) and [enroll your team](docs/capture/team.md).
- Using a coding agent? Give it `sediment guide`.

## Architecture

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/data-flow-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset=".github/assets/data-flow-light.svg">
    <img alt="A coding agent, Git, and CI send Facts to Sediment. Sediment derives an Attributed completion for reports and training rows. Agent context reads the Facts." src=".github/assets/data-flow-light.svg" width="782">
  </picture>
</p>

[Architecture and network boundaries](docs/architecture.md) ·
[Interactive architecture diagram](https://sediment.so/diagrams/architecture.html) ·
[Captured data and privacy](docs/architecture.md#privacy-boundaries-and-ceilings)

## Development

[Contributor guide](CONTRIBUTING.md#reading-order) ·
[Issues](https://github.com/sediment-ai/sediment/issues) ·
[Security](SECURITY.md)

## License

Copyright (C) 2026 PAULSEN'S LLC. Sediment is licensed under
[AGPL-3.0](LICENSE). Harness shims under `shims/` use the
[MIT license](shims/pi/LICENSE).
