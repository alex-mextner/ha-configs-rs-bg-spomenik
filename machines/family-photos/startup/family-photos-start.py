#!/usr/bin/python3
"""Start the existing photo stack after its SSD and read-only source are ready."""
import argparse
import datetime
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import time

BASE = Path("/mnt/models/family-photos")
PRIVATE = Path("/home/ultra/.config/family-photos")
GUARD = Path("/home/ultra/.local/libexec/family-photos-storage-guard.py")
COMPOSE_ENV = PRIVATE / "compose.env"
DOCKER = ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"]
CONTAINERS = {"family-photos-postgres": "database", "family-photos-redis": "redis", "family-photos-server": "immich-server"}
BACKOFF = [0, 5, 15, 30, 60, 60]

class StartupNotReady(RuntimeError):
    def __init__(self, message, *, permanent=False):
        super().__init__(message)
        self.permanent = permanent

def report(event, **fields):
    print(json.dumps({"time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                      "event": event, **fields}), flush=True)

def run(command, *, timeout=20):
    environment = os.environ.copy()
    for name in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
        environment.pop(name, None)
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=environment)

def local_storage():
    paths = [BASE, BASE / "compose.yaml", BASE / "data", BASE / "postgres", BASE / "redis"]
    result = run(["/usr/bin/python3", str(GUARD), *map(str, paths)], timeout=12)
    if result.returncode:
        # Compose errors can contain CIFS credentials; only guard metadata is logged.
        try:
            reason = json.loads(result.stdout).get("reason", "SSD guard failed")
        except (ValueError, AttributeError):
            reason = "SSD guard could not run"
        raise StartupNotReady(reason, permanent=result.returncode in (2, 78))

def private_environment():
    if not PRIVATE.is_dir() or PRIVATE.is_symlink() or PRIVATE.stat().st_mode & 0o077:
        raise StartupNotReady("Private environment directory must have mode0700", permanent=True)
    for path in (COMPOSE_ENV, PRIVATE / "server.env"):
        try:
            identity = path.lstat()
        except FileNotFoundError as error:
            raise StartupNotReady("Required private environment file is missing", permanent=True) from error
        if not stat.S_ISREG(identity.st_mode) or identity.st_uid != os.getuid() or identity.st_mode & 0o077:
            raise StartupNotReady("Environment files must be private regular files owned by the operator", permanent=True)

def readonly_source():
    # A remote lock prevents accumulating overlapping checks on a blocked disk.
    check = "/usr/local/libexec/family-photos-share-guard >/dev/null && systemctl is-active --quiet family-photos-smb.service"
    remote = shlex.join(["flock", "-n", "-E", "75", "/run/family-photos-startup-guard.lock",
                         "timeout", "--signal=TERM", "--kill-after=2s", "15s", "/bin/sh", "-c", check])
    result = run(["/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                  "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2", "root@odroidn2", remote], timeout=25)
    if result.returncode:
        raise StartupNotReady(f"Odroid read-only share is not ready (check exit {result.returncode})")

def container_states():
    template = ('{{.Name}}|{{.State.Status}}|{{.State.Running}}|{{.State.Paused}}|'
                '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|'
                '{{index .Config.Labels "com.docker.compose.project"}}|'
                '{{index .Config.Labels "com.docker.compose.service"}}')
    states = {}
    for name, service in CONTAINERS.items():
        result = run(DOCKER + ["inspect", "--type", "container", "--format", template, name])
        if result.returncode:
            states[name] = {"running": False, "health": "missing"}
            continue
        fields = result.stdout.strip().split("|")
        if len(fields) != 7 or fields[0] != "/" + name or fields[5] != "family-photos" or fields[6] != service:
            raise StartupNotReady("An expected container belongs to another stack", permanent=True)
        if fields[3] == "true":
            raise StartupNotReady("A photo container was explicitly paused; leaving it unchanged", permanent=True)
        states[name] = {"running": fields[2] == "true", "health": fields[4]}
    return states

def ready(states):
    return all(item["running"] and item["health"] in ("healthy", "none") for item in states.values())

def attempt(*, check_only=False):
    local_storage()
    private_environment()
    if run(DOCKER + ["info", "--format", "{{.ServerVersion}}" ]).returncode:
        raise StartupNotReady("Local Docker daemon is not available")
    readonly_source()
    states = container_states()
    if ready(states):
        return {"action": "none", "containers": states}
    if check_only:
        raise StartupNotReady("Photo containers are not all running and healthy")
    if all(item["running"] for item in states.values()):
        raise StartupNotReady("Waiting for existing photo containers to become healthy")
    local_storage()
    result = run(DOCKER + ["compose", "--env-file", str(COMPOSE_ENV), "--file", str(BASE / "compose.yaml"),
                          "up", "--detach", "--no-recreate", "--wait", "--wait-timeout", "90"], timeout=120)
    if result.returncode:
        raise StartupNotReady(f"Compose could not start the existing stack (exit {result.returncode})")
    states = container_states()
    if not ready(states):
        raise StartupNotReady("Photo containers have not become healthy")
    return {"action": "started-existing-stack", "containers": states}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true", help="read-only checks; never invoke compose up")
    args = parser.parse_args()
    delays = [0] if args.check_only else BACKOFF
    for index, delay in enumerate(delays, 1):
        if delay:
            time.sleep(delay)
        try:
            report("ready", **attempt(check_only=args.check_only))
            return 0
        except StartupNotReady as error:
            report("blocked", attempt=index, reason=str(error), permanent=error.permanent)
            if error.permanent:
                return 78
        except (OSError, subprocess.TimeoutExpired) as error:
            report("blocked", attempt=index, reason=type(error).__name__, permanent=False)
    report("retry-batch-finished", attempts=len(delays))
    return 1

if __name__ == "__main__":
    sys.exit(main())
