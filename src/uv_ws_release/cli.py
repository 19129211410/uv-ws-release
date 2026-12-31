"""Command-line interface for uv-ws-release."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import TextIO

from ._version import __version__
from .graph import CycleError, ReleasePlan, plan_workspace_release
from .registry import (
    DEFAULT_INDEX_BASE,
    PackageStatus,
    RegistryClient,
    RegistryError,
    check_workspace_status,
)
from .runner import (
    PublishOptions,
    PublishReport,
    execute_publish_plan,
    render_check_markdown,
    render_plan_markdown,
    render_publish_markdown,
    write_step_summary,
)
from .workspace import WorkspaceError, discover_workspace


def _format_plan_text(plan: ReleasePlan) -> str:
    lines = [
        f"uv-ws-release {__version__} — Release Plan",
        f"Workspace: {plan.workspace.root}",
        (
            f"Packages: {plan.package_count} | Waves: {plan.wave_count} | "
            f"Unpinned siblings: {len(plan.unpinned_issues)}"
        ),
        "",
    ]
    for wave in plan.waves:
        lines.append(f"Wave {wave.index} ({len(wave.packages)} package(s)):")
        for pkg in wave.packages:
            deps = plan.dependency_map.get(pkg.normalized_name, ())
            dep_str = f" <- [{', '.join(deps)}]" if deps else ""
            lines.append(
                f"  - {pkg.name}=={pkg.version} ({pkg.relative_path}){dep_str}"
            )

    if plan.unpinned_issues:
        lines.append("")
        lines.append(
            f"WARNING: {len(plan.unpinned_issues)} unpinned internal sibling "
            "dependency issue(s) detected:"
        )
        for issue in plan.unpinned_issues:
            lines.append(
                f"  ! {issue.package} [{issue.section}]: {issue.raw_requirement!r} "
                f"-> pin as {issue.suggestion!r}"
            )
            lines.append(f"    {issue.reason}")

    return "\n".join(lines) + "\n"


def _format_check_text(
    plan: ReleasePlan,
    statuses: Sequence[PackageStatus],
    *,
    index_base: str,
    offline: bool,
) -> str:
    status_by_pkg = {item.normalized_name: item for item in statuses}
    index_label = "offline" if offline else index_base
    lines = [
        f"uv-ws-release {__version__} — Registry Check ({index_label})",
        f"Workspace: {plan.workspace.root}",
        "",
    ]
    for wave in plan.waves:
        lines.append(f"Wave {wave.index}:")
        for pkg in wave.packages:
            st = status_by_pkg[pkg.normalized_name]
            lines.append(
                f"  [{st.action.value:<7}] {pkg.name}=={pkg.version} — {st.detail}"
            )

    if plan.unpinned_issues:
        lines.append("")
        lines.append(
            f"WARNING: {len(plan.unpinned_issues)} unpinned internal sibling "
            "dependency issue(s) detected:"
        )
        for issue in plan.unpinned_issues:
            lines.append(
                f"  ! {issue.package} [{issue.section}]: {issue.raw_requirement!r} "
                f"-> pin as {issue.suggestion!r}"
            )

    return "\n".join(lines) + "\n"


def _format_publish_text(report: PublishReport) -> str:
    mode = "DRY-RUN" if report.options.dry_run else "EXECUTE"
    lines = [
        f"uv-ws-release {__version__} — Publish ({mode})",
        f"Workspace: {report.plan.workspace.root}",
        "",
    ]
    for wave_res in report.waves:
        lines.append(f"Wave {wave_res.wave}:")
        for pkg in wave_res.packages:
            lines.append(
                f"  [{pkg.action:<9}] {pkg.package}=={pkg.version} ({pkg.detail})"
            )
            for step in pkg.steps:
                prefix = "$" if step.executed else ">"
                lines.append(f"      {prefix} {step.command_str}")
        if wave_res.waited_for:
            lines.append(f"  [WAIT     ] {wave_res.wait_detail}")

    if report.plan.unpinned_issues:
        lines.append("")
        lines.append(
            f"WARNING: {len(report.plan.unpinned_issues)} unpinned internal sibling "
            "dependency issue(s) detected:"
        )
        for issue in report.plan.unpinned_issues:
            lines.append(
                f"  ! {issue.package} [{issue.section}]: {issue.raw_requirement!r} "
                f"-> pin as {issue.suggestion!r}"
            )

    if report.error:
        lines.append("")
        lines.append(f"ERROR: {report.error}")

    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="uv-ws-release",
        description=(
            "Topological release planner, pre-flight auditor, and wave-by-wave "
            "publisher for uv workspaces."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # plan
    plan_parser = subparsers.add_parser(
        "plan",
        help="Compute topological release waves and audit internal sibling pins.",
    )
    plan_parser.add_argument(
        "--root",
        default=".",
        help="Path to the uv workspace root directory (default: .)",
    )
    plan_parser.add_argument(
        "--format",
        choices=("text", "json", "markdown"),
        default="text",
        help="Output format (default: text)",
    )
    plan_parser.add_argument(
        "--step-summary",
        action="store_true",
        help="Append Markdown release wave table to $GITHUB_STEP_SUMMARY.",
    )
    plan_parser.add_argument(
        "--fail-on-unpinned",
        action="store_true",
        help="Exit with code 2 if unpinned internal sibling dependencies are found.",
    )

    # check
    check_parser = subparsers.add_parser(
        "check",
        help="Check PyPI / TestPyPI / custom JSON API for already-published versions.",
    )
    check_parser.add_argument(
        "--root",
        default=".",
        help="Path to the uv workspace root directory (default: .)",
    )
    check_parser.add_argument(
        "--index-base",
        default=DEFAULT_INDEX_BASE,
        help=f"Registry JSON API base URL (default: {DEFAULT_INDEX_BASE})",
    )
    check_parser.add_argument(
        "--offline",
        action="store_true",
        help="Skip registry HTTP queries and mark package status as UNKNOWN.",
    )
    check_parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="HTTP request timeout in seconds (default: 15.0).",
    )
    check_parser.add_argument(
        "--format",
        choices=("text", "json", "markdown"),
        default="text",
        help="Output format (default: text)",
    )
    check_parser.add_argument(
        "--step-summary",
        action="store_true",
        help="Append Markdown check report to $GITHUB_STEP_SUMMARY.",
    )
    check_parser.add_argument(
        "--fail-on-unpinned",
        action="store_true",
        help="Exit with code 2 if unpinned internal sibling dependencies are found.",
    )

    # publish
    pub_parser = subparsers.add_parser(
        "publish",
        help="Plan (default --dry-run) or execute wave-by-wave uv build and uv publish.",
    )
    pub_parser.add_argument(
        "--root",
        default=".",
        help="Path to the uv workspace root directory (default: .)",
    )
    mode_group = pub_parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned wave commands without invoking uv (default).",
    )
    mode_group.add_argument(
        "--execute",
        action="store_true",
        help="Execute uv build and uv publish subprocesses wave by wave.",
    )
    pub_parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip packages whose version already exists on the registry.",
    )
    pub_parser.add_argument(
        "--wait-index",
        action="store_true",
        help="Poll registry between waves until published versions are visible.",
    )
    pub_parser.add_argument(
        "--wait-timeout",
        type=float,
        default=300.0,
        help="Seconds to wait per package when --wait-index is set (default: 300).",
    )
    pub_parser.add_argument(
        "--wait-interval",
        type=float,
        default=5.0,
        help="Polling interval in seconds when --wait-index is set (default: 5).",
    )
    pub_parser.add_argument(
        "--publish-url",
        default=None,
        help="Upload endpoint URL passed to 'uv publish --publish-url'.",
    )
    pub_parser.add_argument(
        "--index-url",
        default=None,
        help="Simple index URL passed to 'uv publish --check-url'.",
    )
    pub_parser.add_argument(
        "--index-base",
        default=DEFAULT_INDEX_BASE,
        help=f"Registry JSON API base URL for checks/polling (default: {DEFAULT_INDEX_BASE})",
    )
    pub_parser.add_argument(
        "--offline",
        action="store_true",
        help="Disable registry HTTP checks during publish planning.",
    )
    pub_parser.add_argument(
        "--out-dir",
        default="dist",
        help="Base output directory for per-package build artifacts (default: dist).",
    )
    pub_parser.add_argument(
        "--fail-on-unpinned",
        action="store_true",
        help="Abort with exit code 2 if unpinned internal sibling dependencies are found.",
    )
    pub_parser.add_argument(
        "--format",
        choices=("text", "json", "markdown"),
        default="text",
        help="Output format (default: text)",
    )
    pub_parser.add_argument(
        "--step-summary",
        action="store_true",
        help="Append Markdown publish report to $GITHUB_STEP_SUMMARY.",
    )

    return parser


def _handle_plan(args: argparse.Namespace, out: TextIO) -> int:
    workspace = discover_workspace(args.root)
    plan = plan_workspace_release(workspace)
    markdown = render_plan_markdown(plan)

    if args.format == "json":
        out.write(json.dumps(plan.to_dict(), indent=2) + "\n")
    elif args.format == "markdown":
        out.write(markdown)
    else:
        out.write(_format_plan_text(plan))

    if args.step_summary:
        write_step_summary(markdown)

    if args.fail_on_unpinned and plan.unpinned_issues:
        return 2
    return 0


def _handle_check(args: argparse.Namespace, out: TextIO) -> int:
    workspace = discover_workspace(args.root)
    plan = plan_workspace_release(workspace)
    client = RegistryClient(index_base=args.index_base, timeout=args.timeout)
    statuses = check_workspace_status(
        plan,
        client=client,
        index_base=args.index_base,
        offline=args.offline,
    )
    markdown = render_check_markdown(
        plan,
        statuses,
        index_base=args.index_base,
        offline=args.offline,
    )

    if args.format == "json":
        payload = {
            **plan.to_dict(),
            "index_base": args.index_base,
            "offline": args.offline,
            "packages": [status.to_dict() for status in statuses],
        }
        out.write(json.dumps(payload, indent=2) + "\n")
    elif args.format == "markdown":
        out.write(markdown)
    else:
        out.write(
            _format_check_text(
                plan,
                statuses,
                index_base=args.index_base,
                offline=args.offline,
            )
        )

    if args.step_summary:
        write_step_summary(markdown)

    if args.fail_on_unpinned and plan.unpinned_issues:
        return 2
    return 0


def _handle_publish(args: argparse.Namespace, out: TextIO) -> int:
    workspace = discover_workspace(args.root)
    plan = plan_workspace_release(workspace)
    dry_run = not args.execute
    options = PublishOptions(
        dry_run=dry_run,
        publish_url=args.publish_url,
        index_url=args.index_url,
        index_base=args.index_base,
        skip_existing=args.skip_existing,
        wait_index=args.wait_index,
        wait_timeout=args.wait_timeout,
        wait_interval=args.wait_interval,
        fail_on_unpinned=args.fail_on_unpinned,
        offline=args.offline,
        out_dir=args.out_dir,
    )
    report = execute_publish_plan(plan, options)
    markdown = render_publish_markdown(report)

    if args.format == "json":
        out.write(json.dumps(report.to_dict(), indent=2) + "\n")
    elif args.format == "markdown":
        out.write(markdown)
    else:
        out.write(_format_publish_text(report))

    if args.step_summary:
        write_step_summary(markdown)

    return report.exit_code


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """CLI entry point returning a process exit code."""
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.command == "plan":
            return _handle_plan(args, out)
        if args.command == "check":
            return _handle_check(args, out)
        if args.command == "publish":
            return _handle_publish(args, out)
    except (WorkspaceError, CycleError, RegistryError, ValueError) as exc:
        err.write(f"error: {exc}\n")
        return 1

    err.write(f"error: unknown command {args.command!r}\n")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
