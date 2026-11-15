"""Run original catalogue concurrency scenarios outside the test runner process."""

# Preserve stdlib unittest assertions and existing nonpackage test discovery.
# ruff: noqa: PT009, PT027, INP001
import importlib.util
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

JsonObject = dict[str, Any]


class ContentionLock:
    """Signal only after the real lock has rejected a nonblocking acquisition."""

    def __init__(self, lock: Any, attempted: threading.Event) -> None:
        """Observe the existing lock without changing its owner or timeouts."""
        self.lock = lock
        self.attempted = attempted

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:  # noqa: FBT001, FBT002 - preserve the native RLock API.
        """Preserve explicit timed acquisitions and prove actual contention."""
        if self.lock.acquire(blocking=False):
            return True
        self.attempted.set()
        return self.lock.acquire(blocking=blocking, timeout=timeout)

    def release(self) -> None:
        """Release the underlying native lock."""
        self.lock.release()

    def __enter__(self) -> None:
        """Acquire with the original lock's reentrant behavior."""
        self.acquire()

    def __exit__(self, *_exception: object) -> None:
        """Release the acquisition owned by this context."""
        self.release()


def _source_disable(self: Any) -> None:
    torrent = self.torrent(episodes=12, completed=0)
    torrent["status"] = 0
    self.catalog.register_source(
        {
            "hash": "a" * 40,
            "managed_queue": True,
            "start_after_setup": True,
            "creation_instance": self.creation(torrent),
        }
    )
    entered, release = threading.Event(), threading.Event()
    disabling, acknowledged = threading.Event(), threading.Event()
    timeline = []

    def rpc(method: str, arguments: JsonObject) -> None:
        if method == "torrent-set" and "files-wanted" in arguments:
            entered.set()
            if not release.wait(2):
                message = "fixture_queue_release_timeout"
                raise RuntimeError(message)
        if method == "torrent-start":
            timeline.append("start")

    controller = self.controller_for(torrent, rpc)
    controller.lock = ContentionLock(controller.lock, disabling)

    def disable() -> Any:
        result = controller.register_source({"hash": "a" * 40, "managed_queue": False})
        timeline.append("ack")
        acknowledged.set()
        return result

    with ThreadPoolExecutor(max_workers=2) as executor:
        operation = executor.submit(controller.refresh, scan=False)
        self.assertTrue(entered.wait(1))
        disabled = executor.submit(disable)
        try:
            self.assertTrue(disabling.wait(1))
            self.assertFalse(acknowledged.wait(0.05))
        finally:
            release.set()
        operation.result(timeout=3)
        self.assertEqual(disabled.result(timeout=3)["queue"]["status"], "unmanaged")
    self.assertLess(timeline.index("start"), timeline.index("ack"))
    controller.refresh(scan=False)
    self.assertEqual(timeline.count("start"), 1)


def _accepted_after_close(self: Any) -> None:
    torrent = self.torrent(episodes=0, completed=0)
    torrent.update(status=0, downloadLimit=77, downloadLimited=False)
    self.catalog.register_source(
        {
            "hash": "a" * 40,
            "managed_queue": True,
            "start_after_setup": True,
            "creation_instance": self.creation(torrent),
        }
    )
    calls, entered, release = [], threading.Event(), threading.Event()
    controller = self.controller_for(
        torrent, lambda method, arguments: calls.append((method, arguments))
    )

    def accepted_request() -> JsonObject:
        entered.set()
        self.assertTrue(release.wait(2))
        return controller.refresh(scan=False)

    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(accepted_request)
        self.assertTrue(entered.wait(1))
        try:
            controller.close()
        finally:
            release.set()
        with self.assertRaisesRegex(self.media.MediaError, "media_controller_closed"):
            pending.result(timeout=3)
    self.assertEqual(calls, [])
    self.assertNotIn("a" * 40, self.catalog.state["torrents"])


def _shutdown_lease(self: Any) -> None:
    torrent = self.torrent(episodes=0, completed=0)
    torrent.update(status=0, downloadLimit=77, downloadLimited=False)
    self.catalog.register_source(
        {
            "hash": "a" * 40,
            "managed_queue": True,
            "start_after_setup": True,
            "creation_instance": self.creation(torrent),
        }
    )
    entered, release, closing, released = [threading.Event() for _ in range(4)]
    timeline = []

    def rpc(method: str, arguments: JsonObject) -> None:
        if method == "torrent-set" and arguments.get("downloadLimit") == 1:
            entered.set()
            self.assertTrue(release.wait(2))
        timeline.append(method)

    controller = self.controller_for(torrent, rpc)
    controller.lock = ContentionLock(controller.lock, closing)

    def release_lease() -> None:
        timeline.append("lease_released")
        released.set()

    controller.writer_lease = SimpleNamespace(close=release_lease)

    def close() -> None:
        controller.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        writer = executor.submit(controller.refresh, scan=False)
        self.assertTrue(entered.wait(1))
        shutdown = executor.submit(close)
        try:
            self.assertTrue(closing.wait(1))
            self.assertFalse(released.wait(0.05))
        finally:
            release.set()
        writer.result(timeout=3)
        shutdown.result(timeout=3)
    self.assertEqual(timeline[-1], "lease_released")
    self.assertEqual(timeline.count("torrent-start"), 1)
    self.assertEqual(timeline.count("torrent-stop"), 1)
    with self.assertRaisesRegex(self.media.MediaError, "media_controller_closed"):
        controller.refresh()


def run_concurrency_scenario(fixture_path: str, scenario: str, scratch: str) -> None:
    """Load the real isolated fixture and execute one fixed concurrency scenario."""
    scenarios = {
        "source_disable": _source_disable,
        "accepted_after_close": _accepted_after_close,
        "shutdown_lease": _shutdown_lease,
    }
    if scenario not in scenarios:
        message = "unknown_concurrency_scenario"
        raise ValueError(message)
    tempfile.tempdir = scratch
    path = Path(fixture_path)
    spec = importlib.util.spec_from_file_location("bounded_kodi_fixture", path)
    if spec is None or spec.loader is None:
        message = "concurrency_fixture_unavailable"
        raise ImportError(message)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    case = module.KodiMediaTests("runTest")
    case.setUpClass()
    try:
        case.setUp()
        scenarios[scenario](case)
    finally:
        try:
            case.tearDown()
        finally:
            case.doCleanups()


if __name__ == "__main__":
    run_concurrency_scenario(
        globals()["FIXTURE_PATH"], globals()["SCENARIO"], globals()["SCRATCH"]
    )
