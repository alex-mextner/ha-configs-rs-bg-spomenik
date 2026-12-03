# Copyright (c) 2026
# ruff: noqa: INP001, ANN001, D102, E501, PT009, PT027, S603
# Standalone standard-library unittest fixtures follow the existing machines suite.
# Standalone unittest suite, matching the repository maintained-test conventions.
"""Behavioral regression tests for the shared bot archive policy (one bounded file)."""

import gzip
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "bot-logging" / "bot_log_retention.py"
SPEC = importlib.util.spec_from_file_location("bot_log_retention", SOURCE)
retention = importlib.util.module_from_spec(SPEC) if SOURCE.exists() else None
if retention is not None:
    SPEC.loader.exec_module(retention)

DAY = 86400
NOW = 2_000_000_000


class ArchivePolicyTests(unittest.TestCase):
    """Exercise real files, processes and durable state in isolated fixtures."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        proc = self.base / "proc"
        proc.mkdir()
        self.proc = proc
        self.addCleanup(patch.stopall)
        patch.object(retention, "PROC", proc).start()
        self.logs = self.base / "logs"
        self.logs.mkdir()
        self.config = {
            "version": 1,
            "managed_by": "bot-log-retention",
            "archive_dir": str(self.base / "archives"),
            "state_dir": str(self.base / "state"),
            "min_age_days": 180,
            "compress_after_hours": 24,
            "archive_budget_bytes": 200,
            "archive_target_bytes": 150,
            "roots": [
                {"id": "test", "path": str(self.logs), "protect_newest_groups": 0}
            ],
            "journal_units": [],
            "docker_containers": [],
        }

    def file(
        self, name, data=b"historic log line\n", age=200 * DAY, *, compressed=False
    ) -> Path:
        path = self.logs / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(data, mtime=0) if compressed else data)
        os.utime(path, (NOW - age, NOW - age))
        return path

    def run_policy(self, now=NOW, *, apply=True) -> dict:
        return retention.run_policy(self.config, now=now, apply=apply)

    def observe(self) -> None:
        self.run_policy(now=NOW - 181 * DAY)

    def test_small_archives_survive_regardless_of_count_or_age(self) -> None:
        self.config["archive_budget_bytes"] = 1024 * 1024
        for i in range(5):
            self.file(f"out_2020-01-0{i + 1}.log.gz", compressed=True)
        self.observe()
        result = self.run_policy()
        self.assertEqual(result["deleted_files"], 0)
        self.assertEqual(len(list(self.logs.glob("*.gz"))), 5)

    def test_budget_and_age_are_both_required(self) -> None:
        old = self.file("old_2020-01-01.log.gz", os.urandom(150), compressed=True)
        self.observe()
        young = self.file(
            "young_2020-01-02.log.gz", os.urandom(150), age=DAY, compressed=True
        )
        result = self.run_policy()
        self.assertFalse(old.exists())
        self.assertTrue(young.exists())
        self.assertEqual(result["deleted_files"], 1)
        self.assertGreater(result["deleted_archive_bytes"], 150)

    def test_exact_budget_does_not_delete(self) -> None:
        path = self.file("out_2020-01-01.log.gz", os.urandom(100), compressed=True)
        self.config["archive_budget_bytes"] = path.stat().st_blocks * 512
        self.config["archive_target_bytes"] = 1
        self.observe()
        self.assertEqual(self.run_policy()["deleted_files"], 0)
        self.assertTrue(path.exists())

    def test_unknown_age_is_protected_despite_old_mtime(self) -> None:
        path = self.file("out_2020-01-01.log.gz", os.urandom(300), compressed=True)
        self.assertEqual(self.run_policy()["deleted_files"], 0)
        self.assertTrue(path.exists())
        self.assertEqual(self.run_policy(now=NOW + 179 * DAY)["deleted_files"], 0)

    def test_changed_archive_resets_observation_age(self) -> None:
        path = self.file("out_2020-01-01.log.gz", b"x", compressed=True)
        self.observe()
        path.write_bytes(gzip.compress(os.urandom(300)))
        os.utime(path, (NOW - 200 * DAY, NOW - 200 * DAY))
        self.assertEqual(self.run_policy()["deleted_files"], 0)
        self.assertTrue(path.exists())

    def test_compression_is_lossless_and_does_not_claim_deleted_archive_bytes(
        self,
    ) -> None:
        payload = b"historical record\n" * 100
        path = self.file("out_2020-01-01.log", payload)
        result = self.run_policy()
        self.assertFalse(path.exists())
        self.assertEqual(
            gzip.decompress(path.with_suffix(".log.gz").read_bytes()), payload
        )
        self.assertEqual(result["compression_input_bytes"], len(payload))
        self.assertEqual(result["deleted_archive_bytes"], 0)

    def test_active_open_file_and_untimestamped_log_survive(self) -> None:
        path = self.file("open_2020-01-01.log", b"open")
        active = self.file("out.log", b"active")
        # Hold by another process: the scanner excludes only its own process.
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys,time; f=open(sys.argv[1]); print('ready',flush=True); time.sleep(30)",
                str(path),
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(lambda: (child.terminate(), child.wait(), child.stdout.close()))
        (self.proc / str(child.pid)).symlink_to(Path("/proc") / str(child.pid))
        self.assertEqual(child.stdout.readline().strip(), "ready")
        self.run_policy()
        self.assertTrue(path.exists())
        self.assertTrue(active.exists())

    def test_hardlinks_and_symlinked_parents_are_not_changed(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        victim = outside / "victim_2020-01-01.log"
        victim.write_bytes(b"keep")
        os.utime(victim, (NOW - 200 * DAY, NOW - 200 * DAY))
        os.link(victim, self.logs / "hard_2020-01-01.log")
        (self.logs / "symlink").symlink_to(outside, target_is_directory=True)
        self.run_policy()
        self.assertEqual(victim.read_bytes(), b"keep")
        self.assertTrue((self.logs / "hard_2020-01-01.log").exists())
        self.assertFalse((outside / "victim_2020-01-01.log.gz").exists())

    def test_corrupt_archive_is_never_deleted(self) -> None:
        path = self.file("bad_2020-01-01.log.gz", os.urandom(300))
        self.observe()
        result = self.run_policy()
        self.assertTrue(path.exists())
        self.assertEqual(result["deleted_files"], 0)
        self.assertTrue(result["errors"])

    def test_dry_run_has_no_source_or_state_side_effects(self) -> None:
        path = self.file("old_2020-01-01.log")
        before = path.read_bytes()
        self.run_policy(apply=False)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(Path(self.config["state_dir"]).exists())
        self.assertFalse(path.with_suffix(".log.gz").exists())

    def test_newest_evidence_group_is_protected(self) -> None:
        self.config["roots"][0]["protect_newest_groups"] = 1
        old = self.file(
            "older/container_2020-01-01.log.gz",
            os.urandom(160),
            age=220 * DAY,
            compressed=True,
        )
        newest = self.file(
            "newest/container_2020-01-02.log.gz",
            os.urandom(160),
            age=200 * DAY,
            compressed=True,
        )
        self.observe()
        result = self.run_policy()
        self.assertFalse(old.exists())
        self.assertTrue(newest.exists())
        self.assertEqual(result["deleted_files"], 1)

    def test_pressure_reports_protected_archives_without_deletion(self) -> None:
        self.file("young_2020-01-01.log.gz", os.urandom(300), compressed=True)
        result = self.run_policy()
        self.assertEqual(result["retention_status"], "blocked_by_protected_archives")
        self.assertGreater(result["protected_archive_bytes"], 200)
        self.assertEqual(result["eligible_archive_bytes"], 0)
        self.assertEqual(result["deleted_files"], 0)

    def test_database_archive_is_outside_log_allowlist(self) -> None:
        path = self.file("data.db.gz", os.urandom(300), compressed=True)
        self.observe()
        result = self.run_policy()
        self.assertTrue(path.exists())
        self.assertEqual(result["archive_bytes_before"], 0)

    def test_many_flushes_append_to_one_private_stream(self) -> None:
        retention.private_directory(self.config["archive_dir"])
        retention.private_directory(self.config["state_dir"])
        for index in range(5):
            retention.seal_batch(
                self.config, "journal:test", b"record\n", {"cursor": str(index)}
            )
        files = list((Path(self.config["archive_dir"]) / "active").iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes(), b"record\n" * 5)
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)

    def test_append_fsync_failure_does_not_advance_checkpoint(self) -> None:
        retention.private_directory(self.config["archive_dir"])
        retention.private_directory(self.config["state_dir"])
        with (
            patch.object(
                retention.os, "fsync", side_effect=OSError("synthetic disk full")
            ),
            self.assertRaises(OSError),
        ):
            retention.seal_batch(
                self.config, "journal:test", b"record\n", {"cursor": "new"}
            )
        self.assertFalse(
            (Path(self.config["state_dir"]) / "collector-state.json").exists()
        )

    def test_follow_batch_is_durable_before_checkpoint(self) -> None:
        retention.private_directory(self.config["archive_dir"])
        retention.private_directory(self.config["state_dir"])
        payload = b'{"__CURSOR":"cursor-one","MESSAGE":"record"}\n'
        path = retention.seal_batch(
            self.config, "journal:test", payload, {"cursor": "cursor-one"}
        )
        state = json.loads(
            (Path(self.config["state_dir"]) / "collector-state.json").read_text()
        )
        self.assertEqual(Path(path).read_bytes(), payload)
        self.assertEqual(state["collectors"]["journal:test"]["cursor"], "cursor-one")

    def test_failed_checkpoint_keeps_previous_cursor_for_replay(self) -> None:
        retention.private_directory(self.config["archive_dir"])
        retention.private_directory(self.config["state_dir"])
        state_path = Path(self.config["state_dir"]) / "collector-state.json"
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "archives": {},
                    "collectors": {"journal:test": {"cursor": "old"}},
                }
            )
        )
        with (
            patch.object(
                retention, "write_json", side_effect=OSError("synthetic state failure")
            ),
            self.assertRaises(OSError),
        ):
            retention.seal_batch(
                self.config,
                "journal:test",
                b'{"__CURSOR":"new"}\n',
                {"cursor": "new"},
            )
        self.assertEqual(
            json.loads(state_path.read_text())["collectors"]["journal:test"]["cursor"],
            "old",
        )
        self.assertEqual(
            len(list((Path(self.config["archive_dir"]) / "active").glob("*.jsonl"))), 1
        )

    def test_docker_boundary_replay_preserves_new_identical_records(self) -> None:
        line = b"2026-11-24T12:00:00.123456789Z exact original text\n"
        position, replay = {}, {}
        encoded = retention.follow_record("docker", "test-bot", line, position, replay)
        record = json.loads(encoded)
        self.assertEqual(record["raw_line"], line.decode())
        self.assertEqual(record["timestamp"], "2026-11-24T12:00:00.123456789Z")
        previous = json.loads(json.dumps(position))
        replay = json.loads(json.dumps(position))
        self.assertIsNone(
            retention.follow_record("docker", "test-bot", line, previous, replay)
        )
        self.assertIsNotNone(
            retention.follow_record("docker", "test-bot", line, previous, replay)
        )
        self.assertEqual(sum(previous["boundary_counts"].values()), 2)

    def test_missing_docker_resume_boundary_is_reported_without_losing_new_record(
        self,
    ) -> None:
        old = b"2026-11-24T10:00:00.123456789Z old event\n"
        position = {"container_id": "container", "history_status": "checkpointed"}
        retention.follow_record("docker", "test-bot", old, position, {})
        replay = json.loads(json.dumps(position))
        new = b"2026-11-24T10:01:00.123456789Z new event\n"
        with self.assertLogs(retention.LOG, level="WARNING"):
            encoded = retention.follow_record(
                "docker", "test-bot", new, position, replay
            )
        self.assertEqual(position["history_status"], "gap_native_boundary_missing")
        self.assertEqual(json.loads(encoded)["raw_line"], new.decode())
        self.assertEqual(position["timestamp"], "2026-11-24T10:01:00.123456789Z")

    def test_real_follower_flushes_and_resumes_without_replaying_checkpoint(
        self,
    ) -> None:
        binary = self.base / "bin"
        binary.mkdir()
        journal = binary / "journalctl"
        journal.write_text(
            "#!/usr/bin/env python3\nimport json,os,sys,signal\n"
            "rows=json.load(open(os.environ['BOT_TEST_EVENTS']))\n"
            "args=sys.argv[1:]\n"
            # Debian journalctl in CET rejects midnight 1970-01-01 as pre-epoch.
            "if '--since' in args and args[args.index('--since')+1]=='1970-01-01':\n"
            " sys.stderr.write('Failed to parse timestamp\\n');sys.exit(1)\n"
            "if '--cursor' in args:\n"
            " cursor=args[args.index('--cursor')+1]\n"
            " for row in rows:\n"
            "  if row['__CURSOR']==cursor: print(json.dumps(row),flush=True);sys.exit(0)\n"
            " sys.exit(1)\n"
            "cursor=args[args.index('--after-cursor')+1] if '--after-cursor' in args else None\n"
            "ready=cursor is None\n"
            "for row in rows:\n"
            " if ready: print(json.dumps(row),flush=True)\n"
            " elif row['__CURSOR']==cursor: ready=True\n"
            "if '--follow' in args:\n"
            " while True: signal.pause()\n"
        )
        journal.chmod(0o700)
        events_path = self.base / "events.json"
        rows = [
            {
                "__CURSOR": str(i),
                "__REALTIME_TIMESTAMP": str(i * 1000000),
                "MESSAGE": "event",
            }
            for i in (1, 2)
        ]
        events_path.write_text(json.dumps(rows))
        self.config.update(journal_units=["test.service"], flush_seconds=0.02)
        config_path = self.base / "profile.json"
        config_path.write_text(json.dumps(self.config))
        runner = (
            "import importlib.util,json,sys; "
            "s=importlib.util.spec_from_file_location('retention',sys.argv[1]); "
            "m=importlib.util.module_from_spec(s);s.loader.exec_module(m); "
            "m.JOURNALCTL=sys.argv[3]; "
            "m.follow_streams(json.load(open(sys.argv[2])))"
        )
        environment = dict(
            os.environ,
            PATH=str(binary) + os.pathsep + os.environ["PATH"],
            BOT_TEST_EVENTS=str(events_path),
        )
        checkpoint = Path(self.config["state_dir"]) / "collector-state.json"

        def cycle(want: str) -> None:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    runner,
                    str(SOURCE),
                    str(config_path),
                    str(journal),
                ],
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    if (
                        checkpoint.exists()
                        and json.loads(checkpoint.read_text())["collectors"][
                            "journal:test.service"
                        ]["cursor"]
                        == want
                    ):
                        break
                    if process.poll() is not None:
                        self.fail(
                            "follower exited before checkpoint: "
                            + process.communicate()[1].decode()
                        )
                    time.sleep(0.02)
                else:
                    self.fail("follower did not flush its checkpoint")
                process.terminate()
                _output, error = process.communicate(timeout=3)
                self.assertEqual(process.returncode, 0, error.decode())
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()

        cycle("2")
        active = next((Path(self.config["archive_dir"]) / "active").glob("*.jsonl"))
        with active.open("ab") as output:
            output.write(
                b'{"MESSAGE":'
            )  # simulate a process killed during an uncommitted record
        rows.append(
            {
                "__CURSOR": "3",
                "__REALTIME_TIMESTAMP": "3000000",
                "MESSAGE": "after restart",
            }
        )
        events_path.write_text(json.dumps(rows))
        cycle("3")
        files = list((Path(self.config["archive_dir"]) / "active").glob("*.jsonl"))
        self.assertEqual(len(files), 1)
        self.assertEqual(
            [
                json.loads(line)["__CURSOR"]
                for line in files[0].read_text().splitlines()
            ],
            ["1", "2", "3"],
        )

    def test_installer_plan_is_read_only_and_install_converges(self) -> None:
        sys.modules["bot_log_retention"] = retention
        spec = importlib.util.spec_from_file_location(
            "bot_logging_install", SOURCE.parent / "install.py"
        )
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        target = self.base / "install-root"
        self.assertTrue(installer.reconcile_files(self.config, "plan", target))
        self.assertFalse(target.exists())
        original = target / "usr/local/sbin/bot-log-retention"
        original.parent.mkdir(parents=True)
        original.write_bytes(b"preserve this prior installed version")
        previous_umask = os.umask(0o077)
        try:
            installer.reconcile_files(self.config, "install", target)
        finally:
            os.umask(previous_umask)
        self.assertEqual(installer.reconcile_files(self.config, "check", target), [])
        backups = list((target / "var/backups/bot-logging").iterdir())
        self.assertEqual(
            [path.read_bytes() for path in backups],
            [b"preserve this prior installed version"],
        )
        self.assertEqual(original.stat().st_mode & 0o777, 0o755)

    def test_partial_append_failure_rolls_back_to_previous_durable_batch(self) -> None:
        retention.private_directory(self.config["archive_dir"])
        retention.private_directory(self.config["state_dir"])
        path = Path(
            retention.seal_batch(
                self.config, "journal:test", b"old\n", {"cursor": "old"}
            )
        )
        real_write = os.write
        calls = 0

        def fail_mid_write(fd: int, data: bytes) -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                return real_write(fd, data[:3])
            message = "synthetic ENOSPC after partial append"
            raise OSError(message)

        with (
            patch.object(retention.os, "write", side_effect=fail_mid_write),
            self.assertRaises(OSError),
        ):
            retention.seal_batch(
                self.config, "journal:test", b"new record\n", {"cursor": "new"}
            )
        self.assertEqual(path.read_bytes(), b"old\n")
        state = json.loads(
            (Path(self.config["state_dir"]) / "collector-state.json").read_text()
        )
        self.assertEqual(state["collectors"]["journal:test"]["cursor"], "old")

    def test_daily_sealing_has_no_hardlink_unlink_crash_window(self) -> None:
        retention.private_directory(self.config["archive_dir"])
        retention.private_directory(self.config["state_dir"])
        path = Path(
            retention.seal_batch(
                self.config, "journal:test", b"old\n", {"cursor": "old"}
            )
        )
        os.utime(path, (time.time() - 2 * DAY, time.time() - 2 * DAY))
        real_unlink = os.unlink

        def reject_active_unlink(name: str, **kwargs: dict) -> None:
            if str(name).endswith(".jsonl"):
                message = "synthetic crash between link and unlink"
                raise OSError(message)
            real_unlink(name, **kwargs)

        with patch.object(retention.os, "unlink", side_effect=reject_active_unlink):
            retention.seal_batch(
                self.config, "journal:test", b"new\n", {"cursor": "new"}
            )
        self.assertEqual(path.read_bytes(), b"new\n")
        closed = list(Path(self.config["archive_dir"]).glob("*.jsonl"))
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0].read_bytes(), b"old\n")
        self.assertEqual(closed[0].stat().st_nlink, 1)

    def test_byte_format_preserves_small_values(self) -> None:
        self.assertEqual(retention.human_bytes(0), "0 B")
        self.assertEqual(retention.human_bytes(5979), "5.84 KiB")
        self.assertEqual(retention.human_bytes(23), "23 B")
        self.assertEqual(retention.human_bytes(2 * 1024**3), "2.00 GiB")


if __name__ == "__main__":
    unittest.main()
