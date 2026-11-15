# Preserve the repository's existing nonpackage unittest discovery convention.
# ruff: noqa: INP001, PT009
"""Offline scoring checks against the actual pure production function."""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Callable

ROOT = Path(__file__).resolve().parents[1]


def load_quality_score() -> Callable[[str], float]:
    """Compile the unchanged production body without importing HA or providers."""
    path = ROOT / "custom_components/rutracker_transmission/__init__.py"
    module = ast.parse(path.read_text())
    function = next(
        node
        for node in module.body
        if isinstance(node, ast.FunctionDef) and node.name == "_release_quality_score"
    )
    namespace = {"re": re}
    body = ast.Module(body=[function], type_ignores=[])
    exec(compile(body, str(path), "exec"), namespace)  # noqa: S102 - exact trusted local function.
    return cast("Callable[[str], float]", namespace["_release_quality_score"])


class ReleaseQualityTokenTests(unittest.TestCase):
    """Distinguish the TS release tag from unrelated title and audio text."""

    def test_ts_penalty_requires_a_release_token(self) -> None:
        """Real TS stays penalized while DTS, Ghosts and Beasts keep their score."""
        score = load_quality_score()
        neutral = score("movie 1080p bdrip")
        for title in (
            "movie 1080p bdrip dts hd ma",
            "ghosts 1080p bdrip",
            "beasts 1080p bdrip",
        ):
            with self.subTest(title=title):
                self.assertEqual(score(title), neutral)
        for tag in ("ts", "camrip", "telesync", "sample", "trailer"):
            with self.subTest(tag=tag):
                self.assertEqual(score(f"movie 1080p bdrip {tag}"), neutral - 30)
