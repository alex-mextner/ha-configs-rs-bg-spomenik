# Copyright (C) 2026 alex-mextner
"""Build the pinned official YouTube playback and personal-section repairs in CI."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import traceback
import zipfile
import zlib
from datetime import UTC, datetime
from pathlib import Path

UPSTREAM_URL = (
    "https://github.com/anxdpanic/plugin.video.youtube/releases/download/"
    "v7.4.4/plugin.video.youtube-7.4.4.zip"
)
UPSTREAM_SHA256 = "2baa7f389816e961f2a509f639c5788ea1a8f9ce95bcd551916bb34df82e2da3"
UPSTREAM_PR = "https://github.com/anxdpanic/plugin.video.youtube/pull/1482"
UPSTREAM_COMMIT = "3d9cd07dcb7e476362adc8fcfb7aa585fbd3d9ec"
TARGET = (
    "plugin.video.youtube/resources/lib/youtube_plugin/youtube/client/request_client.py"
)
BEFORE_SHA256 = "816df34a46408456e4f3e95a24c6f4d8c3d267dfd737dfba9a2a3194c42aec0e"
AFTER_SHA256 = "37cde90c2e01c629d1c20809f17110fba5ef8c19d0d1aa6b7236a645f52b30da"
BEFORE = "            '_auth_type': 'vr',\n            '_use_subtitles': False,\n"
AFTER = (
    "            '_auth_type': 'vr',\n"
    "            '_use_adaptive': False,\n"
    "            '_use_subtitles': False,\n"
)

NOTICE_ANCHOR = "    See LICENSES/GPL-2.0-only for more information.\n"
CHANGE_NOTICE = (
    "    Local modifications 2026-11-29: exclude Android VR from generated DASH\n"
    "    manifests following upstream PR #1482; return the caller default when\n"
    "    a first-match JSON traversal is exhausted. Authentication is unchanged.\n"
)
PARSER_BEFORE = (
    "                        return new_result\n\n"
    "                if isinstance(next_key, range_type):\n"
)
PARSER_AFTER = (
    "                        return new_result\n"
    "                    return default\n\n"
    "                if isinstance(next_key, range_type):\n"
)


SPECIALS_TARGET = (
    "plugin.video.youtube/resources/lib/youtube_plugin/youtube/helper/yt_specials.py"
)
SPECIALS_BEFORE_SHA256 = (
    "b98a3622b79c469918c18d249e0c51842b07913389cf5f790991c29749569e56"
)
SPECIALS_AFTER_SHA256 = (
    "60d2ef1c156fd810abbfa1bd61802ca9631d5a312ba2432ca9650d99fa384558"
)
SPECIALS_NOTICE = (
    "    Local modifications 2026-11-29: read ordinary subscripti"
    "ons from the\n"
    "    authenticated TV feed when no personal Data API key is c"
    "onfigured.\n"
)
SPECIALS_PATCHES = (
    (
        ("def _process_recommendations(provider, context, client):\n"),
        (
            "def _process_recommendations(provider, context, client,\n"
            "                             browse_id='FEwhat_to_watch',\n"
            "                             browse_paths=None):\n"
        ),
    ),
    (
        (
            "    browse_id = 'FEwhat_to_watch'\n"
            "    browse_client = 'tv'\n"
            "    browse_paths = client.JSON_PATHS['tv_shelf_horizontal']\n"
        ),
        (
            "    browse_client = 'tv'\n"
            "    if browse_paths is None:\n"
            "        browse_paths = client.JSON_PATHS['tv_shelf_horizonta"
            "l']\n"
        ),
    ),
    (
        (
            "    if feed_type not in _feed_types:\n"
            "        feed_type = 'videos'\n"
            "\n"
            "    with context.get_ui().create_progress_dialog(\n"
        ),
        (
            "    if feed_type not in _feed_types:\n"
            "        feed_type = 'videos'\n"
            "\n"
            "    if (client.logged_in and not client.v3_api_available()\n"
            "            and not filtered and feed_type == 'videos'):\n"
            "        browse_paths = dict(client.JSON_PATHS['tv_shelf_hori"
            "zontal'])\n"
            "        secondary_nav = (\n"
            "            'contents', 'tvBrowseRenderer', 'content',\n"
            "            'tvSecondaryNavRenderer', 'sections', slice(None"
            "), None,\n"
            "            'tvSecondaryNavSectionRenderer', 'tabs', slice(N"
            "one), None,\n"
            "            'tabRenderer', 'content',\n"
            "        )\n"
            "        for name in ('items', 'continuation'):\n"
            "            original_path = browse_paths[name]\n"
            "            browse_paths[name] = ((\n"
            "                original_path,\n"
            "                secondary_nav + original_path[3:],\n"
            "            ),)\n"
            "        return _process_recommendations(\n"
            "            provider, context, client,\n"
            "            browse_id='FEsubscriptions',\n"
            "            browse_paths=browse_paths,\n"
            "        )\n"
            "\n"
            "    with context.get_ui().create_progress_dialog(\n"
        ),
    ),
    (
        ("    See LICENSES/GPL-2.0-only for more information.\n"),
        (
            "    See LICENSES/GPL-2.0-only for more information.\n"
            "\n"
            "    Local modifications 2026-11-29: read ordinary subscripti"
            "ons from the\n"
            "    authenticated TV feed when no personal Data API key is c"
            "onfigured.\n"
        ),
    ),
)


def digest(data: bytes) -> str:
    """Return a content identifier for public upstream source or artifacts."""
    return hashlib.sha256(data).hexdigest()


def repaired_source(data: bytes) -> bytes:
    """Require the pinned preimage, both exact fixes and the dated change notice."""
    if digest(data) != BEFORE_SHA256:
        message = "The installed-source preimage is not the pinned 7.4.4 release"
        raise ValueError(message)
    source = data.decode("utf-8")
    if source.count(BEFORE) != 1:
        message = "The Android VR profile anchor is not unique"
        raise ValueError(message)
    source = source.replace(BEFORE, AFTER, 1)
    if source.count(PARSER_BEFORE) != 1:
        message = "The first-match traversal anchor is not unique"
        raise ValueError(message)
    source = source.replace(PARSER_BEFORE, PARSER_AFTER, 1)
    if source.count(NOTICE_ANCHOR) != 1:
        message = "The license notice anchor is not unique"
        raise ValueError(message)
    result = source.replace(
        NOTICE_ANCHOR, NOTICE_ANCHOR + "\n" + CHANGE_NOTICE, 1
    ).encode("utf-8")
    if digest(result) != AFTER_SHA256:
        message = (
            "The repaired source differs from the reviewed fixes and change notice"
        )
        raise ValueError(message)
    return result


def repaired_specials_source(data: bytes) -> bytes:
    """Require exact subscription routing changes and the dated GPL notice."""
    if digest(data) != SPECIALS_BEFORE_SHA256:
        message = "Subscriptions helper is not the pinned 7.4.4 release"
        raise ValueError(message)
    source = data.decode("utf-8")
    for before, after in SPECIALS_PATCHES:
        if source.count(before) != 1:
            message = "A subscription routing source anchor is not unique"
            raise ValueError(message)
        source = source.replace(before, after, 1)
    result = source.encode("utf-8")
    if digest(result) != SPECIALS_AFTER_SHA256:
        message = "Subscriptions helper differs from the reviewed repair"
        raise ValueError(message)
    return result


def build(source_zip: Path, output_directory: Path) -> dict[str, object]:
    """Preserve every other archive member and all upstream license bytes."""
    original_bytes = source_zip.read_bytes()
    if digest(original_bytes) != UPSTREAM_SHA256:
        message = "Upstream release archive checksum mismatch"
        raise ValueError(message)
    output_directory.mkdir(parents=True, exist_ok=True)
    destination = (
        output_directory / "plugin.video.youtube-7.4.4-local-repair-20261129.zip"
    )
    if destination.exists():
        message = "Refusing to overwrite an existing repair artifact"
        raise FileExistsError(message)
    with zipfile.ZipFile(io.BytesIO(original_bytes)) as original:
        names = original.namelist()
        if len(names) != len(set(names)):
            message = "The release contains duplicate archive members"
            raise ValueError(message)
        original.read("plugin.video.youtube/LICENSES/GPL-2.0-only")
        changed = {
            TARGET: repaired_source(original.read(TARGET)),
            SPECIALS_TARGET: repaired_specials_source(original.read(SPECIALS_TARGET)),
        }
        with zipfile.ZipFile(destination, "x") as repaired:
            repaired.comment = original.comment
            for entry in original.infolist():
                repaired.writestr(
                    entry, changed.get(entry.filename, original.read(entry))
                )
    receipt = {
        "upstream_url": UPSTREAM_URL,
        "upstream_archive_sha256": UPSTREAM_SHA256,
        "upstream_pr": UPSTREAM_PR,
        "upstream_commit": UPSTREAM_COMMIT,
        "license": "GPL-2.0-only",
        "local_change_date": "2026-11-29",
        "local_change_notice": CHANGE_NOTICE.strip(),
        "python_version": sys.version,
        "zlib_runtime_version": zlib.ZLIB_RUNTIME_VERSION,
        "changed_members": [name for name in names if name in changed],
        "member_sha256s": {
            TARGET: AFTER_SHA256,
            SPECIALS_TARGET: SPECIALS_AFTER_SHA256,
        },
        "subscription_change_notice": SPECIALS_NOTICE.strip(),
        "before_sha256": BEFORE_SHA256,
        "after_sha256": AFTER_SHA256,
        "artifact_name": destination.name,
        "artifact_sha256": digest(destination.read_bytes()),
        "scope": (
            "Exclude Android VR DASH; preserve scalar first-match defaults "
            "and authentication; read ordinary subscriptions without a personal API key"
        ),
    }
    (output_directory / "repair-provenance.json").write_text(
        json.dumps(receipt, indent=2) + "\n", encoding="utf-8"
    )
    return receipt


def main() -> None:
    """Build a private candidate artifact; deployment is a separate guarded action."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-zip", required=True, type=Path)
    parser.add_argument("--output-directory", required=True, type=Path)
    arguments = parser.parse_args()
    os.umask(0o077)
    started = time.monotonic()
    with tempfile.NamedTemporaryFile(
        mode="w", prefix="kodi-youtube-repair-builder-", suffix=".log", delete=False
    ) as log:
        event = {
            "at": datetime.now(UTC).isoformat(),
            "stage": "start",
            "command": "build_pinned_official_youtube_repair",
            "private_log": log.name,
        }
        log.write(json.dumps(event) + "\n")
        log.flush()
        print(json.dumps(event), file=sys.stderr, flush=True)  # noqa: T201 - keep machine-readable stdout for the artifact receipt.
        return_code = 1
        try:
            receipt = build(arguments.source_zip, arguments.output_directory)
            log.write(json.dumps(receipt, indent=2) + "\n")
            print(json.dumps(receipt))  # noqa: T201 - intentional artifact receipt on this CLI.
            return_code = 0
        except Exception as error:
            failure = {
                "at": datetime.now(UTC).isoformat(),
                "stage": "failure",
                "error_type": type(error).__name__,
                "errno": getattr(error, "errno", None),
                "trace": [
                    {
                        "file": Path(frame.filename).name,
                        "line": frame.lineno,
                        "function": frame.name,
                    }
                    for frame in traceback.extract_tb(error.__traceback__)
                ],
            }
            log.write(json.dumps(failure) + "\n")
            log.flush()
            print(json.dumps(failure), file=sys.stderr, flush=True)  # noqa: T201 - sanitized error detail; no source contents or credential values.
            raise
        finally:
            completion = {
                "at": datetime.now(UTC).isoformat(),
                "stage": "complete",
                "return_code": return_code,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "private_log": log.name,
            }
            log.write(json.dumps(completion) + "\n")
            log.flush()
            print(json.dumps(completion), file=sys.stderr, flush=True)  # noqa: T201 - report completion and the private log on success or failure.


if __name__ == "__main__":
    main()
