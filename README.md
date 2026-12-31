# uv-ws-release

English | [简体中文](./README.zh-CN.md)

Zero-dependency Python 3.11+ CLI & GitHub Action for **topological multi-package `uv` workspace release planning, pre-flight auditing, idempotent PyPI/TestPyPI existence checks, and wave-by-wave publishing**.

## Why uv-ws-release?

Publishing a multi-package `uv` workspace to PyPI or TestPyPI still has sharp edges (see [`astral-sh/uv#9811`](https://github.com/astral-sh/uv/issues/9811) and [`astral-sh/uv#16029`](https://github.com/astral-sh/uv/issues/16029)):

1. **Topological release order matters:** Dependent packages must wait until their internal workspace libraries are built, uploaded, and visible on the index.
2. **Unpinned `[tool.uv.sources]` footgun:** During local development, `core-lib = { workspace = true }` lets you write `dependencies = ["core-lib"]`. When you run `uv build --no-sources`, `tool.uv.sources` is stripped and PyPI receives an unpinned `Requires-Dist: core-lib`.
3. **Partial failures break naive loops:** If Wave 1 fails halfway through, re-running a naive release script fails on Wave 0 packages that were already uploaded.
4. **Index propagation lag:** Publishing Wave 1 immediately after Wave 0 can fail downstream installs or checks before the index CDN serves the newly uploaded version.

`uv-ws-release` solves all four with **zero runtime dependencies** (pure Python 3.11+ standard library: `tomllib`, `urllib.request`, `argparse`, `subprocess`) and **strictly defaults to `--dry-run`** for safety.

## Quickstart

Run directly with `uvx` (no installation required once published to PyPI):

```bash
# 1. Inspect topological release waves & audit unpinned internal siblings
uvx uv-ws-release plan --root . --fail-on-unpinned

# 2. Check which package versions already exist on PyPI (or TestPyPI)
uvx uv-ws-release check --root . --index-base https://pypi.org/pypi

# 3. Preview wave-by-wave uv build / uv publish commands (dry-run by default)
uvx uv-ws-release publish --root . --skip-existing --wait-index

# 4. Execute wave-by-wave build and publish (requires explicit --execute)
uvx uv-ws-release publish --root . --execute --skip-existing --wait-index
```

Or run from a local checkout:

```bash
PYTHONPATH=src python -m uv_ws_release plan --root tests/fixtures/diamond_workspace
```

## CLI Reference

### `plan`

Discovers `[tool.uv.workspace]` (`members` and `exclude` globs), builds the internal dependency DAG, groups members into parallel topological waves (`Wave 0 -> Wave 1 -> ...`) using Kahn's algorithm, detects dependency cycles, and audits unpinned internal sibling dependencies.

```bash
uv-ws-release plan \
  --root . \
  --format text \        # text | json | markdown
  --step-summary \       # append Markdown table to $GITHUB_STEP_SUMMARY
  --fail-on-unpinned     # exit 2 if any internal sibling lacks a version pin
```

Example output on a 4-package diamond workspace (`acme-core` <- `acme-auth`, `acme-storage` <- `acme-cli`):

```text
uv-ws-release 0.1.0 — Release Plan
Workspace: /repo
Packages: 4 | Waves: 3 | Unpinned siblings: 0

Wave 0 (1 package(s)):
  - acme-core==0.1.0 (packages/acme-core)
Wave 1 (2 package(s)):
  - acme-auth==0.1.0 (packages/acme-auth) <- [acme-core]
  - acme-storage==0.1.0 (packages/acme-storage) <- [acme-core]
Wave 2 (1 package(s)):
  - acme-cli==0.2.0 (packages/acme-cli) <- [acme-auth, acme-storage]
```

### `check`

Queries PyPI, TestPyPI, or any PyPI-compatible JSON API (`{index_base}/{pkg}/json`) to classify each workspace package as `PUBLISH` or `SKIP`.

```bash
# Check against PyPI
uv-ws-release check --root . --format markdown

# Check against TestPyPI
uv-ws-release check --root . --index-base https://test.pypi.org/pypi

# Offline pre-flight check (no HTTP calls)
uv-ws-release check --root . --offline
```

### `publish`

Generates and optionally executes per-package `uv build --package <name> --no-sources --clear --out-dir dist/<pkg>` and `uv publish` commands wave by wave.

- **Defaults strictly to `--dry-run`.** Pass `--execute` explicitly to invoke `uv build` and `uv publish`.
- **`--skip-existing`:** Skips packages whose `(name, version)` already exists on the registry for idempotent partial-failure retries.
- **`--wait-index`:** Polls the registry JSON API (`--wait-timeout`, `--wait-interval`) between topological waves so Wave `N` is visible before Wave `N+1` runs.
- **`--publish-url` / `--index-url`:** Target TestPyPI or private indexes (`--publish-url` maps to `uv publish --publish-url`; `--index-url` maps to `uv publish --check-url`).

```bash
# TestPyPI dry-run preview
uv-ws-release publish \
  --root . \
  --publish-url https://test.pypi.org/legacy/ \
  --index-url https://test.pypi.org/simple/ \
  --index-base https://test.pypi.org/pypi \
  --skip-existing \
  --wait-index \
  --fail-on-unpinned
```

### Exit Codes

| Exit Code | Meaning |
| --------: | ------- |
| `0` | Success |
| `1` | Runtime error (missing workspace, cycle detected, registry error, build/publish failure, or wait timeout) |
| `2` | Policy audit failure (`--fail-on-unpinned` triggered) or invalid CLI arguments |

## GitHub Action (OIDC Trusted Publishing)

`uv-ws-release` ships as a composite GitHub Action backed by [`astral-sh/setup-uv`](https://github.com/astral-sh/setup-uv). It appends a Markdown release wave table to `$GITHUB_STEP_SUMMARY` and exports `waves-json`, `package-count`, and `unpinned-count` outputs.

### Pull Request Pre-Flight Check

```yaml
name: Workspace Release Audit
on: [pull_request]

permissions:
  contents: read

jobs:
  audit:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - id: plan
        uses: 19129211410/uv-ws-release@v0.1.0
        with:
          command: plan
          fail-on-unpinned: "true"
          step-summary: "true"
      - run: echo "Discovered ${{ steps.plan.outputs.package-count }} packages"
```

### Tag Release with PyPI OIDC Trusted Publishing

Configure a [PyPI Trusted Publisher](https://docs.pypi.org/trusted-publishers/) for each package in your workspace, then grant `id-token: write` on the release job — no long-lived `PYPI_TOKEN` secrets required:

```yaml
name: Publish Workspace
on:
  push:
    tags: ["v*"]

permissions:
  contents: read
  id-token: write

jobs:
  publish:
    runs-on: ubuntu-latest
    environment: pypi
    steps:
      - uses: actions/checkout@v4
      - uses: 19129211410/uv-ws-release@v0.1.0
        with:
          command: publish
          execute: "true"
          skip-existing: "true"
          wait-index: "true"
          fail-on-unpinned: "true"
          step-summary: "true"
```

## Development

```bash
python -m unittest discover -s tests -v
uv build
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md) for guidelines.

## License

MIT — see [LICENSE](LICENSE).
