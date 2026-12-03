# Copyright (c) 2026
"""Synthetic coverage for bounded Docker logging without deployment changes."""

from __future__ import annotations

import importlib.util
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

SOURCE = (
    Path(__file__).resolve().parents[1]
    / "machines/bot-logging/configure_docker_logging.py"
)
SPEC = importlib.util.spec_from_file_location("configure_docker_logging", SOURCE)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
FIXTURE = """# operator notes stay byte-identical
services:
  bot:
    image: fixture-bot:latest
    environment:
      BOT_TOKEN: '${BOT_TOKEN}' # credential reference
    volumes: ['./data:/app/data']
  bot-main:
    image: fixture-main:latest
    command: ['--keep', 'fixture-sensitive-text']
  bge-server:
    image: fixture-bge:latest
    volumes: ['models:/models']
  op-api:
    image: unrelated:latest
    environment: {TOKEN: 'fixture-never-print-this'}
volumes:
  models:
networks:
  default:
"""


class DockerLoggingTests(unittest.TestCase):
    """Keep unrelated service configuration and historical sources intact."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.compose = self.root / "docker-compose.yml"
        self.compose.write_text(FIXTURE)
        self.compose.chmod(0o640)

    def test_only_the_three_verified_services_receive_bounds(self) -> None:
        text = MODULE.render(FIXTURE, tuple(MODULE.TARGETS))
        before, after = yaml.safe_load(FIXTURE), yaml.safe_load(text)
        for name in MODULE.TARGETS:
            logging = after["services"][name].pop("logging")
            self.assertEqual(
                logging,
                {
                    "driver": "json-file",
                    "options": {"max-size": "50m", "max-file": "5"},
                },
            )
        self.assertEqual(after, before)
        self.assertIn("      BOT_TOKEN: '${BOT_TOKEN}' # credential reference", text)
        self.assertIn("    environment: {TOKEN: 'fixture-never-print-this'}", text)
        self.assertTrue(text.startswith("# operator notes stay byte-identical\n"))

    def test_rendering_is_byte_idempotent(self) -> None:
        text = MODULE.render(FIXTURE, tuple(MODULE.TARGETS))
        self.assertEqual(MODULE.render(text, tuple(MODULE.TARGETS)), text)

    def test_existing_unrelated_logging_options_are_retained(self) -> None:
        source = FIXTURE.replace(
            "    image: fixture-bot:latest",
            "    image: fixture-bot:latest\n    logging:\n      driver: json-file\n      options:\n        labels: 'retain,label'\n        max-size: '2m'",
        )
        result = yaml.safe_load(MODULE.render(source, ("bot",)))
        self.assertEqual(
            result["services"]["bot"]["logging"]["options"],
            {"labels": "retain,label", "max-size": "50m", "max-file": "5"},
        )
        self.assertNotIn("logging", result["services"]["bot-main"])

    def test_unlisted_service_and_other_driver_are_refused(self) -> None:
        with self.assertRaises(MODULE.ConfigurationError):
            MODULE.render(FIXTURE, ("op-api",))
        source = FIXTURE.replace(
            "    image: fixture-bot:latest",
            "    image: fixture-bot:latest\n    logging: {driver: syslog}",
        )
        with self.assertRaises(MODULE.ConfigurationError):
            MODULE.render(source, ("bot",))

    def test_duplicate_target_keys_are_refused(self) -> None:
        source = FIXTURE.replace(
            "    image: fixture-bot:latest",
            "    image: fixture-bot:latest\n    logging: {}\n    logging: {}",
        )
        with self.assertRaises(MODULE.ConfigurationError):
            MODULE.render(source, ("bot",))

    def test_shared_logging_anchor_is_not_silently_rewritten(self) -> None:
        source = "x-logs: &logs {driver: json-file}\n" + FIXTURE.replace(
            "    image: fixture-bot:latest",
            "    image: fixture-bot:latest\n    logging: *logs",
        )
        with self.assertRaises(MODULE.ConfigurationError):
            MODULE.render(source, ("bot",))

    def test_apply_creates_private_exact_backup_and_preserves_file_mode(self) -> None:
        expected = MODULE.digest(FIXTURE.encode())
        result = MODULE.apply(
            self.compose,
            ("bot",),
            expected,
            self.root / "backups",
            validator=lambda _text: None,
        )
        backup = Path(result["backup"])
        self.assertEqual(backup.read_text(), FIXTURE)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(backup.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.compose.stat().st_mode), 0o640)
        self.assertTrue(result["changed"])
        current = self.compose.read_bytes()
        again = MODULE.apply(
            self.compose,
            ("bot",),
            MODULE.digest(current),
            self.root / "backups",
            validator=lambda _text: None,
        )
        self.assertFalse(again["changed"])
        self.assertEqual(list((self.root / "backups").rglob("*.yml")), [backup])

    def test_stale_hash_or_failed_validation_never_overwrites_source(self) -> None:
        with self.assertRaises(MODULE.ConfigurationError):
            MODULE.apply(
                self.compose,
                ("bot",),
                "0" * 64,
                self.root / "backups",
                validator=lambda _text: None,
            )

        def refuse(_text: str) -> None:
            reason = "invalid_compose"
            raise MODULE.ConfigurationError(reason)

        with self.assertRaises(MODULE.ConfigurationError):
            MODULE.apply(
                self.compose,
                ("bot",),
                MODULE.digest(FIXTURE.encode()),
                self.root / "backups",
                validator=refuse,
            )
        self.assertEqual(self.compose.read_text(), FIXTURE)
        self.assertFalse((self.root / "backups").exists())

    def test_concurrent_source_change_is_preserved(self) -> None:
        changed = FIXTURE + "# concurrent operator edit\n"

        def concurrent(_text: str) -> None:
            self.compose.write_text(changed)

        with self.assertRaises(MODULE.ConfigurationError):
            MODULE.apply(
                self.compose,
                ("bot",),
                MODULE.digest(FIXTURE.encode()),
                self.root / "backups",
                validator=concurrent,
            )
        self.assertEqual(self.compose.read_text(), changed)

    def test_source_symlinks_are_refused(self) -> None:
        link = self.root / "linked.yml"
        link.symlink_to(self.compose)
        with self.assertRaises((MODULE.ConfigurationError, OSError)):
            MODULE.apply(
                link,
                ("bot",),
                MODULE.digest(FIXTURE.encode()),
                self.root / "backups",
                validator=lambda _text: None,
            )
        self.assertEqual(self.compose.read_text(), FIXTURE)

    def test_cli_failure_has_private_sanitized_execution_log(self) -> None:
        self.compose.write_text("services: [fixture-never-print-this")
        result = subprocess.run(  # noqa: S603 - execute only this owned script with fixtures
            [sys.executable, str(SOURCE), "--compose", str(self.compose)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        match = re.search(r"execution_log=(/[^\s]+)", result.stderr)
        self.assertIsNotNone(match)
        path = Path(match.group(1))
        self.addCleanup(path.unlink, missing_ok=True)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertNotIn(
            "fixture-never-print-this", result.stdout + result.stderr + path.read_text()
        )
        self.assertIn("stage=finished", path.read_text())

    def test_backup_directory_sync_failure_preserves_original(self) -> None:
        real_fsync = os.fsync

        def fail_directory_sync(fd: int) -> None:
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                reason = "fixture_directory_sync_failed"
                raise OSError(reason)
            real_fsync(fd)

        with (
            patch.object(MODULE.os, "fsync", side_effect=fail_directory_sync),
            self.assertRaises(OSError),
        ):
            MODULE.apply(
                self.compose,
                ("bot",),
                MODULE.digest(FIXTURE.encode()),
                self.root / "backups",
                validator=lambda _text: None,
            )
        self.assertEqual(self.compose.read_text(), FIXTURE)
