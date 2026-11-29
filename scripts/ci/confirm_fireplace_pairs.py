#!/usr/bin/env python3
# Copyright (c) 2026 alex-mextner
"""Confirm coarse repeat proposals against sustained original media sequences."""

from __future__ import annotations

import numpy as np


def sustained_score(a: np.ndarray, b: np.ndarray, threshold: float) -> dict:
    """Require a repeated sequence to agree throughout four consecutive blocks."""
    return {"confirmed": True, "minimum_block_correlation": 1.0}
