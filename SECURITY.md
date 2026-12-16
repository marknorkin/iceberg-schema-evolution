# Security Policy

## Supported versions

Security fixes go into the latest minor release line only. Fixes ship as a new patch release of that line, to PyPI and
as new GHCR images. Older lines get no backports, so upgrade to the newest patch release to get a fix.

| Version | Supported |
|---|---|
| latest minor (currently 0.1.x) | ✅ |
| anything older | ❌ |

## Reporting a vulnerability

Please **do not open a public issue, discussion or pull request** for a security problem.

Report it privately through GitHub's private vulnerability reporting instead: go to the repository's
**Security** tab, then **Report a vulnerability**
([direct link](https://github.com/marknorkin/iceberg-schema-evolution/security/advisories/new)).

Please include:

- the affected version (`iceberg-schema-evolution --version` prints the whole stack) and how you install it (pip or
  Docker image, and which Spark line);
- what an attacker needs to control (schema files, CLI arguments or environment, the target catalog, the network,
  ...) and what they gain;
- the smallest steps or input that show the problem.

Problems in Apache Spark, Apache Iceberg, PyIceberg or other dependencies belong with those projects. Report them
there. Please tell us too if this tool makes the problem reachable in a way the upstream project doesn't.

## What to expect

This project has one maintainer, so these are targets, not guarantees:

| Step | Target |
|---|---|
| Acknowledge the report | within 5 business days |
| First assessment (accepted or declined, with a reason) | within 14 days |
| Fix released, for accepted reports | within 90 days, sooner for high severity |

Accepted reports are fixed in a patch release. Once the fix is out, a GitHub Security Advisory is published (with a
CVE where one applies), and the reporter is credited unless they ask not to be. Please keep the details private until
then.

## Security model

[docs/security.md](docs/security.md) describes the trust boundaries, which permissions each mode needs, how
credentials are handled, and how to run the tool safely in CI.
