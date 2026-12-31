"""Internal workspace dependency DAG construction and Kahn wave topological sort."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .workspace import UnpinnedSiblingIssue, Workspace, WorkspaceMember


class CycleError(ValueError):
    """Raised when circular internal dependencies exist inside a uv workspace."""

    def __init__(self, cycle: tuple[str, ...]) -> None:
        self.cycle = cycle
        chain = " -> ".join(cycle)
        super().__init__(f"Circular internal workspace dependency detected: {chain}")


@dataclass(frozen=True)
class ReleaseWave:
    """A parallelizable release wave of workspace packages."""

    index: int
    packages: tuple[WorkspaceMember, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "wave": self.index,
            "packages": [pkg.to_dict() for pkg in self.packages],
        }


@dataclass(frozen=True)
class ReleasePlan:
    """Complete topological release plan for a uv workspace."""

    workspace: Workspace
    waves: tuple[ReleaseWave, ...]
    dependency_map: dict[str, tuple[str, ...]]
    dependent_map: dict[str, tuple[str, ...]]
    unpinned_issues: tuple[UnpinnedSiblingIssue, ...]

    @property
    def package_count(self) -> int:
        return self.workspace.package_count

    @property
    def wave_count(self) -> int:
        return len(self.waves)

    @property
    def ordered_packages(self) -> tuple[WorkspaceMember, ...]:
        return tuple(pkg for wave in self.waves for pkg in wave.packages)

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": str(self.workspace.root),
            "package_count": self.package_count,
            "wave_count": self.wave_count,
            "unpinned_count": len(self.unpinned_issues),
            "waves": [
                {
                    "wave": wave.index,
                    "packages": [
                        {
                            **pkg.to_dict(),
                            "internal_dependencies": list(
                                self.dependency_map.get(pkg.normalized_name, ())
                            ),
                        }
                        for pkg in wave.packages
                    ],
                }
                for wave in self.waves
            ],
            "unpinned_issues": [issue.to_dict() for issue in self.unpinned_issues],
        }


def build_dependency_graph(
    workspace: Workspace,
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """Build internal workspace dependency and reverse-dependent adjacency maps.

    Returns ``(dependency_map, dependent_map)`` keyed by PEP 503 normalized name:
    - ``dependency_map[pkg]`` lists internal packages that ``pkg`` depends on.
    - ``dependent_map[pkg]`` lists internal packages that depend on ``pkg``.
    Self-references (e.g. ``pkg[all]`` depending on ``pkg[extra]``) are ignored.
    """
    member_names = set(workspace.members)
    deps_sets: dict[str, set[str]] = {name: set() for name in member_names}
    dependents_sets: dict[str, set[str]] = {name: set() for name in member_names}

    for norm_name, member in workspace.members.items():
        for _section, dep in member.all_dependencies_with_sections():
            target = dep.normalized_name
            if target in member_names and target != norm_name:
                deps_sets[norm_name].add(target)
                dependents_sets[target].add(norm_name)

    dependency_map = {
        name: tuple(sorted(deps_sets[name])) for name in sorted(member_names)
    }
    dependent_map = {
        name: tuple(sorted(dependents_sets[name])) for name in sorted(member_names)
    }
    return dependency_map, dependent_map


def _find_cycle(
    remaining: set[str],
    dependency_map: dict[str, tuple[str, ...]],
) -> tuple[str, ...]:
    """Find a deterministic cycle path among nodes left unprocessed by Kahn's sort."""
    unvisited = 0
    visiting = 1
    visited = 2

    state: dict[str, int] = {node: unvisited for node in remaining}
    path: list[str] = []
    index_in_path: dict[str, int] = {}

    def dfs(node: str) -> tuple[str, ...] | None:
        state[node] = visiting
        index_in_path[node] = len(path)
        path.append(node)

        for dep in dependency_map.get(node, ()):
            if dep not in remaining:
                continue
            dep_state = state[dep]
            if dep_state == visiting:
                start_idx = index_in_path[dep]
                return tuple(path[start_idx:] + [dep])
            if dep_state == unvisited:
                found = dfs(dep)
                if found is not None:
                    return found

        path.pop()
        del index_in_path[node]
        state[node] = visited
        return None

    for start in sorted(remaining):
        if state[start] == unvisited:
            cycle = dfs(start)
            if cycle is not None:
                return cycle

    # Defensive fallback (should be unreachable when Kahn leaves nodes behind).
    ordered = sorted(remaining)
    return tuple(ordered + [ordered[0]])


def compute_release_waves(workspace: Workspace) -> tuple[ReleaseWave, ...]:
    """Group workspace members into parallel release waves via Kahn topological sort.

    Wave 0 contains packages with zero internal workspace dependencies.
    Wave N contains packages whose internal workspace dependencies all appear in
    waves ``0 .. N-1``.

    Raises :class:`CycleError` with the exact cycle path if circular internal
    dependencies are present.
    """
    dependency_map, dependent_map = build_dependency_graph(workspace)
    in_degree: dict[str, int] = {
        name: len(deps) for name, deps in dependency_map.items()
    }

    current_wave = sorted(name for name, deg in in_degree.items() if deg == 0)
    waves: list[ReleaseWave] = []
    processed: set[str] = set()
    wave_idx = 0

    while current_wave:
        waves.append(
            ReleaseWave(
                index=wave_idx,
                packages=tuple(workspace.members[name] for name in current_wave),
            )
        )
        next_candidates: list[str] = []
        for pkg_name in current_wave:
            processed.add(pkg_name)
            for dependent in dependent_map[pkg_name]:
                in_degree[dependent] -= 1
                if in_degree[dependent] == 0:
                    next_candidates.append(dependent)
        current_wave = sorted(next_candidates)
        wave_idx += 1

    if len(processed) != len(workspace.members):
        remaining = set(workspace.members) - processed
        raise CycleError(_find_cycle(remaining, dependency_map))

    return tuple(waves)


def plan_workspace_release(workspace: Workspace) -> ReleasePlan:
    """Compute a complete :class:`ReleasePlan` for a discovered workspace."""
    dependency_map, dependent_map = build_dependency_graph(workspace)
    waves = compute_release_waves(workspace)
    return ReleasePlan(
        workspace=workspace,
        waves=waves,
        dependency_map=dependency_map,
        dependent_map=dependent_map,
        unpinned_issues=workspace.unpinned_issues,
    )
