# ruff: noqa: INP001 - Standalone script in a non-importable hyphenated directory.
"""Resolve the GUI profile without recreating an absent external volume."""

import os
from pathlib import Path


def filesystem_type(path: Path) -> str:
    """Return the filesystem type of the longest mount containing path."""
    resolved = path.resolve()
    matches = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields, filesystem = line.split(" - ", 1)
        mount = Path(fields.split()[4].replace("\\040", " "))
        if resolved.is_relative_to(mount):
            matches.append((len(str(mount)), filesystem.split()[0]))
    return max(matches, default=(0, "unknown"))[1]


def resolve_profile(
    persistent: Path, runtime: Path, *, ephemeral: bool = False
) -> Path:
    """Return the profile directory, refusing to recreate an absent volume."""
    if ephemeral:
        if not runtime.is_dir() or filesystem_type(runtime) != "tmpfs":
            msg = (
                "Temporary desktop profile requires an existing tmpfs runtime directory"
            )
            raise RuntimeError(msg)
        profile = runtime / "chatgpt-native-ha/profile"
        profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        profile.chmod(0o700)
        return profile
    if not persistent.is_dir() or not persistent.parent.parent.is_mount():
        msg = (
            "Persistent profile volume is absent; mount it or explicitly enable "
            "a temporary RAM profile"
        )
        raise RuntimeError(msg)
    return persistent


if __name__ == "__main__":
    print(  # noqa: T201 - CLI output is the result
        resolve_profile(
            Path(
                os.environ.get(
                    "CHATGPT_NATIVE_PROFILE",
                    "/run/media/ultra/WD500/ultra-work/chatgpt-native",
                )
            ),
            Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")),
            ephemeral=os.environ.get("CHATGPT_NATIVE_EPHEMERAL") == "1",
        )
    )
