"""Unit tests for uv_ws_release.runner."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

_SRC_DIR = str(Path(__file__).resolve().parent.parent / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from uv_ws_release.graph import plan_workspace_release
from uv_ws_release.registry import RegistryClient
from uv_ws_release.runner import (
    PublishOptions,
    execute_publish_plan,
    render_plan_markdown,
    render_publish_markdown,
    write_step_summary,
)
from uv_ws_release.workspace import discover_workspace

FIXTURE_DIAMOND = Path(__file__).resolve().parent / "fixtures" / "diamond_workspace"


class _FakeHTTPResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestPublishRunner(unittest.TestCase):
    def test_defaults_strictly_to_dry_run_and_preserves_wave_order(self) -> None:
        plan = plan_workspace_release(discover_workspace(FIXTURE_DIAMOND))
        invoked: list[tuple[str, ...]] = []

        def spy_runner(argv: tuple[str, ...], *, cwd: Path) -> subprocess.CompletedProcess[str]:
            invoked.append(tuple(argv))
            return subprocess.CompletedProcess(list(argv), 0, "", "")

        # Default PublishOptions must have dry_run=True
        opts = PublishOptions(
            publish_url="https://test.pypi.org/legacy/",
            index_url="https://test.pypi.org/simple/",
            wait_index=True,
        )
        self.assertTrue(opts.dry_run)

        report = execute_publish_plan(plan, opts, command_runner=spy_runner)
        self.assertTrue(report.succeeded)
        self.assertEqual(report.exit_code, 0)
        # Zero subprocess invocations in dry-run mode
        self.assertEqual(invoked, [])

        # Verify wave order and exact command flags
        self.assertEqual(len(report.waves), 3)
        self.assertEqual([p.package for p in report.waves[0].packages], ["acme-core"])
        self.assertEqual(
            [p.package for p in report.waves[1].packages],
            ["acme-auth", "acme-storage"],
        )
        self.assertEqual([p.package for p in report.waves[2].packages], ["acme-cli"])

        core_steps = report.waves[0].packages[0].steps
        self.assertEqual(
            core_steps[0].argv,
            (
                "uv",
                "build",
                "--package",
                "acme-core",
                "--no-sources",
                "--clear",
                "--out-dir",
                "dist/acme-core",
            ),
        )
        self.assertEqual(
            core_steps[1].argv,
            (
                "uv",
                "publish",
                "--publish-url",
                "https://test.pypi.org/legacy/",
                "--check-url",
                "https://test.pypi.org/simple/",
                "dist/acme-core/*",
            ),
        )
        self.assertEqual(report.waves[0].waited_for, ("acme-core==0.1.0",))
        self.assertEqual(
            report.waves[1].waited_for,
            ("acme-auth==0.1.0", "acme-storage==0.1.0"),
        )
        # Final wave does not wait for a nonexistent next wave
        self.assertEqual(report.waves[2].waited_for, ())

    def test_execute_skip_existing_and_wait_index(self) -> None:
        plan = plan_workspace_release(discover_workspace(FIXTURE_DIAMOND))
        executed_cmds: list[tuple[str, ...]] = []
        waited: list[tuple[str, str]] = []

        def fake_opener(request: urllib.request.Request, timeout: float = 0.0) -> _FakeHTTPResponse:
            if request.full_url.endswith("/acme-core/json"):
                return _FakeHTTPResponse({"releases": {"0.1.0": []}})
            raise urllib.error.HTTPError(
                request.full_url, 404, "Not Found", hdrs={}, fp=io.BytesIO(b"")
            )

        def fake_runner(argv: tuple[str, ...], *, cwd: Path) -> subprocess.CompletedProcess[str]:
            self.assertEqual(cwd, plan.workspace.root)
            executed_cmds.append(tuple(argv))
            return subprocess.CompletedProcess(list(argv), 0, "ok", "")

        def fake_wait(pkg: str, ver: str, **kwargs: object) -> bool:
            waited.append((pkg, ver))
            return True

        client = RegistryClient(opener=fake_opener)
        opts = PublishOptions(
            dry_run=False,
            skip_existing=True,
            wait_index=True,
        )
        report = execute_publish_plan(
            plan,
            opts,
            client=client,
            command_runner=fake_runner,
            wait_fn=fake_wait,
        )

        self.assertTrue(report.succeeded)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(report.waves[0].packages[0].action, "SKIPPED")
        # Only 3 remaining packages built & published (6 commands total)
        self.assertEqual(len(executed_cmds), 6)
        self.assertEqual(
            [cmd[3] for cmd in executed_cmds if cmd[1] == "build"],
            ["acme-auth", "acme-storage", "acme-cli"],
        )
        # Wave 0 was skipped, so wait only ran after Wave 1 (before Wave 2)
        self.assertEqual(waited, [("acme-auth", "0.1.0"), ("acme-storage", "0.1.0")])

    def test_execute_aborts_subsequent_waves_on_command_failure(self) -> None:
        plan = plan_workspace_release(discover_workspace(FIXTURE_DIAMOND))
        executed_cmds: list[tuple[str, ...]] = []

        def failing_runner(argv: tuple[str, ...], *, cwd: Path) -> subprocess.CompletedProcess[str]:
            executed_cmds.append(tuple(argv))
            if argv[1] == "publish" and "acme-core" in argv[-1]:
                return subprocess.CompletedProcess(list(argv), 1, "", "403 Forbidden")
            return subprocess.CompletedProcess(list(argv), 0, "", "")

        report = execute_publish_plan(
            plan,
            PublishOptions(dry_run=False),
            command_runner=failing_runner,
        )
        self.assertFalse(report.succeeded)
        self.assertEqual(report.exit_code, 1)
        self.assertIn("403 Forbidden", report.error or "")
        # Only Wave 0 build + publish ran; Wave 1 & Wave 2 never started
        self.assertEqual(len(executed_cmds), 2)
        self.assertEqual(len(report.waves), 1)
        self.assertEqual(report.waves[0].packages[0].action, "FAILED")

    def test_execute_aborts_when_wait_index_times_out(self) -> None:
        plan = plan_workspace_release(discover_workspace(FIXTURE_DIAMOND))
        executed_cmds: list[tuple[str, ...]] = []

        def ok_runner(argv: tuple[str, ...], *, cwd: Path) -> subprocess.CompletedProcess[str]:
            executed_cmds.append(tuple(argv))
            return subprocess.CompletedProcess(list(argv), 0, "", "")

        def timeout_wait(pkg: str, ver: str, **kwargs: object) -> bool:
            return False

        report = execute_publish_plan(
            plan,
            PublishOptions(dry_run=False, wait_index=True, wait_timeout=10.0),
            command_runner=ok_runner,
            wait_fn=timeout_wait,
        )
        self.assertFalse(report.succeeded)
        self.assertEqual(report.exit_code, 1)
        self.assertIn("Timed out", report.error or "")
        # Only Wave 0 ran before wait timed out
        self.assertEqual(len(executed_cmds), 2)

    def test_fail_on_unpinned_blocks_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pyproject.toml").write_text(
                '[tool.uv.workspace]\nmembers = ["packages/*"]\n',
                encoding="utf-8",
            )
            (root / "packages" / "a").mkdir(parents=True)
            (root / "packages" / "b").mkdir(parents=True)
            (root / "packages" / "a" / "pyproject.toml").write_text(
                '[project]\nname = "lib-a"\nversion = "0.1.0"\ndependencies = []\n',
                encoding="utf-8",
            )
            (root / "packages" / "b" / "pyproject.toml").write_text(
                '[project]\nname = "lib-b"\nversion = "0.1.0"\ndependencies = ["lib-a"]\n'
                "[tool.uv.sources]\nlib-a = { workspace = true }\n",
                encoding="utf-8",
            )
            plan = plan_workspace_release(discover_workspace(root))
            called = []

            def spy(argv: tuple[str, ...], *, cwd: Path) -> subprocess.CompletedProcess[str]:
                called.append(argv)
                return subprocess.CompletedProcess(list(argv), 0, "", "")

            report = execute_publish_plan(
                plan,
                PublishOptions(dry_run=False, fail_on_unpinned=True),
                command_runner=spy,
            )
            self.assertFalse(report.succeeded)
            self.assertEqual(report.exit_code, 2)
            self.assertEqual(called, [])

    def test_markdown_rendering_and_github_step_summary(self) -> None:
        plan = plan_workspace_release(discover_workspace(FIXTURE_DIAMOND))
        md_plan = render_plan_markdown(plan)
        self.assertIn("## uv Workspace Release Plan", md_plan)
        self.assertIn("| Wave 0 | `acme-core` | `0.1.0` |", md_plan)
        self.assertIn("| Wave 2 | `acme-cli` | `0.2.0` |", md_plan)

        report = execute_publish_plan(plan, PublishOptions(dry_run=True))
        md_pub = render_publish_markdown(report)
        self.assertIn("## uv Workspace Release Publish (DRY-RUN)", md_pub)
        self.assertIn("uv build --package acme-core --no-sources", md_pub)

        with tempfile.TemporaryDirectory() as tmp:
            summary_file = Path(tmp) / "summary.md"
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary_file)}):
                written = write_step_summary(md_plan)
            self.assertEqual(written, summary_file)
            self.assertIn("## uv Workspace Release Plan", summary_file.read_text(encoding="utf-8"))

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GITHUB_STEP_SUMMARY", None)
            self.assertIsNone(write_step_summary(md_plan))


if __name__ == "__main__":
    unittest.main()
