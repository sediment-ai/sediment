# Security policy

Sediment captures prompts, completions, developer decisions, and repository
contents. Treat a vulnerability that exposes or changes stored Facts as high
severity. Basic redaction doesn't guarantee removal of every secret.

## Report a vulnerability

Report suspected vulnerabilities through
[GitHub's private vulnerability reporting form](https://github.com/sediment-ai/sediment/security/advisories/new).
Include affected versions, reproduction steps, and sanitized evidence. Don't
open a public issue or attach captured data, credentials, or private repository
contents. Maintainers coordinate investigation and disclosure through the
private report.

There is no bounty program or contractual response guarantee.

## Supported releases

Each release's `security-support.json` asset records its support start date,
end date, and maintenance owner. Use those dates to identify supported releases
and upgrade before support ends. A source checkout or Git tag without that
metadata doesn't establish a support period. A successful historical scan
doesn't extend support.

An upstream component that loses support requires replacement or an identified
maintenance provider. Deployment operators install released security updates
and record deployed versions.

## Release checks

The release workflow audits third-party dependencies resolved from the six
release wheels with pip-audit and checks the pi production lockfile with npm
audit. Findings and scanner errors block publication. Ruff and local Semgrep
rules check Python source. Dependabot proposes daily dependency updates.

Trivy checks the final API and PostgreSQL images on amd64 and arm64. A high
or critical vulnerability with a fix blocks publication unless a reviewed
[OpenVEX statement](security/vex.json) applies. Lower severities and unfixed
vulnerabilities can remain. Operators maintain the optional LiteLLM gateway
and assess risks in their own deployment.

Each release includes four CycloneDX image SBOMs, support metadata and
signed checksums. Daily scans cover current main. Operators can rescan a
verified release SBOM with current advisory data.

See [Secure a deployment](docs/operate/security.md) for
reproduction, evidence review, and deployment responsibilities.

## Scope

Authentication, capture installers, client credential storage, Fact storage,
mirrors, exports, dependency handling, and release integrity are in scope.
Operator-managed hosts, databases, gateways, harnesses, and surrounding software
require their own inventories and maintenance checks. Repository checks don't
certify a deployment or establish compliance with a security standard.
