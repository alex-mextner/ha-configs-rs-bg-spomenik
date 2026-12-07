# Copyright (C) 2026 alex-mextner
"""Private, bounded projector photos; capture dates come from original EXIF."""

from __future__ import annotations

import http.client
import json
import os
import random
import re
import shutil
import socket
import ssl
import stat
import struct
import subprocess
import threading
import time
from contextlib import suppress
from datetime import UTC, datetime
from http import HTTPStatus
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import SplitResult, urlsplit
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from collections.abc import Callable

START = datetime(2025, 10, 15, tzinfo=ZoneInfo("Europe/Belgrade"))
START_UTC = START.astimezone(UTC).isoformat()
ID = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
ASSET_ID = re.compile(r"[a-fA-F0-9-]{36}\Z")
MAX_PHOTOS = 60
MAX_IMAGE = 4 * 1024 * 1024
MAX_CACHE = 128 * 1024 * 1024
MAX_IFD_FIELDS = 256
MAX_ASCII = 64
TIFF_LONG = 4
TIFF_ASCII = 2
MAX_SOURCES = 2
REQUEST_TIMEOUT = 6.0
PREPARE_TIMEOUT = 75.0
READ_CHUNK = 64 * 1024


class GalleryError(Exception):
    """A sanitized failure safe for the home interface."""


def bounded_body(
    response: http.client.HTTPResponse, limit: int, end: float, *, prefix: bool
) -> bytes:
    """Read bounded chunks while the connection watchdog enforces wall time."""
    chunks, size = [], 0
    maximum = limit if prefix else limit + 1
    while size < maximum:
        if time.monotonic() >= end:
            raise TimeoutError
        chunk = response.read1(min(READ_CHUNK, maximum - size))
        if not chunk:
            if response.length not in (None, 0):
                raise OSError
            break
        chunks.append(chunk)
        size += len(chunk)
    if time.monotonic() >= end:
        raise TimeoutError
    if size > limit:
        msg = "photo_too_large"
        raise GalleryError(msg)
    return b"".join(chunks)


def write_private(path: Path, data: bytes) -> None:
    """Create one private file without replacing existing content."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def write_private_json(path: Path, value: dict[str, Any]) -> None:
    """Create a private marker or immutable completed manifest exactly once."""
    write_private(path, json.dumps(value).encode())


def original_capture_time(data: bytes) -> datetime | None:
    """
    Read bounded TIFF EXIF inside JPEG/PNG/HEIF, never modified/import dates.

    HEIF files may place EXIF outside the bounded original prefix. They are
    intentionally omitted when the capture tag is not present in those bytes.
    A camera timestamp without an offset is interpreted as Belgrade wall time.
    """
    for match in list(re.finditer(b"II\\x2a\\x00|MM\\x00\\x2a", data))[:32]:
        blob = data[match.start() :]
        endian = "<" if blob[:2] == b"II" else ">"
        try:

            def number(
                offset: int, kind: str, endian: str = endian, blob: bytes = blob
            ) -> int:
                return struct.unpack_from(endian + kind, blob, offset)[0]

            def fields(offset: int, blob: bytes = blob) -> dict[int, Any]:
                count = number(offset, "H")
                if count > MAX_IFD_FIELDS:
                    raise ValueError  # noqa: TRY301 - one malformed-data rejection boundary
                found = {}
                for i in range(count):
                    p = offset + 2 + 12 * i
                    tag, kind, count = (
                        number(p, "H"),
                        number(p + 2, "H"),
                        number(p + 4, "I"),
                    )
                    if kind == TIFF_LONG and count == 1:
                        found[tag] = number(p + 8, "I")
                    elif kind == TIFF_ASCII and 1 <= count <= MAX_ASCII:
                        start = p + 8 if count <= TIFF_LONG else number(p + 8, "I")
                        if start + count > len(blob):
                            raise ValueError  # noqa: TRY301 - one malformed-data rejection boundary
                        found[tag] = (
                            blob[start : start + count].split(b"\0")[0].decode("ascii")
                        )
                return found

            primary = fields(number(4, "I"))
            exif = fields(primary[0x8769])
            original = exif[0x9003]
            value = datetime.fromisoformat(
                original[:10].replace(":", "-") + original[10:]
            )
            if value.tzinfo is not None:
                return value
            offset = exif.get(0x9011)
            if offset:
                return datetime.fromisoformat(value.isoformat() + offset)
            return value.replace(tzinfo=ZoneInfo("Europe/Belgrade"))
        except (ValueError, KeyError, TypeError, struct.error, UnicodeError):
            continue
    return None


def remaining_timeout(end: float) -> float:
    """Share one deadline across TCP, TLS, headers and response body."""
    remaining = end - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def connect_source(url: SplitResult, end: float) -> socket.socket:
    """Connect to a configured numeric address without invoking a DNS resolver."""
    address = ip_address(url.hostname or "")
    family = socket.AF_INET6 if isinstance(address, IPv6Address) else socket.AF_INET
    port = url.port or (
        http.client.HTTPS_PORT if url.scheme == "https" else http.client.HTTP_PORT
    )
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.settimeout(remaining_timeout(end))
        sock.connect((str(address), port))
        if url.scheme == "https":
            sock.settimeout(remaining_timeout(end))
            sock = ssl.create_default_context().wrap_socket(
                sock, server_hostname=url.hostname
            )
        remaining_timeout(end)
    except BaseException:
        sock.close()
        raise
    else:
        return sock


def eligible_asset_id(asset: Any) -> str | None:
    """Select public-to-owner images while skipping malformed catalog entries."""
    if not isinstance(asset, dict):
        return None
    asset_id = asset.get("id", "")
    if not isinstance(asset_id, str) or not ASSET_ID.fullmatch(asset_id):
        return None
    if (
        asset.get("type") != "IMAGE"
        or asset.get("isArchived")
        or asset.get("isTrashed")
        or asset.get("visibility", "timeline") != "timeline"
    ):
        return None
    return asset_id


def owned_generation(folder: Path) -> bool:
    """Recognize our complete or interrupted cache without claiming other files."""
    if folder.is_symlink() or not folder.is_dir() or not ID.fullmatch(folder.name):
        return False
    manifest = folder / "manifest.json"
    if not manifest.exists():
        manifest = folder / "preparing.json"
    if manifest.is_symlink():
        return False
    try:
        value = json.loads(manifest.read_text())
        return (
            isinstance(value, dict)
            and value.get("request_id") == folder.name
            and value.get("start") == START.isoformat()
        )
    except (OSError, ValueError, TypeError):
        return False


class PhotoGallery:
    """Prepare private previews and observe only the owned picture session."""

    def __init__(
        self,
        config_dir: Path,
        rpc: Callable[..., dict[str, Any]],
        invalid_input: type[Exception] = ValueError,
        audit: Callable[..., None] | None = None,
        running: Callable[[], bool] | None = None,
    ) -> None:
        """Bind host dependencies without contacting devices or photo services."""
        self.config_dir = Path(config_dir)
        self.root = self.config_dir / "projector-gallery"
        self.rpc, self.invalid_input = rpc, invalid_input
        self.audit = audit or (lambda *_args, **_kwargs: None)
        self.lock = threading.Lock()
        self.running = running

    def _sources(self) -> list[dict[str, str]]:
        path = self.config_dir / "photo-gallery.json"
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                msg = "gallery_configuration_permissions"
                raise GalleryError(msg)
            sources = json.loads(path.read_text())["sources"]
            if not isinstance(sources, list) or not 1 <= len(sources) <= MAX_SOURCES:
                raise ValueError  # noqa: TRY301 - one malformed-data rejection boundary
            for source in sources:
                if (
                    not isinstance(source, dict)
                    or not isinstance(source.get("url"), str)
                    or not source["url"].startswith(("https://", "http://"))
                    or not source.get("api_key")
                ):
                    raise ValueError  # noqa: TRY301 - one malformed-data rejection boundary
                ip_address(urlsplit(source["url"]).hostname or "")
            return sources  # noqa: TRY300 - configuration parsing boundary
        except (OSError, ValueError, KeyError, TypeError) as error:
            msg = "gallery_not_configured"
            raise GalleryError(msg) from error

    def _request(
        self,
        source: dict[str, str],
        path: str,
        body: dict[str, Any] | None = None,
        *,
        limit: int = 8 * 1024 * 1024,
        deadline: float | None = None,
    ) -> bytes:
        """Bound bytes and wall time, including a continuously trickling response."""
        end = min(deadline or float("inf"), time.monotonic() + REQUEST_TIMEOUT)
        url = urlsplit(source["url"].rstrip("/") + path)
        headers = {"x-api-key": source["api_key"], "Content-Type": "application/json"}
        prefix = path.endswith("/original")
        if prefix:
            headers["Range"] = f"bytes=0-{limit - 1}"
        connection_type = (
            http.client.HTTPSConnection
            if url.scheme == "https"
            else http.client.HTTPConnection
        )
        connection = connection_type(
            url.hostname, url.port, timeout=max(0.01, end - time.monotonic())
        )
        watchdog = None
        try:
            connection.sock = connect_source(url, end)
            sock = connection.sock

            def interrupt() -> None:
                if sock is not None:
                    with suppress(OSError):
                        sock.shutdown(socket.SHUT_RDWR)

            remaining = end - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            watchdog = threading.Timer(remaining, interrupt)
            watchdog.daemon = True
            watchdog.start()
            connection.request(
                "GET" if body is None else "POST",
                url.path + ("?" + url.query if url.query else ""),
                body=None if body is None else json.dumps(body).encode(),
                headers=headers,
            )
            response = connection.getresponse()
            # No redirects: credentials stay with the configured source.
            if not HTTPStatus.OK <= response.status < HTTPStatus.MULTIPLE_CHOICES:
                raise OSError  # noqa: TRY301 - sanitized transport failure
            return bounded_body(response, limit, end, prefix=prefix)
        except (OSError, ValueError, http.client.HTTPException) as error:
            msg = "photo_service_unavailable"
            raise GalleryError(msg) from error
        finally:
            if watchdog is not None:
                watchdog.cancel()
            connection.close()

    def _candidate_page(
        self, source: dict[str, str], page: int, deadline: float
    ) -> tuple[list[str], int | None]:
        if time.monotonic() >= deadline:
            msg = "gallery_prepare_timeout"
            raise GalleryError(msg)
        raw = self._request(
            source,
            "/search/metadata",
            {
                "type": "IMAGE",
                "takenAfter": START_UTC,
                "withExif": True,
                "isArchived": False,
                "isTrashed": False,
                "size": 200,
                "page": page,
            },
            deadline=deadline,
        )
        try:
            assets = json.loads(raw)["assets"]
            items = assets["items"]
            if not isinstance(items, list):
                raise TypeError  # noqa: TRY301 - catalog parsing boundary
            ids = [asset_id for item in items if (asset_id := eligible_asset_id(item))]
            next_page = assets.get("nextPage")
            if next_page is not None:
                next_page = int(next_page)
                if next_page <= page:
                    raise ValueError  # noqa: TRY301 - monotonic pagination
        except (TypeError, ValueError, KeyError, AttributeError) as error:
            msg = "photo_catalog_invalid"
            raise GalleryError(msg) from error
        else:
            return ids, next_page

    def _source_candidates(self, source: dict[str, str], deadline: float) -> list[str]:
        page, selected = 1, []
        for _ in range(10):
            ids, next_page = self._candidate_page(source, page, deadline)
            selected.extend(ids)
            if next_page is None:
                break
            page = next_page
        return selected

    def _candidates(
        self, sources: list[dict[str, str]], deadline: float
    ) -> list[tuple[dict[str, str], str]]:
        selected, seen = [], set()
        for source in sources:
            for asset_id in self._source_candidates(source, deadline):
                identity = (source["url"], asset_id)
                if identity not in seen:
                    seen.add(identity)
                    selected.append((source, asset_id))
        random.SystemRandom().shuffle(selected)
        return selected

    def _rpc_result(self, method: str, params: dict[str, Any]) -> Any:
        try:
            response = self.rpc(method, params, timeout=3)
            body = response.get("body", {})
            if not response.get("ok") or "result" not in body or "error" in body:
                raise ValueError  # noqa: TRY301 - native response boundary
            return body["result"]
        except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
            msg = "kodi_unavailable"
            raise GalleryError(msg) from error

    def _active_picture_file(self) -> str | None:
        try:
            players = self._rpc_result("Player.GetActivePlayers", {})
            if not isinstance(players, list):
                raise TypeError  # noqa: TRY301 - native response boundary
            picture = next((p for p in players if p.get("type") == "picture"), None)
            if picture is None:
                return None
            item = self._rpc_result(
                "Player.GetItem",
                {"playerid": picture["playerid"], "properties": ["file"]},
            )["item"]
            if not isinstance(item.get("file"), str):
                raise TypeError  # noqa: TRY301 - native response boundary
            return item["file"]
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            msg = "kodi_unavailable"
            raise GalleryError(msg) from error

    def _cleanup_completed(self) -> None:
        """Remove our finished or interrupted generations; preserve uncertain state."""
        try:
            active_file = (
                self._active_picture_file()
                if self.running is None or self.running()
                else None
            )
            active = Path(active_file).parent if active_file else None
            folders = list(self.root.iterdir())
        except (GalleryError, OSError, subprocess.TimeoutExpired):
            return
        for folder in folders:
            if folder == active or not owned_generation(folder):
                continue
            with suppress(OSError):
                shutil.rmtree(folder)

    def _prepare_folder(self, request_id: str) -> tuple[Path, int]:
        if self.root.is_symlink():
            msg = "gallery_cache_invalid"
            raise GalleryError(msg)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._cleanup_completed()
        used = sum(
            p.stat().st_size
            for p in self.root.glob("*/*")
            if p.is_file() and not p.is_symlink()
        )
        if used >= MAX_CACHE:
            msg = "gallery_cache_full"
            raise GalleryError(msg)
        folder = self.root / request_id
        if folder.exists() or folder.is_symlink():
            msg = "gallery_request_already_used"
            raise GalleryError(msg)
        folder.mkdir(mode=0o700)
        write_private_json(
            folder / "preparing.json",
            {"request_id": request_id, "start": START.isoformat()},
        )
        return folder, used

    def _verified_preview(
        self, source: dict[str, str], asset_id: str, deadline: float
    ) -> tuple[bytes, datetime] | None:
        try:
            original = self._request(
                source,
                f"/assets/{asset_id}/original",
                limit=1024 * 1024,
                deadline=deadline,
            )
            captured = original_capture_time(original)
            if captured is None or not START <= captured <= datetime.now(UTC):
                return None
            image = self._request(
                source,
                f"/assets/{asset_id}/thumbnail?size=preview",
                limit=MAX_IMAGE,
                deadline=deadline,
            )
        except GalleryError:
            return None
        if not image.startswith(b"\xff\xd8\xff"):
            return None
        return image, captured

    def _collect_previews(
        self,
        candidates: list[tuple[dict[str, str], str]],
        folder: Path,
        used: int,
        deadline: float,
    ) -> tuple[list[dict[str, str]], int]:
        photos, total = [], used
        for source, asset_id in candidates:
            if len(photos) >= MAX_PHOTOS or time.monotonic() >= deadline:
                break
            preview = self._verified_preview(source, asset_id, deadline)
            if preview is None:
                continue
            image, captured = preview
            if total + len(image) > MAX_CACHE:
                continue
            name = f"{len(photos):04d}.jpg"
            write_private(folder / name, image)
            total += len(image)
            photos.append({"name": name, "captured_at": captured.isoformat()})
        return photos, total

    def prepare(self, request_id: str) -> dict[str, Any]:
        """Fetch only current EXIF-verified previews before any power action."""
        deadline = time.monotonic() + PREPARE_TIMEOUT
        candidates = self._candidates(self._sources(), deadline)
        if not candidates:
            return {
                "ok": False,
                "error": "no_eligible_photos",
                "count": 0,
                "request_id": request_id,
            }
        folder, used = self._prepare_folder(request_id)
        try:
            photos, total = self._collect_previews(candidates, folder, used, deadline)
            if not photos:
                msg = "no_verified_photo_previews"
                raise GalleryError(msg)  # noqa: TRY301 - clean incomplete private gallery
            write_private_json(
                folder / "manifest.json",
                {
                    "request_id": request_id,
                    "start": START.isoformat(),
                    "photos": photos,
                },
            )
            (folder / "preparing.json").unlink()
            self.audit("photo_gallery_prepared", count=len(photos), bytes=total - used)
            return {
                "ok": True,
                "request_id": request_id,
                "directory": str(folder),
                "count": len(photos),
                "start_date": START.date().isoformat(),
            }
        except BaseException:
            shutil.rmtree(folder)
            raise

    def status(self, request_id: str) -> dict[str, Any]:
        """Confirm Kodi is displaying a member of this exact gallery."""
        folder = self.root / request_id
        try:
            if folder.is_symlink() or (folder / "manifest.json").is_symlink():
                raise ValueError  # noqa: TRY301 - one malformed-data rejection boundary
            manifest = json.loads((folder / "manifest.json").read_text())
            if (
                manifest["request_id"] != request_id
                or manifest["start"] != START.isoformat()
            ):
                raise ValueError  # noqa: TRY301 - one malformed-data rejection boundary
            allowed = set()
            for photo in manifest["photos"]:
                if (
                    not re.fullmatch(r"[0-9]{4}\.jpg", photo["name"])
                    or datetime.fromisoformat(photo["captured_at"]) < START
                ):
                    raise ValueError  # noqa: TRY301 - one malformed-data rejection boundary
                allowed.add(str(folder / photo["name"]))
        except (OSError, ValueError, KeyError, TypeError) as error:
            msg = "gallery_manifest_invalid"
            raise GalleryError(msg) from error

        active = self._active_picture_file() in allowed
        return {
            "ok": True,
            "active": active,
            "request_id": request_id,
            "count": len(allowed),
        }

    def command(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Handle authenticated preparation/status; never start playback."""
        if set(payload) - {"action", "request_id"} or payload.get("action") not in {
            "prepare",
            "status",
        }:
            msg = "invalid_gallery_action"
            raise self.invalid_input(msg)
        request_id = payload.get("request_id", "")
        if not isinstance(request_id, str) or not ID.fullmatch(request_id):
            msg = "invalid_gallery_request"
            raise self.invalid_input(msg)
        # Completed manifests are immutable; status must remain available while
        # another preparation runs so Stop can still control the active gallery.
        if payload["action"] == "status":
            try:
                return self.status(request_id)
            except GalleryError as error:
                return {"ok": False, "error": str(error), "request_id": request_id}
        if not self.lock.acquire(blocking=False):
            return {"ok": False, "error": "gallery_busy", "request_id": request_id}
        try:
            return self.prepare(request_id)
        except GalleryError as error:
            self.audit("photo_gallery_error", error=str(error))
            return {"ok": False, "error": str(error), "request_id": request_id}
        finally:
            self.lock.release()
