"""Bound real playback catalogue operations while another thread holds a lock."""

# Preserve the nonpackage unittest harness and its actual assertions.
# ruff: noqa: PT009, INP001
from __future__ import annotations

import copy
import importlib.util
import json
import logging
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
REAL_MONOTONIC = time.monotonic
SHORT_BUDGET = 0.03
SCHEDULING_TOLERANCE = 0.2
HOLDER_WATCHDOG = 10.0
HASH = "a" * 40


class BudgetClock:
    """Keep real lock timeouts while shortening a request at one chosen boundary."""

    def __init__(self) -> None:
        self.offset = 0.0
        self.next_budget: tuple[float, bool] | None = None
        self.deadline = 0.0

    def monotonic(self) -> float:
        now = REAL_MONOTONIC()
        if self.next_budget is not None:
            budget, shorten = self.next_budget
            self.next_budget = None
            initial = now - budget + SHORT_BUDGET if shorten else now
            self.deadline = initial + budget
            return initial
        return now + self.offset

    def begin(self, budget: float, *, shorten: bool = False) -> None:
        self.next_budget = (budget, shorten)

    def leave_short_budget(self, deadline: float) -> None:
        self.offset = deadline - SHORT_BUDGET - REAL_MONOTONIC()


class HeldOperation:
    """Hold until explicit cleanup, with an independent failure watchdog."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.unblocked = threading.Event()
        self.errors: list[BaseException] = []
        self.thread: threading.Thread | None = None

    def pause(self) -> None:
        self.entered.set()
        released = self.release.wait(HOLDER_WATCHDOG)
        self.unblocked.set()
        if not released:
            message = "fixture_contention_watchdog_expired"
            raise TimeoutError(message)

    def start(self, operation: Callable[[], None]) -> None:
        def run() -> None:
            try:
                operation()
            except Exception as error:  # noqa: BLE001 - report every worker error.
                self.errors.append(error)

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()


class CatalogueDeadlineTests(unittest.TestCase):
    """Exercise actual bridge selectors and controller locks without native actions."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "host_catalogue_deadlines", ROOT / "scripts/host/ha-host-actions.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture_bridge_unavailable"
            raise ImportError(message)
        cls.host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.host)

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ha-catalogue-deadline-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.video = self.root / "Movie.2020.mkv"
        with self.video.open("wb") as output:
            output.truncate(60 * 1024**2)
        self.clock = BudgetClock()
        self.pagination: HeldOperation | None = None
        self.pages: list[int] = []
        self._catalogue(seeded=True)

    def _catalogue(self, *, seeded: bool) -> None:
        media = self.host._media_module
        label = "ready" if seeded else "empty"
        self.catalog = media.MediaCatalog(
            self.root / (label + "-state"),
            self.root / (label + "-library"),
            self.root / "archive",
            minimum_size=1,
        )
        size = self.video.stat().st_size
        torrent = {
            "id": 7,
            "hashString": HASH,
            "name": self.video.name,
            "downloadDir": str(self.root),
            "doneDate": 100,
            "files": [
                {"name": self.video.name, "length": size, "bytesCompleted": size}
            ],
            "fileStats": [{"wanted": True, "bytesCompleted": size}],
            "status": 6,
        }
        self.snapshots = [torrent] if seeded else []
        if seeded:
            self.catalog.register_source({"hash": HASH, "media_type": "movies"})
            self.catalog.ingest(self.snapshots, now=100)
            self.selected = self.catalog.select("movies")
        self.controller = media.MediaController(
            self.catalog,
            media.MediaServices(
                self._native_rpc,
                None,
                lambda: copy.deepcopy(self.snapshots),
                lambda: True,
                Mock(),
            ),
        )

    def _native_rpc(self, method: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if method == "VideoLibrary.GetTVShows":
            return {"tvshows": [], "limits": {"total": 0}}
        if method == "VideoLibrary.GetEpisodes":
            return {"episodes": [], "limits": {"total": 0}}
        self.assertEqual(method, "VideoLibrary.GetMovies")
        self.assertIsNotNone(self.pagination)
        start = arguments["limits"]["start"]
        self.pages.append(start)
        if start:
            self.pagination.pause()
        row = {
            "movieid": start + 1,
            "file": self.selected["library_path"]
            if not start
            else str(self.root / "Missing.mkv"),
            "title": "Movie" if not start else "Missing",
            "year": 2020,
            "playcount": 0,
            "lastplayed": "",
            "resume": {"position": 0, "total": 300},
        }
        return {"movies": [row], "limits": {"total": 2}}

    @contextmanager
    def _boundaries(self) -> Iterator[None]:
        host = self.host
        with ExitStack() as stack:
            replacements = {
                "_media_controller": Mock(return_value=self.controller),
                "KODI_MEDIA_ENABLED": True,
                "_new_power_guard": Mock(
                    return_value=Mock(expected_revision="fixture")
                ),
                "ensure_kodi_library_setup": Mock(return_value={}),
                "start_kodi": Mock(return_value={"kodi": "already_running"}),
                "wait_for_kodi_jsonrpc": Mock(return_value={}),
                "_media_rpc": Mock(
                    side_effect=AssertionError("unexpected_playback_rpc")
                ),
            }
            for name, replacement in replacements.items():
                stack.enter_context(patch.object(host, name, replacement))
            stack.enter_context(
                patch.object(host.time, "monotonic", self.clock.monotonic)
            )
            stack.enter_context(
                patch.object(
                    host.subprocess,
                    "run",
                    side_effect=AssertionError("unexpected_process"),
                )
            )
            stack.enter_context(
                patch.object(
                    host.urllib.request,
                    "build_opener",
                    side_effect=AssertionError("unexpected_network"),
                )
            )
            yield

    def _close_holder(self, holder: HeldOperation) -> None:
        holder.release.set()
        if holder.thread is not None:
            holder.thread.join(timeout=2)
            self.assertFalse(holder.thread.is_alive(), "fixture thread did not drain")
        self.assertEqual(holder.errors, [])

    def _start_holder(
        self, holder: HeldOperation, operation: Callable[[], None]
    ) -> HeldOperation:
        self.addCleanup(self._close_holder, holder)
        holder.start(operation)
        self.assertTrue(holder.entered.wait(1), "contention was not established")
        return holder

    def _hold_lock(self, lock: Any) -> HeldOperation:
        holder = HeldOperation()

        def operation() -> None:
            with lock:
                holder.pause()

        return self._start_holder(holder, operation)

    def _request(self, operation: Callable[[], Any]) -> tuple[Any, str | None, float]:
        started = REAL_MONOTONIC()
        result, error = None, None
        try:
            result = operation()
        except self.host.MediaError as failure:
            error = str(failure)
        return result, error, REAL_MONOTONIC() - started

    def _assert_result(
        self,
        observed: tuple[Any, str | None, float],
        holder: HeldOperation,
        *,
        success: bool = False,
        prior_starts: int = 0,
    ) -> None:
        result, error, elapsed = observed
        before_release = not holder.unblocked.is_set()
        LOGGER.info(
            "%s",
            json.dumps(
                {
                    "case": self._testMethodName,
                    "elapsed": elapsed,
                    "returned_before_release": before_release,
                    "error": error,
                    "ready": bool(result and result.get("ready")),
                }
            ),
        )
        self.assertTrue(before_release, "request waited for controlled lock release")
        self.assertLess(elapsed, SHORT_BUDGET + SCHEDULING_TOLERANCE)
        if success:
            self.assertIsNone(error)
            self.assertTrue(result["ready"])
        else:
            self.assertEqual(error, "playback_deadline_exceeded")
        self.assertEqual(self.host.start_kodi.call_count, prior_starts)
        self.host._media_rpc.assert_not_called()

    def _exact_payload(self) -> dict[str, Any]:
        payload = {
            name: self.selected[name]
            for name in ("content_key", "torrent_hash", "asset_id")
        }
        payload["expected_power_intent_revision"] = "fixture"
        return payload

    def test_holder_remains_held_across_a_scheduling_pause(self) -> None:
        payload = self._exact_payload()
        with self._boundaries():
            holder = self._hold_lock(self.catalog.lock)
            self.assertFalse(
                holder.unblocked.wait(0.2),
                "holder released without explicit test cleanup",
            )
            deadline = REAL_MONOTONIC() + SHORT_BUDGET
            observed = self._request(
                lambda: self.host.kodi_media_play(payload, deadline=deadline)
            )
            self._assert_result(observed, holder)

    def test_holder_captures_unexpected_worker_exceptions(self) -> None:
        holder = HeldOperation()
        self.addCleanup(holder.release.set)

        def broken_page() -> None:
            message = "unexpected_native_page"
            raise AttributeError(message)

        holder.start(broken_page)
        self.assertIsNotNone(holder.thread)
        holder.thread.join(timeout=2)
        self.assertFalse(holder.thread.is_alive())
        self.assertEqual([type(error) for error in holder.errors], [AttributeError])
        self.assertEqual(str(holder.errors[0]), "unexpected_native_page")

    def test_initial_exact_selection_expires_before_catalogue_release(self) -> None:
        payload = self._exact_payload()
        with self._boundaries():
            holder = self._hold_lock(self.catalog.lock)
            deadline = REAL_MONOTONIC() + SHORT_BUDGET
            observed = self._request(
                lambda: self.host.kodi_media_play(payload, deadline=deadline)
            )
            self._assert_result(observed, holder)

    def test_final_exact_selection_expires_before_catalogue_release(self) -> None:
        payload = self._exact_payload()
        holders: list[HeldOperation] = []
        original = self.controller.refresh_for_playback

        def refresh(deadline: float) -> Any:
            result = original(deadline)
            holders.append(self._hold_lock(self.catalog.lock))
            self.clock.leave_short_budget(deadline)
            return result

        with (
            self._boundaries(),
            patch.object(self.controller, "refresh_for_playback", side_effect=refresh),
        ):
            deadline = REAL_MONOTONIC() + 60
            observed = self._request(
                lambda: self.host.kodi_media_play(payload, deadline=deadline)
            )
            self.assertEqual(len(holders), 1)
            self._assert_result(observed, holders[0], prior_starts=1)

    def test_manual_availability_expires_before_catalogue_release(self) -> None:
        with self._boundaries():
            holder = self._hold_lock(self.catalog.lock)
            self.clock.begin(25, shorten=True)
            observed = self._request(
                lambda: self.host.kodi_play_path({"path": str(self.video)})
            )
            self._assert_result(observed, holder)

    def test_manual_selection_expires_before_catalogue_release(self) -> None:
        holders: list[HeldOperation] = []
        original = self.host._manual_path_selection

        def select(*args: Any, **kwargs: Any) -> Any:
            holders.append(self._hold_lock(self.catalog.lock))
            self.clock.leave_short_budget(self.clock.deadline)
            return original(*args, **kwargs)

        with (
            self._boundaries(),
            patch.object(self.host, "_manual_path_selection", side_effect=select),
        ):
            self.clock.begin(25)
            observed = self._request(
                lambda: self.host.kodi_play_path({"path": str(self.video)})
            )
            self.assertEqual(len(holders), 1)
            self._assert_result(observed, holders[0])

    def test_manual_add_local_expires_before_controller_release(self) -> None:
        self._catalogue(seeded=False)
        holders: list[HeldOperation] = []
        original = self.controller.add_local

        def add(*args: Any, **kwargs: Any) -> Any:
            holders.append(self._hold_lock(self.controller.lock))
            self.clock.leave_short_budget(self.clock.deadline)
            return original(*args, **kwargs)

        with (
            self._boundaries(),
            patch.object(self.controller, "add_local", side_effect=add),
        ):
            self.clock.begin(25)
            observed = self._request(
                lambda: self.host.kodi_play_path({"path": str(self.video)})
            )
            self.assertEqual(len(holders), 1)
            self._assert_result(observed, holders[0])
            self.assertEqual(self.catalog.state["items"], {})

    def test_read_only_selector_expires_before_catalogue_release(self) -> None:
        with self._boundaries():
            holder = self._hold_lock(self.catalog.lock)
            self.clock.begin(10, shorten=True)
            observed = self._request(
                lambda: self.host.kodi_media_select({"media_type": "movies"})
            )
            self._assert_result(observed, holder)

    def test_read_only_selection_detaches_nested_catalogue_data(self) -> None:
        self.video.with_suffix(".nfo").write_text(
            "<movie><title>Movie</title><year>2020</year>"
            '<uniqueid type="tmdb" default="true">42</uniqueid></movie>'
        )
        self.snapshots[0].update(
            _daemon_epoch="11111111-1111-1111-1111-111111111111:123:456",
            addedDate=90,
        )
        self.catalog.ingest(copy.deepcopy(self.snapshots), now=101)
        key = self.catalog.state["torrents"][HASH]["file_keys"]["0"]
        self.catalog.state["items"][key]["content_aliases"] = ["previous-title"]
        expected = copy.deepcopy(self.catalog.state)
        with self._boundaries():
            result = self.host.kodi_media_select({"media_type": "movies"})
            self.assertTrue(result["ready"])
            selected = result["selection"]
            selected["provider_ids"]["tmdb"] = "999"
            selected["content_aliases"].append("caller-change")
            selected["torrent_instance"]["id"] = 99
            self.assertEqual(self.catalog.state, expected)
            self.host.start_kodi.assert_not_called()
            self.host._media_rpc.assert_not_called()

    def test_paginated_native_reads_leave_catalogue_available(self) -> None:
        holder = HeldOperation()
        self.pagination = holder
        with self._boundaries():
            self._start_holder(holder, self.controller.import_library)
            self.assertEqual(self.pages, [0, 1])
            self.clock.begin(10, shorten=True)
            observed = self._request(
                lambda: self.host.kodi_media_select({"media_type": "movies"})
            )
            self._assert_result(observed, holder, success=True)


if __name__ == "__main__":
    unittest.main()
