"""Unit tests for uv_ws_release.workspace."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_SRC_DIR = str(Path(__file__).resolve().parent.parent / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from uv_ws_release.workspace import (
    WorkspaceError,
    discover_workspace,
    normalize_name,
    parse_requirement,
    parse_requirement_name,
    parse_requirement_specifier,
)

FIXTURE_DIAMOND = Path(__file__).resolve().parent / "fixtures" / "diamond_workspace"


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class TestPep503And508(unittest.TestCase):
    def test_normalize_name_pep503(self) -> None:
        self.assertEqual(normalize_name("My_Pkg.Name--Test"), "my-pkg-name-test")
        self.assertEqual(normalize_name("acme_core"), "acme-core")
        self.assertEqual(normalize_name("  Foo___Bar..Baz  "), "foo-bar-baz")

    def test_normalize_name_empty_raises(self) -> None:
        with self.assertRaises(WorkspaceError):
            normalize_name("   ")

    def test_parse_requirement_variants(self) -> None:
        bare = parse_requirement("acme-core")
        self.assertEqual(bare.normalized_name, "acme-core")
        self.assertEqual(bare.specifier, "")
        self.assertFalse(bare.has_version_constraint)

        pinned = parse_requirement("Acme_Core[tls, dev]>=0.1.0,<1.0; python_version >= '3.11'")
        self.assertEqual(pinned.normalized_name, "acme-core")
        self.assertEqual(pinned.extras, ("tls", "dev"))
        self.assertEqual(pinned.specifier, ">=0.1.0,<1.0")
        self.assertEqual(pinned.marker, "python_version >= '3.11'")
        self.assertTrue(pinned.has_version_constraint)

        parens = parse_requirement("acme-core (== 0.2.0)")
        self.assertEqual(parens.specifier, "== 0.2.0")
        self.assertTrue(parens.has_version_constraint)

        direct_url = parse_requirement("acme-core @ file:///tmp/acme-core ; sys_platform == 'linux'")
        self.assertEqual(direct_url.url, "file:///tmp/acme-core")
        self.assertFalse(direct_url.has_version_constraint)
        self.assertEqual(direct_url.marker, "sys_platform == 'linux'")

        self.assertEqual(parse_requirement_name("Foo_Bar>=1.0"), "foo-bar")
        self.assertEqual(parse_requirement_specifier("Foo_Bar>=1.0"), ">=1.0")

    def test_parse_requirement_invalid(self) -> None:
        with self.assertRaises(WorkspaceError):
            parse_requirement("")
        with self.assertRaises(WorkspaceError):
            parse_requirement(">=1.0.0")


class TestWorkspaceDiscovery(unittest.TestCase):
    def test_discover_diamond_fixture_and_exclude(self) -> None:
        ws = discover_workspace(FIXTURE_DIAMOND)
        self.assertEqual(ws.package_count, 4)
        self.assertEqual(
            sorted(ws.members.keys()),
            ["acme-auth", "acme-cli", "acme-core", "acme-storage"],
        )
        # Excluded package must not be present
        self.assertNotIn("acme-experimental", ws.members)
        # Root-level [tool.uv.sources] is inherited by acme-storage
        self.assertTrue(ws.members["acme-storage"].uses_workspace_source("acme-core"))
        self.assertEqual(ws.unpinned_issues, ())

    def test_exclude_glob_skips_matching_directories_before_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "pyproject.toml",
                """
[tool.uv.workspace]
members = ["packages/*"]
exclude = ["packages/internal-*"]
""",
            )
            _write(
                root / "packages" / "public-lib" / "pyproject.toml",
                """
[project]
name = "public-lib"
version = "1.0.0"
dependencies = []
""",
            )
            # Broken TOML inside an excluded directory should never break discovery
            _write(
                root / "packages" / "internal-scratch" / "pyproject.toml",
                "not valid toml === [",
            )
            # Non-package directory under packages/* should be skipped gracefully
            (root / "packages" / "notes").mkdir(parents=True)

            ws = discover_workspace(root)
            self.assertEqual(list(ws.members.keys()), ["public-lib"])

    def test_non_virtual_root_workspace_and_dot_deduplication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "pyproject.toml",
                """
[project]
name = "meta-root"
version = "0.3.0"
dependencies = ["sub-pkg>=0.1.0"]

[tool.uv.workspace]
members = [".", "packages/*"]

[tool.uv.sources]
sub-pkg = { workspace = true }
""",
            )
            _write(
                root / "packages" / "sub-pkg" / "pyproject.toml",
                """
[project]
name = "sub-pkg"
version = "0.1.0"
dependencies = []
""",
            )

            ws = discover_workspace(root)
            self.assertEqual(sorted(ws.members.keys()), ["meta-root", "sub-pkg"])
            self.assertTrue(ws.members["meta-root"].is_root)
            self.assertFalse(ws.members["sub-pkg"].is_root)
            self.assertEqual(ws.unpinned_issues, ())

    def test_unpinned_sibling_detection_variants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "pyproject.toml",
                """
[tool.uv.workspace]
members = ["packages/*"]
""",
            )
            _write(
                root / "packages" / "core" / "pyproject.toml",
                """
[project]
name = "core-lib"
version = "0.4.0"
dependencies = []

[project.optional-dependencies]
fast = []
all = ["core-lib[fast]"]
""",
            )
            _write(
                root / "packages" / "app" / "pyproject.toml",
                """
[project]
name = "app-pkg"
version = "0.4.0"
dependencies = [
    "core-lib",
    "requests>=2.31",
]

[project.optional-dependencies]
cli = ["core_lib[fast]"]

[tool.uv.sources]
core-lib = [{ workspace = true, marker = "python_version >= '3.11'" }]
""",
            )
            _write(
                root / "packages" / "helper" / "pyproject.toml",
                """
[project]
name = "helper-pkg"
version = "0.4.0"
dependencies = ["core-lib"]
""",
            )

            ws = discover_workspace(root)
            self.assertEqual(len(ws.unpinned_issues), 3)

            by_key = {
                (issue.package_normalized, issue.section): issue
                for issue in ws.unpinned_issues
            }
            app_main = by_key[("app-pkg", "dependencies")]
            self.assertTrue(app_main.uses_workspace_source)
            self.assertEqual(app_main.suggestion, "core-lib>=0.4.0")
            self.assertIn("[tool.uv.sources]", app_main.reason)

            app_opt = by_key[("app-pkg", "optional-dependencies.cli")]
            self.assertTrue(app_opt.uses_workspace_source)
            self.assertEqual(app_opt.suggestion, "core_lib[fast]>=0.4.0")

            helper_main = by_key[("helper-pkg", "dependencies")]
            self.assertFalse(helper_main.uses_workspace_source)
            self.assertEqual(helper_main.suggestion, "core-lib>=0.4.0")

    def test_error_conditions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Missing pyproject.toml
            with self.assertRaises(WorkspaceError):
                discover_workspace(root)

            # Missing [tool.uv.workspace]
            _write(root / "pyproject.toml", '[project]\nname = "solo"\nversion = "0.1.0"\n')
            with self.assertRaises(WorkspaceError):
                discover_workspace(root)

            # Duplicate PEP 503 names
            _write(
                root / "pyproject.toml",
                '[tool.uv.workspace]\nmembers = ["packages/*"]\n',
            )
            _write(
                root / "packages" / "a" / "pyproject.toml",
                '[project]\nname = "my_pkg"\nversion = "0.1.0"\n',
            )
            _write(
                root / "packages" / "b" / "pyproject.toml",
                '[project]\nname = "my-pkg"\nversion = "0.1.0"\n',
            )
            with self.assertRaises(WorkspaceError) as ctx:
                discover_workspace(root)
            self.assertIn("Duplicate workspace package name", str(ctx.exception))

            # Dynamic version error
            (root / "packages" / "b" / "pyproject.toml").unlink()
            _write(
                root / "packages" / "a" / "pyproject.toml",
                '[project]\nname = "my-pkg"\ndynamic = ["version"]\n',
            )
            with self.assertRaises(WorkspaceError) as ctx2:
                discover_workspace(root)
            self.assertIn("dynamic version", str(ctx2.exception))


if __name__ == "__main__":
    unittest.main()
