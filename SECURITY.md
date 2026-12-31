# Security Policy

## Supported Versions

| Version | Supported |
| ------- | --------- |
| 0.1.x   | Yes       |

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues.

Instead, report vulnerabilities privately via GitHub Security Advisories:

- `https://github.com/19129211410/uv-ws-release/security/advisories/new`

When reporting, please include:

1. A clear description of the vulnerability and affected component (`workspace.py`, `registry.py`, `runner.py`, `cli.py`, or `action.yml`).
2. Steps to reproduce or a minimal proof-of-concept workspace.
3. Any potential impact on release pipelines, credentials, or supply-chain integrity.

We aim to acknowledge reports within 72 hours and coordinate a fix before public disclosure.

## Security Design Notes

- **Zero runtime dependencies:** `uv-ws-release` uses only the Python 3.11+ standard library, keeping the supply-chain attack surface minimal.
- **Dry-run by default:** `uv-ws-release publish` never executes `uv build` or `uv publish` unless `--execute` is explicitly provided.
- **No shell execution:** Subprocess invocations pass argument vectors directly (`shell=False`) to prevent command injection from package names or URLs.
- **OIDC Trusted Publishing:** When publishing from GitHub Actions, prefer short-lived PyPI OIDC Trusted Publishing (`permissions: { id-token: write }`) over long-lived API tokens.
