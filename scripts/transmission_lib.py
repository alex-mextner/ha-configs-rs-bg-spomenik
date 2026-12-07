"""Shared Transmission RPC client for host CLI and Home Assistant sensors."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

if TYPE_CHECKING:
    from collections.abc import Iterator

HTTP_SESSION_REQUIRED = 409
PRIVATE_LOCK_DIRECTORY_MODE = 0o700
PRIVATE_LOCK_FILE_MODE = 0o600
SELECTION_LOCK_POLL_INTERVAL = 0.05

DEFAULT_RPC_URL = "http://127.0.0.1:9091/transmission/rpc"
FIELDS = (
    "id",
    "name",
    "error",
    "errorString",
    "status",
    "percentDone",
    "downloadDir",
    "rateDownload",
    "rateUpload",
    "eta",
    "labels",
    "uploadRatio",
    "hashString",
)


class TransmissionError(RuntimeError):
    """RPC transport or application failure."""


def _http_origin(url: str) -> tuple[str, str, int]:
    """Normalize a service origin without paths, credentials, or implicit ports."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        message = "Service URL must have an HTTP(S) origin"
        raise ValueError(message)
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return parsed.scheme, parsed.hostname.lower(), port


class _HomeAssistantRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Keep authenticated redirects on the initially configured HA origin."""

    def __init__(self, url: str) -> None:
        """Pin the origin before any authenticated request is issued."""
        self._origin = _http_origin(url)

    def redirect_request(  # noqa: PLR0913 -- urllib redirect callback signature.
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        """Reject a different origin before urllib can construct the next request."""
        try:
            allowed = _http_origin(newurl) == self._origin
        except ValueError:
            allowed = False
        if not allowed:
            if fp is not None:
                fp.close()
            message = "Refusing a Home Assistant redirect outside its HTTP(S) origin"
            raise urllib.error.HTTPError(req.full_url, code, message, headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _acquire_selection_lock(descriptor: int, timeout: float) -> None:
    """Wait within the caller's timeout for a process-shared selection lock."""
    deadline = time.monotonic() + max(0, timeout)
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                message = "Another file selection is in progress for this torrent"
                raise TransmissionError(message) from None
            time.sleep(min(SELECTION_LOCK_POLL_INTERVAL, remaining))
        except OSError as error:
            message = "Could not acquire the file-selection lock"
            raise TransmissionError(message) from error
        else:
            return


@contextmanager
def _selection_lock(url: str, torrent_id: int, timeout: float) -> Iterator[None]:
    """Serialize local CLI processes and instances for one endpoint and torrent."""
    parsed = urlparse(url)
    identity = json.dumps(
        (
            _http_origin(url),
            parsed.path.rstrip("/") or "/",
            parsed.params,
            parsed.query,
            torrent_id,
        ),
        separators=(",", ":"),
    ).encode()
    filename = hashlib.sha256(identity).hexdigest() + ".lock"
    directory = Path(tempfile.gettempdir()) / f"ha-transmission-select-{os.getuid()}"
    with ExitStack() as cleanup:
        try:
            directory.mkdir(mode=PRIVATE_LOCK_DIRECTORY_MODE, exist_ok=True)
            directory_fd = os.open(
                directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            )
            cleanup.callback(os.close, directory_fd)
            info = os.fstat(directory_fd)
            if (
                info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != PRIVATE_LOCK_DIRECTORY_MODE
            ):
                message = "Unsafe file-selection lock directory"
                raise TransmissionError(message)
            descriptor = os.open(
                filename,
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                PRIVATE_LOCK_FILE_MODE,
                dir_fd=directory_fd,
            )
            cleanup.callback(os.close, descriptor)
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != PRIVATE_LOCK_FILE_MODE
            ):
                message = "Unsafe file-selection lock file"
                raise TransmissionError(message)
        except OSError as error:
            message = "Could not prepare a private file-selection lock"
            raise TransmissionError(message) from error
        _acquire_selection_lock(descriptor, timeout)
        cleanup.callback(fcntl.flock, descriptor, fcntl.LOCK_UN)
        yield


class TransmissionClient:
    """Issue bounded JSON RPC requests to the configured Transmission daemon."""

    def __init__(self, url: str | None = None, *, timeout: float = 8) -> None:
        """Validate the endpoint and initialize session negotiation."""
        self.url = url or os.environ.get("TRANSMISSION_RPC_URL", DEFAULT_RPC_URL)
        if urlparse(self.url).scheme not in {"http", "https"}:
            message = "Transmission RPC URL must be HTTP(S)"
            raise ValueError(message)
        self.timeout = timeout
        self._session_id = ""

    def rpc(self, method: str, arguments: dict | None = None) -> dict:
        """Send an RPC request, negotiating the daemon session identifier."""
        payload = json.dumps({"method": method, "arguments": arguments or {}}).encode()
        for _ in range(3):
            headers = {"Content-Type": "application/json"}
            if self._session_id:
                headers["X-Transmission-Session-Id"] = self._session_id
            request = urllib.request.Request(  # noqa: S310 -- Constructors restrict service URLs to HTTP(S).
                self.url, data=payload, headers=headers, method="POST"
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:  # noqa: S310 -- Constructors restrict service URLs to HTTP(S).
                    result = json.load(response)
            except urllib.error.HTTPError as exc:
                session_id = exc.headers.get("X-Transmission-Session-Id")
                if exc.code == HTTP_SESSION_REQUIRED and session_id:
                    self._session_id = session_id
                    continue
                message = f"Transmission HTTP {exc.code}"
                raise TransmissionError(message) from exc
            except (OSError, ValueError) as exc:
                message = f"Transmission RPC: {exc}"
                raise TransmissionError(message) from exc
            if not isinstance(result, dict) or result.get("result") != "success":
                reason = (
                    result.get("result", "invalid response")
                    if isinstance(result, dict)
                    else "invalid response"
                )
                message = f"Transmission RPC {method}: {reason}"
                raise TransmissionError(message)
            arguments_out = result.get("arguments", {})
            if not isinstance(arguments_out, dict):
                message = f"Transmission RPC {method}: invalid arguments"
                raise TransmissionError(message)
            return arguments_out
        message = "Transmission RPC session negotiation failed"
        raise TransmissionError(message)

    def torrents(self, ids: list[int] | None = None) -> list[dict]:
        """Return the current torrent records from the configured service."""
        args = {"fields": list(FIELDS)}
        if ids is not None:
            args["ids"] = ids
        rows = self.rpc("torrent-get", args).get("torrents")
        if not isinstance(rows, list):
            message = "Invalid torrent list"
            raise TransmissionError(message)
        return [normalize_torrent(item) for item in rows]

    def health(self) -> dict:
        """Read daemon capabilities, rates and available download space."""
        session = self.rpc("session-get")
        stats = self.rpc("session-stats")
        download_dir = session.get("download-dir", "")
        space = self.rpc("free-space", {"path": download_dir}) if download_dir else {}
        return {
            "ok": True,
            "version": session.get("version"),
            "rpc_version": session.get("rpc-version"),
            "download_dir": download_dir,
            "free_bytes": space.get("size-bytes"),
            "torrent_count": stats.get("torrentCount"),
            "active_count": stats.get("activeTorrentCount"),
            "paused_count": stats.get("pausedTorrentCount"),
            "download_rate": stats.get("downloadSpeed"),
            "upload_rate": stats.get("uploadSpeed"),
        }

    def files(self, torrent_id: int) -> list[dict]:
        """Read file metadata for the requested torrent."""
        rows = self.rpc(
            "torrent-get", {"ids": [torrent_id], "fields": ["id", "files", "fileStats"]}
        ).get("torrents", [])
        if len(rows) != 1:
            message = f"Torrent {torrent_id} not found"
            raise TransmissionError(message)
        files, stats = rows[0].get("files", []), rows[0].get("fileStats", [])
        if len(files) != len(stats):
            message = "Inconsistent file metadata"
            raise TransmissionError(message)
        return [
            {"index": index, **item, **stat}
            for index, (item, stat) in enumerate(zip(files, stats, strict=False))
        ]

    def select_files(
        self, torrent_id: int, wanted: list[int], *, start: bool = False
    ) -> dict:
        """Select exactly these zero-based indices, verifying them before starting."""
        with _selection_lock(self.url, torrent_id, self.timeout):
            files = self.files(torrent_id)
            selected, unwanted = selection_indices(files, wanted)
            self.rpc("torrent-stop", {"ids": [torrent_id]})
            self.rpc(
                "torrent-set",
                {
                    "ids": [torrent_id],
                    "files-wanted": selected,
                    "files-unwanted": unwanted,
                },
            )
            confirmed = self.files(torrent_id)
            if (
                sorted(item["index"] for item in confirmed if item.get("wanted"))
                != selected
            ):
                message = (
                    "Transmission did not confirm the file selecti"
                    "on; torrent remains paused"
                )
                raise TransmissionError(message)
            if start:
                self.rpc("torrent-start", {"ids": [torrent_id]})
            return {
                "ok": True,
                "torrent_id": torrent_id,
                "wanted": selected,
                "started": start,
                "files": confirmed,
            }

    def control(self, operation: str, torrent_id: int) -> None:
        """Apply a validated action without deleting downloaded data."""
        methods = {
            "start": "torrent-start",
            "stop": "torrent-stop",
            "verify": "torrent-verify",
            "remove": "torrent-remove",
        }
        if operation not in methods or type(torrent_id) is not int or torrent_id < 0:
            message = "Invalid operation or torrent id"
            raise ValueError(message)
        if not self.torrents([torrent_id]):
            message = f"Torrent {torrent_id} not found"
            raise TransmissionError(message)
        args = {"ids": [torrent_id]}
        if operation == "remove":
            args["delete-local-data"] = False
        self.rpc(methods[operation], args)

    def add_file(
        self, path: Path, *, download_dir: str | None = None, paused: bool = True
    ) -> dict:
        """Add explicit local metainfo without searching or selecting sources."""
        data = path.read_bytes()
        if len(data) > 16 * 1024 * 1024:
            message = "Metainfo exceeds 16 MiB"
            raise ValueError(message)
        args = {"metainfo": base64.b64encode(data).decode(), "paused": paused}
        if download_dir is not None:
            if not Path(download_dir).is_absolute():
                message = "Download directory must be absolute"
                raise ValueError(message)
            args["download-dir"] = download_dir
        return self.rpc("torrent-add", args)


def selection_indices(
    files: list[dict], wanted: list[int]
) -> tuple[list[int], list[int]]:
    """Validate requested indices and return selected and omitted files."""
    if not files:
        message = "Torrent metadata is not available yet"
        raise ValueError(message)
    if not wanted or any(type(index) is not int or index < 0 for index in wanted):
        message = "Choose one or more zero-based file indices"
        raise ValueError(message)
    selected = sorted(set(wanted))
    available = {item["index"] for item in files}
    if not set(selected).issubset(available):
        message = "Selected file index is outside the torrent metadata"
        raise ValueError(message)
    return selected, sorted(available.difference(selected))


def normalize_torrent(torrent: dict) -> dict:
    """Normalize RPC field names for CLI and sensor consumers."""
    return {
        "id": torrent.get("id"),
        "name": torrent.get("name") or "",
        "error": int(torrent.get("error") or 0),
        "error_string": torrent.get("errorString") or "",
        "status": torrent.get("status"),
        "percent_done": round(float(torrent.get("percentDone") or 0) * 100, 2),
        "download_dir": torrent.get("downloadDir") or "",
        "rate_download": torrent.get("rateDownload") or 0,
        "rate_upload": torrent.get("rateUpload") or 0,
        "eta": torrent.get("eta"),
        "labels": torrent.get("labels") or [],
        "ratio": torrent.get("uploadRatio"),
        "hash": torrent.get("hashString"),
    }


def error_report(client: TransmissionClient) -> dict:
    """Stable sensor payload; never hide failed RPC as a healthy empty queue."""
    try:
        torrents = client.torrents()
        errors = [item for item in torrents if item["error"] or item["error_string"]]
        return {
            "ok": True,
            "count": len(errors),
            "errors": errors,
            "torrents": torrents,
            "probe_error": None,
        }
    except (TransmissionError, ValueError, TypeError, KeyError) as exc:
        return {
            "ok": False,
            "count": 0,
            "errors": [],
            "torrents": [],
            "probe_error": str(exc),
        }


class HomeAssistantTransmissionClient:
    """Exercise the exact native HA services used by the Torrents dashboard."""

    def __init__(
        self, token: str, url: str = "http://127.0.0.1:8123", *, timeout: float = 15
    ) -> None:
        """Use the operator-provided token for the configured HTTP API."""
        if not token:
            message = "Home Assistant token is required"
            raise ValueError(message)
        self._token = token
        if urlparse(url).scheme not in {"http", "https"}:
            message = "Home Assistant URL must be HTTP(S)"
            raise ValueError(message)
        self.url = url.rstrip("/")
        self.timeout = timeout
        self._entry_id = None
        self._opener = urllib.request.build_opener(
            _HomeAssistantRedirectHandler(self.url)
        )

    def _request(
        self, path: str, data: dict | None = None, *, timeout: float | None = None
    ) -> bytes:
        request = urllib.request.Request(  # noqa: S310 -- Constructors restrict service URLs to HTTP(S).
            self.url + path,
            data=json.dumps(data).encode() if data is not None else None,
            headers={
                "Authorization": "Bearer " + self._token,
                "Content-Type": "application/json",
            },
            method="POST" if data is not None else "GET",
        )
        try:
            with self._opener.open(
                request, timeout=timeout or self.timeout
            ) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            message = f"Home Assistant HTTP {exc.code}: {path}"
            raise TransmissionError(message) from exc
        except OSError as exc:
            message = f"Home Assistant request failed: {type(exc).__name__}"
            raise TransmissionError(message) from exc

    def _service(self, name: str, data: dict, *, timeout: float | None = None) -> dict:
        payload = json.loads(
            self._request(
                "/api/services/rutracker_transmission/" + name + "?return_response",
                data,
                timeout=timeout,
            )
        )
        result = payload.get("service_response") if isinstance(payload, dict) else None
        if not isinstance(result, dict):
            message = "Invalid Home Assistant service response"
            raise TransmissionError(message)
        return result

    def auth_status(self, *, local_only: bool = False) -> dict:
        """Check the same live session status used by the Home Assistant card."""
        result = self._service("status", {"local_only": local_only})
        if not isinstance(result.get("status"), str):
            message = "Invalid session status response"
            raise TransmissionError(message)
        return result

    def save_credentials(self, username: str = "", password: str = "") -> dict:
        """Save credentials through the native HA service."""
        return self._service(
            "save_credentials", {"username": username, "password": password}
        )

    def login(self, username: str = "", password: str = "") -> dict:
        """Authenticate through the same bounded HA service used by the dashboard."""
        return self._service(
            "login",
            {"username": username, "password": password, "method": "http"},
            timeout=max(75, self.timeout),
        )

    def forget_password(self) -> dict:
        """Remove the saved password through the HA service."""
        return self._service("forget_password", {})

    def search(
        self,
        query: str,
        *,
        media_type: str = "series",
        max_results: int = 8,
        verify_mode: str = "none",
        forums: str | None = None,
    ) -> dict:
        """Search the selected media catalog through the HA service."""
        if not query.strip():
            message = "Search query is required"
            raise ValueError(message)
        data = {
            "query": query,
            "media_type": media_type,
            "max_results": max_results,
            "verify_mode": verify_mode,
        }
        if forums:
            data["forums"] = forums
        return self._service("search", data, timeout=max(300, self.timeout))

    def results(self) -> dict:
        """Read the last published search results."""
        result = self._service("results", {})
        if not isinstance(result.get("results"), list):
            message = "Search results are unavailable"
            raise TransmissionError(message)
        return result

    def select_result(self, result_id: str) -> dict:
        """Select a validated catalog result identifier."""
        if not re.fullmatch(r"rt-\d+", result_id):
            message = "A search result id such as rt-123 is required"
            raise ValueError(message)
        return self._service("select_result", {"result_id": result_id})

    def add(  # noqa: PLR0913 -- Mirrors the public HA add-service fields.
        self,
        *,
        result_id: str | None = None,
        topic_id: str | None = None,
        magnet: str | None = None,
        download_dir: str | None = None,
        labels: str | None = None,
        paused: bool = True,
    ) -> dict:
        """Add explicit metainfo or a selected result through HA."""
        data = {
            "paused": paused,
            **{
                key: value
                for key, value in {
                    "result_id": result_id,
                    "topic_id": topic_id,
                    "magnet": magnet,
                    "download_dir": download_dir,
                    "labels": labels,
                }.items()
                if value is not None
            },
        }
        return self._service("add", data, timeout=max(75, self.timeout))

    def files(self, torrent_id: int) -> list[dict]:
        """Read file metadata for the requested torrent."""
        result = self._service("files", {"torrent_id": torrent_id})
        if result.get("ok") is False or not isinstance(result.get("files"), list):
            raise TransmissionError(
                str(result.get("error") or "Invalid torrent files response")
            )
        return result["files"]

    def select_files(
        self, torrent_id: int, wanted: list[int], *, start: bool = False
    ) -> dict:
        """Select the requested files through HA and optionally start them."""
        return self._service(
            "select_files", {"torrent_id": torrent_id, "wanted": wanted, "start": start}
        )

    def entry_id(self) -> str:
        """Resolve and cache the existing Transmission integration entry."""
        if not self._entry_id:
            value = (
                self._request(
                    "/api/template",
                    {"template": "{{ config_entry_id('sensor.transmission_status') }}"},
                )
                .decode()
                .strip()
            )
            if not value or value in {"None", "unknown", "unavailable"}:
                message = "Transmission config entry not found"
                raise TransmissionError(message)
            self._entry_id = value
        return self._entry_id

    def torrents(self) -> list[dict]:
        """Return the current torrent records from the configured service."""
        data = json.loads(
            self._request(
                "/api/services/transmission/get_torrents?return_response",
                {
                    "entry_id": self.entry_id(),
                    "torrent_filter": "all",
                },
            )
        )
        rows = data.get("service_response", {}).get("torrents")
        if not isinstance(rows, dict):
            message = "Invalid Home Assistant torrent response"
            raise TransmissionError(message)
        return list(rows.values())

    def control(self, operation: str, torrent_id: int) -> None:
        """Apply a validated action without deleting downloaded data."""
        if (
            operation not in {"start", "stop", "remove", "verify"}
            or type(torrent_id) is not int
            or torrent_id < 0
        ):
            message = "Unsupported Home Assistant action or invalid torrent id"
            raise ValueError(message)
        if operation == "verify":
            result = self._service("verify", {"torrent_id": torrent_id})
            if not result.get("ok"):
                raise TransmissionError(
                    str(result.get("error") or "Verification request failed")
                )
            return
        if not any(item.get("id") == torrent_id for item in self.torrents()):
            message = f"Torrent {torrent_id} not found"
            raise TransmissionError(message)
        data = {"entry_id": self.entry_id(), "id": torrent_id}
        if operation == "remove":
            data["delete_data"] = False
        self._request("/api/services/transmission/" + operation + "_torrent", data)
