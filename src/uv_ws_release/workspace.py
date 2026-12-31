"""Discovery, PEP 503/508 parsing, and pre-flight auditing for uv workspaces."""

from __future__ import annotations

import fnmatch
import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

_NORMALIZE_RE = re.compile(r"[-_.]+")
_REQ_NAME_RE = re.compile(
    r"^\s*(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)"
    r"(?:\s*\[\s*(?P<extras>[^\]]*)\s*\])?"
    r"(?P<rest>.*)$"
)
_VERSION_OP_RE = re.compile(r"(===|==|!=|<=|>=|~=|<(?!>)|>)")
_GLOB_CHARS = frozenset("*?[")


class WorkspaceError(ValueError):
    """Raised when a uv workspace cannot be discovered or parsed."""


@dataclass(frozen=True)
class DependencySpec:
    """Parsed PEP 508 dependency requirement."""

    raw: str
    name: str
    normalized_name: str
    extras: tuple[str, ...] = ()
    specifier: str = ""
    url: str | None = None
    marker: str | None = None

    @property
    def has_version_constraint(self) -> bool:
        """Return True when an explicit PEP 440 version specifier is declared."""
        return bool(self.specifier and _VERSION_OP_RE.search(self.specifier))


@dataclass(frozen=True)
class UnpinnedSiblingIssue:
    """An internal workspace dependency missing an explicit version constraint."""

    package: str
    package_normalized: str
    dependency: str
    dependency_normalized: str
    raw_requirement: str
    section: str
    uses_workspace_source: bool
    target_version: str
    reason: str
    suggestion: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "package": self.package,
            "package_normalized": self.package_normalized,
            "dependency": self.dependency,
            "dependency_normalized": self.dependency_normalized,
            "raw_requirement": self.raw_requirement,
            "section": self.section,
            "uses_workspace_source": self.uses_workspace_source,
            "target_version": self.target_version,
            "reason": self.reason,
            "suggestion": self.suggestion,
        }


@dataclass(frozen=True)
class WorkspaceMember:
    """Parsed metadata for a single uv workspace member package."""

    name: str
    normalized_name: str
    version: str
    path: Path
    relative_path: str
    pyproject_path: Path
    dependencies: tuple[DependencySpec, ...]
    optional_dependencies: dict[str, tuple[DependencySpec, ...]]
    uv_sources: dict[str, tuple[dict[str, Any], ...]]
    is_root: bool = False

    def all_dependencies_with_sections(self) -> list[tuple[str, DependencySpec]]:
        """Return all published dependencies tagged with their pyproject section."""
        items: list[tuple[str, DependencySpec]] = [
            ("dependencies", dep) for dep in self.dependencies
        ]
        for extra in sorted(self.optional_dependencies):
            for dep in self.optional_dependencies[extra]:
                items.append((f"optional-dependencies.{extra}", dep))
        return items

    def uses_workspace_source(self, normalized_dep: str) -> bool:
        """Return True if ``normalized_dep`` uses ``workspace = true`` in ``tool.uv.sources``."""
        entries = self.uv_sources.get(normalized_dep, ())
        return any(entry.get("workspace") is True for entry in entries)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "normalized_name": self.normalized_name,
            "version": self.version,
            "relative_path": self.relative_path,
            "is_root": self.is_root,
        }


@dataclass(frozen=True)
class Workspace:
    """A discovered uv workspace with parsed members and audit findings."""

    root: Path
    pyproject_path: Path
    member_patterns: tuple[str, ...]
    exclude_patterns: tuple[str, ...]
    members: dict[str, WorkspaceMember]
    unpinned_issues: tuple[UnpinnedSiblingIssue, ...]

    @property
    def package_count(self) -> int:
        return len(self.members)


def normalize_name(name: str) -> str:
    """Normalize a Python distribution name per PEP 503."""
    cleaned = name.strip()
    if not cleaned:
        raise WorkspaceError("Package name cannot be empty.")
    return _NORMALIZE_RE.sub("-", cleaned).lower()


def _split_marker(text: str) -> tuple[str, str | None]:
    """Split a requirement remainder into (before_marker, marker) outside quotes."""
    in_quote: str | None = None
    for idx, ch in enumerate(text):
        if ch in ("'", '"'):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
        elif ch == ";" and in_quote is None:
            before = text[:idx].strip()
            marker = text[idx + 1 :].strip()
            return before, marker or None
    return text.strip(), None


def parse_requirement(raw: str) -> DependencySpec:
    """Parse a PEP 508 dependency string using only the Python standard library."""
    if not isinstance(raw, str) or not raw.strip():
        raise WorkspaceError(f"Invalid PEP 508 dependency specifier: {raw!r}")

    match = _REQ_NAME_RE.match(raw.strip())
    if not match:
        raise WorkspaceError(f"Unable to parse PEP 508 dependency: {raw!r}")

    name = match.group("name")
    extras_raw = match.group("extras")
    extras: tuple[str, ...] = ()
    if extras_raw is not None:
        extras = tuple(
            part.strip() for part in extras_raw.split(",") if part.strip()
        )

    rest, marker = _split_marker(match.group("rest"))
    url: str | None = None
    specifier = ""

    if rest.startswith("@"):
        url = rest[1:].strip() or None
    elif rest:
        if rest.startswith("(") and rest.endswith(")"):
            rest = rest[1:-1].strip()
        specifier = rest

    return DependencySpec(
        raw=raw.strip(),
        name=name,
        normalized_name=normalize_name(name),
        extras=extras,
        specifier=specifier,
        url=url,
        marker=marker,
    )


def parse_requirement_name(raw: str) -> str:
    """Return the PEP 503 normalized package name from a PEP 508 requirement."""
    return parse_requirement(raw).normalized_name


def parse_requirement_specifier(raw: str) -> str:
    """Return the version specifier portion from a PEP 508 requirement."""
    return parse_requirement(raw).specifier


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise WorkspaceError(f"Failed to read {path}: {exc}") from exc
    try:
        return tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise WorkspaceError(f"Failed to parse TOML in {path}: {exc}") from exc


def _parse_uv_sources(data: dict[str, Any]) -> dict[str, tuple[dict[str, Any], ...]]:
    """Extract normalized ``[tool.uv.sources]`` entries from parsed pyproject data."""
    tool = data.get("tool")
    if not isinstance(tool, dict):
        return {}
    uv_cfg = tool.get("uv")
    if not isinstance(uv_cfg, dict):
        return {}
    raw_sources = uv_cfg.get("sources")
    if not isinstance(raw_sources, dict):
        return {}

    parsed: dict[str, tuple[dict[str, Any], ...]] = {}
    for key, value in raw_sources.items():
        if not isinstance(key, str):
            continue
        norm_key = normalize_name(key)
        if isinstance(value, dict):
            parsed[norm_key] = (dict(value),)
        elif isinstance(value, list):
            dicts = tuple(dict(item) for item in value if isinstance(item, dict))
            if dicts:
                parsed[norm_key] = dicts
    return parsed


def _clean_pattern(pattern: str) -> str:
    cleaned = pattern.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned != "/":
        cleaned = cleaned.rstrip("/")
    return cleaned or "."


def _has_glob_magic(pattern: str) -> bool:
    return any(ch in _GLOB_CHARS for ch in pattern)


def _matches_any_exclude(
    root: Path,
    candidate: Path,
    exclude_patterns: Sequence[str],
    exclude_resolved_cache: dict[str, set[Path]],
) -> bool:
    resolved_candidate = candidate.resolve()
    try:
        rel_posix = resolved_candidate.relative_to(root).as_posix()
    except ValueError:
        return False

    for raw_pattern in exclude_patterns:
        pattern = _clean_pattern(raw_pattern)
        if pattern == "." and resolved_candidate == root:
            return True

        matched_paths = exclude_resolved_cache.get(pattern)
        if matched_paths is None:
            matched_paths = set()
            if pattern == ".":
                matched_paths.add(root)
            else:
                direct = (root / pattern).resolve()
                matched_paths.add(direct)
                if _has_glob_magic(pattern):
                    for found in root.glob(pattern):
                        matched_paths.add(found.resolve())
            exclude_resolved_cache[pattern] = matched_paths

        if resolved_candidate in matched_paths:
            return True

        if rel_posix != ".":
            if fnmatch.fnmatch(rel_posix, pattern):
                return True
            if PurePosixPath(rel_posix).match(pattern):
                return True

    return False


def _discover_member_dirs(
    root: Path,
    root_data: dict[str, Any],
    member_patterns: Sequence[str],
    exclude_patterns: Sequence[str],
) -> list[Path]:
    exclude_cache: dict[str, set[Path]] = {}
    discovered: dict[Path, Path] = {}

    # In uv, a root pyproject.toml with [project] is itself a workspace member unless excluded.
    root_project = root_data.get("project")
    if isinstance(root_project, dict) and isinstance(root_project.get("name"), str):
        if not _matches_any_exclude(root, root, exclude_patterns, exclude_cache):
            discovered[root] = root

    for raw_pattern in member_patterns:
        pattern = _clean_pattern(raw_pattern)
        if pattern == ".":
            if not _matches_any_exclude(root, root, exclude_patterns, exclude_cache):
                discovered[root] = root
            continue

        if _has_glob_magic(pattern):
            matches = sorted(root.glob(pattern), key=lambda p: p.as_posix())
            for candidate in matches:
                resolved = candidate.resolve()
                if not resolved.is_dir():
                    continue
                if _matches_any_exclude(root, resolved, exclude_patterns, exclude_cache):
                    continue
                if not (resolved / "pyproject.toml").is_file():
                    continue
                discovered[resolved] = resolved
        else:
            candidate = (root / pattern).resolve()
            if _matches_any_exclude(root, candidate, exclude_patterns, exclude_cache):
                continue
            if not candidate.is_dir() or not (candidate / "pyproject.toml").is_file():
                raise WorkspaceError(
                    f"Workspace member {raw_pattern!r} does not exist or has no pyproject.toml: {candidate}"
                )
            discovered[candidate] = candidate

    return sorted(discovered.values(), key=lambda p: p.relative_to(root).as_posix())


def _parse_member(
    root: Path,
    member_dir: Path,
    root_sources: dict[str, tuple[dict[str, Any], ...]],
) -> WorkspaceMember:
    pyproject_path = member_dir / "pyproject.toml"
    data = _load_toml(pyproject_path)
    project = data.get("project")
    if not isinstance(project, dict):
        raise WorkspaceError(f"Missing [project] table in {pyproject_path}")

    raw_name = project.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise WorkspaceError(f"Missing or invalid [project].name in {pyproject_path}")

    raw_version = project.get("version")
    if not isinstance(raw_version, str) or not raw_version.strip():
        dynamic = project.get("dynamic", [])
        if isinstance(dynamic, list) and "version" in dynamic:
            raise WorkspaceError(
                f"Package {raw_name!r} in {pyproject_path} declares dynamic version; "
                "static [project].version is required for release planning."
            )
        raise WorkspaceError(
            f"Missing or invalid [project].version for {raw_name!r} in {pyproject_path}"
        )

    raw_deps = project.get("dependencies", [])
    if not isinstance(raw_deps, list):
        raise WorkspaceError(
            f"[project].dependencies must be an array in {pyproject_path}"
        )
    dependencies = tuple(parse_requirement(item) for item in raw_deps)

    raw_opt = project.get("optional-dependencies", {})
    if not isinstance(raw_opt, dict):
        raise WorkspaceError(
            f"[project].optional-dependencies must be a table in {pyproject_path}"
        )
    optional_dependencies: dict[str, tuple[DependencySpec, ...]] = {}
    for extra_name, extra_deps in raw_opt.items():
        if not isinstance(extra_deps, list):
            raise WorkspaceError(
                f"[project.optional-dependencies].{extra_name} must be an array in {pyproject_path}"
            )
        optional_dependencies[str(extra_name)] = tuple(
            parse_requirement(item) for item in extra_deps
        )

    member_sources = _parse_uv_sources(data)
    merged_sources = dict(root_sources)
    merged_sources.update(member_sources)

    rel = member_dir.relative_to(root).as_posix()
    return WorkspaceMember(
        name=raw_name.strip(),
        normalized_name=normalize_name(raw_name),
        version=raw_version.strip(),
        path=member_dir,
        relative_path=rel,
        pyproject_path=pyproject_path,
        dependencies=dependencies,
        optional_dependencies=optional_dependencies,
        uv_sources=merged_sources,
        is_root=(member_dir == root),
    )


def detect_unpinned_siblings(
    members: dict[str, WorkspaceMember],
) -> tuple[UnpinnedSiblingIssue, ...]:
    """Detect internal workspace sibling dependencies missing explicit version specifiers."""
    issues: list[UnpinnedSiblingIssue] = []

    for norm_name in sorted(members):
        member = members[norm_name]
        for section, dep in member.all_dependencies_with_sections():
            target = members.get(dep.normalized_name)
            if target is None or target.normalized_name == member.normalized_name:
                continue

            if dep.has_version_constraint:
                continue

            uses_ws = member.uses_workspace_source(target.normalized_name)
            if dep.url is not None:
                reason = (
                    f"Direct URL dependency ({dep.url}) on workspace sibling "
                    f"'{target.name}' is not publishable to PyPI."
                )
            elif uses_ws:
                reason = (
                    f"References workspace sibling '{target.name}' via "
                    "[tool.uv.sources] (workspace = true) without an explicit "
                    f"version constraint in [project].{section}; "
                    "'uv build --no-sources' will publish an unpinned requirement."
                )
            else:
                reason = (
                    f"Depends on workspace sibling '{target.name}' in "
                    f"[project].{section} without an explicit version constraint."
                )

            extras_part = f"[{','.join(dep.extras)}]" if dep.extras else ""
            marker_part = f"; {dep.marker}" if dep.marker else ""
            suggestion = f"{dep.name}{extras_part}>={target.version}{marker_part}"

            issues.append(
                UnpinnedSiblingIssue(
                    package=member.name,
                    package_normalized=member.normalized_name,
                    dependency=target.name,
                    dependency_normalized=target.normalized_name,
                    raw_requirement=dep.raw,
                    section=section,
                    uses_workspace_source=uses_ws,
                    target_version=target.version,
                    reason=reason,
                    suggestion=suggestion,
                )
            )

    return tuple(issues)


def discover_workspace(root: str | Path = ".") -> Workspace:
    """Discover and parse a uv workspace rooted at ``root``."""
    root_path = Path(root).resolve()
    if root_path.is_file() and root_path.name == "pyproject.toml":
        root_path = root_path.parent

    pyproject_path = root_path / "pyproject.toml"
    if not pyproject_path.is_file():
        raise WorkspaceError(f"No pyproject.toml found at {pyproject_path}")

    root_data = _load_toml(pyproject_path)
    tool = root_data.get("tool")
    uv_cfg = tool.get("uv") if isinstance(tool, dict) else None
    ws_cfg = uv_cfg.get("workspace") if isinstance(uv_cfg, dict) else None
    if not isinstance(ws_cfg, dict):
        raise WorkspaceError(
            f"No [tool.uv.workspace] table found in {pyproject_path}"
        )

    raw_members = ws_cfg.get("members", [])
    if not isinstance(raw_members, list) or not all(
        isinstance(item, str) for item in raw_members
    ):
        raise WorkspaceError(
            f"[tool.uv.workspace].members must be a list of strings in {pyproject_path}"
        )

    raw_exclude = ws_cfg.get("exclude", [])
    if not isinstance(raw_exclude, list) or not all(
        isinstance(item, str) for item in raw_exclude
    ):
        raise WorkspaceError(
            f"[tool.uv.workspace].exclude must be a list of strings in {pyproject_path}"
        )

    root_sources = _parse_uv_sources(root_data)
    member_dirs = _discover_member_dirs(
        root_path, root_data, raw_members, raw_exclude
    )

    if not member_dirs:
        raise WorkspaceError(
            f"No workspace members found under {root_path} "
            f"(members={raw_members!r}, exclude={raw_exclude!r})"
        )

    members: dict[str, WorkspaceMember] = {}
    for member_dir in member_dirs:
        member = _parse_member(root_path, member_dir, root_sources)
        existing = members.get(member.normalized_name)
        if existing is not None:
            raise WorkspaceError(
                f"Duplicate workspace package name {member.normalized_name!r}: "
                f"{existing.pyproject_path} and {member.pyproject_path}"
            )
        members[member.normalized_name] = member

    unpinned_issues = detect_unpinned_siblings(members)

    return Workspace(
        root=root_path,
        pyproject_path=pyproject_path,
        member_patterns=tuple(raw_members),
        exclude_patterns=tuple(raw_exclude),
        members=members,
        unpinned_issues=unpinned_issues,
    )
