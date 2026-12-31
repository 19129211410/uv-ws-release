# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-31

### Added

- Zero-dependency Python 3.11+ package (`uv-ws-release`) with CLI entry point and public Python API.
- `uv_ws_release.workspace`: Root `pyproject.toml` `[tool.uv.workspace]` discovery (`members` and `exclude` glob expansion), stdlib `tomllib` parsing, PEP 503 normalization, PEP 508 requirement parsing, root/member `[tool.uv.sources]` inspection, and unpinned internal sibling dependency auditing.
- `uv_ws_release.graph`: Internal workspace dependency DAG builder and Kahn topological sort grouped into parallel release waves (`Wave 0`, `Wave 1`, ...), with deterministic `CycleError` cycle-path reporting.
- `uv_ws_release.registry`: Pure-stdlib PyPI/TestPyPI/custom JSON API existence checks (`PUBLISH` vs `SKIP`) for idempotent retries plus inter-wave `wait_for_version` propagation polling.
- `uv_ws_release.runner`: Wave-by-wave `uv build --package <name> --no-sources` and `uv publish` command generation and execution (strictly `--dry-run` by default, requiring explicit `--execute`), `--skip-existing`, `--wait-index`, `--publish-url`, `--index-url`, `--fail-on-unpinned`, and `$GITHUB_STEP_SUMMARY` Markdown reporting.
- `uv_ws_release.cli`: `plan`, `check`, and `publish` subcommands supporting `text`, `json`, and `markdown` outputs.
- `action.yml`: Composite GitHub Action powered by `astral-sh/setup-uv` exporting `waves-json`, `package-count`, and `unpinned-count` outputs with OIDC Trusted Publishing guidance.
