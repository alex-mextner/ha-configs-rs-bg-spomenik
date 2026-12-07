#!/usr/bin/env python3
# Admit SFTP only on its live writable UUID mount; never probe the storage directory.
import argparse
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

STORAGE_UUID = "8da3f69e-6c2d-4028-8a0e-c344f0922fbb"
DEVICE = Path("/dev/disk/by-uuid") / STORAGE_UUID
MOUNTPOINT = "/mnt/storage"
SERVICE = "anton-storage-sftp.service"
MAINTENANCE = Path("/run/anton-storage-maintenance")


class UnsafeStorage(ValueError):
    """The live namespace cannot safely serve the expected storage."""


class StorageAbsent(UnsafeStorage):
    """The device is live and the mount path has no filesystem to overmount."""


def unescape_field(value):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def check_ancestry(entries, mounted):
    ancestors = set()
    current = mounted
    while True:
        if current["id"] in ancestors:
            raise UnsafeStorage("Mount ancestry contains a cycle")
        ancestors.add(current["id"])
        if current["point"] == "/":
            break
        parent = entries.get(current["parent"])
        if parent is None:
            raise UnsafeStorage("Mount ancestry does not reach the visible root")
        prefix = parent["point"].rstrip("/") + "/"
        if current["point"] != parent["point"] and not current["point"].startswith(prefix):
            raise UnsafeStorage("Inconsistent mount ancestry")
        current = parent
    for entry in entries.values():
        prefix = entry["point"].rstrip("/") + "/"
        if MOUNTPOINT.startswith(prefix) and entry["id"] not in ancestors:
            raise UnsafeStorage("An ancestor overmount may hide the storage path")
    return ancestors


def validate_mountinfo(text, expected_device):
    entries = {}
    for line in text.splitlines():
        left, separator, right = line.partition(" - ")
        fields, filesystem = left.split(), right.split()
        if not separator or len(fields) < 6 or len(filesystem) < 3:
            raise UnsafeStorage("Malformed mountinfo; refusing to infer storage readiness")
        try:
            entry = {
                "id": int(fields[0]),
                "parent": int(fields[1]),
                "device": fields[2],
                "root": unescape_field(fields[3]),
                "point": unescape_field(fields[4]),
                "options": set(fields[5].split(",")),
                "type": filesystem[0],
                "source": unescape_field(filesystem[1]),
                "super_options": set(filesystem[2].split(",")),
            }
        except ValueError as error:
            raise UnsafeStorage("Invalid mount identity") from error
        if entry["id"] in entries:
            raise UnsafeStorage("Duplicate mount identity")
        entries[entry["id"]] = entry
    matches = [entry for entry in entries.values() if entry["point"] == MOUNTPOINT]
    if not matches:
        if any(entry["point"].startswith(MOUNTPOINT + "/") for entry in entries.values()):
            raise UnsafeStorage("Storage has child mounts; refusing to cover them")
        candidates = [
            entry
            for entry in entries.values()
            if MOUNTPOINT.startswith(entry["point"].rstrip("/") + "/")
        ]
        if not candidates:
            raise UnsafeStorage("No visible ancestor for the storage mount path")
        longest = max(len(entry["point"]) for entry in candidates)
        candidates = [entry for entry in candidates if len(entry["point"]) == longest]
        parents = {entry["parent"] for entry in candidates}
        visible = [entry for entry in candidates if entry["id"] not in parents]
        if len(visible) != 1:
            raise UnsafeStorage("Storage ancestor stack is ambiguous")
        ancestors = check_ancestry(entries, visible[0])
        for identity in ancestors:
            ancestor = entries[identity]
            flags = ancestor["options"] | ancestor["super_options"]
            if ancestor["type"] == "autofs" or "ro" in flags or "shutdown" in flags:
                raise UnsafeStorage("Storage ancestor is not safe for a mount retry")
            if "rw" not in ancestor["options"] or "rw" not in ancestor["super_options"]:
                raise UnsafeStorage("Storage ancestor writable state is not established")
        raise StorageAbsent("Live UUID device is waiting for its native mount")
    parents = {entry["parent"] for entry in matches}
    visible = [entry for entry in matches if entry["id"] not in parents]
    if len(visible) != 1:
        raise UnsafeStorage("Storage is absent or its mount stack is ambiguous")
    mounted = visible[0]
    check_ancestry(entries, mounted)
    expected = "{}:{}".format(*expected_device)
    if mounted["type"] != "ext4" or mounted["root"] != "/":
        raise UnsafeStorage("Storage must be the root of the ext4 filesystem")
    if mounted["device"] != expected:
        raise UnsafeStorage(
            "Stale storage mount: mounted {}, UUID device {}".format(mounted["device"], expected)
        )
    flags = mounted["options"] | mounted["super_options"]
    if "shutdown" in flags or "ro" in flags:
        raise UnsafeStorage("Storage is read-only or forced-shutdown")
    if "rw" not in mounted["options"] or "rw" not in mounted["super_options"]:
        raise UnsafeStorage("Writable storage state is not established")
    return mounted


def inspect_storage(
    mountinfo=Path("/proc/self/mountinfo"),
    device=DEVICE,
    stat_device=os.stat,
    sys_devices=Path("/sys/dev/block"),
):
    try:
        identity = stat_device(device)
        if not stat.S_ISBLK(identity.st_mode):
            raise UnsafeStorage("The storage UUID does not resolve to a block device")
        expected = (os.major(identity.st_rdev), os.minor(identity.st_rdev))
        number = "{}:{}".format(*expected)
        if (sys_devices / number / "dev").read_text().strip() != number:
            raise UnsafeStorage("Kernel block-device identity does not match the UUID")
        return validate_mountinfo(mountinfo.read_text(), expected)
    except OSError as error:
        raise UnsafeStorage(f"Storage identity is unavailable: {error}") from error


def listener_owned_by(pid, proc=Path("/proc")):
    try:
        sockets = {os.readlink(entry) for entry in (proc / str(pid) / "fd").iterdir()}
        for line in (proc / str(pid) / "net/tcp").read_text().splitlines()[1:]:
            fields = line.split()
            if (
                len(fields) > 9
                and fields[1] == "0100007F:08B0"
                and fields[3] == "0A"
                and f"socket:[{fields[9]}]" in sockets
            ):
                return True
    except OSError:
        return False
    return False


def wait_listener(log):
    result = subprocess.run(
        ["/usr/bin/systemctl", "show", "--property=MainPID", "--value", SERVICE],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    try:
        pid = int(result.stdout.strip())
    except ValueError as error:
        raise RuntimeError("Could not determine the SFTP process") from error
    if result.returncode or pid <= 0:
        raise RuntimeError("SFTP has no running main process")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if listener_owned_by(pid):
            log.write(f"SFTP owns the localhost:2224 listener pid={pid}")
            return
        time.sleep(0.1)
    raise RuntimeError("SFTP did not own localhost:2224 within 10 seconds")


class RunLog:
    def __init__(self):
        directory = Path(tempfile.mkdtemp(prefix="anton-storage-preflight-", dir="/tmp"))
        self.path = directory / "run.log"
        descriptor = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self.file = os.fdopen(descriptor, "w")
        self.started = time.monotonic()
        self.write(f"start log={self.path}")

    def write(self, message):
        line = f"{datetime.now(timezone.utc).isoformat()} {message}"
        print(line, file=sys.stderr, flush=True)
        self.file.write(line + "\n")
        self.file.flush()

    def finish(self, result):
        self.write(
            f"complete exit={result} elapsed={time.monotonic() - self.started:.3f}s log={self.path}"
        )
        self.file.close()


def service_action(action, log, unit=SERVICE):
    result = subprocess.run(
        ["/usr/bin/systemctl", "--no-block", action, unit],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    log.write(f"systemctl {action} {unit} exit={result.returncode}")
    if result.returncode:
        raise RuntimeError(f"Could not {action} the SFTP service")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--watch", action="store_true", help="Ensure or stop SFTP from mount metadata"
    )
    modes.add_argument(
        "--wait-listener", action="store_true", help="Wait for the service-owned listener"
    )
    args = parser.parse_args(argv)
    log = RunLog()
    result = 1
    try:
        if MAINTENANCE.exists():
            log.write("maintenance is active; no service changes")
            result = 0 if args.watch else 1
            return result
        try:
            mounted = inspect_storage()
        except UnsafeStorage as error:
            log.write(f"storage unavailable: {error}")
            if args.watch:
                service_action("stop", log)
                if isinstance(error, StorageAbsent):
                    service_action("start", log, "mnt-storage.mount")
                result = 0
            return result
        log.write("storage ready device={} source={}".format(mounted["device"], mounted["source"]))
        if args.watch:
            service_action("start", log)
        if args.wait_listener:
            wait_listener(log)
        result = 0
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        log.write(f"failed {type(error).__name__}: {error}")
    finally:
        log.finish(result)
    return result


if __name__ == "__main__":
    sys.exit(main())
