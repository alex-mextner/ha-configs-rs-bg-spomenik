# Copyright (C) 2026 alex-mextner
"""Bound the legacy video launchers to the shared media admission authority."""

from __future__ import annotations

import logging
import math
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ha_youtube_cast import reject
from ha_youtube_cast_backend import canonical_uuid, digest
from ha_youtube_cast_power import remaining

if TYPE_CHECKING:
    from collections.abc import Callable

KINDS = frozenset({"local", "guinea", "episode"})
GUINEA_FILE = re.compile(
    r"plugin://plugin\.video\.youtube/play/\?video_id=[A-Za-z0-9_-]{11}"
)
MAX_PLAYLIST_ITEMS = 1000
ACTION_TIMEOUT = 25.0
OPEN_OBSERVE_INTERVAL = 0.1
OPEN_OBSERVE_READ_TIMEOUT = 2.0
LOG = logging.getLogger(__name__)


def native_request(kind: str) -> dict[str, str]:
    """Permit only the existing server-owned video launch flows."""
    if not isinstance(kind, str) or kind not in KINDS:
        reject("native_video_kind_invalid")
    return {"kind": kind}


class NativeVideoIntent:
    """Use a distinct durable lease; a late prepared request cannot re-admit itself."""

    def reserve_native_video(self, kind: str) -> str:
        """Fence older media before HA lookup or power waits, without device I/O."""
        request = native_request(kind)
        with self.lock:
            if not self.ready():
                reject("backend_not_ready")
            self._fence_pending_gallery()
            self.record = {
                "version": self.state_version,
                "owner": "native",
                "lease": str(uuid4()),
                "request": request,
                "revision": "unobserved",
                "baseline": None,
                "phase": "reserved",
                "hashes": [],
                "ended_hash": None,
                "deliveries": self._deliveries(),
            }
            self._save()
            return self.record["lease"]

    def _require_native_video(self, lease: str, kind: str, deadline: float) -> None:
        remaining(deadline)
        canonical_uuid(lease)
        request = native_request(kind)
        if (
            not self.ready()
            or not self.record
            or self.record["owner"] != "native"
            or self.record["lease"] != lease
            or self.record["request"] != request
            or self.record["phase"] in {"cancelled", "opening"}
        ):
            reject("media_intent_changed")

    def check_native_video(self, lease: str, kind: str, deadline: float) -> None:
        """Check the original receipt before another expensive preparation step."""
        with self.lock:
            self._require_native_video(lease, kind, deadline)

    def claim_native_video(self, lease: str, kind: str, deadline: float) -> None:
        """Capture the native baseline while the original admission remains valid."""
        with self.lock:
            self._require_native_video(lease, kind, deadline)
            if self.record["phase"] != "reserved":
                reject("native_video_already_claimed")
            power = self._explicit_snapshot(deadline)
            if power.target is False or power.error is not None:
                reject("power_not_ready")
            baseline = self._initial_baseline(deadline, running=power.kodi_on)
            self.record.update(
                revision=power.revision, baseline=baseline, phase="claimed"
            )
            self._save()

    def _may_wake_native_video(self, lease: str, kind: str, deadline: float) -> bool:
        with self.lock:
            self._require_native_video(lease, kind, deadline)
            self._baseline(self._power(deadline), deadline)
            return True

    def wake_native_video(self, lease: str, kind: str, deadline: float) -> None:
        """Use guarded paired power after preparation, without a raw Kodi start."""
        with self.lock:
            self._require_native_video(lease, kind, deadline)
            power = self._power(deadline)
            self._baseline(power, deadline)
        if not power.ready:
            power = self.power.wake_if_current(
                power.revision,
                deadline,
                may_dispatch=lambda: self._may_wake_native_video(lease, kind, deadline),
            )
        with self.lock:
            self._require_native_video(lease, kind, deadline)
            self.record.update(revision=power.revision, phase="ready")
            self._save()

    def open_native_video(  # noqa: PLR0913 - explicit admission, identity and actor boundary
        self,
        lease: str,
        kind: str,
        params: dict[str, Any],
        *,
        prepare: Callable[[], Any],
        hashes: list[str],
        current: Callable[[str | None], bool],
        deadline: float,
    ) -> Any:
        """Serialize queue preparation and the prepared Open with all gallery actors."""
        dispatched = False
        try:
            with self.lock:
                self._require_native_video(lease, kind, deadline)
                if self.record["phase"] != "ready":
                    reject("power_not_ready")
                power = self._power(deadline)
                if not power.ready:
                    reject("power_not_ready")
                self._baseline(power, deadline)
                self._require_video_settlement(deadline)
                existing = self._reuse_native_video(kind, current, hashes, deadline)
                if existing is not None:
                    return existing
                # Queue/library failure must not stop the current photograph first.
                prepare()
                self._require_native_video(lease, kind, deadline)
                self._baseline(self._power(deadline), deadline)
                self._before_video_open(deadline)
                if self._native_hash(deadline) != self.record["baseline"]:
                    reject("native_owner_changed")
                actual = self._native_hash(deadline)
                prior = self._native_video_identity(deadline, actual, kind=kind)
                self.record.update(phase="opening", hashes=hashes)
                self._remember_delivery(
                    "native",
                    {"kind": kind, "prior_hash": prior, "departed": False},
                    lease,
                    self.record["revision"],
                    hashes,
                )
                dispatched = True
                return {
                    "already_playing": False,
                    "result": self.raw_rpc("Player.Open", params, deadline),
                }
        finally:
            # Release the actor lock between read-only probes; a later admission
            # may cancel preparation while this exact receipt remains uncertain.
            if dispatched:
                self._observe_native_open(lease, deadline)

    def _observe_native_open(self, lease: str, deadline: float) -> None:
        """Witness a fresh dispatch within its request budget, then stop polling."""
        while time.monotonic() < deadline:
            try:
                probe_deadline = min(
                    deadline, time.monotonic() + OPEN_OBSERVE_READ_TIMEOUT
                )
                if self._native_dispatch_resolved(lease, probe_deadline):
                    return
            except (OSError, ValueError, TypeError, KeyError) as error:
                # Failed reads cannot turn an ACK into proof or discard its row.
                LOG.debug(
                    "native Open confirmation retained pending type=%s",
                    type(error).__name__,
                )
            delay = min(OPEN_OBSERVE_INTERVAL, deadline - time.monotonic())
            if delay > 0:
                time.sleep(delay)

    def _native_dispatch_resolved(self, lease: str, deadline: float) -> bool:
        """Observe only an existing native receipt under the shared actor lock."""
        if not self.lock.acquire(timeout=remaining(deadline)):
            return False
        try:
            row = next(
                (
                    item
                    for item in self._deliveries()
                    if item["owner"] == "native" and item["lease"] == lease
                ),
                None,
            )
            if row is None or row["phase"] in {"stopped", "ended"}:
                return True
            if row["matched"]:
                self._save()
                return True
            actual = self._native_hash(deadline)
            self._refresh_native_deliveries(deadline, actual)
            return row["matched"] or row["phase"] in {"stopped", "ended"}
        finally:
            self.lock.release()

    def _reuse_native_video(
        self,
        kind: str,
        current: Callable[[str | None], bool],
        hashes: list[str],
        deadline: float,
    ) -> dict[str, Any] | None:
        """Avoid a second ambiguous Open for precisely the already playing content."""
        if self._owned_gallery_baseline(deadline) is not None:
            return None
        actual = self._native_hash(deadline)
        identity = self._native_video_identity(deadline, actual, kind=kind)
        if actual is None or not current(identity):
            if identity in hashes:
                reject("native_video_replay_ambiguous")
            return None
        properties = self.raw_rpc(
            "Player.GetProperties", {"playerid": 1, "properties": ["speed"]}, deadline
        )
        speed = properties.get("speed") if isinstance(properties, dict) else None
        if type(speed) not in (int, float) or not math.isfinite(speed):
            reject("native_video_playback_unavailable")
        self.record.update(phase="opening", hashes=hashes)
        self._save()
        result = "OK"
        if speed == 0:
            result = self.raw_rpc(
                "Player.PlayPause", {"playerid": 1, "play": True}, deadline
            )
        return {"already_playing": True, "result": result}

    def resume_native_episode(self, lease: str, deadline: float) -> Any:
        """Keep the existing no-library fallback on its admitted current video only."""
        with self.lock:
            self._require_native_video(lease, "episode", deadline)
            power = self._power(deadline)
            if not power.ready or self.record["phase"] != "ready":
                reject("power_not_ready")
            actual = self._native_hash(deadline)
            if actual is None or actual != self.record["baseline"]:
                reject("native_owner_changed")
            self._before_video_open(deadline)
            if self._native_hash(deadline) != actual:
                reject("native_owner_changed")
            self.record["phase"] = "opening"
            self._save()
            return self.raw_rpc(
                "Player.PlayPause", {"playerid": 1, "play": True}, deadline
            )


class NativeVideoEndpoints:
    """Expose narrow authenticated admission and existing file/playlist playback."""

    def __init__(self, host: dict[str, Any], media: Callable[[], Any]) -> None:
        """Retain existing host callbacks without device access at construction."""
        self.host, self.media = host, media

    def command(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Keep raw RPC and arbitrary media outside this action schema."""
        action = payload.get("action")
        if action == "begin" and set(payload) == {"action", "kind"}:
            lease = self.media().reserve_native_video(payload["kind"])
            return {"ok": True, "protocol": 1, "lease": lease}
        if action == "check" and set(payload) == {"action", "kind", "lease"}:
            self.media().check_native_video(
                payload["lease"], payload["kind"], time.monotonic() + ACTION_TIMEOUT
            )
            return {"ok": True, "protocol": 1}
        if action == "guinea" and set(payload) == {"action", "lease", "files"}:
            return self._guinea(payload)
        if action == "episode" and set(payload) == {"action", "lease", "episodeid"}:
            return self._episode(payload)
        return reject("native_video_action_invalid")

    @staticmethod
    def _guinea_files(value: Any) -> list[dict[str, str]]:
        if not isinstance(value, list) or not 0 < len(value) <= MAX_PLAYLIST_ITEMS:
            reject("native_video_playlist_invalid")
        for item in value:
            if (
                not isinstance(item, dict)
                or set(item) != {"file"}
                or not isinstance(item["file"], str)
                or not GUINEA_FILE.fullmatch(item["file"])
            ):
                reject("native_video_playlist_invalid")
        return value

    @staticmethod
    def _same_guinea_playlist(
        media: Any, files: list[dict[str, str]], identity: str | None, deadline: float
    ) -> list[dict[str, str]] | None:
        """Recognize the same playlist mode without reshuffling an active run."""
        if identity not in {digest(item["file"]) for item in files}:
            return None
        properties = media.raw_rpc(
            "Player.GetProperties",
            {"playerid": 1, "properties": ["repeat", "shuffled", "playlistid"]},
            deadline,
        )
        if not isinstance(properties, dict) or any(
            properties.get(key) != value
            for key, value in {
                "repeat": "all",
                "shuffled": False,
                "playlistid": 1,
            }.items()
        ):
            return None
        result = media.raw_rpc(
            "Playlist.GetItems",
            {"playlistid": 1, "properties": ["mediapath"]},
            deadline,
        )
        return NativeVideoEndpoints._matching_playlist_files(result, files)

    @staticmethod
    def _matching_playlist_files(
        result: Any, files: list[dict[str, str]]
    ) -> list[dict[str, str]] | None:
        """Keep the active weighted order only when every requested entry matches."""
        items = result.get("items") if isinstance(result, dict) else None
        if not isinstance(items, list) or len(items) != len(files):
            return None
        paths = [
            item.get("mediapath") if isinstance(item, dict) else None for item in items
        ]
        if any(not isinstance(path, str) for path in paths):
            return None
        if sorted(paths) != sorted(item["file"] for item in files):
            return None
        return [{"file": path} for path in paths]

    def _guinea(self, payload: dict[str, Any]) -> dict[str, Any]:
        files = self._guinea_files(payload["files"])
        lease, deadline = payload["lease"], time.monotonic() + ACTION_TIMEOUT
        media = self.media()
        media.claim_native_video(lease, "guinea", deadline)
        media.wake_native_video(lease, "guinea", deadline)

        current_files = []

        def current(identity: str | None) -> bool:
            matched = self._same_guinea_playlist(media, files, identity, deadline)
            if matched is None:
                return False
            current_files.extend(matched)
            return True

        def prepare() -> None:
            media.raw_rpc("Playlist.Clear", {"playlistid": 1}, deadline)
            media.raw_rpc("Playlist.Add", {"playlistid": 1, "item": files}, deadline)

        result = media.open_native_video(
            lease,
            "guinea",
            {
                "item": {"playlistid": 1, "position": 0},
                "options": {"shuffled": False, "repeat": "all"},
            },
            prepare=prepare,
            hashes=[digest(files[0]["file"])],
            current=current,
            deadline=deadline,
        )
        return {
            "ok": True,
            "protocol": 1,
            "phase": "opening",
            "open": result["result"],
            "already_playing": result["already_playing"],
            "files": current_files if result["already_playing"] else files,
        }

    def _episode(self, payload: dict[str, Any]) -> dict[str, Any]:
        episode = payload["episodeid"]
        if episode is not None and (type(episode) is not int or episode <= 0):
            reject("native_video_episode_invalid")
        lease, deadline = payload["lease"], time.monotonic() + ACTION_TIMEOUT
        media = self.media()
        media.claim_native_video(lease, "episode", deadline)
        media.wake_native_video(lease, "episode", deadline)
        if episode is None:
            opened = {
                "result": media.resume_native_episode(lease, deadline),
                "already_playing": True,
            }
        else:
            details = media.raw_rpc(
                "VideoLibrary.GetEpisodeDetails",
                {"episodeid": episode, "properties": ["file"]},
                deadline,
            )
            file = (
                details.get("episodedetails", {}).get("file")
                if isinstance(details, dict)
                else None
            )
            if not isinstance(file, str) or not file:
                reject("native_video_episode_unavailable")
            opened = media.open_native_video(
                lease,
                "episode",
                {"item": {"episodeid": episode}},
                prepare=lambda: None,
                hashes=[digest(f"episode:{episode}:{file}")],
                current=lambda identity: (
                    identity == digest(f"episode:{episode}:{file}")
                ),
                deadline=deadline,
            )
        return {
            "ok": True,
            "protocol": 1,
            "phase": "opening",
            "open": opened["result"],
            "already_playing": opened["already_playing"],
        }

    def play_path(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Retain local selection while using the admission captured before HA waits."""
        raw_path = str(payload.get("path") or "").strip()
        if not raw_path:
            reject("native_video_path_required")
        root = Path(raw_path).expanduser()
        if not root.exists():
            reject("native_video_path_missing")
        root = root.resolve()
        media = self.media()
        lease = payload.get("lease") or media.reserve_native_video("local")
        deadline = time.monotonic() + ACTION_TIMEOUT
        media.claim_native_video(lease, "local", deadline)
        rpc_error = ""
        matched_torrent = None
        try:
            candidates, matched_torrent, _ = self.host[
                "completed_video_files_for_payload"
            ](payload, root)
        except Exception as error:  # noqa: BLE001 - existing local playback fallback
            candidates = []
            rpc_error = type(error).__name__
        if matched_torrent is None:
            candidates = self.host["video_candidates"](root)
        elif not candidates:
            reject("native_video_download_incomplete")
        media_type = self.host["detect_media_type"](
            root, candidates, payload, matched_torrent
        )
        selected = self.host["choose_video_file_from_candidates"](
            candidates, media_type
        )
        media.check_native_video(lease, "local", deadline)
        sync_result = self.host["sync_completed_files_to_kodi"]({"scan": False})
        media.wake_native_video(lease, "local", deadline)
        scan_result = []

        def prepare() -> None:
            scan_result.append(
                media.raw_rpc(
                    "VideoLibrary.Scan", {"directory": str(selected.parent)}, deadline
                )
            )

        opened = media.open_native_video(
            lease,
            "local",
            {"item": {"file": str(selected)}},
            prepare=prepare,
            hashes=[digest(str(selected))],
            current=lambda identity: identity == digest(str(selected)),
            deadline=deadline,
        )
        # Kodi's acknowledgement is a submitted Open, not proof of visible playback.
        return {
            "kodi": "opening",
            "requested_path": str(root),
            "selected_file": str(selected),
            "media_type": media_type,
            "transmission_rpc_error": rpc_error,
            "library_sync": {
                "linked_count": sync_result.get("linked_count"),
                "known_count": sync_result.get("known_count"),
                "skipped": sync_result.get("skipped", [])[:3],
            },
            "scan": scan_result[0] if scan_result else None,
            "open": opened["result"],
            "already_playing": opened["already_playing"],
        }
