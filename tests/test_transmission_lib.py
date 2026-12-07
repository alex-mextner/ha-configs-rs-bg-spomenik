"""Regression tests for the shared Transmission library."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from transmission_lib import (
    TransmissionClient,
    TransmissionError,
    error_report,
    normalize_torrent,
)


class RPCResponse(io.BytesIO):
    """Provide a byte stream for a simulated Transmission RPC response."""


class TransmissionTests(unittest.TestCase):
    """Verify transmission behavior."""

    def test_negotiates_and_reuses_session(self) -> None:
        client = TransmissionClient()

        def response() -> RPCResponse:
            return RPCResponse(b'{"result":"success","arguments":{"torrents":[]}}')

        conflict = HTTPError(
            client.url,
            409,
            "Conflict",
            {"X-Transmission-Session-Id": "test-session"},
            None,
        )
        with patch(
            "urllib.request.urlopen", side_effect=[conflict, response(), response()]
        ) as request:
            self.assertEqual(client.torrents(), [])
            self.assertEqual(client.torrents(), [])
            self.assertEqual(request.call_count, 3)
            self.assertEqual(
                request.call_args.args[0].get_header("X-transmission-session-id"),
                "test-session",
            )

    def test_rpc_result_failure(self) -> None:
        client = TransmissionClient()
        with (
            patch(
                "urllib.request.urlopen",
                return_value=RPCResponse(b'{"result":"permission denied"}'),
            ),
            self.assertRaises(TransmissionError),
        ):
            client.torrents()

    def test_fractional_percentage(self) -> None:
        self.assertEqual(normalize_torrent({"percentDone": 0.005})["percent_done"], 0.5)

    def test_reports_probe_failure(self) -> None:
        client = TransmissionClient()
        with patch.object(client, "torrents", side_effect=TransmissionError("offline")):
            report = error_report(client)
        self.assertFalse(report["ok"])
        self.assertEqual(report["probe_error"], "offline")

    def test_error_report(self) -> None:
        client = TransmissionClient()
        with patch.object(
            client,
            "torrents",
            return_value=[
                normalize_torrent({"id": 2, "error": 1, "errorString": "problem"})
            ],
        ):
            report = error_report(client)
        self.assertTrue(report["ok"])
        self.assertEqual(report["count"], 1)

    def test_remove_preserves_files(self) -> None:
        client = TransmissionClient()
        with (
            patch.object(client, "torrents", return_value=[{"id": 3}]),
            patch.object(client, "rpc") as rpc,
        ):
            client.control("remove", 3)
            rpc.assert_called_once_with(
                "torrent-remove", {"ids": [3], "delete-local-data": False}
            )

    def test_unknown_id_does_not_mutate(self) -> None:
        client = TransmissionClient()
        with (
            patch.object(client, "torrents", return_value=[]),
            patch.object(client, "rpc") as rpc,
        ):
            with self.assertRaises(TransmissionError):
                client.control("start", 3)
            rpc.assert_not_called()


class SelectionBoundary:
    """Expose the readback/start interleaving using only in-memory RPC state."""

    def __init__(self) -> None:
        self.confirmed = threading.Event()
        self.release_first = threading.Event()
        self.second_entered = threading.Event()
        self.guard = threading.Lock()
        self.reads: dict[tuple[str, int], int] = {}
        self.selected: dict[int, list[int]] = {1: [0, 1], 2: [0, 1]}
        self.running: dict[int, bool] = {1: False, 2: False}
        self.starts: list[tuple[int, list[int]]] = []

    def files(self, name: str, torrent_id: int) -> list[dict]:
        with self.guard:
            key = (name, torrent_id)
            self.reads[key] = count = self.reads.get(key, 0) + 1
            result = [
                {"index": index, "wanted": index in self.selected[torrent_id]}
                for index in (0, 1)
            ]
        if name == "second":
            self.second_entered.set()
        if name == "first" and torrent_id == 1 and count == 2:
            self.confirmed.set()
            if not self.release_first.wait(5):
                message = "Test did not release the confirmed selection"
                raise RuntimeError(message)
        return result

    def rpc(self, method: str, arguments: dict) -> dict:
        torrent_id = arguments["ids"][0]
        with self.guard:
            if method == "torrent-stop":
                self.running[torrent_id] = False
            elif method == "torrent-set":
                self.selected[torrent_id] = list(arguments["files-wanted"])
            elif method == "torrent-start":
                self.running[torrent_id] = True
                self.starts.append((torrent_id, list(self.selected[torrent_id])))
        return {}


class ConcurrentSelectionTests(unittest.TestCase):
    """Serialize complete selections across clients sharing the same RPC target."""

    def test_concurrent_selection_keeps_confirmed_start_and_later_pause(self) -> None:
        first = TransmissionClient("http://rpc.invalid/transmission/rpc")
        second = TransmissionClient("http://RPC.INVALID:80/transmission/rpc")
        other = TransmissionClient("http://rpc.invalid/transmission/rpc")
        boundary = SelectionBoundary()
        errors: list[BaseException] = []
        results: dict[str, dict] = {}
        second_started = threading.Event()

        def select(
            name: str, client: TransmissionClient, wanted: int, *, start: bool
        ) -> None:
            if name == "second":
                second_started.set()
            try:
                results[name] = client.select_files(1, [wanted], start=start)
            except (TransmissionError, ValueError, RuntimeError) as error:
                errors.append(error)

        first_thread = threading.Thread(
            target=select, args=("first", first, 0), kwargs={"start": True}
        )
        second_thread = threading.Thread(
            target=select, args=("second", second, 1), kwargs={"start": False}
        )
        with (
            patch.object(
                first, "files", side_effect=lambda item: boundary.files("first", item)
            ),
            patch.object(
                second, "files", side_effect=lambda item: boundary.files("second", item)
            ),
            patch.object(
                other, "files", side_effect=lambda item: boundary.files("other", item)
            ),
            patch.object(first, "rpc", side_effect=boundary.rpc),
            patch.object(second, "rpc", side_effect=boundary.rpc),
            patch.object(other, "rpc", side_effect=boundary.rpc),
        ):
            first_thread.start()
            try:
                self.assertTrue(boundary.confirmed.wait(5))
                second_thread.start()
                self.assertTrue(second_started.wait(5))
                self.assertFalse(boundary.second_entered.wait(0.1))
                self.assertTrue(other.select_files(2, [1])["ok"])
            finally:
                boundary.release_first.set()
                first_thread.join(5)
                if second_thread.ident is not None:
                    second_thread.join(5)
        self.assertFalse(first_thread.is_alive())
        self.assertFalse(second_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(boundary.starts, [(1, [0])])
        self.assertEqual(boundary.selected[1], [1])
        self.assertFalse(boundary.running[1])
        self.assertTrue(results["first"]["started"])
        self.assertFalse(results["second"]["started"])

    def test_selection_failure_releases_other_instances(self) -> None:
        first = TransmissionClient("http://rpc.invalid/transmission/rpc")
        second = TransmissionClient("http://rpc.invalid/transmission/rpc")
        files = [{"index": 0, "wanted": True}]
        with (
            patch.object(first, "files", return_value=files),
            patch.object(
                first, "rpc", side_effect=TransmissionError("fixture failure")
            ),
            self.assertRaises(TransmissionError),
        ):
            first.select_files(1, [0], start=True)
        with (
            patch.object(second, "files", return_value=files),
            patch.object(second, "rpc", return_value={}),
        ):
            self.assertTrue(second.select_files(1, [0], start=False)["ok"])

    @staticmethod
    def _wait_for_path(path: Path, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists():
                return True
            time.sleep(0.01)
        return path.exists()

    def test_selection_serializes_a_second_cli_process(self) -> None:
        child_source = """
import os
from pathlib import Path
from transmission_lib import TransmissionClient

markers = Path(os.environ["SELECTION_TEST_MARKERS"])

class FakeClient(TransmissionClient):
    def files(self, torrent_id):
        (markers / "entered").touch()
        return [{"index": 0, "wanted": True}]

    def rpc(self, method, arguments=None):
        return {}

(markers / "started").touch()
client = FakeClient("http://RPC.INVALID:80/transmission/rpc", timeout=3)
assert client.select_files(1, [0], start=False)["ok"]
(markers / "finished").touch()
"""
        boundary = SelectionBoundary()
        first = TransmissionClient("http://rpc.invalid/transmission/rpc")
        errors: list[BaseException] = []

        def select_first() -> None:
            try:
                first.select_files(1, [0], start=True)
            except (TransmissionError, ValueError, RuntimeError) as error:
                errors.append(error)

        thread = threading.Thread(target=select_first)
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch("transmission_lib.tempfile.gettempdir", return_value=temporary),
            patch.object(
                first, "files", side_effect=lambda item: boundary.files("first", item)
            ),
            patch.object(first, "rpc", side_effect=boundary.rpc),
        ):
            markers = Path(temporary)
            environment = {
                **os.environ,
                "TMPDIR": temporary,
                "SELECTION_TEST_MARKERS": temporary,
            }
            thread.start()
            try:
                self.assertTrue(boundary.confirmed.wait(5))
                with subprocess.Popen(  # noqa: S603 -- Fixed interpreter and local mock program.
                    [sys.executable, "-c", child_source],
                    env=environment,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ) as child:
                    self.assertTrue(self._wait_for_path(markers / "started", 5))
                    self.assertFalse(self._wait_for_path(markers / "entered", 0.15))
                    boundary.release_first.set()
                    stdout, stderr = child.communicate(timeout=5)
                    self.assertEqual(child.returncode, 0, stdout + stderr)
                    self.assertTrue((markers / "finished").is_file())
            finally:
                boundary.release_first.set()
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(boundary.starts, [(1, [0])])

    def test_unsafe_lock_directory_fails_before_any_rpc(self) -> None:
        client = TransmissionClient("http://rpc.invalid/transmission/rpc")
        with tempfile.TemporaryDirectory() as temporary:
            victim = Path(temporary) / "unrelated"
            victim.mkdir()
            lock_directory = Path(temporary) / f"ha-transmission-select-{os.getuid()}"
            lock_directory.symlink_to(victim, target_is_directory=True)
            with (
                patch("transmission_lib.tempfile.gettempdir", return_value=temporary),
                patch.object(client, "files") as files,
                patch.object(client, "rpc") as rpc,
                self.assertRaises(TransmissionError),
            ):
                client.select_files(1, [0])
            files.assert_not_called()
            rpc.assert_not_called()
            self.assertEqual(list(victim.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
