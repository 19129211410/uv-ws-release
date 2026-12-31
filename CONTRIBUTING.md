# Contributing to uv-ws-release

Thank you for your interest in contributing to `uv-ws-release`!

## Development Setup

Requirements:

- Python 3.11+
- [`uv`](https://docs.astral.sh/uv/) (for local build verification)

Clone the repository and run the unit test suite directly with the standard library test runner:

```bash
git clone https://github.com/19129211410/uv-ws-release.git
cd uv-ws-release
python -m unittest discover -s tests -v
```

Run CLI smoke tests without installing globally:

```bash
PYTHONPATH=src python -m uv_ws_release plan --root tests/fixtures/diamond_workspace
PYTHONPATH=src python -m uv_ws_release publish --root tests/fixtures/diamond_workspace --dry-run
```

Verify wheel and sdist packaging locally:

```bash
uv build
```

## Design Principles

1. **Zero runtime dependencies:** Core modules under `src/uv_ws_release/` must remain pure Python 3.11+ stdlib (`tomllib`, `urllib.request`, `argparse`, `subprocess`, `pathlib`, etc.).
2. **Safety first:** Publish operations must default strictly to `--dry-run`. Never add destructive defaults.
3. **Deterministic ordering:** Topological waves and package listings must remain deterministically sorted by PEP 503 normalized package name.
4. **Tests for every change:** Add unit tests under `tests/` using `unittest` and mocked HTTP/subprocess boundaries — never hit real PyPI or run live `uv publish` in tests.

## Pull Request Process

1. Open an issue or discussion first for major behavioral changes.
2. Keep pull requests focused and include updated tests and `CHANGELOG.md` entries where appropriate.
3. Ensure `python -m unittest discover -s tests -v` and `uv build` pass cleanly before requesting review.
