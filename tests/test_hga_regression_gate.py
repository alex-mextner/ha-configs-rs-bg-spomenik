# Copyright 2026 Project contributors
# ruff: noqa: FBT003
"""A baseline exception cannot conceal new failures or a changed test inventory."""

import importlib.util
import io
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class RegressionGateTests(unittest.TestCase):
    """Exercise fail-closed comparison of the copied upstream tests."""

    def setUp(self) -> None:
        path = ROOT / "scripts/ha_hga_regression_check.py"
        self.assertTrue(path.is_file(), "A real baseline comparison is required")
        spec = importlib.util.spec_from_file_location("hga_regression_check", path)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def test_only_identical_nonempty_results_are_accepted(self) -> None:
        baseline = {("suite", "a"): "passed", ("suite", "b"): "failure"}
        self.module.compare_results(baseline, dict(baseline))
        for altered in (
            {},
            {("suite", "a"): "passed"},
            {**baseline, ("suite", "c"): "failure"},
            {**baseline, ("suite", "a"): "failure"},
            {**baseline, ("suite", "b"): "skipped"},
        ):
            with self.subTest(altered=altered), self.assertRaises(ValueError):
                self.module.compare_results(baseline, altered)
        with self.assertRaises(ValueError):
            self.module.compare_results({}, {})

    def test_report_rejects_errors_duplicate_ids_and_no_tests(self) -> None:
        for content in (
            "<testsuites/>",
            '<testsuite><testcase classname="s" name="a"><error/></testcase></testsuite>',
            '<testsuite><testcase classname="s" name="a"/><testcase classname="s" name="a"/></testsuite>',
        ):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "report.xml"
                path.write_text(content)
                with self.assertRaises(ValueError):
                    self.module.read_results(path)

    def test_source_change_disables_baseline_failure_tolerance(self) -> None:
        self.module.require_unchanged_source("abc", "abc", "abc", False)
        for values in (
            ("abc", "def", "def", False),
            ("abc", "abc", "def", False),
            ("abc", "abc", "abc", True),
        ):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.module.require_unchanged_source(*values)

    def make_main_fixture(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="hga-gate-fixture-")
        self.addCleanup(self.directory.cleanup)
        self.fixture_root = Path(self.directory.name)
        self.module.ROOT = self.fixture_root
        self.source_root = self.fixture_root / self.module.SOURCE
        self.canonical = self.source_root / self.module.COPIED
        self.canonical.mkdir(parents=True)
        (self.canonical / "test_fixture.py").write_text("# Pinned test fixture.\n")
        self.alias = self.fixture_root / self.module.COPIED
        self.alias.parent.mkdir(parents=True)
        self.alias.symlink_to(os.path.relpath(self.canonical, self.alias.parent))
        self.candidate_pin = "c" * 40
        self.loaded_pin = self.candidate_pin
        self.base_pin = self.candidate_pin
        self.source_dirty = b""
        self.pytest_exit = 0
        self.pytest_outcome = "passed"
        self.git_calls = []
        self.pytest_calls = []
        payload = b"# Archived physical legacy test.\n"
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as bundle:
            entry = tarfile.TarInfo(str(self.module.COPIED / "test_fixture.py"))
            entry.size = len(payload)
            bundle.addfile(entry, io.BytesIO(payload))
        self.archive = buffer.getvalue()

    def fixture_git(self, *args: str, cwd=None) -> bytes:
        self.git_calls.append((args, cwd))
        if args == ("rev-parse", "HEAD") or args[0] == "status":
            self.assertEqual(cwd, self.source_root)
        archived_test = str(self.module.COPIED / "test_fixture.py")
        responses = {
            ("rev-parse", f"HEAD:{self.module.SOURCE}"): self.candidate_pin.encode(),
            ("rev-parse", "HEAD"): self.loaded_pin.encode(),
            ("status", "--porcelain", "--untracked-files=normal"): self.source_dirty,
            ("merge-base", "origin/main", "HEAD"): b"actual-base",
            ("rev-parse", f"actual-base:{self.module.SOURCE}"): self.base_pin.encode(),
            ("diff", "--name-only", "actual-base", "--", *self.module.GUARDED): b"",
            (
                "ls-files",
                "--others",
                "--exclude-standard",
                "--",
                *self.module.GUARDED,
            ): b"",
            (
                "ls-tree",
                "-r",
                "--name-only",
                "actual-base",
                "--",
                str(self.module.COPIED),
                *self.module.GUARDED[3:],
            ): (archived_test + "\n").encode(),
            ("archive", "actual-base", "--", archived_test): self.archive,
        }
        self.assertTrue(args in responses, f"Unexpected Git query: {args!r}")
        return responses[args]

    def fixture_pytest(self, command, **kwargs: Any) -> SimpleNamespace:
        self.pytest_calls.append((command, kwargs))
        root = Path(command[command.index("--rootdir") + 1])
        report = Path(command[command.index("--junitxml") + 1])
        suite = Path(command[command.index("--junitxml") - 1])
        self.assertEqual(suite, root / self.module.COPIED)
        self.assertTrue((suite / "test_fixture.py").is_file())
        self.assertEqual(kwargs["cwd"], self.source_root)
        self.assertEqual(kwargs["env"]["PYTHONPATH"], str(self.source_root))
        self.assertNotIn("PYTEST_ADDOPTS", kwargs["env"])
        outcome = "" if self.pytest_outcome == "passed" else f"<{self.pytest_outcome}/>"
        report.write_text(
            '<testsuite><testcase classname="pinned" name="test_fixture">'
            + outcome
            + "</testcase></testsuite>"
        )
        return SimpleNamespace(returncode=self.pytest_exit)

    def invoke_main(self) -> int:
        self.git_calls.clear()
        self.pytest_calls.clear()
        with (
            patch.object(self.module, "git_bytes", side_effect=self.fixture_git),
            patch.object(
                self.module.subprocess, "run", side_effect=self.fixture_pytest
            ),
            patch.object(self.module.sys, "stdout", io.StringIO()),
            patch.object(self.module.sys, "stderr", io.StringIO()),
            patch.dict(os.environ, {"PYTEST_ADDOPTS": "-k omitted_test"}),
        ):
            return self.module.main()

    def test_main_runs_complete_canonical_suite_from_source_root(self) -> None:
        self.make_main_fixture()
        self.base_pin = "b" * 40
        self.assertEqual(self.invoke_main(), 0)
        self.assertEqual(len(self.pytest_calls), 1)
        command = self.pytest_calls[0][0]
        self.assertEqual(command[command.index("--rootdir") + 1], str(self.source_root))
        self.assertEqual(command[command.index("--junitxml") - 1], str(self.canonical))
        self.assertFalse(
            any(args[0] in {"merge-base", "archive"} for args, _cwd in self.git_calls)
        )

    def test_main_canonical_failure_never_uses_identical_legacy_baseline(self) -> None:
        self.make_main_fixture()
        self.pytest_outcome = "failure"
        for exit_code in (1, 2, 5):
            with self.subTest(exit_code=exit_code):
                self.pytest_exit = exit_code
                self.assertEqual(self.invoke_main(), 1)
                self.assertEqual(len(self.pytest_calls), 1)
                self.assertFalse(
                    any(
                        args[0] in {"merge-base", "archive"}
                        for args, _cwd in self.git_calls
                    )
                )

    def test_main_checks_source_pin_and_cleanliness_before_pytest(self) -> None:
        self.make_main_fixture()
        for candidate, loaded, dirty in (
            ("c" * 40, "d" * 40, b""),
            ("", "c" * 40, b""),
            ("c" * 40, "", b""),
            ("c" * 40, "c" * 40, b" M implementation.py\n"),
            ("c" * 40, "c" * 40, b"?? untracked.py\n"),
        ):
            with self.subTest(candidate=candidate, loaded=loaded, dirty=dirty):
                self.candidate_pin = candidate
                self.loaded_pin = loaded
                self.source_dirty = dirty
                self.assertEqual(self.invoke_main(), 1)
                self.assertEqual(self.pytest_calls, [])

    def test_main_rejects_foreign_narrow_broad_and_broken_aliases(self) -> None:
        self.make_main_fixture()
        foreign = self.fixture_root / "foreign"
        foreign.mkdir()
        narrow = self.canonical / "subset"
        narrow.mkdir()
        for target in (
            foreign,
            narrow,
            self.source_root / "tests",
            self.fixture_root / "missing",
            self.canonical / "test_fixture.py",
        ):
            with self.subTest(target=target):
                self.alias.unlink()
                self.alias.symlink_to(os.path.relpath(target, self.alias.parent))
                self.assertEqual(self.invoke_main(), 1)
                self.assertEqual(self.pytest_calls, [])
                self.assertEqual(self.git_calls, [])

    def test_main_canonical_exit_zero_does_not_hide_junit_failure(self) -> None:
        self.make_main_fixture()
        self.pytest_outcome = "failure"
        self.assertEqual(self.invoke_main(), 1)
        self.assertEqual(len(self.pytest_calls), 1)
        self.assertFalse(any(args[0] == "archive" for args, _cwd in self.git_calls))

    def test_main_physical_legacy_keeps_actual_base_comparison(self) -> None:
        self.make_main_fixture()
        self.alias.unlink()
        self.alias.mkdir()
        (self.alias / "test_fixture.py").write_text("# Physical legacy fixture.\n")
        self.pytest_exit = 1
        self.pytest_outcome = "failure"
        self.assertEqual(self.invoke_main(), 0)
        self.assertEqual(len(self.pytest_calls), 2)
        self.assertTrue(any(args[0] == "archive" for args, _cwd in self.git_calls))
        current, baseline = (command for command, _kwargs in self.pytest_calls)
        self.assertEqual(
            current[current.index("--rootdir") + 1], str(self.fixture_root)
        )
        baseline_root = Path(baseline[baseline.index("--rootdir") + 1])
        self.assertNotEqual(baseline_root, self.fixture_root)
        self.assertNotEqual(baseline_root, self.source_root)


if __name__ == "__main__":
    unittest.main()
