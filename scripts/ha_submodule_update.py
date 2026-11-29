"""
Transactional Git installer reached by HACS Update or pinned clone setup.

Policies protect fork patches; Git hooks must pass before the pin is accepted.
Deployment rollback never reads or writes HA .storage.
"""

from __future__ import annotations

import argparse
import fcntl
import io
import json
import os
import pwd
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, overload
from uuid import uuid4

# Resolved once, before any PATH change: a checkout's files never choose Git.
GIT = shutil.which("git") or "git"


class UpdateInterruptedError(BaseException):
    """SIGTERM before the transaction; no `except Exception` may swallow it."""


class Termination:
    """SIGTERM policy: abort while nothing is changed, hold during a transaction."""

    deferred = False
    pending = False


def interrupted(_signum: int, _frame: object) -> None:
    """Abort while nothing is changed; never interrupt Git and file moves halfway."""
    if Termination.deferred:
        # Remembered, so a multi-integration run stops after this transaction.
        Termination.pending = True
        return
    msg = "Update interrupted; the deployment was not changed"
    raise UpdateInterruptedError(msg)


def defer_termination() -> None:
    """Hold SIGTERM from the first checkout; only commit and rollback remain."""
    Termination.deferred = True


def release_termination() -> None:
    """Re-enable aborting: the transaction is committed or rolled back."""
    Termination.deferred = False


def git_environment() -> dict[str, str]:
    """Environment for Git without the repository variables a hook exports."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    # Git exports repository-local variables to hooks. A nested -C must not
    # reuse the parent merge's temporary index or object database.
    for key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_PREFIX",
    ):
        env.pop(key, None)
    return env


def scanner_directory(path: Path) -> Path | None:
    """Return the provisioned scanner directory, never one inside a submodule."""
    tools = path / ".tools/bin"
    if not (tools / "gitleaks").is_file():
        return None
    # A submodule's tree is third-party content and must never extend the
    # executable search path; Git itself knows whether this is one.
    superproject = subprocess.run(  # noqa: S603 - fixed git argv, no shell
        [GIT, "-C", str(path), "rev-parse", "--show-superproject-working-tree"],
        capture_output=True,
        text=True,
        timeout=30,
        env=git_environment(),
        check=False,
    )
    return None if superproject.stdout.strip() else tools


@overload
def git(
    path: Path, *args: str, binary: Literal[True], optional: Literal[False] = False
) -> bytes: ...


@overload
def git(
    path: Path, *args: str, binary: Literal[True], optional: Literal[True]
) -> bytes | None: ...


@overload
def git(
    path: Path,
    *args: str,
    binary: Literal[False] = False,
    optional: Literal[False] = False,
) -> str: ...


@overload
def git(
    path: Path, *args: str, binary: Literal[False] = False, optional: Literal[True]
) -> str | None: ...


def git(
    path: Path, *args: str, binary: bool = False, optional: bool = False
) -> str | bytes | None:
    """Run Git in a sanitized environment and return stripped text or raw bytes."""
    env = git_environment()
    tools = scanner_directory(path)
    if tools:
        env["PATH"] = str(tools) + os.pathsep + env.get("PATH", os.defpath)
    command = [
        GIT,
        "-c",
        "user.name=Home Assistant",
        "-c",
        "user.email=homeassistant@localhost",
        "-C",
        str(path),
        *args,
    ]
    try:
        result = subprocess.run(  # noqa: S603 - fixed git argv, no shell
            command,
            capture_output=True,
            text=not binary,
            timeout=120,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        msg = f"Git {args[0]} timed out after {exc.timeout:.0f}s"
        raise RuntimeError(msg) from exc
    if result.returncode:
        if optional:
            return None
        detail = result.stderr.decode(errors="replace") if binary else result.stderr
        msg = f"Git {args[0]} failed: {detail.strip()}"
        raise RuntimeError(msg)
    return result.stdout if binary else result.stdout.strip()


def checked_ref(ref: str) -> str:
    """Reject refs that could be parsed as options or escape the ref namespace."""
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/+-]*", ref)
        or ".." in ref
        or ref.endswith("/")
    ):
        msg = "Invalid update ref"
        raise RuntimeError(msg)
    return ref


def version_tuple(version: str) -> tuple[int, ...]:
    """Parse the leading numeric components of a Home Assistant version."""
    match = re.match(r"v?(\d+(?:\.\d+)*)", version)
    if not match:
        msg = f"Unrecognized Home Assistant version: {version}"
        raise RuntimeError(msg)
    return tuple(int(part) for part in match[1].split("."))


def verify_deployed(
    root: Path, submodule: Path, domain: str, revision: str, persistent: str | None
) -> None:
    """Preserve local deployment patches instead of silently replacing them."""
    deployed = root / "custom_components" / domain
    component = f"custom_components/{domain}"
    if not deployed.exists():
        return
    if (
        deployed.is_symlink()
        and deployed.resolve() != (submodule / component).resolve()
    ):
        msg = "The deployed symlink does not point to its declared submodule"
        raise RuntimeError(msg)
    archive = git(
        submodule, "archive", "--format=tar", revision, component, binary=True
    )
    tracked = set()
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            relative = Path(member.name).relative_to(component)
            tracked.add(relative.as_posix())
            target = deployed / relative
            content = tar.extractfile(member)
            if content is None:
                msg = f"Archive has no content for {relative}"
                raise RuntimeError(msg)
            if not target.is_file() or target.read_bytes() != content.read():
                msg = (
                    f"{domain}: deployed local changes in {relative}; "
                    "commit patches in the source first"
                )
                raise RuntimeError(msg)
    for directory, subdirs, filenames in os.walk(deployed):
        subdirs[:] = [name for name in subdirs if name != "__pycache__"]
        for name in filenames:
            relative = (Path(directory) / name).relative_to(deployed)
            if name.endswith(".pyc") or relative.as_posix() in tracked:
                continue
            if persistent and relative.is_relative_to(Path(persistent)):
                continue
            msg = (
                f"{domain}: untracked deployed file {relative}; "
                "preserve it before updating"
            )
            raise RuntimeError(msg)


def roll_back(
    submodule: Path, before: str, deployed: Path, backup: Path, *, replaced: bool
) -> list[str]:
    """Restore the deployment first, then the checkout; no step skips the other."""
    problems = []
    original = backup / "original"
    try:
        if replaced:
            deployed.replace(backup / "failed-deployment")
        if original.exists() or original.is_symlink():
            original.replace(deployed)
    except OSError as exc:
        problems.append(f"deployment: {exc}")
    try:
        git(submodule, "checkout", "--detach", before)
    except RuntimeError as exc:
        problems.append(f"checkout: {exc}")
    return problems


def install(  # noqa: C901, PLR0913, PLR0912, PLR0915 - existing transactional flow
    *,
    root: Path,
    domain: str,
    repository: str,
    ref: str,
    ha_version: str,
    pinned: bool = False,
    previous_revision: str | None = None,
) -> dict:
    """Deploy the requested integration revision transactionally with rollback."""
    root = Path(root).resolve()
    policies_path = root / "integration-sources.json"
    if not policies_path.is_file():
        return {"managed": False}
    policies = json.loads(policies_path.read_text())
    policy = policies.get(domain)
    if not policy:
        deployed = root / "custom_components" / domain
        if deployed.is_symlink() and deployed.resolve().is_relative_to(
            root / "submodules"
        ):
            msg = "Submodule integration is missing an explicit update policy"
            raise RuntimeError(msg)
        return {"managed": False}
    if not re.fullmatch(r"[a-z][a-z0-9_]*", domain):
        msg = "Invalid integration domain"
        raise RuntimeError(msg)
    approved = {
        str(name).lower() for name in [policy["repository"], *policy.get("aliases", [])]
    }
    if repository.lower() not in approved:
        msg = f"Unapproved repository for protected integration {domain}"
        raise RuntimeError(msg)
    checked_ref(ref)
    subpath = policy["submodule"]
    submodule = (root / subpath).resolve()
    if not submodule.is_relative_to(root / "submodules") or not submodule.is_dir():
        msg = "Submodule path is absent or outside the configured root"
        raise RuntimeError(msg)
    config_path = git(
        root, "config", "-f", ".gitmodules", "--get", f"submodule.{subpath}.path"
    )
    url = git(root, "config", "-f", ".gitmodules", "--get", f"submodule.{subpath}.url")
    if config_path != subpath or not url or url.startswith("-"):
        msg = "Submodule does not match .gitmodules"
        raise RuntimeError(msg)
    with (root / ".ha-submodule-updates.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            msg = "Another submodule update is running; retry after it finishes"
            raise RuntimeError(msg) from exc
        if git(submodule, "status", "--porcelain", "--untracked-files=no"):
            msg = (
                f"{domain}: submodule is dirty; preserve or commit local patches first"
            )
            raise RuntimeError(msg)
        if git(
            root,
            "diff",
            "--cached",
            "--ignore-submodules=none",
            "--name-only",
            "--",
            subpath,
        ):
            msg = "Submodule pointer has staged work; refusing to overwrite it"
            raise RuntimeError(msg)
        before = git(submodule, "rev-parse", "HEAD")
        recorded = git(root, "rev-parse", f"HEAD:{subpath}")
        baseline = before
        permitted = {recorded}
        if pinned and previous_revision:
            checked_ref(previous_revision)
            previous_pin = git(
                root, "rev-parse", f"{previous_revision}:{subpath}", optional=True
            )
            if previous_pin:
                permitted.add(previous_pin)
                if not (root / "custom_components" / domain).is_symlink():
                    baseline = previous_pin
        if pinned and before not in permitted:
            msg = (
                f"{domain}: checkout differs from the recorded pin; "
                "commit or restore it before syncing"
            )
            raise RuntimeError(msg)
        commit_version = (
            not pinned and re.fullmatch(r"[0-9a-fA-F]{7,40}", ref) is not None
        )
        requested_ref = policy.get("branch", "main") if commit_version else ref
        selected = (
            before
            if pinned
            else checked_ref(policy.get("protected_branch", requested_ref))
        )
        is_branch = (
            selected == policy.get("branch", "main") or "protected_branch" in policy
        )
        fetch_ref = ("refs/heads/" if is_branch else "refs/tags/") + selected
        if pinned:
            target = recorded
        else:
            git(submodule, "fetch", "--no-tags", url, fetch_ref)
            target = git(submodule, "rev-parse", "FETCH_HEAD^{commit}")
            if commit_version and not target.lower().startswith(ref.lower()):
                msg = (
                    "The requested commit is no longer the approved branch head; "
                    "refresh HACS and retry"
                )
                raise RuntimeError(msg)
        hacs_text = git(submodule, "show", target + ":hacs.json", optional=True)
        metadata = json.loads(hacs_text) if hacs_text else {}
        minimum = metadata.get("homeassistant")
        if minimum and version_tuple(ha_version) < version_tuple(str(minimum)):
            msg = f"{domain} requires Home Assistant {minimum}; running {ha_version}"
            raise RuntimeError(msg)
        # A hook or explicit transition can be repeated after deployment already
        # reached the new pin. Accept either exact baseline, never arbitrary drift.
        if baseline != before:
            try:
                verify_deployed(
                    root,
                    submodule,
                    domain,
                    before,
                    metadata.get("persistent_directory"),
                )
                baseline = before
            except RuntimeError:
                verify_deployed(
                    root,
                    submodule,
                    domain,
                    baseline,
                    metadata.get("persistent_directory"),
                )
        else:
            verify_deployed(
                root, submodule, domain, baseline, metadata.get("persistent_directory")
            )
        component_path = f"custom_components/{domain}"
        archive = git(
            submodule, "archive", "--format=tar", target, component_path, binary=True
        )
        with tempfile.TemporaryDirectory(prefix=".ha-update-", dir=root) as temporary:
            staging = Path(temporary)
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                tar.extractall(staging, filter="data")
            source = staging / component_path
            manifest = json.loads((source / "manifest.json").read_text())
            if manifest.get("domain") != domain or not manifest.get("version"):
                msg = "Target manifest domain/version is invalid"
                raise RuntimeError(msg)
            if (
                not pinned
                and not commit_version
                and policy.get("protected_branch")
                and re.match(r"^v?[0-9]", ref)
                and str(manifest["version"]).lstrip("v") != ref.lstrip("v")
            ):
                msg = (
                    "Protected fork does not contain the requested release; "
                    "update the fork first"
                )
                raise RuntimeError(msg)
            for file in source.rglob("*"):
                if file.is_symlink():
                    msg = "Integration archive contains unsupported symbolic links"
                    raise RuntimeError(msg)
                if file.is_file() and file.suffix == ".py":
                    compile(file.read_bytes(), str(file), "exec")
            for required in policy.get("required_files", []):
                if not (source / required).is_file():
                    msg = f"Protected fork patch is missing: {required}"
                    raise RuntimeError(msg)
            deployed = root / component_path
            persistent = metadata.get("persistent_directory")
            if persistent:
                relative = Path(persistent)
                if relative.is_absolute() or ".." in relative.parts:
                    msg = "Invalid persistent directory"
                    raise RuntimeError(msg)
                previous_data = deployed / relative
                if previous_data.is_dir():
                    shutil.copytree(
                        previous_data,
                        source / relative,
                        dirs_exist_ok=True,
                        symlinks=True,
                    )
            stamp = (
                datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
                + "-"
                + domain
                + "-"
                + uuid4().hex[:8]
            )
            backup = root / "backups/integration-updates" / stamp
            had_deployment = deployed.exists() or deployed.is_symlink()
            tracked_link = deployed.is_symlink() and git(
                root, "ls-files", "-s", "--", component_path
            ).startswith("120000 ")
            if (
                pinned
                and target == before
                and baseline == target
                and had_deployment
                and (not deployed.is_symlink() or tracked_link)
            ):
                return {
                    "managed": True,
                    "domain": domain,
                    "commit": target,
                    "version": str(manifest["version"]),
                    "unchanged": True,
                    "selected_ref": selected,
                    "requested_is_branch": True,
                }
            backup.mkdir(parents=True)
            if deployed.exists():
                shutil.copytree(
                    deployed,
                    backup / "deployed",
                    symlinks=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                )
            (backup / "transaction.json").write_text(
                json.dumps(
                    {
                        "domain": domain,
                        "before": before,
                        "target": target,
                        "requested_ref": ref,
                        "selected_ref": selected,
                    },
                    indent=2,
                )
            )
            original = backup / "original"
            replaced = False
            defer_termination()
            try:
                git(submodule, "checkout", "--detach", target)
                if not tracked_link:
                    if had_deployment:
                        deployed.replace(original)
                    deployed.parent.mkdir(parents=True, exist_ok=True)
                    source.replace(deployed)
                    replaced = True
                previous_pin = git(root, "rev-parse", f"HEAD:{subpath}")
                if previous_pin != target:
                    git(
                        root,
                        "commit",
                        "--only",
                        "-m",
                        f"Update {domain} to {manifest['version']} "
                        f"via HACS ({target[:12]})",
                        "--",
                        subpath,
                    )
            except Exception as error:
                problems = roll_back(
                    submodule, before, deployed, backup, replaced=replaced
                )
                if problems:
                    msg = (
                        "Rollback incomplete ("
                        + "; ".join(problems)
                        + f"); the previous deployment is kept in {backup}"
                    )
                    raise RuntimeError(msg) from error
                raise
            finally:
                release_termination()
            return {
                "managed": True,
                "domain": domain,
                "commit": target,
                "version": str(manifest["version"]),
                "selected_ref": selected,
                "requested_is_branch": pinned
                or commit_version
                or ref
                in {policy.get("branch", "main"), policy.get("protected_branch")},
                "backup": str(backup),
            }


def run_as_owner(root: Path) -> None:
    """Git and hooks run as the checkout owner with an accessible home in containers."""
    owner = root.stat()
    if os.geteuid() == 0 and owner.st_uid != 0:
        os.setgroups([])
        os.setgid(owner.st_gid)
        os.setuid(owner.st_uid)
    if os.geteuid() != owner.st_uid:
        msg = "Run integration setup as the checkout owner"
        raise RuntimeError(msg)
    try:
        home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    except KeyError:
        home = root.resolve()
    if not home.is_dir() or not os.access(home, os.W_OK | os.X_OK):
        home = root.resolve()
    os.environ["HOME"] = str(home)


def main() -> int:
    """Parse CLI arguments and run the transactional installer."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--domain", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--ha-version", required=True)
    parser.add_argument(
        "--pinned",
        action="store_true",
        help="Deploy the currently checked-out commit without fetching",
    )
    parser.add_argument(
        "--previous-revision",
        help="Previous parent Git revision for a pinned deployment transition",
    )
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, interrupted)
    try:
        run_as_owner(args.root)
        print(  # noqa: T201 - CLI output
            json.dumps(
                install(
                    root=args.root,
                    domain=args.domain,
                    repository=args.repository,
                    ref=args.ref,
                    ha_version=args.ha_version,
                    pinned=args.pinned,
                    previous_revision=args.previous_revision,
                )
            )
        )
    except (Exception, UpdateInterruptedError) as exc:  # noqa: BLE001 - CLI reports every failure and exits 1
        print(json.dumps({"error": str(exc)}), file=sys.stderr)  # noqa: T201
        return 1
    else:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
