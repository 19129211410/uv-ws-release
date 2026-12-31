"""PyPI, TestPyPI, and custom JSON API client for idempotent release checks and index polling."""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

from ._version import __version__
from .graph import ReleasePlan
from .workspace import normalize_name

DEFAULT_INDEX_BASE = "https://pypi.org/pypi"
TESTPYPI_INDEX_BASE = "https://test.pypi.org/pypi"


class ReleaseAction(str, Enum):
    """Determined release action for a workspace package."""

    PUBLISH = "PUBLISH"
    SKIP = "SKIP"
    UNKNOWN = "UNKNOWN"


class RegistryError(RuntimeError):
    """Raised when querying the package index JSON API fails."""

    def __init__(
        self,
        message: str,
        *,
        url: str,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.url = url
        self.status_code = status_code


@dataclass(frozen=True)
class PackageStatus:
    """Registry existence check result for a single workspace package version."""

    name: str
    normalized_name: str
    version: str
    action: ReleaseAction
    exists: bool | None
    url: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "normalized_name": self.normalized_name,
            "version": self.version,
            "action": self.action.value,
            "exists": self.exists,
            "url": self.url,
            "detail": self.detail,
        }


def default_user_agent() -> str:
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    return (
        f"uv-ws-release/{__version__} "
        f"(+https://github.com/19129211410/uv-ws-release) Python/{py_ver}"
    )


class RegistryClient:
    """Pure-stdlib client for PyPI-compatible ``{index_base}/{pkg}/json`` endpoints."""

    def __init__(
        self,
        index_base: str = DEFAULT_INDEX_BASE,
        *,
        timeout: float = 15.0,
        user_agent: str | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        cleaned = index_base.strip().rstrip("/")
        if not cleaned:
            raise ValueError("index_base cannot be empty.")
        self.index_base = cleaned
        self.timeout = timeout
        self.user_agent = user_agent or default_user_agent()
        self._opener = opener

    def package_json_url(self, package_name: str) -> str:
        """Build the JSON API URL for ``package_name``."""
        return f"{self.index_base}/{normalize_name(package_name)}/json"

    def fetch_releases(self, package_name: str) -> set[str] | None:
        """Return published version strings for ``package_name``, or ``None`` on HTTP 404."""
        url = self.package_json_url(package_name)
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "application/json",
            },
            method="GET",
        )
        open_fn = self._opener if self._opener is not None else urllib.request.urlopen

        try:
            response = open_fn(request, timeout=self.timeout)
            with response:
                raw_body = response.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise RegistryError(
                f"Registry returned HTTP {exc.code} for {url}: {exc.reason}",
                url=url,
                status_code=exc.code,
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RegistryError(
                f"Failed to contact registry at {url}: {exc}",
                url=url,
            ) from exc

        try:
            text = raw_body.decode("utf-8") if isinstance(raw_body, bytes) else str(raw_body)
            payload = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RegistryError(
                f"Invalid JSON payload from {url}: {exc}",
                url=url,
            ) from exc

        if not isinstance(payload, dict):
            raise RegistryError(
                f"Unexpected JSON root type from {url}: expected object.",
                url=url,
            )

        releases = payload.get("releases")
        if isinstance(releases, dict):
            return {str(ver) for ver in releases.keys()}

        info = payload.get("info")
        if isinstance(info, dict) and isinstance(info.get("version"), str):
            return {info["version"]}

        return set()

    def check_package(self, package_name: str, version: str) -> PackageStatus:
        """Check whether ``(package_name, version)`` already exists on the registry."""
        norm = normalize_name(package_name)
        url = self.package_json_url(package_name)
        releases = self.fetch_releases(package_name)

        if releases is None:
            return PackageStatus(
                name=package_name,
                normalized_name=norm,
                version=version,
                action=ReleaseAction.PUBLISH,
                exists=False,
                url=url,
                detail="Package not found on registry (404)",
            )

        if version in releases:
            return PackageStatus(
                name=package_name,
                normalized_name=norm,
                version=version,
                action=ReleaseAction.SKIP,
                exists=True,
                url=url,
                detail=f"Version {version} already exists on registry",
            )

        return PackageStatus(
            name=package_name,
            normalized_name=norm,
            version=version,
            action=ReleaseAction.PUBLISH,
            exists=False,
            url=url,
            detail=(
                f"Version {version} not yet published "
                f"({len(releases)} existing release(s))"
            ),
        )


def check_workspace_status(
    plan: ReleasePlan,
    *,
    client: RegistryClient | None = None,
    index_base: str = DEFAULT_INDEX_BASE,
    offline: bool = False,
) -> tuple[PackageStatus, ...]:
    """Check registry status for every package in ``plan`` in topological wave order."""
    active_client = client if client is not None else RegistryClient(index_base=index_base)
    results: list[PackageStatus] = []

    for member in plan.ordered_packages:
        url = active_client.package_json_url(member.name)
        if offline:
            results.append(
                PackageStatus(
                    name=member.name,
                    normalized_name=member.normalized_name,
                    version=member.version,
                    action=ReleaseAction.UNKNOWN,
                    exists=None,
                    url=url,
                    detail="Offline mode — registry not queried",
                )
            )
        else:
            results.append(active_client.check_package(member.name, member.version))

    return tuple(results)


def _is_retryable_error(exc: RegistryError) -> bool:
    if exc.status_code is None:
        return True
    return exc.status_code == 429 or exc.status_code >= 500


def wait_for_version(
    package_name: str,
    version: str,
    *,
    client: RegistryClient | None = None,
    index_base: str = DEFAULT_INDEX_BASE,
    timeout: float = 300.0,
    interval: float = 5.0,
    retry_errors: bool = True,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> bool:
    """Poll the registry JSON API until ``(package_name, version)`` becomes visible.

    Returns ``True`` as soon as the target version appears, or ``False`` if
    ``timeout`` seconds elapse before it becomes visible.
    """
    if timeout < 0:
        raise ValueError("timeout must be >= 0.")
    if interval <= 0:
        raise ValueError("interval must be > 0.")

    active_client = client if client is not None else RegistryClient(index_base=index_base)
    deadline = monotonic_fn() + timeout

    while True:
        try:
            status = active_client.check_package(package_name, version)
        except RegistryError as exc:
            if not retry_errors or not _is_retryable_error(exc):
                raise
            remaining = deadline - monotonic_fn()
            if remaining <= 0:
                raise
            sleep_fn(min(interval, remaining))
            continue

        if status.exists is True:
            return True

        remaining = deadline - monotonic_fn()
        if remaining <= 0:
            return False

        sleep_fn(min(interval, remaining))
