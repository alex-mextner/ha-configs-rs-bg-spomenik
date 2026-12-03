# Copyright (c) 2026 Alex Mextner
"""Behavioral checks for private provisioning and the staged public boundary."""

from __future__ import annotations

import base64
import importlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PREPARE = ROOT / "scripts/prepare_esphome_secrets.py"
GUARD = ROOT / "scripts/check_esphome_secrets.py"
SSID = "fixture-only-network"
PASSWORD = "fixture-only-password"  # noqa: S105 - intentionally public test data.
SENTINEL = "PRIVATE-FIXTURE-MUST-NOT-APPEAR"


class ESPHomeSecurityTests(unittest.TestCase):
    """Exercise real files and staged Git blobs without production credentials."""

    def setUp(self) -> None:
        self.scratch = tempfile.TemporaryDirectory(prefix="esphome-security-test-")
        self.root = Path(self.scratch.name)
        self.logs: set[Path] = set()
        self.config_root = self.root / "config"
        (self.config_root / "libs").mkdir(parents=True)
        self.config = self.config_root / "node.yaml"
        self.config.write_text(
            "packages:\n  base: !include libs/base.yaml\n"
            "api:\n  encryption:\n    key: !secret toilet_presence_api_key\n",
            encoding="utf-8",
        )
        self.base = self.config_root / "libs/base.yaml"
        self.base.write_text(
            "esphome:\n  name: fixture-node\n"
            "wifi:\n  ssid: !secret wifi_ssid\n  password: !secret wifi_password\n"
            "ota:\n  - platform: esphome\n    encryption: {}\n",
            encoding="utf-8",
        )
        self.source = self.root / "source-secrets.yaml"
        self.source.write_text(
            yaml.safe_dump(
                {"wifi_ssid": SSID, "wifi_password": PASSWORD, "unused": SENTINEL}
            ),
            encoding="utf-8",
        )
        self.source.chmod(0o600)
        self.output = self.root / "private-node"

    def tearDown(self) -> None:
        for log in self.logs:
            # Exact paths returned by this test's own child processes.
            if log.parent.name.startswith(("esphome-prepare-", "esphome-guard-")):
                shutil.rmtree(log.parent)
        self.scratch.cleanup()

    def run_script(
        self, script: Path, *args: str, python_site: bool = True
    ) -> subprocess.CompletedProcess[str]:
        command = [sys.executable]
        if not python_site:
            command.append("-S")
        command.extend((str(script), *args))
        result = subprocess.run(  # noqa: S603 - fixed scripts, argument arrays, no shell.
            command,
            text=True,
            capture_output=True,
            check=False,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        for path in re.findall(
            r"^Log: (/tmp/[^\n]+/run\.log)$", result.stderr, re.MULTILINE
        ):
            self.logs.add(Path(path))
        return result

    def prepare(self, *extra: str) -> subprocess.CompletedProcess[str]:
        return self.run_script(
            PREPARE,
            "--config",
            str(self.config),
            "--source-secrets",
            str(self.source),
            "--output-dir",
            str(self.output),
            *extra,
        )

    def assert_private_output(self, result: subprocess.CompletedProcess[str]) -> None:
        visible = result.stdout + result.stderr
        for log in self.logs:
            self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(log.parent.stat().st_mode), 0o700)
            visible += log.read_text(encoding="utf-8")
        for value in (SSID, PASSWORD, SENTINEL):
            self.assertNotIn(value, visible)

    def test_log_retention_keeps_recent_completed_logs_and_unknown_content(
        self,
    ) -> None:
        sys.path.insert(0, str(ROOT))
        security = importlib.import_module("scripts.esphome_security")
        directories = []
        for index in range(22):
            directory = self.root / f"fixture-logs-{index:02}"
            directory.mkdir(mode=0o700)
            log = directory / "run.log"
            log.write_text(f"finished rc=0 elapsed=0s log={log}\n", encoding="utf-8")
            log.chmod(0o600)
            os.utime(log, (1000 + index, 1000 + index))
            directories.append(directory)
        unknown = self.root / "fixture-logs-unknown"
        unknown.mkdir(mode=0o700)
        (unknown / "notes.txt").write_text(SENTINEL, encoding="utf-8")
        linked = self.root / "fixture-logs-linked"
        linked.symlink_to(self.config_root, target_is_directory=True)
        security.prune_completed_logs(self.root, "fixture-logs")
        self.assertFalse(directories[0].exists())
        self.assertFalse(directories[1].exists())
        self.assertTrue(all(path.exists() for path in directories[2:]))
        self.assertEqual((unknown / "notes.txt").read_text(encoding="utf-8"), SENTINEL)
        self.assertTrue(linked.is_symlink())
        self.assertTrue(self.config.exists())

    def test_default_is_inventory_without_secret_output_or_destination(self) -> None:
        before = self.source.read_bytes()
        result = self.prepare()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("wifi_ssid: available", result.stderr)
        self.assertIn("toilet_presence_api_key: will generate", result.stderr)
        self.assertIn("Dry run", result.stderr)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.source.read_bytes(), before)
        self.assertTrue(self.logs)
        self.assert_private_output(result)

    def test_prepare_copies_only_referenced_secrets_and_config_graph(self) -> None:
        before = self.source.read_bytes()
        result = self.prepare("--prepare")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = yaml.safe_load(
            (self.output / "secrets.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(
            set(data), {"wifi_ssid", "wifi_password", "toilet_presence_api_key"}
        )
        self.assertEqual(data["wifi_ssid"], SSID)
        self.assertEqual(data["wifi_password"], PASSWORD)
        self.assertEqual(
            len(base64.b64decode(data["toilet_presence_api_key"], validate=True)), 32
        )
        self.assertEqual(
            (self.output / "node.yaml").read_bytes(), self.config.read_bytes()
        )
        self.assertEqual(
            (self.output / "libs/base.yaml").read_bytes(), self.base.read_bytes()
        )
        for path in [self.output, *self.output.rglob("*")]:
            self.assertEqual(
                stat.S_IMODE(path.stat().st_mode), 0o700 if path.is_dir() else 0o600
            )
        self.assertEqual(self.source.read_bytes(), before)
        self.assert_private_output(result)

    def test_source_location_ancestors_are_not_config_artifact_paths(self) -> None:
        nested = self.root / "esphome" / "build" / "source"
        shutil.copytree(self.config_root, nested)
        self.config = nested / "node.yaml"
        result = self.prepare("--prepare")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (self.output / "node.yaml").read_bytes(), self.config.read_bytes()
        )
        self.assert_private_output(result)

    def test_build_directory_inside_config_is_still_rejected(self) -> None:
        build = self.config_root / "build"
        build.mkdir()
        (build / "base.yaml").write_bytes(self.base.read_bytes())
        self.config.write_text(
            self.config.read_text().replace("libs/base.yaml", "build/base.yaml"),
            encoding="utf-8",
        )
        result = self.prepare("--prepare")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())
        self.assert_private_output(result)

    def test_existing_api_key_is_preserved(self) -> None:
        key = base64.b64encode(bytes(range(32))).decode("ascii")
        with self.source.open("a", encoding="utf-8") as stream:
            stream.write(f"toilet_presence_api_key: {key}\n")
        result = self.prepare("--prepare")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = yaml.safe_load(
            (self.output / "secrets.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(data["toilet_presence_api_key"], key)
        self.assertNotIn(key, result.stdout + result.stderr)

    def test_prepared_bundle_is_a_reusable_device_key_store(self) -> None:
        first = self.prepare("--prepare")
        self.assertEqual(first.returncode, 0, first.stderr)
        canonical = self.output / "secrets.yaml"
        original = canonical.read_bytes()
        self.source = canonical
        self.output = self.root / "next-private-build"
        second = self.prepare("--prepare")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual((self.output / "secrets.yaml").read_bytes(), original)
        self.assertEqual(canonical.read_bytes(), original)
        self.assertIn("future builds", first.stderr)
        self.assert_private_output(second)

    def test_cpp_include_is_relative_to_the_entrypoint(self) -> None:
        self.base.write_text(
            self.base.read_text(encoding="utf-8").replace(
                "  name: fixture-node\n",
                "  name: fixture-node\n  includes:\n    - shared.hpp\n",
            ),
            encoding="utf-8",
        )
        header = self.config_root / "shared.hpp"
        header.write_text("// Public fixture header\n", encoding="utf-8")
        result = self.prepare("--prepare")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.output / "shared.hpp").read_bytes(), header.read_bytes())

    def test_existing_destination_is_never_overwritten(self) -> None:
        self.output.mkdir(mode=0o700)
        existing = self.output / "secrets.yaml"
        existing.write_text(SENTINEL, encoding="utf-8")
        result = self.prepare("--prepare")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(existing.read_text(encoding="utf-8"), SENTINEL)
        self.assert_private_output(result)

    def test_symlinked_source_and_destination_parent_are_refused(self) -> None:
        actual = self.root / "actual-secrets.yaml"
        self.source.rename(actual)
        self.source.symlink_to(actual)
        result = self.prepare("--prepare")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.output.exists())
        self.source.unlink()
        actual.rename(self.source)
        alias = self.root / "alias"
        alias.symlink_to(self.config_root, target_is_directory=True)
        self.output = alias / "private-node"
        result = self.prepare("--prepare")
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.config_root / "private-node").exists())

    def test_output_inside_git_is_refused_even_when_ignored(self) -> None:
        self.git("init", "--quiet", str(self.config_root))
        (self.config_root / ".gitignore").write_text(
            "private-node/\n", encoding="utf-8"
        )
        self.output = self.config_root / "private-node"
        result = self.prepare("--prepare")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.output.exists())

    def test_hardening_is_explicit_and_preserves_source_bytes(self) -> None:
        self.source.chmod(0o644)
        before = self.source.read_bytes()
        inventory = self.prepare("--harden-source")
        self.assertEqual(inventory.returncode, 0, inventory.stderr)
        self.assertEqual(stat.S_IMODE(self.source.stat().st_mode), 0o644)
        refused = self.prepare("--prepare")
        self.assertEqual(refused.returncode, 2)
        self.assertFalse(self.output.exists())
        result = self.prepare("--prepare", "--harden-source")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(stat.S_IMODE(self.source.stat().st_mode), 0o600)
        self.assertEqual(self.source.read_bytes(), before)

    def test_missing_wifi_parse_errors_and_duplicate_keys_are_redacted(self) -> None:
        cases = (
            "wifi_ssid: fixture-only-network\n",
            f'wifi_password: "{SENTINEL}\n',
            f"wifi_password: {SENTINEL}\nwifi_password: duplicate\n",
        )
        for content in cases:
            with self.subTest(case=cases.index(content)):
                self.source.write_text(content, encoding="utf-8")
                result = self.prepare("--prepare")
                self.assertEqual(result.returncode, 2)
                self.assertFalse(self.output.exists())
                self.assert_private_output(result)

    def test_include_escape_cycle_symlink_and_remote_package_are_refused(self) -> None:
        outside = self.root / "outside.yaml"
        outside.write_text(f"password: {SENTINEL}\n", encoding="utf-8")
        (self.config_root / "libs/linked.yaml").symlink_to(outside)
        encryption = "api:\n  encryption:\n    key: !secret toilet_presence_api_key\n"
        for include, refusal in (
            ("../outside.yaml", "Include escapes the config directory"),
            ("node.yaml", "Cyclic local include"),
            ("libs/linked.yaml", "Symlink paths are not accepted"),
        ):
            with self.subTest(include=include):
                self.config.write_text(
                    f"packages:\n  base: !include {include}\n{encryption}",
                    encoding="utf-8",
                )
                result = self.prepare("--prepare")
                self.assertEqual(result.returncode, 2)
                self.assertIn(refusal, result.stderr)
                self.assertFalse(self.output.exists())
                self.assert_private_output(result)
        self.config.write_text(
            "packages:\n  base: github://owner/repo/device.yaml\n" + encryption,
            encoding="utf-8",
        )
        result = self.prepare("--prepare")
        self.assertEqual(result.returncode, 2)
        self.assertIn("explicit local package includes", result.stderr)
        self.assertFalse(self.output.exists())
        self.assert_private_output(result)

    def test_plaintext_configuration_credentials_are_refused(self) -> None:
        self.base.write_text(f"wifi:\n  password: {SENTINEL}\n", encoding="utf-8")
        result = self.prepare("--prepare")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.output.exists())
        self.assert_private_output(result)

    def git(self, *args: str, cwd: Path | None = None) -> None:
        subprocess.run(  # noqa: S603 - fixed Git operations in an owned fixture.
            [shutil.which("git") or "/usr/bin/git", *args],
            cwd=cwd or self.root,
            check=True,
            capture_output=True,
        )

    def repository(self) -> Path:
        repo = self.root / "repo"
        repo.mkdir()
        self.git("init", "--quiet", str(repo))
        (repo / "esphome").mkdir()
        return repo

    def guard(
        self, repo: Path, mode: str = "--staged"
    ) -> subprocess.CompletedProcess[str]:
        return self.run_script(GUARD, "--repo", str(repo), mode)

    def test_guard_without_pyyaml_allows_unrelated_index_blobs(self) -> None:
        repo = self.repository()
        (repo / "README.md").write_text("Public documentation\n", encoding="utf-8")
        self.git("add", "README.md", cwd=repo)
        result = self.run_script(
            GUARD, "--repo", str(repo), "--staged", python_site=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_private_output(result)

    def test_guard_without_pyyaml_still_rejects_artifacts(self) -> None:
        repo = self.repository()
        (repo / "secrets.yaml").write_text(SENTINEL, encoding="utf-8")
        self.git("add", "secrets.yaml", cwd=repo)
        result = self.run_script(
            GUARD, "--repo", str(repo), "--staged", python_site=False
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("forbidden artifact", result.stderr)
        self.assert_private_output(result)

    def test_guard_without_pyyaml_refuses_yaml_with_setup_guidance(self) -> None:
        repo = self.repository()
        (repo / "esphome/node.yaml").write_text(
            "wifi:\n  password: !secret wifi_password\n", encoding="utf-8"
        )
        self.git("add", "esphome/node.yaml", cwd=repo)
        result = self.run_script(
            GUARD, "--repo", str(repo), "--staged", python_site=False
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("PyYAML", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assert_private_output(result)

    def test_guard_reads_staged_content_not_working_copy(self) -> None:
        repo = self.repository()
        config = repo / "esphome/node.yaml"
        config.write_text(f"wifi:\n  password: {SENTINEL}\n", encoding="utf-8")
        self.git("add", "esphome/node.yaml", cwd=repo)
        config.write_text(
            "wifi:\n  password: !secret wifi_password\n", encoding="utf-8"
        )
        rejected = self.guard(repo)
        self.assertEqual(rejected.returncode, 1, rejected.stderr)
        self.assert_private_output(rejected)
        self.git("add", "esphome/node.yaml", cwd=repo)
        config.write_text(f"wifi:\n  password: {SENTINEL}\n", encoding="utf-8")
        accepted = self.guard(repo)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)

    def test_guard_rejects_literal_sensitive_fields_without_printing_them(self) -> None:
        repo = self.repository()
        config = repo / "esphome/node.yaml"
        for content in (
            f"wifi:\n  ssid: {SENTINEL}\n",
            f"wifi:\n  networks:\n    - ssid: {SENTINEL}\n",
            f"api:\n  encryption:\n    key: {SENTINEL}\n",
            f"ota:\n  - platform: esphome\n    password: {SENTINEL}\n",
            f"web_server:\n  auth:\n    password: {SENTINEL}\n",
        ):
            config.write_text(content, encoding="utf-8")
            self.git("add", "esphome/node.yaml", cwd=repo)
            result = self.guard(repo, "--tracked")
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assert_private_output(result)

    def test_guard_rejects_secret_files_and_generated_artifacts(self) -> None:
        repo = self.repository()
        for name in (
            "secrets.yaml",
            "nested/secrets.yml",
            ".env",
            "esphome/.esphome/build/node/src/main.cpp",
            "esphome/build/node/firmware.bin",
            "firmware.factory.bin",
            "firmware.elf",
            "firmware.map",
            "node.esphomebundle.tar.gz",
        ):
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(SENTINEL, encoding="utf-8")
        self.git("add", ".", cwd=repo)
        result = self.guard(repo, "--tracked")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("forbidden artifact", result.stderr)
        self.assert_private_output(result)

    def test_guard_rejects_type_change_to_symlink(self) -> None:
        repo = self.repository()
        config = repo / "esphome/node.yaml"
        config.write_text(
            "wifi:\n  password: !secret wifi_password\n", encoding="utf-8"
        )
        self.git("add", "esphome/node.yaml", cwd=repo)
        self.git(
            "-c",
            "user.name=Public Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--quiet",
            "-m",
            "Record a public fixture",
            cwd=repo,
        )
        config.unlink()
        config.symlink_to(self.source)
        self.git("add", "esphome/node.yaml", cwd=repo)
        result = self.guard(repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assert_private_output(result)

    def test_guard_rejects_symlinked_esphome_yaml(self) -> None:
        repo = self.repository()
        (repo / "esphome/node.yaml").symlink_to(self.source)
        self.git("add", "esphome/node.yaml", cwd=repo)
        result = self.guard(repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assert_private_output(result)


if __name__ == "__main__":
    unittest.main()
