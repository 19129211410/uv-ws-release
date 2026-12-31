"""Unit tests for uv_ws_release.registry."""

from __future__ import annotations

import io
import json
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_SRC_DIR = str(Path(__file__).resolve().parent.parent / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from uv_ws_release.graph import plan_workspace_release
from uv_ws_release.registry import (
    TESTPYPI_INDEX_BASE,
    RegistryClient,
    RegistryError,
    ReleaseAction,
    check_workspace_status,
    wait_for_version,
)
from uv_ws_release.workspace import discover_workspace

FIXTURE_DIAMOND = Path(__file__).resolve().parent / "fixtures" / "diamond_workspace"


class _FakeHTTPResponse:
    def __init__(self, payload: Any) -> None:
        if isinstance(payload, bytes):
            self._data = payload
        elif isinstance(payload, str):
            self._data = payload.encode("utf-8")
        else:
            self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _http_error(url: str, code: int, msg: str = "Error") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, msg, hdrs={}, fp=io.BytesIO(b""))


class TestRegistryClient(unittest.TestCase):
    def test_url_normalization_and_user_agent_header(self) -> None:
        captured: list[urllib.request.Request] = []

        def fake_opener(request: urllib.request.Request, timeout: float = 0.0) -> _FakeHTTPResponse:
            captured.append(request)
            return _FakeHTTPResponse({"releases": {"0.1.0": [{"filename": "x.whl"}]}})

        client = RegistryClient(
            index_base=f"{TESTPYPI_INDEX_BASE}/",
            opener=fake_opener,
        )
        status = client.check_package("Acme_Core", "0.1.0")

        self.assertEqual(status.action, ReleaseAction.SKIP)
        self.assertTrue(status.exists)
        self.assertEqual(status.url, "https://test.pypi.org/pypi/acme-core/json")
        self.assertEqual(len(captured), 1)
        self.assertIn("uv-ws-release/", captured[0].get_header("User-agent"))
        self.assertEqual(captured[0].get_header("Accept"), "application/json")

    def test_200_existing_vs_new_version_and_404(self) -> None:
        responses = {
            "https://pypi.org/pypi/acme-core/json": {"releases": {"0.1.0": []}},
            "https://pypi.org/pypi/acme-auth/json": {"releases": {"0.0.9": []}},
        }

        def fake_opener(request: urllib.request.Request, timeout: float = 0.0) -> _FakeHTTPResponse:
            url = request.full_url
            if url in responses:
                return _FakeHTTPResponse(responses[url])
            raise _http_error(url, 404, "Not Found")

        client = RegistryClient(opener=fake_opener)

        st_core = client.check_package("acme-core", "0.1.0")
        self.assertEqual(st_core.action, ReleaseAction.SKIP)
        self.assertTrue(st_core.exists)

        st_auth = client.check_package("acme-auth", "0.1.0")
        self.assertEqual(st_auth.action, ReleaseAction.PUBLISH)
        self.assertFalse(st_auth.exists)

        st_cli = client.check_package("acme-cli", "0.2.0")
        self.assertEqual(st_cli.action, ReleaseAction.PUBLISH)
        self.assertFalse(st_cli.exists)
        self.assertIn("404", st_cli.detail)

    def test_http_500_and_invalid_json_raise_registry_error(self) -> None:
        def opener_500(request: urllib.request.Request, timeout: float = 0.0) -> _FakeHTTPResponse:
            raise _http_error(request.full_url, 500, "Internal Server Error")

        client_500 = RegistryClient(opener=opener_500)
        with self.assertRaises(RegistryError) as ctx:
            client_500.check_package("acme-core", "0.1.0")
        self.assertEqual(ctx.exception.status_code, 500)

        def opener_bad_json(request: urllib.request.Request, timeout: float = 0.0) -> _FakeHTTPResponse:
            return _FakeHTTPResponse("{not-json")

        client_bad = RegistryClient(opener=opener_bad_json)
        with self.assertRaises(RegistryError):
            client_bad.check_package("acme-core", "0.1.0")

    def test_check_workspace_status_online_and_offline(self) -> None:
        plan = plan_workspace_release(discover_workspace(FIXTURE_DIAMOND))
        calls: list[str] = []

        def fake_opener(request: urllib.request.Request, timeout: float = 0.0) -> _FakeHTTPResponse:
            calls.append(request.full_url)
            if request.full_url.endswith("/acme-core/json"):
                return _FakeHTTPResponse({"releases": {"0.1.0": []}})
            raise _http_error(request.full_url, 404, "Not Found")

        client = RegistryClient(opener=fake_opener)

        # Offline mode must perform zero HTTP calls
        offline_statuses = check_workspace_status(plan, client=client, offline=True)
        self.assertEqual(calls, [])
        self.assertTrue(all(st.action == ReleaseAction.UNKNOWN for st in offline_statuses))
        self.assertTrue(all(st.exists is None for st in offline_statuses))

        # Online mode follows wave order
        online_statuses = check_workspace_status(plan, client=client, offline=False)
        self.assertEqual(
            [st.normalized_name for st in online_statuses],
            ["acme-core", "acme-auth", "acme-storage", "acme-cli"],
        )
        self.assertEqual(
            [st.action for st in online_statuses],
            [
                ReleaseAction.SKIP,
                ReleaseAction.PUBLISH,
                ReleaseAction.PUBLISH,
                ReleaseAction.PUBLISH,
            ],
        )


class TestWaitForVersion(unittest.TestCase):
    def test_wait_for_version_retries_until_visible(self) -> None:
        clock = [0.0]
        sleeps: list[float] = []
        attempts = [0]

        def fake_monotonic() -> float:
            return clock[0]

        def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        def fake_opener(request: urllib.request.Request, timeout: float = 0.0) -> _FakeHTTPResponse:
            attempts[0] += 1
            if attempts[0] == 1:
                raise _http_error(request.full_url, 404, "Not Found")
            if attempts[0] == 2:
                return _FakeHTTPResponse({"releases": {"0.0.9": []}})
            return _FakeHTTPResponse({"releases": {"0.0.9": [], "0.1.0": []}})

        client = RegistryClient(opener=fake_opener)
        visible = wait_for_version(
            "acme-core",
            "0.1.0",
            client=client,
            timeout=30.0,
            interval=5.0,
            sleep_fn=fake_sleep,
            monotonic_fn=fake_monotonic,
        )
        self.assertTrue(visible)
        self.assertEqual(attempts[0], 3)
        self.assertEqual(sleeps, [5.0, 5.0])

    def test_wait_for_version_times_out_cleanly(self) -> None:
        clock = [0.0]
        sleeps: list[float] = []

        def fake_monotonic() -> float:
            return clock[0]

        def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        def always_404(request: urllib.request.Request, timeout: float = 0.0) -> _FakeHTTPResponse:
            raise _http_error(request.full_url, 404, "Not Found")

        client = RegistryClient(opener=always_404)
        visible = wait_for_version(
            "acme-core",
            "0.1.0",
            client=client,
            timeout=12.0,
            interval=5.0,
            sleep_fn=fake_sleep,
            monotonic_fn=fake_monotonic,
        )
        self.assertFalse(visible)
        self.assertEqual(sleeps, [5.0, 5.0, 2.0])

    def test_wait_for_version_retries_transient_503(self) -> None:
        clock = [0.0]
        attempts = [0]

        def fake_monotonic() -> float:
            return clock[0]

        def fake_sleep(seconds: float) -> None:
            clock[0] += seconds

        def flaky_opener(request: urllib.request.Request, timeout: float = 0.0) -> _FakeHTTPResponse:
            attempts[0] += 1
            if attempts[0] == 1:
                raise _http_error(request.full_url, 503, "Service Unavailable")
            return _FakeHTTPResponse({"releases": {"0.1.0": []}})

        client = RegistryClient(opener=flaky_opener)
        self.assertTrue(
            wait_for_version(
                "acme-core",
                "0.1.0",
                client=client,
                timeout=20.0,
                interval=3.0,
                sleep_fn=fake_sleep,
                monotonic_fn=fake_monotonic,
            )
        )
        self.assertEqual(attempts[0], 2)


if __name__ == "__main__":
    unittest.main()
