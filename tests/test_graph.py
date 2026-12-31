"""Unit tests for uv_ws_release.graph."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_SRC_DIR = str(Path(__file__).resolve().parent.parent / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from uv_ws_release.graph import (
    CycleError,
    build_dependency_graph,
    compute_release_waves,
    plan_workspace_release,
)
from uv_ws_release.workspace import discover_workspace

FIXTURE_DIAMOND = Path(__file__).resolve().parent / "fixtures" / "diamond_workspace"


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class TestDependencyGraphAndWaves(unittest.TestCase):
    def test_diamond_dag_wave_grouping(self) -> None:
        ws = discover_workspace(FIXTURE_DIAMOND)
        plan = plan_workspace_release(ws)

        self.assertEqual(plan.package_count, 4)
        self.assertEqual(plan.wave_count, 3)

        wave_names = [
            [pkg.normalized_name for pkg in wave.packages] for wave in plan.waves
        ]
        self.assertEqual(
            wave_names,
            [
                ["acme-core"],
                ["acme-auth", "acme-storage"],
                ["acme-cli"],
            ],
        )
        self.assertEqual(plan.dependency_map["acme-core"], ())
        self.assertEqual(plan.dependency_map["acme-auth"], ("acme-core",))
        self.assertEqual(plan.dependency_map["acme-storage"], ("acme-core",))
        self.assertEqual(
            plan.dependency_map["acme-cli"],
            ("acme-auth", "acme-storage"),
        )
        self.assertEqual(
            plan.dependent_map["acme-core"],
            ("acme-auth", "acme-storage"),
        )

        payload = plan.to_dict()
        self.assertEqual(payload["package_count"], 4)
        self.assertEqual(payload["wave_count"], 3)
        self.assertEqual(payload["unpinned_count"], 0)

    def test_self_reference_extra_does_not_create_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "pyproject.toml",
                '[tool.uv.workspace]\nmembers = ["packages/*"]\n',
            )
            _write(
                root / "packages" / "solo" / "pyproject.toml",
                """
[project]
name = "solo-pkg"
version = "0.1.0"
dependencies = []

[project.optional-dependencies]
extra = []
all = ["solo-pkg[extra]"]
""",
            )
            ws = discover_workspace(root)
            dep_map, _ = build_dependency_graph(ws)
            self.assertEqual(dep_map["solo-pkg"], ())
            waves = compute_release_waves(ws)
            self.assertEqual(len(waves), 1)
            self.assertEqual(waves[0].packages[0].normalized_name, "solo-pkg")

    def test_two_node_cycle_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "pyproject.toml",
                '[tool.uv.workspace]\nmembers = ["packages/*"]\n',
            )
            _write(
                root / "packages" / "a" / "pyproject.toml",
                '[project]\nname = "pkg-a"\nversion = "0.1.0"\ndependencies = ["pkg-b>=0.1.0"]\n',
            )
            _write(
                root / "packages" / "b" / "pyproject.toml",
                '[project]\nname = "pkg-b"\nversion = "0.1.0"\ndependencies = ["pkg-a>=0.1.0"]\n',
            )
            ws = discover_workspace(root)
            with self.assertRaises(CycleError) as ctx:
                compute_release_waves(ws)

            self.assertEqual(ctx.exception.cycle, ("pkg-a", "pkg-b", "pkg-a"))
            self.assertIn("pkg-a -> pkg-b -> pkg-a", str(ctx.exception))

    def test_three_node_cycle_with_healthy_leaf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "pyproject.toml",
                '[tool.uv.workspace]\nmembers = ["packages/*"]\n',
            )
            _write(
                root / "packages" / "leaf" / "pyproject.toml",
                '[project]\nname = "leaf-lib"\nversion = "0.1.0"\ndependencies = []\n',
            )
            _write(
                root / "packages" / "alpha" / "pyproject.toml",
                '[project]\nname = "alpha"\nversion = "0.1.0"\ndependencies = ["leaf-lib>=0.1.0", "beta>=0.1.0"]\n',
            )
            _write(
                root / "packages" / "beta" / "pyproject.toml",
                '[project]\nname = "beta"\nversion = "0.1.0"\ndependencies = ["gamma>=0.1.0"]\n',
            )
            _write(
                root / "packages" / "gamma" / "pyproject.toml",
                '[project]\nname = "gamma"\nversion = "0.1.0"\ndependencies = ["alpha>=0.1.0"]\n',
            )
            ws = discover_workspace(root)
            with self.assertRaises(CycleError) as ctx:
                plan_workspace_release(ws)

            self.assertEqual(ctx.exception.cycle, ("alpha", "beta", "gamma", "alpha"))
            self.assertNotIn("leaf-lib", ctx.exception.cycle)
            self.assertIn("alpha -> beta -> gamma -> alpha", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
