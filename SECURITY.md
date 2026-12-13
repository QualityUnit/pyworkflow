# Security Policy

## Supported versions

Security fixes are released for the latest minor version of `pyworkflow-engine` on PyPI
(and the matching dashboard Docker images). Upgrade to the newest release before reporting.

| Version | Supported |
|---------|-----------|
| 0.5.x   | Yes       |
| < 0.5   | No        |

## Reporting a vulnerability

**Do not open a public issue, pull request or discussion for a security problem.**

Report it privately through GitHub's private vulnerability reporting:

1. Go to <https://github.com/QualityUnit/pyworkflow/security/advisories/new>
   (or the repository's **Security** tab → **Report a vulnerability**).
2. Describe the issue, the affected version or commit, and how to reproduce it.
   A minimal proof of concept helps; please do not include real credentials or user data.

The report is visible only to you and the maintainers. We will discuss the fix with you in
the advisory, publish a patched release, and credit you in the advisory unless you prefer
otherwise.

## Scope

In scope: the `pyworkflow` Python package, its CLI, the dashboard in `dashboard/`, the
Docker images built from this repository, and this repository's GitHub Actions workflows.

Out of scope: vulnerabilities in third-party dependencies that are already public (report
them upstream; we track them through Dependabot), and deployments that expose services
such as Redis, PostgreSQL or the dashboard to untrusted networks without authentication.
