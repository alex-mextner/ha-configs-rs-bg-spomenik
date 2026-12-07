"""Shared Transmission RPC client for host CLI and Home Assistant sensors."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.request
from urllib.parse import urlparse

DEFAULT_RPC_URL = "http://127.0.0.1:9091/transmission/rpc"
FIELDS = (
    "id", "name", "error", "errorString", "status", "percentDone",
    "downloadDir", "rateDownload", "rateUpload", "eta", "labels",
    "uploadRatio", "hashString",
)

class TransmissionError(RuntimeError):
    """RPC transport or application failure."""

class TransmissionClient:
    def __init__(self, url: str | None = None, *, timeout: float = 8):
        self.url = url or os.environ.get("TRANSMISSION_RPC_URL", DEFAULT_RPC_URL)
        if urlparse(self.url).scheme not in {"http", "https"}:
            raise ValueError("Transmission RPC URL must be HTTP(S)")
        self.timeout = timeout
        self._session_id = ""

    def rpc(self, method: str, arguments: dict | None = None) -> dict:
        payload = json.dumps({"method": method, "arguments": arguments or {}}).encode()
        for _ in range(3):
            headers = {"Content-Type": "application/json"}
            if self._session_id:
                headers["X-Transmission-Session-Id"] = self._session_id
            request = urllib.request.Request(self.url, data=payload, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    result = json.load(response)
            except urllib.error.HTTPError as exc:
                session_id = exc.headers.get("X-Transmission-Session-Id")
                if exc.code == 409 and session_id:
                    self._session_id = session_id
                    continue
                raise TransmissionError(f"Transmission HTTP {exc.code}") from exc
            except (OSError, ValueError) as exc:
                raise TransmissionError(f"Transmission RPC: {exc}") from exc
            if not isinstance(result, dict) or result.get("result") != "success":
                raise TransmissionError(f"Transmission RPC {method}: {result.get('result', 'invalid response') if isinstance(result, dict) else 'invalid response'}")
            arguments_out = result.get("arguments", {})
            if not isinstance(arguments_out, dict):
                raise TransmissionError(f"Transmission RPC {method}: invalid arguments")
            return arguments_out
        raise TransmissionError("Transmission RPC session negotiation failed")

    def torrents(self, ids: list[int] | None = None) -> list[dict]:
        args = {"fields": list(FIELDS)}
        if ids is not None:
            args["ids"] = ids
        rows = self.rpc("torrent-get", args).get("torrents")
        if not isinstance(rows, list):
            raise TransmissionError("Invalid torrent list")
        return [normalize_torrent(item) for item in rows]

    def health(self) -> dict:
        session = self.rpc("session-get")
        stats = self.rpc("session-stats")
        download_dir = session.get("download-dir", "")
        space = self.rpc("free-space", {"path": download_dir}) if download_dir else {}
        return {
            "ok": True, "version": session.get("version"),
            "rpc_version": session.get("rpc-version"),
            "download_dir": download_dir, "free_bytes": space.get("size-bytes"),
            "torrent_count": stats.get("torrentCount"),
            "active_count": stats.get("activeTorrentCount"),
            "paused_count": stats.get("pausedTorrentCount"),
            "download_rate": stats.get("downloadSpeed"),
            "upload_rate": stats.get("uploadSpeed"),
        }

    def files(self, torrent_id: int) -> list[dict]:
        rows = self.rpc("torrent-get", {"ids": [torrent_id], "fields": ["id", "files", "fileStats"]}).get("torrents", [])
        if len(rows) != 1:
            raise TransmissionError(f"Torrent {torrent_id} not found")
        files, stats = rows[0].get("files", []), rows[0].get("fileStats", [])
        if len(files) != len(stats):
            raise TransmissionError("Inconsistent file metadata")
        return [{"index": index, **item, **stat} for index, (item, stat) in enumerate(zip(files, stats))]

    def select_files(self, torrent_id: int, wanted: list[int], *, start: bool = False) -> dict:
        """Select exactly these zero-based indices, verifying them before starting."""
        files = self.files(torrent_id)
        selected, unwanted = selection_indices(files, wanted)
        self.rpc("torrent-stop", {"ids": [torrent_id]})
        self.rpc("torrent-set", {"ids": [torrent_id], "files-wanted": selected, "files-unwanted": unwanted})
        confirmed = self.files(torrent_id)
        if sorted(item["index"] for item in confirmed if item.get("wanted")) != selected:
            raise TransmissionError("Transmission did not confirm the file selection; torrent remains paused")
        if start:
            self.rpc("torrent-start", {"ids": [torrent_id]})
        return {"ok": True, "torrent_id": torrent_id, "wanted": selected, "started": start, "files": confirmed}

    def control(self, operation: str, torrent_id: int) -> None:
        methods = {"start": "torrent-start", "stop": "torrent-stop", "verify": "torrent-verify", "remove": "torrent-remove"}
        if operation not in methods or type(torrent_id) is not int or torrent_id < 0:
            raise ValueError("Invalid operation or torrent id")
        if not self.torrents([torrent_id]):
            raise TransmissionError(f"Torrent {torrent_id} not found")
        args = {"ids": [torrent_id]}
        if operation == "remove":
            args["delete-local-data"] = False
        self.rpc(methods[operation], args)

    def add_file(self, path: Path, *, download_dir: str | None = None, paused: bool = True) -> dict:
        """Add explicit local metainfo; no external search or automatic source selection."""
        data = path.read_bytes()
        if len(data) > 16 * 1024 * 1024:
            raise ValueError("Metainfo exceeds 16 MiB")
        args = {"metainfo": base64.b64encode(data).decode(), "paused": paused}
        if download_dir is not None:
            if not Path(download_dir).is_absolute():
                raise ValueError("Download directory must be absolute")
            args["download-dir"] = download_dir
        return self.rpc("torrent-add", args)

def selection_indices(files: list[dict], wanted: list[int]) -> tuple[list[int], list[int]]:
    if not files:
        raise ValueError("Torrent metadata is not available yet")
    if not wanted or any(type(index) is not int or index < 0 for index in wanted):
        raise ValueError("Choose one or more zero-based file indices")
    selected = sorted(set(wanted))
    available = {item["index"] for item in files}
    if not set(selected).issubset(available):
        raise ValueError("Selected file index is outside the torrent metadata")
    return selected, sorted(available.difference(selected))


def normalize_torrent(torrent: dict) -> dict:
    return {
        "id": torrent.get("id"), "name": torrent.get("name") or "",
        "error": int(torrent.get("error") or 0),
        "error_string": torrent.get("errorString") or "",
        "status": torrent.get("status"),
        "percent_done": round(float(torrent.get("percentDone") or 0) * 100, 2),
        "download_dir": torrent.get("downloadDir") or "",
        "rate_download": torrent.get("rateDownload") or 0,
        "rate_upload": torrent.get("rateUpload") or 0,
        "eta": torrent.get("eta"), "labels": torrent.get("labels") or [],
        "ratio": torrent.get("uploadRatio"), "hash": torrent.get("hashString"),
    }

def error_report(client: TransmissionClient) -> dict:
    """Stable sensor payload; never hide failed RPC as a healthy empty queue."""
    try:
        torrents = client.torrents()
        errors = [item for item in torrents if item["error"] or item["error_string"]]
        return {"ok": True, "count": len(errors), "errors": errors, "torrents": torrents, "probe_error": None}
    except (TransmissionError, ValueError, TypeError, KeyError) as exc:
        return {"ok": False, "count": 0, "errors": [], "torrents": [], "probe_error": str(exc)}

class HomeAssistantTransmissionClient:
    """Exercise the exact native HA services used by the Torrents dashboard."""

    def __init__(self, token: str, url: str = "http://127.0.0.1:8123", *, timeout: float = 15):
        if not token:
            raise ValueError("Home Assistant token is required")
        self._token = token
        self.url = url.rstrip("/")
        self.timeout = timeout
        self._entry_id = None

    def _request(self, path: str, data: dict | None = None, *, timeout: float | None = None) -> bytes:
        request = urllib.request.Request(
            self.url + path, data=json.dumps(data).encode() if data is not None else None,
            headers={"Authorization": "Bearer " + self._token, "Content-Type": "application/json"},
            method="POST" if data is not None else "GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raise TransmissionError(f"Home Assistant HTTP {exc.code}: {path}") from exc
        except OSError as exc:
            raise TransmissionError(f"Home Assistant request failed: {type(exc).__name__}") from exc

    def _service(self, name: str, data: dict, *, timeout: float | None = None) -> dict:
        payload = json.loads(self._request("/api/services/rutracker_transmission/" + name + "?return_response", data, timeout=timeout))
        result = payload.get("service_response") if isinstance(payload, dict) else None
        if not isinstance(result, dict):
            raise TransmissionError("Invalid Home Assistant service response")
        return result

    def auth_status(self, *, local_only: bool = False) -> dict:
        """Check the same live session status used by the Home Assistant card."""
        result = self._service("status", {"local_only": local_only})
        if not isinstance(result.get("status"), str):
            raise TransmissionError("Invalid session status response")
        return result

    def save_credentials(self, username: str = "", password: str = "") -> dict:
        return self._service("save_credentials", {"username": username, "password": password})

    def login(self, username: str = "", password: str = "") -> dict:
        return self._service("login", {"username": username, "password": password, "method": "http"}, timeout=max(75, self.timeout))

    def forget_password(self) -> dict:
        return self._service("forget_password", {})

    def search(self, query: str, *, media_type: str = "series", max_results: int = 8, verify_mode: str = "none", forums: str | None = None) -> dict:
        if not query.strip():
            raise ValueError("Search query is required")
        data = {"query": query, "media_type": media_type, "max_results": max_results, "verify_mode": verify_mode}
        if forums:
            data["forums"] = forums
        return self._service("search", data, timeout=max(300, self.timeout))

    def results(self) -> dict:
        result = self._service("results", {})
        if not isinstance(result.get("results"), list):
            raise TransmissionError("Search results are unavailable")
        return result

    def select_result(self, result_id: str) -> dict:
        if not re.fullmatch(r"rt-\d+", result_id):
            raise ValueError("A search result id such as rt-123 is required")
        return self._service("select_result", {"result_id": result_id})

    def add(self, *, result_id: str | None = None, topic_id: str | None = None, magnet: str | None = None, download_dir: str | None = None, labels: str | None = None, paused: bool = True) -> dict:
        data = {"paused": paused}
        for key, value in {"result_id": result_id, "topic_id": topic_id, "magnet": magnet, "download_dir": download_dir, "labels": labels}.items():
            if value is not None:
                data[key] = value
        return self._service("add", data, timeout=max(75, self.timeout))

    def files(self, torrent_id: int) -> list[dict]:
        result = self._service("files", {"torrent_id": torrent_id})
        if result.get("ok") is False or not isinstance(result.get("files"), list):
            raise TransmissionError(str(result.get("error") or "Invalid torrent files response"))
        return result["files"]

    def select_files(self, torrent_id: int, wanted: list[int], *, start: bool = False) -> dict:
        return self._service("select_files", {"torrent_id": torrent_id, "wanted": wanted, "start": start})

    def entry_id(self) -> str:
        if not self._entry_id:
            value = self._request("/api/template", {
                "template": "{{ config_entry_id('sensor.transmission_status') }}"
            }).decode().strip()
            if not value or value in {"None", "unknown", "unavailable"}:
                raise TransmissionError("Transmission config entry not found")
            self._entry_id = value
        return self._entry_id

    def torrents(self) -> list[dict]:
        data = json.loads(self._request("/api/services/transmission/get_torrents?return_response", {
            "entry_id": self.entry_id(), "torrent_filter": "all",
        }))
        rows = data.get("service_response", {}).get("torrents")
        if not isinstance(rows, dict):
            raise TransmissionError("Invalid Home Assistant torrent response")
        return list(rows.values())

    def control(self, operation: str, torrent_id: int) -> None:
        if operation not in {"start", "stop", "remove", "verify"} or type(torrent_id) is not int or torrent_id < 0:
            raise ValueError("Unsupported Home Assistant action or invalid torrent id")
        if operation == "verify":
            result = self._service("verify", {"torrent_id": torrent_id})
            if not result.get("ok"):
                raise TransmissionError(str(result.get("error") or "Verification request failed"))
            return
        if not any(item.get("id") == torrent_id for item in self.torrents()):
            raise TransmissionError(f"Torrent {torrent_id} not found")
        data = {"entry_id": self.entry_id(), "id": torrent_id}
        if operation == "remove":
            data["delete_data"] = False
        self._request("/api/services/transmission/" + operation + "_torrent", data)
