#!/usr/bin/env python3
"""
Deploy recorded integration pins after cloning or from Git checkout/merge hooks.

Missing submodules require explicit --initialize. Existing checkouts and deployments
must match their pins; local patches and hook managers are never overwritten.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from ha_submodule_update import (
    Termination,
    UpdateInterruptedError,
    checked_ref,
    git,
    install,
    interrupted,
    run_as_owner,
)


def changed_pins(root: Path, previous_revision: str | None) -> set[str]:
    """Submodule paths whose pin differs from the previous parent revision."""
    if not previous_revision:
        msg = "Changed-only sync needs the previous parent revision"
        raise RuntimeError(msg)
    checked_ref(previous_revision)
    return set(
        git(
            root,
            "diff",
            "--ignore-submodules=none",
            "--name-only",
            previous_revision,
            "HEAD",
            "--",
            "submodules/",
        ).splitlines()
    )


def select_policies(
    policies: dict, target: str | None, changed: set[str] | None
) -> list[tuple[str, dict]]:
    """Policies matching the target (all by default) and, if given, a changed pin."""
    selected = []
    for domain, policy in policies.items():
        if not isinstance(policy, dict):
            msg = f"Invalid policy for {domain}"
            raise RuntimeError(msg)  # noqa: TRY004 - policy errors stay RuntimeError
        subpath = policy["submodule"]
        if changed is not None and subpath not in changed:
            continue
        if target is None or target in (domain, subpath, Path(subpath).name):
            selected.append((domain, policy))
    return selected


def install_one(  # noqa: PLR0913 - mirrors the keyword set of install()
    root: Path,
    domain: str,
    policy: dict,
    ha_version: str,
    previous_revision: str | None,
    *,
    initialize: bool,
) -> dict:
    """Install one integration at its recorded pin, cloning it first if allowed."""
    subpath = policy["submodule"]
    checkout = (root / subpath).resolve()
    if not checkout.is_relative_to(root / "submodules"):
        msg = "Submodule path is outside the configured root"
        raise RuntimeError(msg)
    if not (checkout / ".git").exists():
        if not initialize:
            msg = f"{domain}: submodule is missing; rerun with --initialize"
            raise RuntimeError(msg)
        git(root, "submodule", "update", "--init", "--", subpath)
    return install(
        root=root,
        domain=domain,
        repository=policy["repository"],
        ref="HEAD",
        ha_version=ha_version,
        pinned=True,
        previous_revision=previous_revision,
    )


def setup(  # noqa: PLR0913 - public entry point with stable signature
    root: Path,
    target: str | None,
    ha_version: str | None,
    initialize: bool,  # noqa: FBT001 - positional API kept for existing callers
    previous_revision: str | None = None,
    changed_only: bool = False,  # noqa: FBT001, FBT002 - positional API kept
) -> list[dict]:
    """Install every selected integration at its recorded pin."""
    policies = json.loads((root / "integration-sources.json").read_text())
    if not isinstance(policies, dict) or not policies:
        msg = "Integration policies must be a nonempty mapping"
        raise RuntimeError(msg)
    changed = changed_pins(root, previous_revision) if changed_only else None
    selected = select_policies(policies, target, changed)
    if not selected and changed is not None:
        return []
    if not selected:
        msg = f"Unknown integration target: {target}"
        raise RuntimeError(msg)
    if not ha_version:
        msg = (
            "Supply --ha-version or HA_VERSION (or a checkout .HA_VERSION) "
            "for compatibility checks"
        )
        raise RuntimeError(msg)
    results = []
    failures = []
    for domain, policy in selected:
        if Termination.pending:
            msg = (
                "Update interrupted after a completed transaction; "
                f"not deployed: {domain} and any later integrations"
            )
            raise UpdateInterruptedError(msg)
        try:
            results.append(
                install_one(
                    root,
                    domain,
                    policy,
                    ha_version,
                    previous_revision,
                    initialize=initialize,
                )
            )
        except Exception as exc:  # noqa: BLE001 - every integration failure is collected
            # One broken integration must not leave the rest of the pins undeployed.
            text = str(exc)
            failures.append(
                text if text.startswith(f"{domain}:") else f"{domain}: {text}"
            )
    if failures:
        raise RuntimeError("; ".join(failures))
    return results


def install_secret_scanner(root: Path, source: Path) -> Path:
    """Provision the host scanner for the existing container commit gate."""
    source = source.resolve()
    try:
        probe = subprocess.run(  # noqa: S603 - fixed argv, operator-supplied scanner
            [str(source), "version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        msg = "A working host gitleaks binary is required"
        raise RuntimeError(msg) from exc
    target = root / ".tools/bin/gitleaks"
    target.parent.mkdir(parents=True, exist_ok=True)
    checksum = hashlib.sha256(source.read_bytes()).hexdigest()
    if source != target.resolve():
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temporary:
            staged = Path(temporary.name)
        try:
            shutil.copy2(source, staged)
            staged.chmod(0o755)
            staged.replace(target)
        finally:
            staged.unlink(missing_ok=True)
    (target.parent / "gitleaks.json").write_text(
        json.dumps({"version": probe.stdout.strip(), "sha256": checksum}, indent=2)
    )
    return target


def install_hooks(root: Path) -> None:
    """Respect an existing global or local hook manager instead of shadowing it."""
    active = git(root, "config", "--get", "core.hooksPath", optional=True)
    if active == ".githooks":
        return
    raw = Path(git(root, "rev-parse", "--path-format=absolute", "--git-path", "hooks"))
    existing = raw.exists() and any(
        p.is_file() and os.access(p, os.X_OK) and not p.name.endswith(".sample")
        for p in raw.iterdir()
    )
    if active or existing:
        msg = (
            "Existing Git hooks detected; add .githooks/post-checkout and "
            "post-merge to that manager without replacing it"
        )
        raise RuntimeError(msg)
    git(root, "config", "--local", "core.hooksPath", ".githooks")


def main() -> int:
    """Parse CLI arguments and run integration setup."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", type=Path, default=Path(__file__).resolve().parents[1]
    )
    parser.add_argument(
        "--target",
        help="Domain, submodule name, or policy submodule path; default: all",
    )
    parser.add_argument(
        "--ha-version",
        default=os.environ.get("HA_VERSION"),
        help="Running HA version; defaults to HA_VERSION or checkout .HA_VERSION",
    )
    parser.add_argument(
        "--initialize",
        action="store_true",
        help="Fetch missing submodules at recorded pins, never remote branch tips",
    )
    parser.add_argument(
        "--install-hooks",
        action="store_true",
        help="Enable tracked hooks only if no other hook manager is configured",
    )
    parser.add_argument(
        "--gitleaks",
        type=Path,
        help="Provision this host scanner for container commit hooks",
    )
    parser.add_argument(
        "--previous-revision",
        help="Previous parent Git revision supplied by checkout/merge hooks",
    )
    parser.add_argument(
        "--changed-only",
        action="store_true",
        help="Sync only submodule pins changed from the previous revision",
    )
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupted)
    try:
        root = args.root.resolve()
        run_as_owner(root)
        version_file = root / ".HA_VERSION"
        version = args.ha_version or (
            version_file.read_text().strip() if version_file.is_file() else None
        )
        if args.gitleaks:
            install_secret_scanner(root, args.gitleaks)
        if args.install_hooks:
            install_hooks(root)
        print(  # noqa: T201 - CLI output
            json.dumps(
                setup(
                    root,
                    args.target,
                    version,
                    args.initialize,
                    args.previous_revision,
                    args.changed_only,
                ),
                indent=2,
            )
        )
    except (Exception, UpdateInterruptedError) as exc:  # noqa: BLE001 - CLI reports every failure and exits 1
        print(f"Integration setup failed: {exc}", file=sys.stderr)  # noqa: T201
        return 1
    else:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
