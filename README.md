<p align="left">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/sediment-logo-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset=".github/assets/sediment-logo-light.svg">
    <img alt="Sediment" src=".github/assets/sediment-logo-light.svg" width="320">
  </picture>
</p>

[![Continuous integration](https://github.com/sediment-ai/sediment/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/sediment-ai/sediment/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/sediment-cli?release=1.2.0&cacheSeconds=300)](https://pypi.org/project/sediment-cli/)
[![Python 3.12](https://img.shields.io/badge/python-3.12-blue)](CONTRIBUTING.md)
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue)](LICENSE)
[![Follow @sedimentai on X](https://img.shields.io/badge/Follow-%40sedimentai-000000?logo=x&logoColor=white)](https://x.com/sedimentai)
[![Join Discord](https://img.shields.io/badge/Discord-Join-5865F2?logo=discord&logoColor=white)](https://discord.gg/ZJPePGGuma)

[Website](https://sediment.so) |
[Documentation](https://docs.sediment.so) |
[Changelog](CHANGELOG.md)

<!-- docs-home:start -->

Sediment is an open-source, self-hosted evidence store for coding agents.

Connect model calls, code changes, developer decisions, and CI results on
your own infrastructure. See what developers accepted, what passed CI,
and what made it into the merged code.

## Why Sediment?

- [Compare models](docs/operate/measure-agent-work.md#compare-model-outcomes) by CI pass rate across repositories.
- [Track edits](docs/operate/measure-agent-work.md#measure-retention-through-merge) through acceptance, review, and merge.
- [Find rework](docs/operate/measure-agent-work.md#find-where-accepted-work-stops) in rejected, retried, and rewritten edits.
- [Resume tasks](docs/operate/resume-with-evidence.md) with context from previous sessions.
- [Build training datasets](docs/exports/training-data.md) from real development work.

<!-- docs-home:end -->

## Example

Compare two models on synthetic data.

```sh
sediment report model --org acme --compare claude-sonnet-4-5 gpt-5-codex
```

| Metric | Claude Sonnet 4.5 | GPT-5 Codex |
| --- | ---: | ---: |
| Model calls | 30 | 30 |
| Calls attributed to commits | 80% | 60% |
| CI pass rate | 87.5% (21/24) | 72.2% (13/18) |

Neither difference is statistically significant.
[Learn how to interpret the results](docs/operate/measure-agent-work.md#compare-model-outcomes).

## Get started

Run the [installer](install.sh) on macOS, Debian, or Ubuntu.

```sh
curl -fsSL https://sediment.so/install.sh | sh
```

Start the local server.

```sh
sediment server
```

[Run the five-minute demo](docs/quickstart.md) with synthetic data.
No agent configuration required.

On a fresh server, `sediment demo` stores one model call and one developer
decision. Run it again and the counts stay the same. This 30-second
walkthrough shows selected output after local login.

![Running sediment demo twice keeps one Session, one inference call and one developer decision.](.github/assets/local-demo.gif)

- [Configure capture](docs/capture/local.md) for Claude Code, Codex, Cursor, pi, or Copilot Chat.
- [Review what gets captured](docs/architecture.md#privacy-boundaries-and-ceilings).
- [Deploy Sediment](docs/operate/deploy.md) and [enroll your team](docs/capture/team.md).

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
