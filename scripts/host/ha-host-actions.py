#!/usr/bin/env python3
"""Small local HTTP bridge for Home Assistant host actions."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import importlib.util
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import shutil
import signal
import socket
import struct
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4


# Load the adjacent standalone controller when executed normally or by file-path
# test import; it performs no network calls or background work during import.
_fireplace_spec = importlib.util.spec_from_file_location(
    "ha_kodi_fireplace", Path(__file__).with_name("ha_kodi_fireplace.py"))
_fireplace_module = importlib.util.module_from_spec(_fireplace_spec)
_fireplace_spec.loader.exec_module(_fireplace_module)
FireplaceError = _fireplace_module.FireplaceError
_manifest_spec = importlib.util.spec_from_file_location(
    'ha_kodi_youtube_manifest', Path(__file__).with_name('ha_kodi_youtube_manifest.py'))
_manifest_module = importlib.util.module_from_spec(_manifest_spec)
_manifest_spec.loader.exec_module(_manifest_module)
ManifestError = _manifest_module.ManifestError
_FIREPLACE = None
_FIREPLACE_LOCK = threading.Lock()


CONFIG_DIR = Path.home() / ".config" / "ha-host-actions"
TOKEN_FILE = CONFIG_DIR / "token"
PASSWORD_FILE = CONFIG_DIR / "desktop-password"
KODI_UNIT = os.environ.get("KODI_UNIT", "kodi.service")
AGENT_BROWSER = Path(os.environ.get("AGENT_BROWSER", "/home/linuxbrew/.linuxbrew/bin/agent-browser"))
RUTRACKER_LOGIN_URL = os.environ.get(
    "RUTRACKER_LOGIN_URL", "https://rutracker.org/forum/login.php"
)
RUTRACKER_BROWSER_SESSION = os.environ.get(
    "RUTRACKER_BROWSER_SESSION", "ha-rutracker-login"
)
KODI_JSONRPC_URL = os.environ.get("KODI_JSONRPC_URL", "http://127.0.0.1:8080/jsonrpc")
KODI_USERNAME = os.environ.get("KODI_USERNAME", "kodi")
KODI_PASSWORD = os.environ.get("KODI_PASSWORD", "")
KODI_USERDATA_DIR = Path(os.environ.get("KODI_USERDATA_DIR", str(Path.home() / ".kodi/userdata")))
KODI_LIBRARY_DIR = Path(os.environ.get("KODI_LIBRARY_DIR", str(Path.home() / "KodiLibrary")))
KODI_SERIES_DIR = KODI_LIBRARY_DIR / "Series"
KODI_MOVIES_DIR = KODI_LIBRARY_DIR / "Movies"
TRANSMISSION_RPC_URL = os.environ.get("TRANSMISSION_RPC_URL", "http://127.0.0.1:9091/transmission/rpc")
TRANSMISSION_RPC_USERNAME = os.environ.get("TRANSMISSION_RPC_USERNAME", "")
TRANSMISSION_RPC_PASSWORD = os.environ.get("TRANSMISSION_RPC_PASSWORD", "")
VIDEO_SUFFIXES = {".avi", ".m2ts", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg", ".ts", ".webm"}
MIN_VIDEO_SIZE = 50 * 1024 * 1024
EPISODE_RE = re.compile(
    r"(?:^|[ ._\-\[\(])(?:s(?P<season>\d{1,2})[ ._\-]*e(?P<episode>\d{1,3})|"
    r"(?P<season_alt>\d{1,2})x(?P<episode_alt>\d{1,3}))(?:[ ._\-\]\)]|$)",
    re.IGNORECASE,
)
SEASON_HINT_RE = re.compile(r"(?:^|[ ._\-/\\])(?:s(?:eason)?|сезон)[ ._\-]*(\d{1,2})(?:[ ._\-/\\]|$)", re.IGNORECASE)
SERIES_HINT_RE = re.compile(r"(?:season|series|tv[ ._\-]?show|сезон|сериал|серии|эпизод)", re.IGNORECASE)
TITLE_CUT_RE = re.compile(
    r"\b(?:s\d{1,2}(?:e\d{1,3})?|season|сезон|1080p|720p|2160p|4320p|"
    r"bluray|bdrip|brrip|web[ ._\-]?dl|webrip|hdtv|hdrip|dvdrip|remux|"
    r"x264|x265|h\.?264|h\.?265|hevc|avc|hdr|dv|rus|eng|multi|teamhd|lostfilm)\b",
    re.IGNORECASE,
)


def read_secret(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def session_env() -> dict[str, str]:
    env = os.environ.copy()
    runtime_dir = f"/run/user/{os.getuid()}"
    env.update(
        {
            "HOME": str(Path.home()),
            "USER": os.environ.get("USER", "ultra"),
            "LOGNAME": os.environ.get("LOGNAME", "ultra"),
            "XDG_RUNTIME_DIR": runtime_dir,
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime_dir}/bus",
            "DISPLAY": os.environ.get("DISPLAY", ":0"),
            "WAYLAND_DISPLAY": os.environ.get("WAYLAND_DISPLAY", "wayland-0"),
        }
    )
    xauthority = os.environ.get("XAUTHORITY")
    if not xauthority:
        auth_files = sorted(Path(runtime_dir).glob(".mutter-Xwaylandauth.*"))
        if auth_files:
            xauthority = str(auth_files[-1])
    if xauthority:
        env["XAUTHORITY"] = xauthority
    return env


def run(
    cmd: list[str],
    timeout: float = 10.0,
    check: bool = False,
    input_data: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        env=session_env(),
        text=True,
        capture_output=True,
        timeout=timeout,
        check=check,
        input=input_data,
    )


def dbus_call(args: list[str], timeout: float = 5.0) -> dict[str, Any]:
    try:
        proc = run(["gdbus", "call", "--session", *args], timeout=timeout)
    except FileNotFoundError:
        # gdbus is absent on headless hosts; report the probe as unavailable.
        return {"cmd": " ".join(args), "returncode": None, "stdout": None, "stderr": "gdbus unavailable"}
    return {
        "cmd": " ".join(args),
        "returncode": proc.returncode,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def wake_and_unlock_screen() -> dict[str, Any]:
    results = []
    results.append(
        dbus_call(
            [
                "--dest",
                "org.gnome.Mutter.DisplayConfig",
                "--object-path",
                "/org/gnome/Mutter/DisplayConfig",
                "--method",
                "org.freedesktop.DBus.Properties.Set",
                "org.gnome.Mutter.DisplayConfig",
                "PowerSaveMode",
                "<int32 0>",
            ]
        )
    )
    results.append(
        dbus_call(
            [
                "--dest",
                "org.gnome.ScreenSaver",
                "--object-path",
                "/org/gnome/ScreenSaver",
                "--method",
                "org.gnome.ScreenSaver.SetActive",
                "false",
            ]
        )
    )
    return {"screen": "unlocked", "results": results}


def lock_screen() -> dict[str, Any]:
    result = dbus_call(
        [
            "--dest",
            "org.gnome.ScreenSaver",
            "--object-path",
            "/org/gnome/ScreenSaver",
            "--method",
            "org.gnome.ScreenSaver.Lock",
        ]
    )
    return {"screen": "locked", "result": result}


def kodi_running() -> bool:
    return run(["systemctl", "is-active", "--quiet", KODI_UNIT], timeout=3).returncode == 0


def kodi_status() -> dict[str, Any]:
    """Report actual process power separately from the supervisor's result."""
    proc = run([
        "systemctl", "show", KODI_UNIT,
        "--property=LoadState,ActiveState,SubState,MainPID,Result,ExecMainStatus",
    ], timeout=2)
    if proc.returncode:
        raise RuntimeError("Kodi process status could not be read")
    properties = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
    if properties.get("LoadState") != "loaded":
        raise RuntimeError("Kodi process unit is not loaded")
    main_pid = properties.get("MainPID")
    if not isinstance(main_pid, str) or not re.fullmatch(r"[0-9]+", main_pid):
        raise RuntimeError("Kodi process identifier could not be read")
    active, sub = properties.get("ActiveState"), properties.get("SubState")
    process_present = int(main_pid) > 0
    if not process_present:
        process = run(["pgrep", "-u", str(os.getuid()), "-x", "kodi.bin"], timeout=2)
        if process.returncode not in {0, 1}:
            raise RuntimeError("Kodi independent process check failed")
        process_present = process.returncode == 0
    state = "unknown"
    if active == "active" and int(main_pid) > 0:
        state = "on"
    elif active in {"inactive", "failed"} and not process_present:
        state = "off"
    exit_status = properties.get("ExecMainStatus", "")
    return {
        "state": state, "active_state": active, "sub_state": sub,
        "process_present": process_present, "unit_result": properties.get("Result"),
        "exit_status": int(exit_status) if re.fullmatch(r"[0-9]+", exit_status) else None,
    }


def start_kodi() -> dict[str, Any]:
    if kodi_running():
        return {"kodi": "already_running"}

    # kodi.service is a system unit (DRM/ALSA access, see /usr/local/bin/kodi-session); the sudoers
    # drop-in /etc/sudoers.d/ha-kodi lets this user start/stop exactly that unit.
    proc = run(["sudo", "-n", "systemctl", "start", "--no-block", KODI_UNIT], timeout=10)
    if proc.returncode != 0:
        raise RuntimeError(f"systemctl start {KODI_UNIT} failed: {proc.stderr.strip()[-300:]}")
    return {"kodi": "starting", "unit": KODI_UNIT}


def kodi_jsonrpc(method: str, params: dict[str, Any] | None = None, timeout: float = 5.0) -> dict[str, Any]:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "id": "ha-host-actions", "method": method}
    if params is not None:
        payload["params"] = params
    request = urllib.request.Request(
        KODI_JSONRPC_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    credentials = f"{KODI_USERNAME}:{KODI_PASSWORD}".encode("utf-8")
    request.add_header(
        "Authorization",
        "Basic " + __import__("base64").b64encode(credentials).decode("ascii"),
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read(65536).decode("utf-8", "replace")
    try:
        decoded: Any = json.loads(body)
    except json.JSONDecodeError:
        decoded = body
    return {"ok": True, "status": response.status, "body": decoded}



# Kodi's JSON-RPC Input.SendText is a whole-field replacement, and the v21.2
# Input.ButtonEvent KB path does not populate printable Unicode. Use its native
# local EventServer Unicode path instead; keep every edit behind existing HTTP
# authentication, a real keyboard dialog, and an observed field change.
_KODI_TEXT_LOCK = threading.Lock()
_KODI_TEXT_CLIENT_ID = int.from_bytes(os.urandom(4), "big") or 1
_KODI_KEYBOARD_WINDOW = 10103
_KODI_KEYBOARD_LABEL = "Control.GetLabel(312).index(1)"
# A cycle may replace only the character produced by our immediately preceding
# confirmed operation. Keep a short, volatile witness, never stored field text.
_KODI_TEXT_CONTEXT: tuple[bytes, float] | None = None
_KODI_TEXT_CONTEXT_KEY = os.urandom(32)
_KODI_TEXT_CONTEXT_TTL = 3.0


def _kodi_text_fingerprint(text: str) -> bytes:
    return hmac.digest(_KODI_TEXT_CONTEXT_KEY, text.encode("utf-8", "surrogatepass"), hashlib.sha256)


def _kodi_text_rpc(method: str, params: dict[str, Any], deadline: float) -> Any:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Kodi text input deadline exceeded")
    response = kodi_jsonrpc(method, params, timeout=min(1.0, remaining))
    body = response.get("body")
    if not response.get("ok") or not isinstance(body, dict) or "error" in body or "result" not in body:
        raise RuntimeError("Kodi text input JSON-RPC request failed")
    return body["result"]


def _kodi_keyboard_window(deadline: float) -> bool:
    result = _kodi_text_rpc("GUI.GetProperties", {"properties": ["currentwindow"]}, deadline)
    return isinstance(result, dict) and result.get("currentwindow", {}).get("id") == _KODI_KEYBOARD_WINDOW


def _kodi_keyboard_text(deadline: float) -> str:
    if not _kodi_keyboard_window(deadline):
        raise RuntimeError("Kodi keyboard dialog is not active")
    result = _kodi_text_rpc("XBMC.GetInfoLabels", {"labels": [_KODI_KEYBOARD_LABEL]}, deadline)
    text = result.get(_KODI_KEYBOARD_LABEL) if isinstance(result, dict) else None
    if not isinstance(text, str):
        raise RuntimeError("Kodi keyboard field cannot be read")
    return text



def _kodi_wake_keyboard(deadline: float) -> None:
    """Wake through JSON-RPC before a character/action can be consumed as wake."""
    def active() -> bool:
        result = _kodi_text_rpc("XBMC.GetInfoBooleans",
                               {"booleans": ["System.ScreenSaverActive"]}, deadline)
        value = result.get("System.ScreenSaverActive") if isinstance(result, dict) else None
        if type(value) is not bool:
            raise RuntimeError("Kodi screensaver state cannot be read")
        return value

    if not active():
        return
    # InputOperations::SendAction wakes before dispatching the actual action.
    # NOOP preserves the field when already awake; never repeat the typed edit.
    _kodi_text_rpc("Input.ExecuteAction", {"action": "noop"}, deadline)
    wake_until = min(deadline, time.monotonic() + 0.6)
    while active():
        if time.monotonic() >= wake_until:
            raise TimeoutError("Kodi keyboard wake was not observed")
        time.sleep(0.03)


def _kodi_eventserver_listening(port: int) -> bool:
    # Linux /proc reports the socket actually bound now, rather than merely a
    # configured preference. Only a socket reachable through IPv4 loopback fits
    # this local-only transport. This never enables a listener or changes a bind.
    try:
        lines = Path("/proc/net/udp").read_text().splitlines()[1:]
    except OSError:
        return False
    for line in lines:
        fields = line.split()
        if len(fields) < 4:
            continue
        local = fields[1].split(":")
        if len(local) == 2 and local[0] in {"0100007F", "00000000"}:
            try:
                if int(local[1], 16) == port:
                    return True
            except ValueError:
                continue
    return False


def _kodi_unicode_packet(codepoint: int) -> bytes:
    # Kodi21.2 EventPacket.h + EventClient::OnPacketBUTTON:
    # PT_BUTTON=3, PTB_UNICODE|NO_REPEAT|QUEUE|DOWN=0x232, no named keymap.
    payload = struct.pack("!HHH2s", codepoint, 0x232, 0, b"\0\0")
    return struct.pack("!4sBBHIIHI10s", b"XBMC", 2, 0, 3, 1, 1,
                       len(payload), _KODI_TEXT_CLIENT_ID, bytes(10)) + payload


def _kodi_text_edit_observed(action: str, before: str, after: str, char: str) -> bool:
    # Compare a single edit at any cursor position. Do not assume the caret is at
    # the end and do not hold a stale mirror of the user's text between presses.
    if action == "add" and len(after) == len(before) + 1:
        return any(after[i] == char and after[:i] + after[i + 1:] == before
                   for i in range(len(after)))
    if action == "cycle" and len(after) == len(before) and after != before:
        return any(after[i] == char and before[:i] == after[:i] and before[i + 1:] == after[i + 1:]
                   for i in range(len(before)))
    if action == "backspace" and len(after) + 1 == len(before):
        return any(before[:i] + before[i + 1:] == after for i in range(len(before)))
    return False


def kodi_text_input(payload: dict[str, Any]) -> dict[str, Any]:
    """Edit only an observable Kodi keyboard; never start Kodi or change power.

    EventServer carries one BMP code point per 16-bit button. Reject unsupported
    non-BMP/control/format characters explicitly, rather than truncating them.
    Results contain no field text, entered character, or keyboard heading.
    """
    if not isinstance(payload, dict):
        raise InvalidInput("Kodi text input requires a JSON object")
    action = payload.get("action")
    if not isinstance(action, str) or action not in {"add", "cycle", "backspace", "commit"}:
        raise InvalidInput("Unsupported Kodi text input action")
    char = ""
    allowed_keys = {"action"}
    if action in {"add", "cycle"}:
        allowed_keys.add("char")
        char = payload.get("char")
        if (not isinstance(char, str) or len(char) != 1 or ord(char) > 0xFFFF
                or not char.isprintable() or unicodedata.category(char).startswith("C")):
            raise InvalidInput("Kodi text input requires one printable BMP Unicode character")
    if set(payload) != allowed_keys:
        raise InvalidInput("Unexpected Kodi text input fields")
    global _KODI_TEXT_CONTEXT
    deadline = time.monotonic() + 4.0
    if not _KODI_TEXT_LOCK.acquire(timeout=0.5):
        raise RuntimeError("Kodi text input is busy")
    try:
        previous = _KODI_TEXT_CONTEXT
        # Invalidate before any I/O. A timeout, failed send, foreign edit or focus
        # loss must never authorize a later backspace against pre-existing text.
        _KODI_TEXT_CONTEXT = None
        if not kodi_running():
            raise RuntimeError("Kodi is not running")
        before = _kodi_keyboard_text(deadline)
        if action == "cycle" and (
            not before or previous is None
            or time.monotonic() - previous[1] > _KODI_TEXT_CONTEXT_TTL
            or not hmac.compare_digest(previous[0], _kodi_text_fingerprint(before))
        ):
            raise RuntimeError("Kodi cycle has no current confirmed character")
        if action == "backspace" and not before:
            return {"kodi": "text_input", "action": action, "verified": True}
        _kodi_wake_keyboard(deadline)
        if _kodi_keyboard_text(deadline) != before:
            raise RuntimeError("Kodi keyboard field changed while waking")
        if action in {"add", "cycle"}:
            enabled = _kodi_text_rpc("Settings.GetSettingValue", {"setting": "services.esenabled"}, deadline)
            port_result = _kodi_text_rpc("Settings.GetSettingValue", {"setting": "services.esport"}, deadline)
            port = port_result.get("value") if isinstance(port_result, dict) else None
            if not isinstance(enabled, dict) or enabled.get("value") is not True:
                raise RuntimeError("Kodi EventServer is disabled")
            if type(port) is not int or not 0 < port < 65536 or not _kodi_eventserver_listening(port):
                raise RuntimeError("Kodi EventServer loopback socket is not available")
            # Settings/socket checks take time. Re-read the actual text as well
            # as focus immediately before sending; our lock cannot stop external
            # remotes or Kodi itself from editing the field.
            if _kodi_keyboard_text(deadline) != before:
                raise RuntimeError("Kodi keyboard field changed before input")
            if time.monotonic() >= deadline:
                raise TimeoutError("Kodi text input deadline exceeded")
            codes = ([8] if action == "cycle" else []) + [ord(char)]
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                udp.settimeout(0.2)
                for code in codes:
                    packet = _kodi_unicode_packet(code)
                    if udp.sendto(packet, ("127.0.0.1", port)) != len(packet):
                        raise RuntimeError("Kodi EventServer packet was not sent completely")
        else:
            _kodi_text_rpc("Input.ExecuteAction", {"action": "enter" if action == "commit" else "backspace"}, deadline)
        observe_until = min(deadline, time.monotonic() + 1.2)
        while time.monotonic() < observe_until:
            if action == "commit":
                if not _kodi_keyboard_window(deadline):
                    return {"kodi": "text_input", "action": action, "verified": True}
            else:
                after = _kodi_keyboard_text(deadline)
                if _kodi_text_edit_observed(action, before, after, char):
                    if action in {"add", "cycle"}:
                        _KODI_TEXT_CONTEXT = (_kodi_text_fingerprint(after), time.monotonic())
                    return {"kodi": "text_input", "action": action, "verified": True}
            time.sleep(0.03)
        # UDP delivery is not an acknowledgement. Never retry a text edit: a late
        # packet plus a retry would duplicate/delete input. Surface lack of proof.
        raise TimeoutError("Kodi text edit was sent but its field change was not observed")
    finally:
        _KODI_TEXT_LOCK.release()


# Private phone keyboard API. Its plaintext snapshot is returned only to the
# authenticated HA provider, never an HA REST command/entity or diagnostic log.
_KODI_PHONE: dict[str, Any] = {}

class KeyboardFailure(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _phone_context(kind: str, status: str | None = None) -> None:
    _KODI_PHONE.clear()
    _KODI_PHONE.update(kind=kind, session_id=uuid4().hex, revision=0, text=None,
                       status=status or ("sensitive" if kind == "password" else "idle"),
                       fresh_at=None)


def _phone_snapshot() -> dict[str, Any]:
    state = _KODI_PHONE
    ready = state.get("status") == "ready" and isinstance(state.get("text"), str)
    result = {
        "session_id": state.get("session_id"), "revision": state.get("revision", 0),
        "focused": ready or state.get("status") == "sensitive",
        "sensitive": state.get("status") == "sensitive", "selection": None,
        "capabilities": {"edit": ready, "commit": ready, "close": ready, "selection": False},
        "status": state.get("status", "idle"), "fresh_at": state.get("fresh_at"),
    }
    if ready:
        result["text"] = state["text"]
    return result


def _phone_valid_text(value: Any) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise KeyboardFailure("invalid_input")
    try:
        if len(value.encode("utf-16-le")) // 2 > 16384:
            raise KeyboardFailure("invalid_input")
    except UnicodeError as exc:
        raise KeyboardFailure("invalid_input") from exc
    return value


def _phone_observe(deadline: float) -> dict[str, Any]:
    if _KODI_PHONE.get("kind") != "keyboard":
        return _phone_snapshot()
    if not kodi_running():
        _phone_context("closed", "unavailable")
        return _phone_snapshot()
    if not _kodi_keyboard_window(deadline):
        _phone_context("closed")
        return _phone_snapshot()
    values = _kodi_text_rpc("XBMC.GetInfoLabels", {"labels": [_KODI_KEYBOARD_LABEL]}, deadline)
    text = _phone_valid_text(values.get(_KODI_KEYBOARD_LABEL) if isinstance(values, dict) else None)
    if text != _KODI_PHONE.get("text"):
        _KODI_PHONE["revision"] += 1
        _KODI_PHONE["text"] = text
    _KODI_PHONE["status"] = "ready"
    _KODI_PHONE["fresh_at"] = datetime.now().astimezone().isoformat()
    return _phone_snapshot()


def _phone_validate(payload: dict[str, Any]) -> str:
    if not isinstance(payload, dict):
        raise KeyboardFailure("invalid_input")
    action = payload.get("action")
    allowed = {"context": {"action", "kind"}, "snapshot": {"action"},
               "edit": {"action", "session_id", "expected_revision", "text"},
               "commit": {"action", "session_id", "expected_revision"},
               "close": {"action", "session_id", "expected_revision"}}
    if not isinstance(action, str) or action not in allowed or set(payload) != allowed[action]:
        raise KeyboardFailure("invalid_input")
    if action == "context" and (
        not isinstance(payload["kind"], str)
        or payload["kind"] not in {"keyboard", "password", "closed", "unknown"}
    ):
        raise KeyboardFailure("invalid_input")
    if action in {"edit", "commit", "close"}:
        if (not isinstance(payload["session_id"], str)
                or not re.fullmatch("[0-9a-f]{32}", payload["session_id"])
                or type(payload["expected_revision"]) is not int
                or payload["expected_revision"] < 0):
            raise KeyboardFailure("invalid_input")
    if action == "edit":
        _phone_valid_text(payload["text"])
    return action


def _phone_guard(payload: dict[str, Any], current: dict[str, Any]) -> None:
    if not current["capabilities"]["edit"]:
        raise KeyboardFailure("sensitive" if current["sensitive"] else "not_focused")
    if payload["session_id"] != current["session_id"]:
        raise KeyboardFailure("session_changed")
    if payload["expected_revision"] != current["revision"]:
        raise KeyboardFailure("stale_revision")


def _phone_mutate(action: str, payload: dict[str, Any], before: dict[str, Any], deadline: float) -> dict[str, Any]:
    global _KODI_TEXT_CONTEXT
    # Wake through a harmless action before commit/close can be consumed.
    # Re-read after wake and CAS processing, immediately before the write. Kodi
    # has no server CAS; our shared lock cannot stop another physical input.
    _kodi_wake_keyboard(deadline)
    if _kodi_keyboard_text(deadline) != before["text"]:
        _phone_observe(deadline)
        raise KeyboardFailure("conflict")
    _KODI_TEXT_CONTEXT = None
    if action == "edit":
        if payload["text"] == before["text"]:
            return {"snapshot": before, "verified": True}
        _kodi_text_rpc("Input.SendText", {"text": payload["text"], "done": False}, deadline)
    elif action == "commit":
        _kodi_text_rpc("Input.ExecuteAction", {"action": "enter"}, deadline)
    else:
        _kodi_text_rpc("Input.Back", {}, deadline)
    observe_until = min(deadline, time.monotonic() + 1.2)
    while time.monotonic() < observe_until:
        current = _phone_observe(deadline)
        if action != "edit":
            if current["status"] == "idle":
                return {"snapshot": current, "verified": True}
        elif current.get("text") == payload["text"]:
            return {"snapshot": current, "verified": True}
        elif current.get("text") not in {before["text"], payload["text"]}:
            raise KeyboardFailure("conflict")
        time.sleep(0.03)
    _phone_context("keyboard", "stale")
    raise KeyboardFailure("unconfirmed")


def kodi_keyboard(payload: dict[str, Any]) -> dict[str, Any]:
    """Observed non-sensitive phone field on the same lock as T9 operations."""
    global _KODI_TEXT_CONTEXT
    action = _phone_validate(payload)
    if not _KODI_TEXT_LOCK.acquire(timeout=0.5):
        raise KeyboardFailure("busy")
    try:
        deadline = time.monotonic() + 4.0
        if action == "context":
            # The HA provider sends only the actual Kodi Input.OnInputRequested
            # type, or OnInputFinished. Unknown/control types never permit text.
            _KODI_TEXT_CONTEXT = None
            _phone_context(payload["kind"])
        if not _KODI_PHONE:
            _phone_context("unknown")
        current = _phone_observe(deadline)
        if action in {"snapshot", "context"}:
            return {"snapshot": current}
        _phone_guard(payload, current)
        return _phone_mutate(action, payload, current, deadline)
    except KeyboardFailure:
        raise
    except Exception as exc:
        _phone_context("closed", "unavailable")
        raise KeyboardFailure("unavailable") from exc
    finally:
        _KODI_TEXT_LOCK.release()


def transmission_rpc(method: str, arguments: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
    payload = {"method": method, "arguments": arguments or {}}
    body = json.dumps(payload).encode("utf-8")
    session_id = ""
    for _ in range(2):
        request = urllib.request.Request(
            TRANSMISSION_RPC_URL,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        if session_id:
            request.add_header("X-Transmission-Session-Id", session_id)
        if TRANSMISSION_RPC_USERNAME or TRANSMISSION_RPC_PASSWORD:
            credentials = f"{TRANSMISSION_RPC_USERNAME}:{TRANSMISSION_RPC_PASSWORD}".encode("utf-8")
            request.add_header(
                "Authorization",
                "Basic " + __import__("base64").b64encode(credentials).decode("ascii"),
            )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                decoded = json.loads(response.read().decode("utf-8"))
            if decoded.get("result") != "success":
                raise RuntimeError(decoded.get("result") or decoded)
            return decoded
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                session_id = exc.headers.get("X-Transmission-Session-Id", "")
                if session_id:
                    continue
            raise
    raise RuntimeError("Transmission RPC did not return a session id")


def transmission_torrents() -> list[dict[str, Any]]:
    response = transmission_rpc(
        "torrent-get",
        {
            "fields": [
                "id",
                "name",
                "downloadDir",
                "files",
                "fileStats",
                "labels",
                "status",
                "percentDone",
                "error",
                "errorString",
            ]
        },
    )
    torrents = response.get("arguments", {}).get("torrents", [])
    return torrents if isinstance(torrents, list) else []


def kodi_jsonrpc_quit() -> dict[str, Any]:
    try:
        return kodi_jsonrpc("Application.Quit", timeout=2)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def _kodi_active_state() -> str:
    """Read the unit phase before cancelling an unfinished start."""
    proc = run(
        ["systemctl", "show", KODI_UNIT, "--property=ActiveState", "--value"],
        timeout=3,
    )
    state = proc.stdout.strip()
    if proc.returncode != 0 or not state:
        error_message = "Kodi unit state could not be read"
        raise RuntimeError(error_message)
    return state


def stop_kodi() -> dict[str, Any]:
    if not kodi_running():
        state = _kodi_active_state()
        if state == "activating":
            stop = run(["sudo", "-n", "systemctl", "stop", KODI_UNIT], timeout=20)
            return {
                "kodi": (
                    "stopped"
                    if _kodi_active_state() in {"inactive", "failed"}
                    else "stop_requested"
                ),
                "method": "systemctl_stop",
                "jsonrpc": None,
                "systemctl_returncode": stop.returncode,
            }
        if state not in {"active", "reloading"}:
            return {"kodi": "not_running"}

    rpc_result = kodi_jsonrpc_quit()
    # Kodi needs a few seconds to shut down on this board; killing the unit mid-shutdown also
    # kills its virtual X server and Kodi then dies with an X IO error (unit left "failed").
    deadline = time.monotonic() + 8
    while kodi_running() and time.monotonic() < deadline:
        time.sleep(0.5)
    if not kodi_running():
        return {"kodi": "stopped", "method": "jsonrpc", "jsonrpc": rpc_result}

    stop = run(["sudo", "-n", "systemctl", "stop", KODI_UNIT], timeout=20)
    return {
        "kodi": "stopped" if not kodi_running() else "stop_requested",
        "method": "systemctl_stop",
        "jsonrpc": rpc_result,
        "systemctl_returncode": stop.returncode,
    }


def projector_on() -> dict[str, Any]:
    return {"kodi": start_kodi()}


def projector_off() -> dict[str, Any]:
    return {"kodi": stop_kodi()}


def episode_match(text: str) -> re.Match[str] | None:
    return EPISODE_RE.search(text)


def season_episode_key(path: Path) -> tuple[int, int, str]:
    probe = " ".join([path.name, str(path)])
    match = episode_match(probe)
    if match:
        season = match.group("season") or match.group("season_alt") or "999"
        episode = match.group("episode") or match.group("episode_alt") or "999"
        return (int(season), int(episode), str(path).lower())

    season = season_number(path)
    return (season if season is not None else 999, 999, str(path).lower())


def season_number(path: Path) -> int | None:
    for part in reversed(path.parts):
        match = SEASON_HINT_RE.search(part)
        if match:
            return int(match.group(1))
        short = re.search(r"(?:^|[ ._\-])s(\d{1,2})(?:[ ._\-]|$)", part, re.IGNORECASE)
        if short:
            return int(short.group(1))
    return None


def video_candidates(root: Path) -> list[Path]:
    files = [root] if root.is_file() else list(root.rglob("*"))
    candidates: list[Path] = []
    for path in files:
        if not path.is_file():
            continue
        name = path.name.lower()
        if name.endswith(".part") or path.suffix.lower() not in VIDEO_SUFFIXES:
            continue
        try:
            if path.stat().st_size < MIN_VIDEO_SIZE:
                continue
        except OSError:
            continue
        candidates.append(path)
    return candidates


def choose_video_file_from_candidates(candidates: list[Path], media_type: str) -> Path:
    if not candidates:
        raise FileNotFoundError("no completed video files are available")
    if media_type == "series":
        return sorted(candidates, key=season_episode_key)[0]
    return sorted(candidates, key=lambda path: (path.stat().st_size, str(path).lower()), reverse=True)[0]


def choose_video_file(root: Path, media_type: str) -> Path:
    candidates = video_candidates(root)
    if not candidates:
        raise FileNotFoundError(f"no completed video files under {root}")
    return choose_video_file_from_candidates(candidates, media_type)


def normalized_path(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path.absolute())


def path_contains(parent: Path, child: Path) -> bool:
    parent_s = normalized_path(parent).rstrip("/") + "/"
    child_s = normalized_path(child)
    return child_s == parent_s.rstrip("/") or child_s.startswith(parent_s)


def torrent_root_path(torrent: dict[str, Any]) -> Path:
    download_dir = Path(str(torrent.get("downloadDir") or ""))
    name = str(torrent.get("name") or "").strip()
    if name:
        return download_dir / name

    files = torrent.get("files") or []
    if files and isinstance(files[0], dict):
        first = str(files[0].get("name") or "").strip()
        if first:
            return download_dir / first.split("/", 1)[0]
    return download_dir


def torrent_matches_payload(torrent: dict[str, Any], payload: dict[str, Any], root: Path | None = None) -> bool:
    requested_id = str(payload.get("id") or "").strip()
    if requested_id and str(torrent.get("id") or "") == requested_id:
        return True

    requested_name = str(payload.get("name") or "").strip()
    torrent_name = str(torrent.get("name") or "").strip()
    if requested_name and torrent_name and requested_name == torrent_name:
        return True

    if root is not None:
        candidate_root = torrent_root_path(torrent)
        if path_contains(candidate_root, root) or path_contains(root, candidate_root):
            return True

    return False


def completed_video_files_for_torrent(torrent: dict[str, Any]) -> list[Path]:
    download_dir = Path(str(torrent.get("downloadDir") or ""))
    files = torrent.get("files") or []
    stats = torrent.get("fileStats") or []
    candidates: list[Path] = []

    if not isinstance(files, list):
        return candidates

    for index, file_info in enumerate(files):
        if not isinstance(file_info, dict):
            continue
        relative_name = str(file_info.get("name") or "").strip()
        if not relative_name:
            continue
        suffix = Path(relative_name).suffix.lower()
        if suffix not in VIDEO_SUFFIXES or relative_name.lower().endswith(".part"):
            continue

        length = int(file_info.get("length") or 0)
        if length < MIN_VIDEO_SIZE:
            continue

        file_stat = stats[index] if isinstance(stats, list) and index < len(stats) and isinstance(stats[index], dict) else {}
        if file_stat.get("wanted") is False:
            continue

        completed = int(file_stat.get("bytesCompleted") or file_info.get("bytesCompleted") or 0)
        if completed < length:
            continue

        path = download_dir / relative_name
        if path.exists() and path.is_file():
            candidates.append(path)

    return candidates


def completed_video_files_for_payload(payload: dict[str, Any], root: Path) -> tuple[list[Path], dict[str, Any] | None, list[dict[str, Any]]]:
    torrents = transmission_torrents()
    for torrent in torrents:
        if torrent_matches_payload(torrent, payload, root):
            completed = [path for path in completed_video_files_for_torrent(torrent) if path_contains(root, path) or path_contains(torrent_root_path(torrent), path)]
            return completed, torrent, torrents
    return [], None, torrents


def detect_media_type(
    root: Path,
    candidates: list[Path],
    payload: dict[str, Any] | None = None,
    torrent: dict[str, Any] | None = None,
) -> str:
    payload = payload or {}
    requested = str(payload.get("media_type") or payload.get("type") or "auto").strip().lower()
    if requested in {"series", "movies"}:
        return requested

    labels = []
    if torrent and isinstance(torrent.get("labels"), list):
        labels = [str(label) for label in torrent.get("labels") or []]

    texts = [
        str(payload.get("name") or ""),
        str(payload.get("title") or ""),
        str(root),
        str(torrent.get("name") or "") if torrent else "",
        " ".join(labels),
    ]
    texts.extend(str(path.relative_to(root)) if path_contains(root, path) else str(path) for path in candidates)
    probe = "\n".join(text for text in texts if text)

    if episode_match(probe) or SERIES_HINT_RE.search(probe):
        return "series"

    if len(candidates) >= 3 and any(season_number(path) is not None for path in candidates):
        return "series"
    if len(candidates) >= 6:
        return "series"

    return "movies"


def trailing_slash(path: Path) -> str:
    return str(path) if str(path).endswith("/") else f"{path}/"


def sanitize_path_part(value: str, fallback: str) -> str:
    text = re.sub(r"[._]+", " ", value).strip()
    text = re.sub(r"[/:\\\0]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    return (text or fallback)[:120].strip(" .") or fallback


def clean_media_title(value: str, fallback: str) -> str:
    text = Path(value).stem if "/" in value else value
    text = re.sub(r"[._]+", " ", text)
    cut = TITLE_CUT_RE.search(text)
    if cut and cut.start() >= 3:
        text = text[: cut.start()]
    text = re.sub(r"\[[^\]]*\]|\([^\)]*\)", " ", text)
    return sanitize_path_part(text, fallback)


def library_destination(src: Path, torrent: dict[str, Any], media_type: str) -> Path:
    torrent_name = str(torrent.get("name") or src.parent.name)
    if media_type == "series":
        show_title = clean_media_title(torrent_name, src.parent.name)
        season = season_number(src) or 1
        return KODI_SERIES_DIR / show_title / f"Season {season:02d}" / src.name

    movie_title = clean_media_title(torrent_name, src.stem)
    return KODI_MOVIES_DIR / movie_title / src.name


def ensure_symlink(src: Path, dest: Path) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink():
        try:
            if dest.resolve() == src.resolve():
                return "exists"
        except OSError:
            pass
        dest.unlink()
    elif dest.exists():
        if dest.is_file() and dest.stat().st_size == src.stat().st_size:
            return "exists_file"
        raise FileExistsError(f"destination already exists and is not this video: {dest}")

    os.symlink(src, dest)
    return "created"


def latest_kodi_video_db() -> Path | None:
    database_dir = KODI_USERDATA_DIR / "Database"
    databases = sorted(
        database_dir.glob("MyVideos*.db"),
        key=lambda path: int(re.search(r"(\d+)", path.stem).group(1)) if re.search(r"(\d+)", path.stem) else 0,
    )
    return databases[-1] if databases else None


def ensure_kodi_sources_xml() -> dict[str, Any]:
    KODI_SERIES_DIR.mkdir(parents=True, exist_ok=True)
    KODI_MOVIES_DIR.mkdir(parents=True, exist_ok=True)
    sources_path = KODI_USERDATA_DIR / "sources.xml"
    changed = False

    if sources_path.exists():
        tree = ET.parse(sources_path)
        root = tree.getroot()
    else:
        root = ET.Element("mediasources")
        tree = ET.ElementTree(root)
        changed = True

    video = root.find("video")
    if video is None:
        video = ET.SubElement(root, "video")
        changed = True

    for name, path in (("HA Series", KODI_SERIES_DIR), ("HA Movies", KODI_MOVIES_DIR)):
        source = None
        for candidate in video.findall("source"):
            if (candidate.findtext("name") or "") == name:
                source = candidate
                break
        if source is None:
            source = ET.SubElement(video, "source")
            ET.SubElement(source, "name").text = name
            ET.SubElement(source, "path", {"pathversion": "1"}).text = trailing_slash(path)
            ET.SubElement(source, "allowsharing").text = "true"
            changed = True
            continue

        path_node = source.find("path")
        wanted_path = trailing_slash(path)
        if path_node is None:
            path_node = ET.SubElement(source, "path", {"pathversion": "1"})
            changed = True
        if path_node.text != wanted_path:
            path_node.text = wanted_path
            changed = True

    if changed:
        sources_path.parent.mkdir(parents=True, exist_ok=True)
        if sources_path.exists():
            backup = sources_path.with_suffix(".xml.ha-host-actions.bak")
            if not backup.exists():
                shutil.copy2(sources_path, backup)
        ET.indent(tree, space="  ")
        tree.write(sources_path, encoding="utf-8", xml_declaration=True)

    return {"path": str(sources_path), "changed": changed}


def ensure_kodi_video_db_sources() -> dict[str, Any]:
    db_path = latest_kodi_video_db()
    if db_path is None:
        return {"changed": False, "error": "Kodi video database was not found"}

    backup = db_path.with_suffix(db_path.suffix + ".ha-host-actions.bak")
    if not backup.exists():
        shutil.copy2(db_path, backup)

    changed = False
    rows: list[dict[str, Any]] = []
    conn = sqlite3.connect(db_path, timeout=5)
    try:
      with conn:
        conn.execute("PRAGMA busy_timeout=5000")
        for path, content, scraper, use_folder_names in (
            (KODI_SERIES_DIR, "tvshows", "metadata.tvshows.themoviedb.org.python", 0),
            (KODI_MOVIES_DIR, "movies", "metadata.themoviedb.org.python", 1),
        ):
            path_text = trailing_slash(path)
            row = conn.execute(
                "select idPath, strContent, strScraper, scanRecursive, useFolderNames, noUpdate, exclude from path where strPath = ?",
                (path_text,),
            ).fetchone()
            if row:
                desired = (content, scraper, 2147483647, use_folder_names, 0, 0)
                current = (row[1], row[2], row[3], row[4], row[5], row[6])
                updated = current != desired
                if updated:
                    conn.execute(
                        """
                        update path
                           set strContent = ?, strScraper = ?, scanRecursive = ?,
                               useFolderNames = ?, noUpdate = ?, exclude = ?
                         where strPath = ?
                        """,
                        (*desired, path_text),
                    )
                    changed = True
                rows.append({"path": path_text, "idPath": row[0], "updated": updated})
            else:
                conn.execute(
                    """
                    insert into path
                      (strPath, strContent, strScraper, scanRecursive, useFolderNames, noUpdate, exclude, dateAdded)
                    values (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (path_text, content, scraper, 2147483647, use_folder_names, 0, 0, datetime.now().isoformat(timespec="seconds")),
                )
                changed = True
                rows.append({"path": path_text, "idPath": conn.execute("select last_insert_rowid()").fetchone()[0], "updated": False})
        conn.commit()
    finally:
        conn.close()

    return {"path": str(db_path), "changed": changed, "rows": rows}


def ensure_kodi_library_setup() -> dict[str, Any]:
    result: dict[str, Any] = {}
    result["sources_xml"] = ensure_kodi_sources_xml()
    try:
        result["video_db"] = ensure_kodi_video_db_sources()
    except Exception as exc:  # noqa: BLE001 - report DB lock instead of hiding useful symlink sync.
        result["video_db"] = {"changed": False, "error": repr(exc)}
    return result


def sync_completed_files_to_kodi(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload or {}
    setup = ensure_kodi_library_setup()
    torrents = transmission_torrents()
    linked: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    touched_roots: set[Path] = set()

    for torrent in torrents:
        candidates = completed_video_files_for_torrent(torrent)
        if not candidates:
            continue
        root = torrent_root_path(torrent)
        media_type = detect_media_type(root, candidates, {"name": torrent.get("name")}, torrent)
        for src in candidates:
            if path_contains(KODI_LIBRARY_DIR, src):
                continue
            try:
                dest = library_destination(src, torrent, media_type)
                status = ensure_symlink(src, dest)
                if status == "created":
                    touched_roots.add(KODI_SERIES_DIR if media_type == "series" else KODI_MOVIES_DIR)
                linked.append(
                    {
                        "source": str(src),
                        "library_path": str(dest),
                        "media_type": media_type,
                        "status": status,
                    }
                )
            except Exception as exc:  # noqa: BLE001 - continue syncing other completed files.
                skipped.append({"source": str(src), "error": repr(exc)})

    scan_result: list[dict[str, Any]] = []
    should_scan = bool(payload.get("scan", True))
    if should_scan and payload.get("start_kodi"):
        start_kodi()
    if should_scan and kodi_running() and (touched_roots or setup.get("sources_xml", {}).get("changed") or setup.get("video_db", {}).get("changed")):
        try:
            wait_for_kodi_jsonrpc(timeout=20)
            for root in sorted(touched_roots or {KODI_SERIES_DIR, KODI_MOVIES_DIR}, key=str):
                scan_result.append({"directory": str(root), "result": kodi_jsonrpc("VideoLibrary.Scan", {"directory": trailing_slash(root)}, timeout=3)})
        except Exception as exc:  # noqa: BLE001 - return scan diagnostics to HA.
            scan_result.append({"error": repr(exc)})

    return {
        "library_dir": str(KODI_LIBRARY_DIR),
        "setup": setup,
        "linked_count": len([item for item in linked if item["status"] == "created"]),
        "known_count": len(linked),
        "linked": linked[:50],
        "skipped": skipped[:20],
        "scan": scan_result,
    }


def wait_for_kodi_jsonrpc(timeout: float = 25.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        try:
            return kodi_jsonrpc("Application.GetProperties", {"properties": ["name", "version"]}, timeout=2)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = str(exc)
            time.sleep(1)
    raise RuntimeError(f"Kodi JSON-RPC is not ready: {last_error}")


def kodi_play_path(payload: dict[str, Any]) -> dict[str, Any]:
    raw_path = str(payload.get("path") or "").strip()
    if not raw_path:
        raise ValueError("path is required")

    root = Path(raw_path).expanduser()
    if not root.exists():
        raise FileNotFoundError(f"path does not exist: {root}")

    rpc_error = ""
    matched_torrent: dict[str, Any] | None = None
    try:
        completed_candidates, matched_torrent, _ = completed_video_files_for_payload(payload, root)
    except Exception as exc:  # noqa: BLE001 - allow manual local playback without Transmission RPC.
        completed_candidates = []
        rpc_error = repr(exc)

    if matched_torrent is not None:
        candidates = completed_candidates
        if not candidates:
            raise FileNotFoundError(f"no fully downloaded video files are available under {root}")
    else:
        candidates = video_candidates(root)

    media_type = detect_media_type(root, candidates, payload, matched_torrent)
    selected = choose_video_file_from_candidates(candidates, media_type)
    sync_result = sync_completed_files_to_kodi({"scan": False})
    start_result = start_kodi()
    ready = wait_for_kodi_jsonrpc()
    scan_dir = str(selected.parent if selected.is_file() else selected)
    scan_result = kodi_jsonrpc("VideoLibrary.Scan", {"directory": scan_dir}, timeout=3)
    open_result = kodi_jsonrpc("Player.Open", {"item": {"file": str(selected)}}, timeout=8)
    time.sleep(2)
    players = kodi_jsonrpc("Player.GetActivePlayers", timeout=3)
    active_players = []
    body = players.get("body")
    if isinstance(body, dict):
        active_players = body.get("result") or []
    if not active_players:
        raise RuntimeError(f"Kodi did not start playback for {selected}: {open_result}")
    return {
        "kodi": "playing",
        "requested_path": str(root),
        "selected_file": str(selected),
        "media_type": media_type,
        "transmission_rpc_error": rpc_error,
        "library_sync": {
            "linked_count": sync_result.get("linked_count"),
            "known_count": sync_result.get("known_count"),
            "skipped": sync_result.get("skipped", [])[:3],
        },
        "start": start_result,
        "ready": ready,
        "scan": scan_result,
        "open": open_result,
        "players": players,
    }


def agent_browser(args: list[str], timeout: float = 30.0, input_data: str | None = None) -> subprocess.CompletedProcess[str]:
    if not AGENT_BROWSER.exists():
        return subprocess.CompletedProcess(
            [str(AGENT_BROWSER), *args],
            127,
            "",
            f"{AGENT_BROWSER} is not installed",
        )
    return run(
        [str(AGENT_BROWSER), "--session", RUTRACKER_BROWSER_SESSION, *args],
        timeout=timeout,
        input_data=input_data,
    )


def browser_cookie_header(stdout: str) -> str:
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        return ""

    cookies = payload
    if isinstance(payload, dict):
        cookies = payload.get("data", {}).get("cookies", [])
    if not isinstance(cookies, list):
        return ""

    parts: list[str] = []
    seen: set[str] = set()
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        domain = str(cookie.get("domain") or "")
        if "rutracker.org" not in domain:
            continue
        name = str(cookie.get("name") or "").strip()
        value = str(cookie.get("value") or "")
        if not name or name in seen:
            continue
        seen.add(name)
        parts.append(f"{name}={value}")
    return "; ".join(parts)


def rutracker_browser_login(payload: dict[str, Any]) -> dict[str, Any]:
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    if not username or not password:
        return {"ok": False, "error": "username_and_password_required"}

    opened = agent_browser(["open", RUTRACKER_LOGIN_URL], timeout=45)
    if opened.returncode != 0:
        return {
            "ok": False,
            "error": "agent_browser_open_failed",
            "stderr": opened.stderr.strip()[-500:],
        }

    script = f"""
(() => {{
  const username = {json.dumps(username)};
  const password = {json.dumps(password)};
  const pick = (selectors) => selectors.map((selector) => document.querySelector(selector)).find(Boolean);
  const setValue = (element, value) => {{
    element.focus();
    const descriptor = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
    if (descriptor && descriptor.set) {{
      descriptor.set.call(element, value);
    }} else {{
      element.value = value;
    }}
    element.dispatchEvent(new Event("input", {{ bubbles: true }}));
    element.dispatchEvent(new Event("change", {{ bubbles: true }}));
  }};

  const user = pick([
    'input[name="login_username"]',
    'input[name="username"]',
    'input[name="user"]',
    'input[type="email"]',
    'input[type="text"]'
  ]);
  const pass = pick([
    'input[name="login_password"]',
    'input[name="password"]',
    'input[type="password"]'
  ]);
  if (!user || !pass) {{
    return {{
      ok: false,
      reason: "login_fields_not_found",
      url: location.href,
      title: document.title,
      text: (document.body && document.body.innerText || "").slice(0, 300)
    }};
  }}

  setValue(user, username);
  setValue(pass, password);
  const form = pass.form || user.form || document.querySelector("form");
  const submit = form && form.querySelector('input[type="submit"], button[type="submit"], input[name="login"], button[name="login"]');
  if (submit) {{
    submit.click();
  }} else if (form && typeof form.submit === "function") {{
    form.submit();
  }} else {{
    pass.dispatchEvent(new KeyboardEvent("keydown", {{ key: "Enter", code: "Enter", bubbles: true }}));
  }}
  return {{ ok: true, url: location.href, title: document.title }};
}})()
"""
    submitted = agent_browser(["--json", "eval", "--stdin"], timeout=15, input_data=script)
    if submitted.returncode != 0:
        return {
            "ok": False,
            "error": "agent_browser_submit_failed",
            "stderr": submitted.stderr.strip()[-500:],
        }

    agent_browser(["wait", "6000"], timeout=10)
    cookies = agent_browser(["--json", "cookies", "get"], timeout=15)
    cookie_header = browser_cookie_header(cookies.stdout)
    current_url = agent_browser(["get", "url"], timeout=10)
    title = agent_browser(["get", "title"], timeout=10)

    if not cookie_header:
        return {
            "ok": False,
            "error": "no_rutracker_cookies_returned",
            "url": current_url.stdout.strip(),
            "title": title.stdout.strip(),
        }

    return {
        "ok": True,
        "method": "agent-browser",
        "cookie_header": cookie_header,
        "cookies_count": cookie_header.count("="),
        "url": current_url.stdout.strip(),
        "title": title.stdout.strip(),
        "message": "agent-browser login produced RuTracker.org cookies",
    }


def health() -> dict[str, Any]:
    active = dbus_call(
        [
            "--dest",
            "org.gnome.ScreenSaver",
            "--object-path",
            "/org/gnome/ScreenSaver",
            "--method",
            "org.gnome.ScreenSaver.GetActive",
        ],
        # HA's health probe gives up after 3 s; a stuck gnome-shell must not stall it.
        timeout=1.5,
    )
    return {
        "ok": True,
        "kodi_running": kodi_running(),
        "screen_active_raw": active.get("stdout"),
        "password_file_present": PASSWORD_FILE.exists(),
    }


# Network devices (router-cli). HA's network-devices card reads the inventory and
# pins/unpins DHCP leases through these endpoints. Every argument is validated and
# passed as an argv list — never through a shell. `dry_run: true` in a body makes
# pin/unpin pass --dry-run so the flow can be tested without touching the router.
ROUTER_BIN = os.environ.get("ROUTER_BIN") or shutil.which("router") or str(Path.home() / ".local/bin/router")
MAC_RE = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$")
SINCE_RE = re.compile(r"^\d{1,4}[smhd]$")
MDI_RE = re.compile(r"^mdi:[a-z0-9-]{1,64}$")
INVENTORY_FILTERS = {"recent", "active", "all", "reserved", "new"}
SCAN_WAIT = 20.0
_scan_lock = threading.Lock()
_scan_state: dict[str, Any] = {"running": None, "started_at": None, "last": None}

# Managed DHCP source. The LAN's serving DHCP is dnsmasq (docker, host network); the
# router's own DHCP server is disabled by design and is written only in the rare
# fallback case where dnsmasq is dead AND the router verifiably serves DHCP.
DNSMASQ_CONF = Path(os.environ.get("DNSMASQ_CONF") or Path.home() / ".local/share/home-lan/dhcp/dnsmasq-dhcp.conf")
DNSMASQ_CONTAINER = os.environ.get("DNSMASQ_CONTAINER", "home-lan-dhcp")
DNSMASQ_DC = Path(os.environ.get("DNSMASQ_DC") or Path.home() / ".local/share/home-lan/dc")
IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def _dhcp_host_mac(line: str) -> str | None:
    """MAC of a `dhcp-host=` line (inline `# kind` comments are ignored), else None."""
    body = line.split("#", 1)[0].strip()
    if not body.startswith("dhcp-host="):
        return None
    mac = body[len("dhcp-host="):].split(",")[0].strip().lower()
    return mac if MAC_RE.match(mac) else None


def _dnsmasq_container_running() -> bool:
    try:
        proc = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", DNSMASQ_CONTAINER],
            text=True, capture_output=True, timeout=10, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def _dnsmasq_pins() -> dict[str, str]:
    """Current pins as {mac: ip}, parsed from the dnsmasq config (no docker calls)."""
    try:
        text = DNSMASQ_CONF.read_text()
    except OSError as exc:
        raise RuntimeError(f"dnsmasq_conf_unreadable: {exc}") from exc
    pins: dict[str, str] = {}
    for line in text.splitlines():
        mac = _dhcp_host_mac(line)
        if not mac:
            continue
        fields = line.split("#", 1)[0].strip()[len("dhcp-host="):].split(",")
        ip = next((f.strip() for f in fields[1:] if IPV4_RE.match(f.strip())), None)
        if ip:
            pins[mac] = ip
    return pins


def _router_dhcp_serving() -> bool:
    """True only if the router CLI verifiably reports its DHCP server enabled."""
    try:
        proc = router_cmd(["dhcp", "show", "--json"], timeout=45)
    except Exception:  # noqa: BLE001 - any failure here means "not a fallback source".
        return False
    if proc.returncode != 0:
        return False
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return False
    return isinstance(data, dict) and data.get("enabled") is True


def _pin_target() -> str:
    """Which DHCP source pin/unpin writes to; hard-fails when none is manageable."""
    if DNSMASQ_CONF.is_file() and _dnsmasq_container_running():
        return "dnsmasq"
    if _router_dhcp_serving():
        return "router"
    raise RuntimeError("no_managed_dhcp_source: dnsmasq not manageable and router DHCP is off/unreachable")


def _dnsmasq_validate() -> None:
    try:
        proc = subprocess.run(
            ["docker", "exec", DNSMASQ_CONTAINER, "dnsmasq", "--test", "--conf-file=/etc/dnsmasq-dhcp.conf"],
            text=True, capture_output=True, timeout=30, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"dnsmasq_config_invalid: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"dnsmasq_config_invalid: {(proc.stderr or proc.stdout).strip()[-300:]}")


def _dnsmasq_restart() -> None:
    try:
        proc = subprocess.run(
            [str(DNSMASQ_DC), "--profile", "dhcp", "restart", "dhcp"],
            text=True, capture_output=True, timeout=120, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"dnsmasq_restart_failed: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"dnsmasq_restart_failed: {(proc.stderr or proc.stdout).strip()[-300:]}")
    for _ in range(10):
        if _dnsmasq_container_running():
            return
        time.sleep(1.0)
    raise RuntimeError("dnsmasq_not_running_after_restart")


def _dnsmasq_apply(new_text: str, dry_run: bool, action: str) -> dict[str, Any]:
    if dry_run:
        return {"dry_run": True, "changed": True}
    # The conf is bind-mounted read-only into the container, so it MUST be rewritten
    # in place: an inode-replacing edit (temp+rename) stays invisible inside the
    # container. copy2 backups also truncate in place, which is what a restore needs.
    backup = DNSMASQ_CONF.with_name(f"{DNSMASQ_CONF.name}.bak-bridge-{datetime.now():%Y%m%dT%H%M%S}")
    shutil.copy2(DNSMASQ_CONF, backup)
    DNSMASQ_CONF.write_text(new_text)
    try:
        _dnsmasq_validate()
        _dnsmasq_restart()
    except Exception:
        shutil.copy2(backup, DNSMASQ_CONF)  # in-place restore
        try:
            _dnsmasq_restart()
        except Exception as exc:  # noqa: BLE001 - the original error matters more.
            print(f"dnsmasq {action}: restart after restore failed: {exc!r}", flush=True)
        raise
    return {"source": "dnsmasq", "backup": backup.name}


def _dnsmasq_reserve(mac: str, ip: str, name: str, dry_run: bool) -> dict[str, Any]:
    pins = _dnsmasq_pins()
    if pins.get(mac) == ip:
        return {"source": "dnsmasq", "unchanged": True, "reserved_ip": ip}
    other = next((m for m, p in pins.items() if p == ip), None)
    if other:
        raise RuntimeError(f"ip_taken:{other}")
    # dnsmasq requires a syntactically valid hostname (no spaces/unicode) in the
    # third field; the free-form card name is slugified and dropped if it empties out.
    host = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:40] if name else ""
    line = f"dhcp-host={mac},{ip}" + (f",{host}" if host else "")
    try:
        text = DNSMASQ_CONF.read_text()
    except OSError as exc:
        raise RuntimeError(f"dnsmasq_conf_unreadable: {exc}") from exc
    lines = text.splitlines()
    replaced = False
    for idx, existing in enumerate(lines):
        if _dhcp_host_mac(existing) == mac:
            # Repin: replace the line in place, keeping its position and neighbours.
            lines[idx] = line
            replaced = True
            break
    if replaced:
        new_text = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    else:
        base = text if text.endswith("\n") else text + "\n"
        new_text = base + line + "\n"
    return {"source": "dnsmasq", "changed": True, "line": line, **_dnsmasq_apply(new_text, dry_run, "pin")}


def _dnsmasq_unreserve(mac: str, dry_run: bool) -> dict[str, Any]:
    if mac not in _dnsmasq_pins():
        raise InvalidInput("not_reserved")
    try:
        text = DNSMASQ_CONF.read_text()
    except OSError as exc:
        raise RuntimeError(f"dnsmasq_conf_unreadable: {exc}") from exc
    # Drop only the dhcp-host line; any comment above it may stay.
    lines = [ln for ln in text.splitlines() if _dhcp_host_mac(ln) != mac]
    new_text = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    return {"source": "dnsmasq", "changed": True, **_dnsmasq_apply(new_text, dry_run, "unpin")}


def _self_lan_ip() -> str:
    """This host's LAN address (UDP connect only does a route lookup, no traffic)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.168.0.1", 53))
        return s.getsockname()[0]


class InvalidInput(ValueError):
    """Bad request data (reported to HA as HTTP 400)."""


def router_cmd(args: list[str], timeout: float = 25.0) -> subprocess.CompletedProcess[str]:
    if not Path(ROUTER_BIN).exists():
        raise RuntimeError(f"router CLI not found at {ROUTER_BIN}")
    return subprocess.run(
        [ROUTER_BIN, *args], text=True, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL
    )


def router_result(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    if proc.returncode != 0:
        raise RuntimeError(f"router failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()[-500:]}")
    out = proc.stdout.strip()
    try:
        parsed: Any = json.loads(out) if out else None
    except json.JSONDecodeError:
        parsed = None
    result: dict[str, Any] = {"returncode": proc.returncode, "stderr": proc.stderr.strip()[-800:]}
    if isinstance(parsed, (dict, list)):
        result["result"] = parsed
    else:
        result["stdout"] = out[-2000:]
    return result


def first_value(value: Any) -> Any:
    # GET query params arrive as lists (parse_qs); JSON bodies as scalars.
    return value[0] if isinstance(value, list) and value else value


def valid_mac(value: Any) -> str:
    mac = str(first_value(value) or "").strip().lower().replace("-", ":")
    if not MAC_RE.match(mac):
        raise InvalidInput("invalid_mac")
    return mac


def valid_ip(value: Any) -> str:
    try:
        ip = ipaddress.ip_address(str(first_value(value) or "").strip())
    except ValueError as exc:
        raise InvalidInput("invalid_ip") from exc
    if ip.version != 4 or not ip.is_private or ip.is_loopback or ip.is_multicast or ip.is_unspecified:
        raise InvalidInput("invalid_ip")
    return str(ip)


def valid_name(value: Any) -> str:
    name = re.sub(r"[\x00-\x1f\x7f]", "", str(first_value(value) or "")).strip()[:64]
    if name.startswith("-"):
        raise InvalidInput("invalid_name")
    return name


def is_dry_run(payload: dict[str, Any]) -> bool:
    return str(first_value(payload.get("dry_run", False))).lower() in {"1", "true", "yes", "on"}


def network_inventory(payload: dict[str, Any]) -> dict[str, Any]:
    flt = str(first_value(payload.get("filter")) or "all")
    if flt not in INVENTORY_FILTERS:
        raise InvalidInput("invalid_filter")
    args = ["inventory", "list", "--json", "--filter", flt]
    since = str(first_value(payload.get("since")) or "")
    if since:
        if not SINCE_RE.match(since):
            raise InvalidInput("invalid_since")
        args += ["--since", since]
    no_favicons = str(first_value(payload.get("favicons", "1"))).lower() in {"0", "false", "no"}
    if no_favicons:
        # Fast path: the CLI never even reads the favicon blobs (the full answer is ~100 KB).
        args.append("--no-favicons")
    proc = router_cmd(args, timeout=20)
    if proc.returncode != 0:
        raise RuntimeError(f"router inventory failed ({proc.returncode}): {proc.stderr.strip()[-500:]}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("router inventory returned invalid JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("devices"), list):
        raise RuntimeError("router inventory returned unexpected JSON")
    if no_favicons:
        for device in data["devices"]:
            for service in device.get("services") or []:
                service["favicon_data_url"] = None
    # dnsmasq is the serving DHCP: its pins are authoritative over the inventory DB's
    # stale reserved_ip rows. Overlay silently — a missing conf must not break the view.
    try:
        pins = _dnsmasq_pins()
    except RuntimeError:
        pins = {}
    for device in data["devices"]:
        mac = str(device.get("mac") or "").lower()
        if mac in pins:
            device["reserved_ip"] = pins[mac]
            device["reserved_source"] = "dnsmasq"
        elif device.get("reserved_ip"):
            device["reserved_source"] = "router"
    data["scan"] = {"running": _scan_state["running"], "started_at": _scan_state["started_at"], "last": _scan_state["last"]}
    return data


# History / stats (router-cli `inventory history|stats`, local DB only — never the router).
# Responses are capped: at most HISTORY_MAX_BUCKETS buckets (the bucket grows to fit the
# requested days) and at most STATS_MAX_HOURS entries in per_hour (averaged down to fit).
BUCKET_RE = re.compile(r"^\d{1,3}[mhd]$")
HISTORY_MAX_BUCKETS = 400
STATS_MAX_HOURS = 336
_BUCKET_STEPS = [(300, "5m"), (900, "15m"), (1800, "30m"), (3600, "1h"), (10800, "3h"), (21600, "6h"), (43200, "12h"), (86400, "1d")]


def valid_days(value: Any, default: float = 7.0) -> float:
    raw = first_value(value)
    if raw in (None, ""):
        return default
    try:
        days = float(str(raw))
    except ValueError as exc:
        raise InvalidInput("invalid_days") from exc
    if not 0 < days <= 90:
        raise InvalidInput("invalid_days")
    return days


def valid_device(value: Any) -> str:
    raw = str(first_value(value) or "").strip()
    if not raw:
        raise InvalidInput("device_required")
    try:
        return valid_mac(raw)
    except InvalidInput:
        pass
    try:
        return valid_ip(raw)
    except InvalidInput:
        pass
    name = valid_name(raw)
    if not name:
        raise InvalidInput("invalid_device")
    return name


def _bucket_seconds(text: str) -> int:
    return int(text[:-1]) * {"m": 60, "h": 3600, "d": 86400}[text[-1]]


def network_history(payload: dict[str, Any]) -> dict[str, Any]:
    device = valid_device(payload.get("device") or payload.get("mac"))
    days = valid_days(payload.get("days"))
    bucket = str(first_value(payload.get("bucket")) or "1h")
    if not BUCKET_RE.match(bucket) or not 300 <= _bucket_seconds(bucket) <= 86400:
        raise InvalidInput("invalid_bucket")
    for seconds, label in _BUCKET_STEPS:
        if seconds >= _bucket_seconds(bucket) and days * 86400 / seconds <= HISTORY_MAX_BUCKETS:
            bucket = label
            break
    args = ["inventory", "history", device, "--json", "--days", f"{days:g}", "--bucket", bucket]
    result = router_result(router_cmd(args, timeout=20))
    data = result.get("result")
    if not isinstance(data, dict) or not isinstance(data.get("buckets"), list):
        raise RuntimeError(f"router inventory history failed: {result.get('stderr') or result.get('stdout')}")
    return data


def _downsample_hours(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    if len(rows) <= limit:
        return rows
    step = -(-len(rows) // limit)
    out = []
    for i in range(0, len(rows), step):
        group = rows[i : i + step]
        values = [r["online"] for r in group if r.get("online") is not None]
        out.append(
            {
                "t": group[0]["t"],
                "online": round(sum(values) / len(values), 1) if values else None,
                "samples": sum(int(r.get("samples") or 0) for r in group),
                "hours": len(group),
            }
        )
    return out


def network_stats(payload: dict[str, Any]) -> dict[str, Any]:
    days = valid_days(payload.get("days"))
    result = router_result(router_cmd(["inventory", "stats", "--json", "--days", f"{days:g}"], timeout=30))
    data = result.get("result")
    if not isinstance(data, dict) or not isinstance(data.get("per_hour"), list):
        raise RuntimeError(f"router inventory stats failed: {result.get('stderr') or result.get('stdout')}")
    data["per_hour"] = _downsample_hours(data["per_hour"], STATS_MAX_HOURS)
    return data


def _scan_worker(args: list[str], label: str) -> None:
    try:
        proc = subprocess.run(
            [ROUTER_BIN, *args], text=True, capture_output=True, timeout=1800, stdin=subprocess.DEVNULL
        )
        _scan_state["last"] = {
            "target": label,
            "returncode": proc.returncode,
            "finished_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "stderr": proc.stderr.strip()[-300:],
        }
    except Exception as exc:  # noqa: BLE001 - background thread, record and move on.
        _scan_state["last"] = {"target": label, "error": repr(exc)}
    finally:
        _scan_state["running"] = None
        _scan_state["started_at"] = None
        _scan_lock.release()


def network_scan(payload: dict[str, Any]) -> dict[str, Any]:
    ip = first_value(payload.get("ip"))
    if ip:
        ip = valid_ip(ip)
        args, label = ["scan", "--ip", ip, "--json"], ip
    else:
        args, label = ["scan", "--all-online", "--json"], "all-online"
    if not Path(ROUTER_BIN).exists():
        raise RuntimeError(f"router CLI not found at {ROUTER_BIN}")
    if not _scan_lock.acquire(blocking=False):
        return {"started": False, "busy": True, "running": _scan_state["running"]}
    _scan_state["running"] = label
    _scan_state["started_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    worker = threading.Thread(target=_scan_worker, args=(args, label), daemon=True)
    worker.start()
    # A single-host scan usually finishes quickly: wait briefly so the card can refresh
    # right away. Full scans (and slow hosts) keep running in the background.
    worker.join(SCAN_WAIT if label != "all-online" else 0)
    done = not worker.is_alive()
    return {"started": True, "target": label, "done": done, "last": _scan_state["last"] if done else None}


# Static-lease writes are serialized. router-cli's reserve/unreserve change the router but
# not the local inventory DB (its reserved_ip is refreshed only by `inventory update`), so a
# successful write is followed by exactly one `router inventory update` — otherwise the card
# would keep showing the old state until the hourly poll.
_write_lock = threading.Lock()
SLOTS_FULL_RE = re.compile(r"all (\d+) static lease slots are in use")


def _refresh_after_write() -> dict[str, Any]:
    if not _update_lock.acquire(timeout=60):
        return {"refreshed": False, "reason": "busy"}
    try:
        result = router_result(router_cmd(["inventory", "update", "--json", "--wait", "40"], timeout=60))
        summary = result.get("result") if isinstance(result.get("result"), dict) else {}
        print(f"network write: inventory refreshed, {summary.get('reservations')} reservations", flush=True)
        return {"refreshed": True, "last_poll": summary.get("at"), "reservations": summary.get("reservations")}
    except Exception as exc:  # noqa: BLE001 - the write itself succeeded; report, don't fail it.
        print(f"network write: inventory refresh failed: {exc!r}", flush=True)
        return {"refreshed": False, "error": str(exc)[-300:]}
    finally:
        _update_lock.release()


def _reserve(mac: str, ip: str, name: str, dry_run: bool) -> dict[str, Any]:
    args = ["reserve", mac, ip, "--yes", "--json"]
    if name:
        args += ["--name", name]
    if dry_run:
        args.append("--dry-run")
    proc = router_cmd(args, timeout=60)
    if proc.returncode != 0:
        m = SLOTS_FULL_RE.search(f"{proc.stderr}\n{proc.stdout}")
        if m:
            # Structured for the card: it offers to replace one of the existing reservations.
            raise RuntimeError(f"slots_full:{m.group(1)}")
    return router_result(proc)


def _unreserve(mac: str, dry_run: bool) -> dict[str, Any]:
    args = ["unreserve", mac, "--yes", "--json"]
    if dry_run:
        args.append("--dry-run")
    return router_result(router_cmd(args, timeout=60))


def network_pin(payload: dict[str, Any]) -> dict[str, Any]:
    mac, ip = valid_mac(payload.get("mac")), valid_ip(payload.get("ip"))
    name = valid_name(payload.get("name"))
    dry_run = is_dry_run(payload)
    with _write_lock:
        if _pin_target() == "dnsmasq":
            out = {"action": "pin", "mac": mac, "ip": ip, "dry_run": dry_run,
                   **_dnsmasq_reserve(mac, ip, name, dry_run)}
        else:  # router fallback — only reached when the router verifiably serves DHCP.
            out = {"action": "pin", "mac": mac, "ip": ip, "dry_run": dry_run, **_reserve(mac, ip, name, dry_run)}
        if not dry_run:
            out["inventory"] = _refresh_after_write()
    return out


def network_unpin(payload: dict[str, Any]) -> dict[str, Any]:
    mac = valid_mac(payload.get("mac"))
    dry_run = is_dry_run(payload)
    with _write_lock:
        if _pin_target() == "dnsmasq":
            # Unpinning this host's own LAN IP would cut HA off the network.
            if _dnsmasq_pins().get(mac) == _self_lan_ip():
                raise InvalidInput("protected_reservation")
            out = {"action": "unpin", "mac": mac, "dry_run": dry_run, **_dnsmasq_unreserve(mac, dry_run)}
        else:
            out = {"action": "unpin", "mac": mac, "dry_run": dry_run, **_unreserve(mac, dry_run)}
        if not dry_run:
            out["inventory"] = _refresh_after_write()
    return out


def _reserved_devices() -> dict[str, dict[str, Any]]:
    """Current reservations: dnsmasq pins overlaid with router-inventory rows
    (which carry extras like is_self). No router traffic beyond the local DB."""
    try:
        reserved = {mac: {"mac": mac, "reserved_ip": ip, "source": "dnsmasq"}
                    for mac, ip in _dnsmasq_pins().items()}
    except RuntimeError:
        reserved = {}
    proc = router_cmd(["inventory", "list", "--json", "--filter", "reserved", "--no-favicons"], timeout=20)
    if proc.returncode != 0:
        raise RuntimeError(f"router inventory failed ({proc.returncode}): {proc.stderr.strip()[-300:]}")
    data = json.loads(proc.stdout)
    for d in data.get("devices") or []:
        if not d.get("reserved_ip"):
            continue
        row = dict(d)
        existing = reserved.get(str(d.get("mac")))
        row["source"] = existing["source"] if existing else "router"
        reserved[str(d.get("mac"))] = row
    return reserved


def network_pin_replace(payload: dict[str, Any]) -> dict[str, Any]:
    """All static-lease slots are taken: free `replace_mac`'s slot, then pin `mac` to `ip`.

    If the new reservation fails, the old one is restored (same MAC and IP)."""
    old_mac = valid_mac(payload.get("replace_mac"))
    mac, ip = valid_mac(payload.get("mac")), valid_ip(payload.get("ip"))
    name = valid_name(payload.get("name"))
    dry_run = is_dry_run(payload)
    if old_mac == mac:
        raise InvalidInput("same_device")
    with _write_lock:
        target = _pin_target()
        old = _reserved_devices().get(old_mac)
        if not old:
            raise InvalidInput("not_reserved")
        if old.get("is_self"):
            # This server's LAN IP is hardcoded in HA's config (internal_url, go2rtc).
            raise InvalidInput("protected_reservation")
        old_ip = valid_ip(old.get("reserved_ip"))
        if target == "dnsmasq" and old_ip == _self_lan_ip():
            raise InvalidInput("protected_reservation")
        out: dict[str, Any] = {
            "action": "pin-replace", "source": target, "replace_mac": old_mac, "replace_ip": old_ip,
            "mac": mac, "ip": ip, "dry_run": dry_run,
        }
        print(f"network pin-replace: {old_mac} {old_ip} -> {mac} {ip} via {target} (dry_run={dry_run})", flush=True)
        unres, res = (_dnsmasq_unreserve, _dnsmasq_reserve) if target == "dnsmasq" else (_unreserve, _reserve)
        out["unreserve"] = unres(old_mac, dry_run)
        try:
            out["reserve"] = res(mac, ip, name, dry_run)
        except Exception as exc:
            if dry_run:
                raise
            print(f"network pin-replace: reserve failed ({exc!r}); restoring {old_mac} {old_ip}", flush=True)
            try:
                res(old_mac, old_ip, "", False)
                rollback = "restored"
            except Exception as exc2:  # noqa: BLE001 - report both failures.
                rollback = f"FAILED: {exc2}"
            _refresh_after_write()
            raise RuntimeError(f"reserve failed: {exc}; old reservation {rollback}") from exc
        if not dry_run:
            out["inventory"] = _refresh_after_write()
    return out


def network_alias(payload: dict[str, Any]) -> dict[str, Any]:
    mac = valid_mac(payload.get("mac"))
    name = valid_name(payload.get("name"))
    icon = str(first_value(payload.get("icon")) or "").strip().lower()
    if icon and not MDI_RE.match(icon):
        raise InvalidInput("invalid_icon")
    if not name and not icon:
        raise InvalidInput("name_or_icon_required")
    args = ["alias", mac, "--json"]
    if name:
        args += ["--name", name]
    if icon:
        args += ["--icon", icon]
    return {"action": "alias", "mac": mac, **router_result(router_cmd(args, timeout=15))}


# The router (Ubee) hangs when polled often. It is polled ONLY by the hourly
# router-inventory-update.timer and by this endpoint (the card's "Обновить" button / the
# button.network_devices_update entity). Requests are serialized, and a poll younger than
# NETWORK_UPDATE_MIN_AGE seconds is reused instead of hitting the router again.
NETWORK_UPDATE_MIN_AGE = float(os.environ.get("NETWORK_UPDATE_MIN_AGE", "60"))
ROUTER_DB = Path(os.environ.get("ROUTER_CLI_DB") or Path.home() / ".local/share/router-cli/inventory.sqlite3")
_update_lock = threading.Lock()


def last_poll() -> tuple[str | None, float | None]:
    """(ISO time, age in seconds) of the last inventory poll, read from the local DB."""
    try:
        con = sqlite3.connect(f"file:{ROUTER_DB}?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute("SELECT value FROM meta WHERE key = 'last_poll'").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None, None
    if not row or not row[0]:
        return None, None
    try:
        age = time.time() - datetime.fromisoformat(str(row[0])).timestamp()
    except ValueError:
        return str(row[0]), None
    return str(row[0]), age


def network_update(payload: dict[str, Any]) -> dict[str, Any]:
    at, age = last_poll()
    if age is not None and age < NETWORK_UPDATE_MIN_AGE:
        print(f"network update: skipped, last poll {age:.0f}s ago", flush=True)
        return {"polled": False, "reason": "fresh", "last_poll": at, "age_s": round(age)}
    if not _update_lock.acquire(timeout=45):
        return {"polled": False, "reason": "busy", "last_poll": at}
    try:
        # Another request may have polled while this one waited for the lock.
        at, age = last_poll()
        if age is not None and age < NETWORK_UPDATE_MIN_AGE:
            print(f"network update: joined a poll {age:.0f}s old", flush=True)
            return {"polled": False, "reason": "fresh", "last_poll": at, "age_s": round(age)}
        print("network update: polling the router (router inventory update)", flush=True)
        started = time.monotonic()
        result = router_result(router_cmd(["inventory", "update", "--json", "--wait", "40"], timeout=60))
        took = time.monotonic() - started
        summary = result.get("result") if isinstance(result.get("result"), dict) else {}
        print(f"network update: done in {took:.1f}s, seen {summary.get('seen')}", flush=True)
        return {
            "polled": not summary.get("skipped", False),
            "last_poll": summary.get("at") or last_poll()[0],
            "seen": summary.get("seen"),
            "new": summary.get("new"),
            "went_offline": summary.get("went_offline"),
            "took_s": round(took, 1),
        }
    finally:
        _update_lock.release()


def network_summary(query: dict[str, Any]) -> dict[str, Any]:
    """Compact, local-DB-only view for Home Assistant sensors (never touches the router)."""
    proc = router_cmd(["inventory", "list", "--json", "--filter", "all"], timeout=20)
    if proc.returncode != 0:
        raise RuntimeError(f"router inventory failed ({proc.returncode}): {proc.stderr.strip()[-300:]}")
    data = json.loads(proc.stdout)
    devices = data.get("devices") or []
    # dnsmasq pins are the serving truth for reserved_count (local conf read only).
    try:
        pins = _dnsmasq_pins()
    except RuntimeError:
        pins = {}
    for d in devices:
        mac = str(d.get("mac") or "").lower()
        if mac in pins:
            d["reserved_ip"] = pins[mac]
    online = [d for d in devices if d.get("online")]
    day_ago = time.time() - 86400

    def ts(value: Any) -> float:
        try:
            return datetime.fromisoformat(str(value)).timestamp()
        except ValueError:
            return 0.0

    def label(d: dict[str, Any]) -> str:
        return str(d.get("hostname") or d.get("vendor") or d.get("mac"))

    return {
        "last_poll": data.get("last_poll"),
        "online_count": len(online),
        "known_count": len(devices),
        "reserved_count": sum(1 for d in devices if d.get("reserved_ip")),
        "new_24h": [
            {"name": label(d), "mac": d.get("mac"), "ip": d.get("ip")}
            for d in devices
            if d.get("first_seen") and ts(d["first_seen"]) >= day_ago
        ],
        "online": [{"name": label(d), "ip": d.get("ip"), "mac": d.get("mac")} for d in online],
        "online_macs": [d.get("mac") for d in online],
        "online_names": sorted({label(d) for d in online}, key=str.casefold),
    }


def _fireplace_rpc(method: str, params: dict[str, Any], deadline: float) -> Any:
    started = time.monotonic()

    def audit(outcome: str, error: BaseException | None = None) -> None:
        # Coalesce repeated read failures; never emit each successful poll.
        if method not in {"Player.Open", "Player.Stop", "Player.SetRepeat"}:
            logged = _fireplace_rpc.__dict__.setdefault("failure_logged_at", {})
            key = (method, outcome, type(error).__name__)
            failure_log_interval = 5.0
            if started - logged.get(key, float("-inf")) < failure_log_interval:
                return
            logged[key] = started
        _audit(
            "fireplace_rpc",
            method=method,
            outcome=outcome,
            elapsed=round(time.monotonic() - started, 3),
            error_class=type(error).__name__ if error is not None else "-",
        )

    remaining = deadline - started
    if remaining <= 0:
        error_message = "deadline"
        raise _fireplace_module.RpcNotDispatchedError(error_message)
    call_timeout = 8.0 if method in {"Player.Open", "Player.Stop", "Player.SetRepeat"} else 1.0
    try:
        response = kodi_jsonrpc(method, params, timeout=min(call_timeout, remaining))
    except urllib.error.HTTPError as exc:
        audit("rejected", exc)
        exc.close()
        error_message = "rpc_rejected"
        raise FireplaceError(error_message) from exc
    except OSError as exc:
        audit("transport_unconfirmed", exc)
        error_message = "rpc_transport_unconfirmed"
        raise _fireplace_module.RpcTransportError(error_message) from exc
    body = response.get("body")
    if (
        not response.get("ok")
        or not isinstance(body, dict)
        or "error" in body
        or "result" not in body
    ):
        audit("rejected")
        error_message = "rpc_unavailable"
        raise FireplaceError(error_message)
    if method in {"Player.Open", "Player.Stop", "Player.SetRepeat"}:
        audit("acknowledged")
    return body["result"]


def _fireplace_controller():
    global _FIREPLACE
    with _FIREPLACE_LOCK:
        if _FIREPLACE is None:
            _FIREPLACE = _fireplace_module.FireplaceController(
                _fireplace_rpc, CONFIG_DIR / "fireplace-owner.json"
            )
            _FIREPLACE.start_monitor()
        return _FIREPLACE


def kodi_fireplace(payload: dict[str, Any]) -> dict[str, Any]:
    if (
        set(payload) not in ({"action"}, {"action", "request_id"})
        or not isinstance(payload.get("action"), str)
        or payload["action"] not in {"start", "stop"}
        or "request_id" in payload
        and (
            payload["action"] != "start"
            or not isinstance(payload["request_id"], str)
            or re.fullmatch(r"[A-Za-z0-9_.:+-]{1,96}", payload["request_id"]) is None
        )
    ):
        raise InvalidInput("invalid_fireplace_action")
    controller = _fireplace_controller()
    return (
        controller.start(payload.get("request_id"))
        if payload["action"] == "start"
        else controller.stop()
    )


def kodi_fireplace_status() -> dict[str, Any]:
    return _fireplace_controller().status()


def kodi_youtube_manifest(query: dict[str, list[str]]) -> bytes:
    return _manifest_module.read_manifest(CONFIG_DIR / "youtube", query)


ROUTES = {
    ("GET", "/kodi/youtube/manifest"): kodi_youtube_manifest,
    ("POST", "/projector/on"): projector_on,
    ("POST", "/projector/off"): projector_off,
    ("GET", "/kodi/status"): kodi_status,
    ("GET", "/kodi/fireplace"): kodi_fireplace_status,
    ("POST", "/kodi/fireplace"): kodi_fireplace,
    ("POST", "/kodi/start"): start_kodi,
    ("POST", "/kodi/stop"): stop_kodi,
    ("POST", "/kodi/text-input"): kodi_text_input,
    ("POST", "/kodi/keyboard"): kodi_keyboard,
    ("POST", "/kodi/play-path"): kodi_play_path,
    ("POST", "/kodi/sync-library"): sync_completed_files_to_kodi,
    ("POST", "/screen/unlock"): wake_and_unlock_screen,
    ("POST", "/screen/lock"): lock_screen,
    ("POST", "/rutracker/login"): rutracker_browser_login,
    ("GET", "/health"): health,
    ("GET", "/network/inventory"): network_inventory,
    ("POST", "/network/inventory"): network_inventory,
    ("POST", "/network/scan"): network_scan,
    ("POST", "/network/pin"): network_pin,
    ("POST", "/network/unpin"): network_unpin,
    ("POST", "/network/pin-replace"): network_pin_replace,
    ("POST", "/network/alias"): network_alias,
    ("POST", "/network/update"): network_update,
    ("GET", "/network/summary"): network_summary,
    ("GET", "/network/history"): network_history,
    ("POST", "/network/history"): network_history,
    ("GET", "/network/stats"): network_stats,
    ("POST", "/network/stats"): network_stats,
}

BODY_ROUTES = {
    ("POST", "/kodi/fireplace"),
    ("POST", "/network/update"),
    ("POST", "/kodi/text-input"),
    ("POST", "/kodi/keyboard"),
    ("POST", "/kodi/play-path"),
    ("POST", "/kodi/sync-library"),
    ("POST", "/rutracker/login"),
    ("POST", "/network/inventory"),
    ("POST", "/network/scan"),
    ("POST", "/network/pin"),
    ("POST", "/network/unpin"),
    ("POST", "/network/pin-replace"),
    ("POST", "/network/alias"),
    ("POST", "/network/history"),
    ("POST", "/network/stats"),
}
QUERY_ROUTES = {
    ("GET", "/kodi/youtube/manifest"),
    ("GET", "/network/inventory"),
    ("GET", "/network/summary"),
    ("GET", "/network/history"),
    ("GET", "/network/stats"),
}


_AUDIT = logging.getLogger("ha-host-actions.audit")
_AUDIT.addHandler(logging.NullHandler())


class _PrivateRotatingFileHandler(RotatingFileHandler):
    def _open(self):
        # Initial and rotated files are private without altering the daemon's
        # umask or the permissions of files created by unrelated host routes.
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        return os.fdopen(fd, self.mode, encoding=self.encoding, errors=self.errors)


def _start_audit() -> tuple[Path, float]:
    # A private unique run directory avoids following somebody else's /tmp
    # symlinks. Rotation caps this daemon's disk use at three 256 KiB files.
    directory = Path(tempfile.mkdtemp(prefix=f"ha-host-actions-{os.getpid()}-", dir="/tmp"))
    directory.chmod(0o700)
    path = directory / "ha-host-actions.jsonl"
    with path.open("x", encoding="utf-8"):
        pass
    path.chmod(0o600)
    file_handler = _PrivateRotatingFileHandler(path, maxBytes=256 * 1024, backupCount=2, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter("%(message)s"))
    terminal_handler = logging.StreamHandler(sys.stderr)
    terminal_handler.setFormatter(logging.Formatter("%(message)s"))
    _AUDIT.handlers = [file_handler, terminal_handler]
    _AUDIT.setLevel(logging.INFO)
    _AUDIT.propagate = False
    started = time.monotonic()
    _audit("startup", outcome="started", log=str(path))
    return path, started


def _audit(stage: str, **metadata: Any) -> None:
    # Callers supply only fixed labels, status codes, durations and the log path.
    # Never include a request body/query, text/character, token, heading or an
    # exception message (which could contain user-provided data).
    record = {"at": datetime.now().astimezone().isoformat(), "stage": stage, **metadata}
    _AUDIT.info(json.dumps(record, ensure_ascii=True, sort_keys=True))


class Handler(BaseHTTPRequestHandler):
    token = read_secret(TOKEN_FILE)

    def log_message(self, fmt: str, *args: Any) -> None:
        # BaseHTTPRequestHandler logs the raw request target, including query
        # strings. handle_route emits a sanitized record instead.
        return

    def authorized(self) -> bool:
        supplied = self.headers.get("X-HA-Host-Token", "")
        if not self.token:
            return False
        return hmac.compare_digest(supplied, self.token)

    def send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def handle_route(self) -> None:
        started = time.monotonic()
        url = urllib.parse.urlsplit(self.path)
        route_key = (self.command, url.path)
        route = ROUTES.get(route_key)
        label = url.path if route is not None else "unknown"
        status, error_class = 500, None
        try:
            if route is None:
                status = 404
                self.send_json(status, {"ok": False, "error": "not_found"})
                return
            if not self.authorized():
                status = 403
                self.send_json(status, {"ok": False, "error": "forbidden"})
                return
            if route_key in BODY_ROUTES:
                result = route(self.read_json_body())
            elif route_key in QUERY_ROUTES:
                result = route(urllib.parse.parse_qs(url.query))
            else:
                result = route()
            status = 200
            if route_key == ("GET", "/kodi/youtube/manifest"):
                self.send_response(status)
                self.send_header("Content-Type", "application/dash+xml")
                self.send_header("Content-Length", str(len(result)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(result)
            else:
                self.send_json(status, {"ok": True, **result})
        except ManifestError as exc:
            status, error_class = 404, type(exc).__name__
            self.send_json(status, {"ok": False, "error": str(exc)})
        except FireplaceError as exc:
            status, error_class = 503, type(exc).__name__
            proof = _FIREPLACE.status() if _FIREPLACE is not None else {"state": "error"}
            self.send_json(status, {**proof, "ok": False, "error": str(exc)})
        except KeyboardFailure as exc:
            status = 422 if exc.code == "invalid_input" else 409
            error_class = type(exc).__name__
            self.send_json(status, {"ok": False, "error": exc.code})
        except InvalidInput as exc:
            status, error_class = 400, type(exc).__name__
            self.send_json(status, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - keep bridge alive and report error to HA.
            status, error_class = 500, type(exc).__name__
            self.send_json(status, {"ok": False, "error": repr(exc)})
        finally:
            _audit("request", route=label, method=self.command, status=status,
                   error_class=error_class, elapsed_ms=round((time.monotonic() - started) * 1000))

    def do_GET(self) -> None:
        self.handle_route()

    def do_POST(self) -> None:
        self.handle_route()


def main() -> None:
    path, started = _start_audit()
    # systemd uses SIGTERM; unwind through the same sanitized completion record.
    def stop_requested(signum: int, frame: Any) -> None:
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop_requested)
    server = None
    outcome, error_class = "stopped", None
    try:
        bind = os.environ.get("HA_HOST_ACTIONS_BIND", "172.20.0.1")
        port = int(os.environ.get("HA_HOST_ACTIONS_PORT", "8787"))
        server = ThreadingHTTPServer((bind, port), Handler)
        _fireplace_controller().start_monitor()
        _audit("listener", outcome="ready", log=str(path))
        server.serve_forever()
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)) and getattr(exc, "code", 0) in {None, 0}:
            outcome = "stopped"
        else:
            outcome, error_class = "failed", type(exc).__name__
        raise
    finally:
        if _FIREPLACE is not None:
            _FIREPLACE.close()
        if server is not None:
            server.server_close()
        _audit("completion", outcome=outcome, error_class=error_class,
               elapsed_ms=round((time.monotonic() - started) * 1000), log=str(path))
        for handler in _AUDIT.handlers:
            handler.flush()


if __name__ == "__main__":
    main()
