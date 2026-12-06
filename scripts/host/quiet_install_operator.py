#!/usr/bin/env python3
# Copyright (C) 2026 alex-mextner
"""
One quiet Odroid release with a separately pinned, reviewed release manifest.

Successor to the immutable 2026-12-06 operator (source SHA in the release docs).
Stage this file beside freshly reviewed release controls and new preimages.
Prepared for manual execution through ssh -t. This runner never powers devices,
starts Kodi, reloads HA, changes credentials, or writes runtime files itself.
"""

import argparse
import datetime
import hashlib
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

OWNER_ID = 1000
PRIVATE_MODE = 0o600
MAX_TOKEN_BYTES = 4096
MAX_API_BYTES = 65536
MAX_REVISION_LENGTH = 80
MIN_CI_RECEIPTS = 3

RUNTIME_HOME = Path("/home/ultra")
AMBIENT = Path(__file__).absolute().parent
YOUTUBE = RUNTIME_HOME / ".local/state/youtube-search-reviewed-D-20261206-z86ziq9g"
YOUTUBE_HELPER_SHA = "a9143e9b7c78c8132b78c849983c71d4b034127c1b95f5b3d77975924385ff12"
YOUTUBE_SPEC_SHA = "409c56e90aa5b354b3a95fa5a8be399f3b8a53e8986604184778f482dda6b299"
YOUTUBE_ZIP_SHA = "b77a4cb4dbb3eaa1d09b60e9dbf71345f763f3ef8ad6430553ba25abfa3998bd"
AMBIENT_HELPER = AMBIENT / "deploy-reviewed-ambient.py"
AMBIENT_PLAN = AMBIENT / "install-plan.final.json"
YOUTUBE_HELPER = YOUTUBE / "activate_search_sections.py"
YOUTUBE_SPEC = YOUTUBE / "activation-manifest.json"
YOUTUBE_ZIP = YOUTUBE / "plugin.video.youtube-7.4.4-local-repair-20261206.zip"
BRIDGE = "ha-host-actions.service"
CONFIG = RUNTIME_HOME / ".config/ha-host-actions"
context = {
    "phase": "preflight",
    "bridge_stop_requested": False,
    "ambient_backup": None,
    "youtube_backup": None,
    "youtube_log": None,
}


log_stream = None
log_path = None
started_at = time.monotonic()


def emit(message: object) -> None:
    """Print and durably record one sanitized progress event."""
    text = str(message)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()
    record = {
        "at": datetime.datetime.now(datetime.UTC).isoformat(),
        "elapsed_seconds": round(time.monotonic() - started_at, 3),
        "phase": context["phase"],
        "message": text,
    }
    log_stream.write(json.dumps(record, sort_keys=True) + "\n")
    log_stream.flush()
    os.fsync(log_stream.fileno())


def require(ok: object, message: str) -> None:
    """Stop this sequential operation when its observed precondition fails."""
    if not ok:
        raise RuntimeError(message)


def checked_file(path: Path, digest: str) -> bytes:
    """Read one owner-controlled regular file and verify its pinned digest."""
    context["action"] = "verify file " + str(path)
    require(
        re.fullmatch(r"[0-9a-f]{64}", digest) is not None,
        "Final release is not bound: " + path.name,
    )
    metadata = path.lstat()
    require(
        stat.S_ISREG(metadata.st_mode) and metadata.st_uid == OWNER_ID,
        "Unexpected file type/owner: " + str(path),
    )
    data = path.read_bytes()
    require(hashlib.sha256(data).hexdigest() == digest, "SHA mismatch: " + str(path))
    emit("SHA verified: " + str(path) + " " + digest)
    return data


def remaining_timeout(action: str, cap: float, deadline: float | None = None) -> float:
    """Account for every blocking readiness operation in one shared deadline."""
    context["action"] = action
    if deadline is None:
        return cap
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        context["action"] = "wait bridge HTTP readiness"
        message = "Bridge HTTP readiness deadline expired"
        raise RuntimeError(message)
    return min(cap, remaining)


def unit(name: str, *, deadline: float | None = None) -> dict[str, str]:
    """Read one fixed native service within the remaining operation allowance."""
    context["action"] = "systemctl show " + name
    result = subprocess.run(  # noqa: S603 - fixed native service query arguments.
        [
            "/usr/bin/systemctl",
            "show",
            name,
            "--property=LoadState,ActiveState,MainPID",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=remaining_timeout("systemctl show " + name, 5, deadline),
    )
    return dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    )


class NoRedirect(HTTPRedirectHandler):
    """Keep existing credentials on their configured local API origin."""

    def redirect_request(  # noqa: PLR0913, PLR0917 - stdlib override signature.
        self, req: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        """Decline redirect handling for both authenticated local APIs."""
        del req, fp, code, msg, headers, newurl


API_PROBE_ARG_COUNT = 3
API_PROBES = {
    "bridge": (
        "http://172.20.0.1:8787/kodi/status",
        CONFIG / "token",
        "X-HA-Host-Token",
        "",
    ),
    "projector": (
        "http://127.0.0.1:8123/api/states/media_player.projector",
        CONFIG / "ha-token",
        "Authorization",
        "Bearer ",
    ),
}


def _read_api_direct(name: str) -> dict[str, Any]:
    """Perform only the fixed read inside a process with a parent wall timeout."""
    url, token_path, header, prefix = API_PROBES[name]
    context["action"] = "GET " + url
    metadata = token_path.lstat()
    require(
        stat.S_ISREG(metadata.st_mode)
        and metadata.st_uid == OWNER_ID
        and stat.S_IMODE(metadata.st_mode) == PRIVATE_MODE,
        "Existing API token is not private",
    )
    token = token_path.read_text().strip()
    require(
        0 < len(token) <= MAX_TOKEN_BYTES and "\r" not in token and "\n" not in token,
        "Existing API token is invalid",
    )
    request = Request(url, headers={header: prefix + token})  # noqa: S310 - fixed local URLs only.
    with build_opener(ProxyHandler({}), NoRedirect()).open(
        request, timeout=3
    ) as response:
        data = response.read(MAX_API_BYTES + 1)
    require(len(data) <= MAX_API_BYTES, "API response exceeds the bounded snapshot")
    body = json.loads(data)
    require(isinstance(body, dict), "API response is not an object")
    return body


def _api_probe_main(name: str) -> int:
    """Return a bounded sanitized envelope; this worker has no mutation path."""
    try:
        require(
            os.getuid() == os.geteuid() == os.getgid() == os.getegid() == OWNER_ID
            and socket.gethostname() == "odroidn2",
            "API probe must run as ultra on odroidn2",
        )
        result = {"ok": True, "body": _read_api_direct(name)}
        code = 0
    except Exception as error:  # noqa: BLE001 - sanitized child result, never stderr credentials.
        result = {"ok": False, "error": safe_error(error)}
        code = 1
    sys.stdout.write(json.dumps(result, sort_keys=True) + "\n")
    sys.stdout.flush()
    return code


def read_api(
    url: str,
    token_path: Path,
    header: str,
    prefix: str = "",
    *,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Bound connection, headers and body together using one read-only child."""
    name = next(
        (
            key
            for key, values in API_PROBES.items()
            if values == (url, token_path, header, prefix)
        ),
        None,
    )
    require(name is not None, "Unknown local API probe")
    allowance = remaining_timeout("GET " + url, 3, deadline)
    try:
        result = subprocess.run(  # noqa: S603 - this pinned script and one fixed probe name.
            [
                sys.executable,
                str(Path(__file__).absolute()),
                "--internal-api-probe",
                name,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=allowance,
        )
    except subprocess.TimeoutExpired as error:
        # Only this read-only HTTP worker is terminated/reaped by subprocess.run.
        # Installation helpers retain their original completion/recovery handling.
        message = "Local API probe exceeded its complete-request allowance"
        raise TimeoutError(message) from error
    envelope = json.loads(result.stdout)
    if result.returncode == 0 and envelope.get("ok") is True:
        body = envelope.get("body")
        require(isinstance(body, dict), "API response is not an object")
        return body
    error = envelope.get("error", {})
    if error.get("type") == "HTTPError":
        raise HTTPError(
            url, error["http_status"], "Local API rejected the request", None, None
        )
    if error.get("type") in {"URLError", "TimeoutError"}:
        message = "Local API transport unavailable"
        raise URLError(message)
    message = error.get("reason", "Local API probe failed")
    raise RuntimeError(message)


def bridge_off(*, deadline: float | None = None) -> None:
    """Require an actual native OFF observation without changing playback."""
    status = read_api(
        "http://172.20.0.1:8787/kodi/status",
        CONFIG / "token",
        "X-HA-Host-Token",
        deadline=deadline,
    )
    require(
        status.get("ok") is True
        and status.get("state") == "off"
        and status.get("process_present") is False
        and status.get("active_state") in {"inactive", "failed"},
        "Native bridge Kodi power status is not OFF",
    )


def require_bridge_pid(expected_pid: str, *, deadline: float | None = None) -> None:
    """Require the same active bridge process throughout readiness checks."""
    bridge = unit(BRIDGE, deadline=deadline)
    require(
        bridge.get("LoadState") == "loaded"
        and bridge.get("ActiveState") == "active"
        and bridge.get("MainPID") == expected_pid,
        "Bridge stopped or restarted during HTTP readiness",
    )


def wait_bridge(baseline: tuple[str, str | None], expected_pid: str) -> None:
    """Wait within one budget while retaining fresh OFF and same-process guards."""
    context["phase"] = "waiting-bridge-http"
    started = time.monotonic()
    deadline = started + 10
    context["readiness"] = {"budget_seconds": 10, "confirmed": False}
    try:
        while True:
            require_bridge_pid(expected_pid, deadline=deadline)
            quiet(baseline, deadline=deadline)
            remaining_timeout("probe bridge HTTP readiness", 3, deadline)
            try:
                bridge_off(deadline=deadline)
            except HTTPError:
                raise  # Authenticated errors are not a missing startup listener.
            except (URLError, TimeoutError):
                delay = remaining_timeout("wait bridge HTTP readiness", 0.2, deadline)
                emit(
                    "Waiting for bridge HTTP listener; service and OFF intent unchanged"
                )
                time.sleep(delay)
                continue
            require_bridge_pid(expected_pid, deadline=deadline)
            remaining_timeout("confirm bridge HTTP readiness", 3, deadline)
            context["readiness"]["confirmed"] = True
            return
    finally:
        context["readiness"]["elapsed_seconds"] = round(time.monotonic() - started, 3)


def quiet_media_intent() -> str | None:
    """Read the existing durable no-owner guard and return its unchanged digest."""
    context["action"] = "read media ownership records"
    owner = CONFIG / "fireplace-owner.json"
    require(not owner.exists() and not owner.is_symlink(), "Fireplace owner is present")
    intent_path = CONFIG / "media-intent.json"
    intent_digest = None
    if intent_path.exists() or intent_path.is_symlink():
        metadata = intent_path.lstat()
        require(
            stat.S_ISREG(metadata.st_mode) and metadata.st_uid == OWNER_ID,
            "Media intent is not a regular owner file",
        )
        raw_intent = intent_path.read_bytes()
        intent_digest = hashlib.sha256(raw_intent).hexdigest()
        intent = json.loads(raw_intent)
        deliveries = intent.get("deliveries")
        require(
            intent.get("owner") == "none"
            and intent.get("phase") == "cancelled"
            and isinstance(deliveries, list)
            and all(
                isinstance(row, dict) and row.get("phase") in {"stopped", "ended"}
                for row in deliveries
            ),
            "Media admission or delivery remains owned",
        )
    return intent_digest


def quiet(
    expected_snapshot: tuple[str, str | None] | None = None,
    *,
    bridge_available: bool = False,
    deadline: float | None = None,
) -> tuple[str, str | None]:
    """Fresh native process, durable no-owner and supported HA read-only checks."""
    kodi = unit("kodi.service", deadline=deadline)
    require(
        kodi.get("LoadState") == "loaded"
        and kodi.get("MainPID") == "0"
        and kodi.get("ActiveState") in {"inactive", "failed"},
        "Kodi is not inactive",
    )
    process = subprocess.run(
        ["/usr/bin/pgrep", "-u", "1000", "-x", "kodi.bin"],
        capture_output=True,
        text=True,
        check=False,
        timeout=remaining_timeout("pgrep kodi.bin", 3, deadline),
    )
    require(
        process.returncode == 1 and not process.stdout and not process.stderr,
        "Kodi process exists or process check failed",
    )
    intent_digest = quiet_media_intent()
    if bridge_available:
        bridge_off(deadline=deadline)
    projector = read_api(
        "http://127.0.0.1:8123/api/states/media_player.projector",
        CONFIG / "ha-token",
        "Authorization",
        "Bearer ",
        deadline=deadline,
    )
    attributes = projector.get("attributes", {})
    revision = attributes.get("power_intent_revision")
    required = {
        "last_power_intent",
        "power_intent_revision",
        "power_sync_target",
        "power_sync_error",
    }
    require(
        required.issubset(attributes)
        and projector.get("entity_id") == "media_player.projector"
        and projector.get("state") == "off"
        and (
            attributes["last_power_intent"] is False
            or attributes["last_power_intent"] is None
        )
        and attributes.get("power_sync_target") is None
        and attributes.get("power_sync_error") is None
        and isinstance(revision, str)
        and 0 < len(revision) <= MAX_REVISION_LENGTH,
        "Projector OFF intent is not settled",
    )
    current_snapshot = (revision, intent_digest)
    require(
        expected_snapshot is None or current_snapshot == expected_snapshot,
        "Human power or durable media intent changed; "
        "leave this operation for recovery",
    )
    emit(
        json.dumps(
            {
                "guard": "quiet",
                "projector": "off",
                "kodi": "off",
                "owner": "none",
                "last_power_intent": attributes["last_power_intent"],
                "media_intent_sha256": intent_digest,
                "revision_sha256": hashlib.sha256(revision.encode()).hexdigest(),
            },
            sort_keys=True,
        )
    )
    return current_snapshot


def remember_helper_event(label: str, line: str) -> None:
    """Retain the exact backup and log emitted by the already-running helper."""
    if label != "youtube-apply":
        return
    try:
        event = json.loads(line)
    except ValueError:
        return
    if not isinstance(event, dict):
        return
    if event.get("stage") == "start":
        context["youtube_log"] = event.get("log")
    if event.get("stage") in {"prepared", "applied"}:
        context["youtube_backup"] = event.get("backup")


def helper(label: str, command: list[str]) -> None:
    """Finish the existing helper before any recovery handoff; never launch twice."""
    context["action"] = label
    emit(label + " started")
    process = subprocess.Popen(  # noqa: S603 - digest-checked helper and fixed arguments.
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    try:
        for line in process.stdout:
            remember_helper_event(label, line)
            emit(label + ": " + line.rstrip())
        code = process.wait()
    except BaseException:
        # Ctrl-C also reaches the existing child. Let its own transaction finish or
        # roll back. A logging error likewise must not abandon a live file writer.
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            tail, _ = process.communicate()
            for line in (tail or "").splitlines():
                remember_helper_event(label, line)
            context["settled_helper"] = {"label": label, "return_code": process.wait()}
        finally:
            process.wait()
            signal.signal(signal.SIGINT, previous)
        raise
    emit(label + " return_code=" + str(code))
    if code:
        raise subprocess.CalledProcessError(code, label)


def safe_error(error: BaseException) -> dict[str, Any]:
    """Report bounded failure metadata without copying credential material."""
    details = {"type": type(error).__name__, "action": context.get("action")}
    if isinstance(error, subprocess.TimeoutExpired):
        details.update(timeout_seconds=error.timeout)
    elif isinstance(error, RuntimeError):
        details["reason"] = str(error)
    elif isinstance(error, HTTPError):
        details["http_status"] = error.code
    elif isinstance(error, URLError):
        details.update(
            reason_type=type(error.reason).__name__,
            errno=getattr(error.reason, "errno", None),
        )
    elif isinstance(error, subprocess.CalledProcessError):
        details.update(command=error.cmd, return_code=error.returncode)
        if error.stderr:
            details["diagnostic"] = str(error.stderr)[-1600:]
    elif isinstance(error, OSError):
        details.update(errno=error.errno, filename=error.filename)
    elif isinstance(error, json.JSONDecodeError):
        details.update(line=error.lineno, column=error.colno)
    return details


def youtube_preflight(mode: str, command: list[str], inputs: list[str]) -> None:
    """Verify the explicitly pinned initial YouTube state before any mutation."""
    if mode == "verify-installed":
        helper("youtube-verify-existing", [*command, "verify-after", *inputs])
    else:
        helper(
            "youtube-check", [*command, "check", *inputs, "--archive", str(YOUTUBE_ZIP)]
        )


def install_youtube(mode: str, command: list[str], inputs: list[str]) -> None:
    """Only apply the old preimages when this reviewed release explicitly asks."""
    if mode == "verify-installed":
        emit(
            "YouTube is already installed; its pinned postimages will be verified again"
        )
        return
    helper("youtube-apply", [*command, "apply", *inputs, "--archive", str(YOUTUBE_ZIP)])
    require(
        context["youtube_backup"],
        "YouTube backup receipt missing; use its exact private log",
    )


def main(args: argparse.Namespace) -> None:  # noqa: PLR0915 - preserve the sequential recovery boundaries.
    """Apply one explicitly pinned release while preserving current OFF intent."""
    require(
        os.getuid() == os.geteuid() == os.getgid() == os.getegid() == OWNER_ID
        and socket.gethostname() == "odroidn2",
        "Run as ultra on odroidn2, never as root",
    )
    require(sys.stdin.isatty(), "Use ssh -t for the native sudo password prompt")
    require(
        re.fullmatch(r"[0-9a-f]{40}", args.expected_commit) is not None
        and re.fullmatch(r"[0-9a-f]{64}", args.expected_artifact_sha256) is not None,
        "Expected release identity is invalid",
    )
    pins = json.loads(checked_file(args.release_pins, args.release_pins_sha256))
    require(
        pins.get("schema") == "quiet-ambient-release-pins/v1"
        and pins.get("state") == "reviewed-green-ci"
        and pins.get("commit") == args.expected_commit
        and pins.get("artifact_sha256") == args.expected_artifact_sha256,
        "Release pin manifest is not finalized",
    )
    youtube_mode = pins.get("youtube_mode")
    require(
        youtube_mode in {"apply", "verify-installed"},
        "YouTube activation mode is not pinned",
    )
    context["youtube_mode"] = youtube_mode
    checked_file(Path(__file__).absolute(), pins["operator_sha256"])
    checked_file(AMBIENT_HELPER, pins["ambient_helper_sha256"])
    plan = json.loads(checked_file(AMBIENT_PLAN, pins["ambient_plan_sha256"]))
    require(
        plan.get("state") == "reviewed-green-ci"
        and plan.get("commit") == args.expected_commit
        and plan.get("host") == "odroidn2"
        and isinstance(plan.get("ci_receipts"), list)
        and len(plan["ci_receipts"]) >= MIN_CI_RECEIPTS,
        "Ambient release plan is not finalized",
    )
    checked_file(YOUTUBE_HELPER, YOUTUBE_HELPER_SHA)
    checked_file(YOUTUBE_SPEC, YOUTUBE_SPEC_SHA)
    checked_file(YOUTUBE_ZIP, YOUTUBE_ZIP_SHA)
    a = [sys.executable, str(AMBIENT_HELPER)]
    a_inputs = [
        "--home",
        str(RUNTIME_HOME),
        "--manifest",
        str(AMBIENT_PLAN),
        "--bundle",
        str(AMBIENT / "install-files"),
    ]
    b = [sys.executable, str(YOUTUBE_HELPER)]
    b_inputs = ["--spec", str(YOUTUBE_SPEC), "--spec-sha256", YOUTUBE_SPEC_SHA]
    helper("ambient-verify", [*a, "verify", *a_inputs])
    youtube_preflight(youtube_mode, b, b_inputs)
    bridge = unit(BRIDGE)
    require(
        bridge.get("LoadState") == "loaded"
        and bridge.get("ActiveState") == "active"
        and int(bridge.get("MainPID", "0")) > 0,
        "Bridge is not active; use the recovery handoff",
    )
    baseline = quiet(bridge_available=True)
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    backup = AMBIENT / ("backup-ambient-" + stamp + "-" + str(os.getpid()))
    require(
        not backup.exists() and not backup.is_symlink(), "Backup path already exists"
    )
    context["ambient_backup"] = str(backup)
    emit(
        "Preflight passed. sudo may request your password; "
        "no device will be powered on."
    )
    emit("Ambient backup: " + str(backup))
    context.update(phase="authorizing-service-control", action="sudo -v")
    subprocess.run(["/usr/bin/sudo", "-v"], check=True)
    quiet(baseline, bridge_available=True)  # No human prompt may follow this guard.
    context.update(
        phase="stopping-bridge",
        action="sudo -n systemctl stop " + BRIDGE,
        bridge_stop_requested=True,
    )
    subprocess.run(  # noqa: S603 - fixed bridge service operation.
        ["/usr/bin/sudo", "-n", "/usr/bin/systemctl", "stop", BRIDGE],
        check=True,
        capture_output=True,
        text=True,
    )
    stopped = unit(BRIDGE)
    require(
        stopped.get("ActiveState") == "inactive" and stopped.get("MainPID") == "0",
        "Bridge stop is not confirmed",
    )
    quiet(baseline)  # Recheck after any delay at the manual sudo prompt, before writes.
    context["phase"] = "installing-ambient"
    helper("ambient-install", [*a, "install", *a_inputs, "--backup", str(backup)])
    context["phase"] = "installing-youtube"
    quiet(baseline)
    install_youtube(youtube_mode, b, b_inputs)
    context["phase"] = "full-readback"
    for row in plan["rows"]:
        target = RUNTIME_HOME / row["target_relative_to_home"]
        checked_file(target, row["candidate_sha256"])
        metadata = target.lstat()
        require(
            metadata.st_gid == OWNER_ID
            and stat.S_IMODE(metadata.st_mode) == int(row["mode"], 8),
            "Installed metadata mismatch: " + str(target),
        )
    helper("youtube-verify-after", [*b, "verify-after", *b_inputs])
    context["installed_files_verified"] = True
    quiet(baseline)
    stopped = unit(BRIDGE)
    require(
        stopped.get("ActiveState") == "inactive" and stopped.get("MainPID") == "0",
        "Bridge is no longer inactive",
    )
    context.update(phase="starting-bridge", action="sudo -n systemctl start " + BRIDGE)
    subprocess.run(  # noqa: S603 - fixed bridge service operation.
        ["/usr/bin/sudo", "-n", "/usr/bin/systemctl", "start", BRIDGE],
        check=True,
        capture_output=True,
        text=True,
    )
    bridge = unit(BRIDGE)
    require(
        bridge.get("ActiveState") == "active" and int(bridge.get("MainPID", "0")) > 0,
        "Bridge start is not confirmed",
    )
    context["started_bridge_pid"] = bridge["MainPID"]
    wait_bridge(baseline, bridge["MainPID"])
    quiet(baseline, bridge_available=True)
    require_bridge_pid(bridge["MainPID"])
    context["phase"] = "complete"
    emit(
        "Quiet installation complete: all source postimages verified; "
        "bridge active; devices still OFF."
    )
    emit(json.dumps(context, sort_keys=True))
    emit(
        "HA package reload/config API updates and live acceptance "
        "remain with the coordinator."
    )
    emit("SUCCESS log: " + str(log_path))


if __name__ == "__main__":
    if (
        len(sys.argv) == API_PROBE_ARG_COUNT
        and sys.argv[1] == "--internal-api-probe"
        and sys.argv[2] in API_PROBES
    ):
        raise SystemExit(_api_probe_main(sys.argv[2]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument("--expected-artifact-sha256", required=True)
    parser.add_argument("--release-pins", required=True, type=Path)
    parser.add_argument("--release-pins-sha256", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        descriptor, log_path = tempfile.mkstemp(
            prefix="ambient-release-operator-", suffix=".log", dir="/tmp"
        )
        log_stream = os.fdopen(descriptor, "w", encoding="utf-8")
        emit("START log: " + str(log_path))
        main(args)
    except BaseException as error:  # noqa: BLE001 - preserve recovery handoff on interruption.
        code = (
            error.returncode
            if isinstance(error, subprocess.CalledProcessError)
            else 130
            if isinstance(error, KeyboardInterrupt)
            else 1
        )
        code = code if code >= 0 else 128 - code
        context["exit_code"] = code
        lines = [
            "STOPPED: " + json.dumps(safe_error(error), sort_keys=True),
            json.dumps(context, sort_keys=True),
            "ERROR log: " + str(log_path),
            (
                "No automatic restart or rollback is attempted. If stop was requested, "
                "leave the bridge for the coordinator to inspect. "
                "Preserve exact backup "
                "paths and the YouTube private log printed above; do not choose the "
                "newest backup or rerun this installer."
            ),
        ]
        for line in lines:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
        if log_stream is not None:
            try:
                record = {
                    "at": datetime.datetime.now(datetime.UTC).isoformat(),
                    "elapsed_seconds": round(time.monotonic() - started_at, 3),
                    "phase": context["phase"],
                    "return_code": code,
                    "messages": lines,
                }
                log_stream.write(json.dumps(record, sort_keys=True) + "\n")
                log_stream.flush()
                os.fsync(log_stream.fileno())
            except OSError:
                pass
        raise SystemExit(code) from None
    finally:
        if log_stream is not None:
            log_stream.close()
