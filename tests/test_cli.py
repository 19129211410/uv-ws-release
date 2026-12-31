"""Unit and smoke tests for uv_ws_release.cli and action.yml."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_ROOT_DIR = Path(__file__).resolve().parent.parent
_SRC_DIR = str(_ROOT_DIR / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from uv_ws_release import __version__
from uv_ws_release.cli import main

FIXTURE_DIAMOND = Path(__file__).resolve().parent / "fixtures" / "diamond_workspace"


class TestCLI(unittest.TestCase):
    def test_plan_formats_and_step_summary(self) -> None:
        # text
        out, err = io.StringIO(), io.StringIO()
        code = main(["plan", "--root", str(FIXTURE_DIAMOND)], stdout=out, stderr=err)
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertIn("Wave 0 (1 package(s)):", out.getvalue())
        self.assertIn("acme-core==0.1.0", out.getvalue())
        self.assertIn("acme-cli==0.2.0", out.getvalue())

        # json
        out_json, err_json = io.StringIO(), io.StringIO()
        code = main(
            ["plan", "--root", str(FIXTURE_DIAMOND), "--format", "json"],
            stdout=out_json,
            stderr=err_json,
        )
        self.assertEqual(code, 0)
        data = json.loads(out_json.getvalue())
        self.assertEqual(data["package_count"], 4)
        self.assertEqual(data["wave_count"], 3)
        self.assertEqual(data["unpinned_count"], 0)

        # markdown + GITHUB_STEP_SUMMARY
        with tempfile.TemporaryDirectory() as tmp:
            summary_path = Path(tmp) / "step_summary.md"
            out_md, err_md = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary_path)}):
                code = main(
                    [
                        "plan",
                        "--root",
                        str(FIXTURE_DIAMOND),
                        "--format",
                        "markdown",
                        "--step-summary",
                        "--fail-on-unpinned",
                    ],
                    stdout=out_md,
                    stderr=err_md,
                )
            self.assertEqual(code, 0)
            self.assertIn("## uv Workspace Release Plan", out_md.getvalue())
            self.assertIn("| Wave 1 | `acme-auth` |", summary_path.read_text(encoding="utf-8"))

    def test_plan_fail_on_unpinned_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pyproject.toml").write_text(
                '[tool.uv.workspace]\nmembers = ["packages/*"]\n',
                encoding="utf-8",
            )
            (root / "packages" / "a").mkdir(parents=True)
            (root / "packages" / "b").mkdir(parents=True)
            (root / "packages" / "a" / "pyproject.toml").write_text(
                '[project]\nname = "a-lib"\nversion = "0.1.0"\ndependencies = []\n',
                encoding="utf-8",
            )
            (root / "packages" / "b" / "pyproject.toml").write_text(
                '[project]\nname = "b-app"\nversion = "0.1.0"\ndependencies = ["a-lib"]\n'
                "[tool.uv.sources]\na-lib = { workspace = true }\n",
                encoding="utf-8",
            )

            out, err = io.StringIO(), io.StringIO()
            code = main(
                ["plan", "--root", str(root), "--fail-on-unpinned"],
                stdout=out,
                stderr=err,
            )
            self.assertEqual(code, 2)
            self.assertIn("unpinned internal sibling", out.getvalue())

    def test_check_offline_json_and_markdown(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        code = main(
            [
                "check",
                "--root",
                str(FIXTURE_DIAMOND),
                "--offline",
                "--format",
                "json",
            ],
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["offline"])
        self.assertEqual(len(payload["packages"]), 4)
        self.assertTrue(all(p["action"] == "UNKNOWN" for p in payload["packages"]))

    def test_publish_dry_run_default_and_step_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            summary_path = Path(tmp) / "pub_summary.md"
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary_path)}):
                code = main(
                    [
                        "publish",
                        "--root",
                        str(FIXTURE_DIAMOND),
                        "--wait-index",
                        "--step-summary",
                        "--format",
                        "json",
                    ],
                    stdout=out,
                    stderr=err,
                )
            self.assertEqual(code, 0)
            data = json.loads(out.getvalue())
            self.assertTrue(data["dry_run"])
            self.assertTrue(data["succeeded"])
            self.assertEqual(len(data["waves"]), 3)
            self.assertIn(
                "## uv Workspace Release Publish (DRY-RUN)",
                summary_path.read_text(encoding="utf-8"),
            )

    def test_check_online_mocked_text_and_markdown(self) -> None:
        from uv_ws_release.registry import PackageStatus, ReleaseAction

        fake_statuses = (
            PackageStatus(
                name="acme-core",
                normalized_name="acme-core",
                version="0.1.0",
                action=ReleaseAction.SKIP,
                exists=True,
                url="https://pypi.org/pypi/acme-core/json",
                detail="Version 0.1.0 already exists on registry",
            ),
            PackageStatus(
                name="acme-auth",
                normalized_name="acme-auth",
                version="0.1.0",
                action=ReleaseAction.PUBLISH,
                exists=False,
                url="https://pypi.org/pypi/acme-auth/json",
                detail="Package not found on registry (404)",
            ),
            PackageStatus(
                name="acme-storage",
                normalized_name="acme-storage",
                version="0.1.0",
                action=ReleaseAction.PUBLISH,
                exists=False,
                url="https://pypi.org/pypi/acme-storage/json",
                detail="Package not found on registry (404)",
            ),
            PackageStatus(
                name="acme-cli",
                normalized_name="acme-cli",
                version="0.2.0",
                action=ReleaseAction.PUBLISH,
                exists=False,
                url="https://pypi.org/pypi/acme-cli/json",
                detail="Package not found on registry (404)",
            ),
        )
        with mock.patch("uv_ws_release.cli.check_workspace_status", return_value=fake_statuses):
            out_txt, err_txt = io.StringIO(), io.StringIO()
            code_txt = main(
                ["check", "--root", str(FIXTURE_DIAMOND), "--format", "text"],
                stdout=out_txt,
                stderr=err_txt,
            )
            self.assertEqual(code_txt, 0)
            self.assertIn("[SKIP   ] acme-core==0.1.0", out_txt.getvalue())
            self.assertIn("[PUBLISH] acme-cli==0.2.0", out_txt.getvalue())

            out_md, err_md = io.StringIO(), io.StringIO()
            code_md = main(
                ["check", "--root", str(FIXTURE_DIAMOND), "--format", "markdown"],
                stdout=out_md,
                stderr=err_md,
            )
            self.assertEqual(code_md, 0)
            self.assertIn("(PUBLISH: 3, SKIP: 1, UNKNOWN: 0)", out_md.getvalue())

    def test_publish_dry_run_and_execute_mutually_exclusive(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            with self.assertRaises(SystemExit) as ctx:
                main(["publish", "--dry-run", "--execute"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("not allowed with argument --dry-run", buf.getvalue())

    def test_cycle_and_missing_workspace_exit_code_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out, err = io.StringIO(), io.StringIO()
            code = main(["plan", "--root", str(root)], stdout=out, stderr=err)
            self.assertEqual(code, 1)
            self.assertIn("No pyproject.toml found", err.getvalue())

            (root / "pyproject.toml").write_text(
                '[tool.uv.workspace]\nmembers = ["packages/*"]\n',
                encoding="utf-8",
            )
            (root / "packages" / "x").mkdir(parents=True)
            (root / "packages" / "y").mkdir(parents=True)
            (root / "packages" / "x" / "pyproject.toml").write_text(
                '[project]\nname = "pkg-x"\nversion = "0.1.0"\ndependencies = ["pkg-y>=0.1.0"]\n',
                encoding="utf-8",
            )
            (root / "packages" / "y" / "pyproject.toml").write_text(
                '[project]\nname = "pkg-y"\nversion = "0.1.0"\ndependencies = ["pkg-x>=0.1.0"]\n',
                encoding="utf-8",
            )
            out2, err2 = io.StringIO(), io.StringIO()
            code2 = main(["plan", "--root", str(root)], stdout=out2, stderr=err2)
            self.assertEqual(code2, 1)
            self.assertIn("pkg-x -> pkg-y -> pkg-x", err2.getvalue())

    def test_module_subprocess_version_and_smoke(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = _SRC_DIR
        ver = subprocess.run(
            [sys.executable, "-m", "uv_ws_release", "--version"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(ver.returncode, 0)
        self.assertIn(f"uv-ws-release {__version__}", ver.stdout)

    def test_action_yml_contract_and_safety(self) -> None:
        action_text = (_ROOT_DIR / "action.yml").read_text(encoding="utf-8")
        self.assertIn("astral-sh/setup-uv", action_text)
        for output_name in ("waves-json", "package-count", "unpinned-count"):
            self.assertIn(output_name, action_text)
        self.assertIn("id-token: write", action_text)
        # Ensure no raw ${{ inputs.* }} interpolation occurs inside the shell `run: |` block
        run_section = action_text.split("run: |", maxsplit=1)[1]
        self.assertNotIn("${{ inputs.", run_section)


if __name__ == "__main__":
    unittest.main()
