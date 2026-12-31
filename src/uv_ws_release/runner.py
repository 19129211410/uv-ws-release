"""Wave-by-wave uv build/publish command runner and Markdown summary renderer."""

from __future__ import annotations

import os
import shlex
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .graph import ReleasePlan
from .registry import (
    DEFAULT_INDEX_BASE,
    PackageStatus,
    RegistryClient,
    RegistryError,
    ReleaseAction,
    check_workspace_status,
    wait_for_version,
)
from .workspace import UnpinnedSiblingIssue, WorkspaceMember


@dataclass(frozen=True)
class CommandStep:
    """A single ``uv build`` or ``uv publish`` command invocation (planned or executed)."""

    kind: str
    argv: tuple[str, ...]
    executed: bool
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""

    @property
    def command_str(self) -> str:
        return shlex.join(self.argv)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "argv": list(self.argv),
            "command": self.command_str,
            "executed": self.executed,
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
        }


@dataclass(frozen=True)
class PackageExecutionResult:
    """Result of planning or executing a single package within a release wave."""

    package: str
    normalized_name: str
    version: str
    wave: int
    action: str
    steps: tuple[CommandStep, ...]
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "package": self.package,
            "normalized_name": self.normalized_name,
            "version": self.version,
            "wave": self.wave,
            "action": self.action,
            "detail": self.detail,
            "steps": [step.to_dict() for step in self.steps],
        }


@dataclass(frozen=True)
class WaveExecutionResult:
    """Result of planning or executing one topological release wave."""

    wave: int
    packages: tuple[PackageExecutionResult, ...]
    waited_for: tuple[str, ...] = ()
    wait_succeeded: bool = True
    wait_detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "wave": self.wave,
            "packages": [pkg.to_dict() for pkg in self.packages],
            "waited_for": list(self.waited_for),
            "wait_succeeded": self.wait_succeeded,
            "wait_detail": self.wait_detail,
        }


@dataclass(frozen=True)
class PublishOptions:
    """Configuration options controlling wave-by-wave build and publish execution.

    ``dry_run`` defaults strictly to ``True``. Callers must explicitly pass
    ``dry_run=False`` (CLI ``--execute``) to invoke subprocesses.
    """

    dry_run: bool = True
    publish_url: str | None = None
    index_url: str | None = None
    index_base: str = DEFAULT_INDEX_BASE
    skip_existing: bool = False
    wait_index: bool = False
    wait_timeout: float = 300.0
    wait_interval: float = 5.0
    fail_on_unpinned: bool = False
    offline: bool = False
    out_dir: str = "dist"
    uv_bin: str = "uv"


@dataclass(frozen=True)
class PublishReport:
    """Complete execution or dry-run report across all topological release waves."""

    plan: ReleasePlan
    options: PublishOptions
    waves: tuple[WaveExecutionResult, ...]
    statuses: dict[str, PackageStatus]
    succeeded: bool
    exit_code: int
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": str(self.plan.workspace.root),
            "dry_run": self.options.dry_run,
            "succeeded": self.succeeded,
            "exit_code": self.exit_code,
            "error": self.error,
            "package_count": self.plan.package_count,
            "wave_count": self.plan.wave_count,
            "unpinned_count": len(self.plan.unpinned_issues),
            "waves": [wave.to_dict() for wave in self.waves],
            "unpinned_issues": [
                issue.to_dict() for issue in self.plan.unpinned_issues
            ],
        }


def _package_dist_dir(out_dir: str, member: WorkspaceMember) -> str:
    cleaned = out_dir.rstrip("/\\") or "dist"
    return f"{cleaned}/{member.normalized_name}"


def build_uv_build_command(
    member: WorkspaceMember,
    *,
    out_dir: str = "dist",
    uv_bin: str = "uv",
) -> tuple[str, ...]:
    """Construct the ``uv build`` command for a single workspace member."""
    pkg_out = _package_dist_dir(out_dir, member)
    return (
        uv_bin,
        "build",
        "--package",
        member.name,
        "--no-sources",
        "--clear",
        "--out-dir",
        pkg_out,
    )


def build_uv_publish_command(
    member: WorkspaceMember,
    *,
    out_dir: str = "dist",
    publish_url: str | None = None,
    index_url: str | None = None,
    uv_bin: str = "uv",
) -> tuple[str, ...]:
    """Construct the ``uv publish`` command for a single workspace member."""
    pkg_out = _package_dist_dir(out_dir, member)
    argv: list[str] = [uv_bin, "publish"]
    if publish_url:
        argv.extend(["--publish-url", publish_url])
    if index_url:
        argv.extend(["--check-url", index_url])
    argv.append(f"{pkg_out}/*")
    return tuple(argv)


def _default_command_runner(
    argv: Sequence[str],
    *,
    cwd: Path,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def execute_publish_plan(
    plan: ReleasePlan,
    options: PublishOptions | None = None,
    *,
    client: RegistryClient | None = None,
    command_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    wait_fn: Callable[..., bool] | None = None,
) -> PublishReport:
    """Generate and optionally execute wave-by-wave ``uv build`` / ``uv publish`` commands."""
    opts = options if options is not None else PublishOptions()
    active_client = client if client is not None else RegistryClient(index_base=opts.index_base)
    runner_fn = command_runner if command_runner is not None else _default_command_runner
    active_wait_fn = wait_fn if wait_fn is not None else wait_for_version

    if opts.fail_on_unpinned and plan.unpinned_issues:
        count = len(plan.unpinned_issues)
        return PublishReport(
            plan=plan,
            options=opts,
            waves=(),
            statuses={},
            succeeded=False,
            exit_code=2,
            error=(
                f"Aborted: found {count} unpinned internal sibling "
                "dependency issue(s) (--fail-on-unpinned)."
            ),
        )

    statuses: dict[str, PackageStatus] = {}
    if opts.skip_existing and not opts.offline:
        try:
            checked = check_workspace_status(
                plan,
                client=active_client,
                index_base=opts.index_base,
                offline=False,
            )
        except RegistryError as exc:
            return PublishReport(
                plan=plan,
                options=opts,
                waves=(),
                statuses={},
                succeeded=False,
                exit_code=1,
                error=str(exc),
            )
        statuses = {item.normalized_name: item for item in checked}

    wave_results: list[WaveExecutionResult] = []
    total_waves = len(plan.waves)

    for wave in plan.waves:
        pkg_results: list[PackageExecutionResult] = []
        wave_failed_error: str | None = None

        for member in wave.packages:
            status = statuses.get(member.normalized_name)
            if opts.skip_existing and status is not None and status.action == ReleaseAction.SKIP:
                pkg_results.append(
                    PackageExecutionResult(
                        package=member.name,
                        normalized_name=member.normalized_name,
                        version=member.version,
                        wave=wave.index,
                        action="SKIPPED",
                        steps=(),
                        detail=status.detail,
                    )
                )
                continue

            build_argv = build_uv_build_command(
                member,
                out_dir=opts.out_dir,
                uv_bin=opts.uv_bin,
            )
            publish_argv = build_uv_publish_command(
                member,
                out_dir=opts.out_dir,
                publish_url=opts.publish_url,
                index_url=opts.index_url,
                uv_bin=opts.uv_bin,
            )

            if opts.dry_run:
                pkg_results.append(
                    PackageExecutionResult(
                        package=member.name,
                        normalized_name=member.normalized_name,
                        version=member.version,
                        wave=wave.index,
                        action="DRY_RUN",
                        steps=(
                            CommandStep(kind="build", argv=build_argv, executed=False),
                            CommandStep(kind="publish", argv=publish_argv, executed=False),
                        ),
                        detail="Dry run — pass --execute to run build and publish",
                    )
                )
                continue

            executed_steps: list[CommandStep] = []
            for kind, argv in (("build", build_argv), ("publish", publish_argv)):
                try:
                    completed = runner_fn(argv, cwd=plan.workspace.root)
                except OSError as exc:
                    executed_steps.append(
                        CommandStep(
                            kind=kind,
                            argv=argv,
                            executed=True,
                            returncode=127,
                            stderr=str(exc),
                        )
                    )
                    wave_failed_error = (
                        f"Failed to invoke {kind} command for {member.name}=={member.version}: {exc}"
                    )
                    break

                step = CommandStep(
                    kind=kind,
                    argv=argv,
                    executed=True,
                    returncode=completed.returncode,
                    stdout=completed.stdout or "",
                    stderr=completed.stderr or "",
                )
                executed_steps.append(step)
                if completed.returncode != 0:
                    err_snippet = (completed.stderr or completed.stdout or "").strip()
                    suffix = f": {err_snippet}" if err_snippet else ""
                    wave_failed_error = (
                        f"Command '{step.command_str}' failed for "
                        f"{member.name}=={member.version} (exit {completed.returncode}){suffix}"
                    )
                    break

            if wave_failed_error is not None:
                pkg_results.append(
                    PackageExecutionResult(
                        package=member.name,
                        normalized_name=member.normalized_name,
                        version=member.version,
                        wave=wave.index,
                        action="FAILED",
                        steps=tuple(executed_steps),
                        detail=wave_failed_error,
                    )
                )
                break

            pkg_results.append(
                PackageExecutionResult(
                    package=member.name,
                    normalized_name=member.normalized_name,
                    version=member.version,
                    wave=wave.index,
                    action="PUBLISHED",
                    steps=tuple(executed_steps),
                    detail="Built and published",
                )
            )

        if wave_failed_error is not None:
            wave_results.append(
                WaveExecutionResult(
                    wave=wave.index,
                    packages=tuple(pkg_results),
                )
            )
            return PublishReport(
                plan=plan,
                options=opts,
                waves=tuple(wave_results),
                statuses=statuses,
                succeeded=False,
                exit_code=1,
                error=wave_failed_error,
            )

        waited_for: list[str] = []
        wait_succeeded = True
        wait_detail = ""
        has_more_waves = wave.index < total_waves - 1

        if opts.wait_index and has_more_waves:
            candidates = [
                pkg for pkg in pkg_results if pkg.action in ("PUBLISHED", "DRY_RUN")
            ]
            if candidates:
                waited_for = [f"{pkg.package}=={pkg.version}" for pkg in candidates]
                if opts.dry_run:
                    wait_detail = (
                        f"Dry run — would poll {opts.index_base} for "
                        f"{', '.join(waited_for)} before Wave {wave.index + 1}"
                    )
                else:
                    for pkg in candidates:
                        try:
                            visible = active_wait_fn(
                                pkg.package,
                                pkg.version,
                                client=active_client,
                                index_base=opts.index_base,
                                timeout=opts.wait_timeout,
                                interval=opts.wait_interval,
                            )
                        except RegistryError as exc:
                            wait_succeeded = False
                            wait_detail = (
                                f"Registry error while waiting for "
                                f"{pkg.package}=={pkg.version}: {exc}"
                            )
                            break

                        if not visible:
                            wait_succeeded = False
                            wait_detail = (
                                f"Timed out after {opts.wait_timeout:g}s waiting for "
                                f"{pkg.package}=={pkg.version} on {opts.index_base}"
                            )
                            break

                    if wait_succeeded:
                        wait_detail = (
                            f"Verified {len(candidates)} package(s) visible on "
                            f"{opts.index_base}"
                        )

        wave_results.append(
            WaveExecutionResult(
                wave=wave.index,
                packages=tuple(pkg_results),
                waited_for=tuple(waited_for),
                wait_succeeded=wait_succeeded,
                wait_detail=wait_detail,
            )
        )

        if not wait_succeeded:
            return PublishReport(
                plan=plan,
                options=opts,
                waves=tuple(wave_results),
                statuses=statuses,
                succeeded=False,
                exit_code=1,
                error=wait_detail,
            )

    return PublishReport(
        plan=plan,
        options=opts,
        waves=tuple(wave_results),
        statuses=statuses,
        succeeded=True,
        exit_code=0,
    )


def _escape_md(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def _render_unpinned_section(issues: Sequence[UnpinnedSiblingIssue]) -> list[str]:
    if not issues:
        return []
    lines = [
        "",
        f"### Unpinned Internal Sibling Warnings ({len(issues)})",
        "",
        "| Package | Section | Requirement | Workspace Source | Suggested Pin |",
        "| --- | --- | --- | --- | --- |",
    ]
    for issue in issues:
        ws_flag = "yes" if issue.uses_workspace_source else "no"
        lines.append(
            f"| `{_escape_md(issue.package)}` | `{_escape_md(issue.section)}` "
            f"| `{_escape_md(issue.raw_requirement)}` | {ws_flag} "
            f"| `{_escape_md(issue.suggestion)}` |"
        )
    return lines


def render_plan_markdown(plan: ReleasePlan) -> str:
    """Render a topological release plan as GitHub-flavored Markdown."""
    lines = [
        "## uv Workspace Release Plan",
        "",
        f"- **Packages:** {plan.package_count}",
        f"- **Release waves:** {plan.wave_count}",
        f"- **Unpinned internal siblings:** {len(plan.unpinned_issues)}",
        "",
        "| Wave | Package | Version | Path | Internal Dependencies |",
        "| ---: | --- | --- | --- | --- |",
    ]
    for wave in plan.waves:
        for pkg in wave.packages:
            deps = plan.dependency_map.get(pkg.normalized_name, ())
            deps_str = ", ".join(f"`{dep}`" for dep in deps) if deps else "—"
            lines.append(
                f"| Wave {wave.index} | `{_escape_md(pkg.name)}` "
                f"| `{_escape_md(pkg.version)}` | `{_escape_md(pkg.relative_path)}` "
                f"| {deps_str} |"
            )

    lines.extend(_render_unpinned_section(plan.unpinned_issues))
    return "\n".join(lines) + "\n"


def render_check_markdown(
    plan: ReleasePlan,
    statuses: Sequence[PackageStatus],
    *,
    index_base: str = DEFAULT_INDEX_BASE,
    offline: bool = False,
) -> str:
    """Render registry check results as GitHub-flavored Markdown."""
    status_by_pkg = {item.normalized_name: item for item in statuses}
    publish_count = sum(1 for item in statuses if item.action == ReleaseAction.PUBLISH)
    skip_count = sum(1 for item in statuses if item.action == ReleaseAction.SKIP)
    unknown_count = sum(1 for item in statuses if item.action == ReleaseAction.UNKNOWN)

    mode_label = "offline" if offline else index_base
    lines = [
        "## uv Workspace Release Check",
        "",
        f"- **Index:** `{_escape_md(mode_label)}`",
        f"- **Packages:** {plan.package_count} "
        f"(PUBLISH: {publish_count}, SKIP: {skip_count}, UNKNOWN: {unknown_count})",
        f"- **Unpinned internal siblings:** {len(plan.unpinned_issues)}",
        "",
        "| Wave | Package | Version | Action | Detail |",
        "| ---: | --- | --- | --- | --- |",
    ]
    for wave in plan.waves:
        for pkg in wave.packages:
            st = status_by_pkg[pkg.normalized_name]
            lines.append(
                f"| Wave {wave.index} | `{_escape_md(pkg.name)}` "
                f"| `{_escape_md(pkg.version)}` | **{st.action.value}** "
                f"| {_escape_md(st.detail)} |"
            )

    lines.extend(_render_unpinned_section(plan.unpinned_issues))
    return "\n".join(lines) + "\n"


def render_publish_markdown(report: PublishReport) -> str:
    """Render a publish or dry-run report as GitHub-flavored Markdown."""
    mode = "DRY-RUN" if report.options.dry_run else "EXECUTE"
    status_text = "SUCCEEDED" if report.succeeded else "FAILED"
    lines = [
        f"## uv Workspace Release Publish ({mode})",
        "",
        f"- **Result:** {status_text}",
        f"- **Packages:** {report.plan.package_count}",
        f"- **Release waves:** {report.plan.wave_count}",
        f"- **Unpinned internal siblings:** {len(report.plan.unpinned_issues)}",
    ]
    if report.error:
        lines.append(f"- **Error:** {_escape_md(report.error)}")

    if report.waves:
        lines.extend(
            [
                "",
                "| Wave | Package | Version | Status | Commands |",
                "| ---: | --- | --- | --- | --- |",
            ]
        )
        for wave_res in report.waves:
            for pkg in wave_res.packages:
                if pkg.steps:
                    cmds = "<br>".join(
                        f"`{_escape_md(step.command_str)}`" for step in pkg.steps
                    )
                else:
                    cmds = _escape_md(pkg.detail) if pkg.detail else "—"
                lines.append(
                    f"| Wave {wave_res.wave} | `{_escape_md(pkg.package)}` "
                    f"| `{_escape_md(pkg.version)}` | **{pkg.action}** | {cmds} |"
                )

        waits = [w for w in report.waves if w.waited_for]
        if waits:
            lines.extend(["", "### Inter-Wave Index Propagation Waits", ""])
            for w in waits:
                state = "OK" if w.wait_succeeded else "FAILED"
                lines.append(
                    f"- **After Wave {w.wave}** ({state}): {_escape_md(w.wait_detail)}"
                )

    lines.extend(_render_unpinned_section(report.plan.unpinned_issues))
    return "\n".join(lines) + "\n"


def write_step_summary(
    markdown: str,
    summary_path: str | Path | None = None,
) -> Path | None:
    """Append Markdown content to ``$GITHUB_STEP_SUMMARY`` when configured."""
    target_raw = (
        str(summary_path)
        if summary_path is not None
        else os.environ.get("GITHUB_STEP_SUMMARY", "")
    )
    if not target_raw.strip():
        return None

    target = Path(target_raw)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(markdown.rstrip() + "\n\n")
    return target
