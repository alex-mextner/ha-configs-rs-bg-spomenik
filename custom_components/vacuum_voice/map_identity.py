# Copyright (C) 2026 alex-mextner
"""Fingerprint Dreame's cached saved-map mask without requesting a robot update."""

from __future__ import annotations

import hashlib
import json
from typing import Any

MAX_MAP_CELLS = 1_000_000


def _saved_map(coordinator: Any, source_map_id: Any) -> Any:
    device = getattr(coordinator, "device", None)
    status = getattr(device, "status", None)
    selected = getattr(status, "selected_map", None)
    # Coordinator data can change before the vacuum entity publishes its new ID.
    # Dreame also clears selected_map for new and temporary maps.
    if selected is None or str(getattr(selected, "map_id", None)) != str(source_map_id):
        return None
    maps = getattr(status, "map_data_list", None)
    if not isinstance(maps, dict) or source_map_id is None:
        return None
    found = [value for key, value in maps.items() if str(key) == str(source_map_id)]
    if len(found) != 1:
        return None
    data = found[0]
    if (
        str(getattr(data, "map_id", None)) != str(source_map_id)
        or getattr(data, "empty_map", True)
        or getattr(data, "temporary_map", False)
    ):
        return None
    return data


def _mask_snapshot(data: Any) -> tuple[Any, bytes] | None:
    mask = getattr(data, "pixel_type", None)
    dimensions = getattr(data, "dimensions", None)
    if (
        mask is None
        or dimensions is None
        or not callable(getattr(mask, "tobytes", None))
    ):
        return None
    width, height, grid_size = dimensions.width, dimensions.height, dimensions.grid_size
    if (
        any(
            type(value) is not int or value <= 0 for value in (width, height, grid_size)
        )
        or width * height > MAX_MAP_CELLS
        or tuple(getattr(mask, "shape", ())) != (width, height)
    ):
        return None
    pixels = mask.tobytes(order="C")
    return (dimensions, pixels) if len(pixels) == width * height else None


def _render_frame(
    coordinator: Any, data: Any, dimensions: Any
) -> dict[str, int] | None:
    """Match pinned get_map_for_render's coordinate normalization without calling it."""
    capability = getattr(getattr(coordinator, "device", None), "capability", None)
    lidar = getattr(capability, "lidar_navigation", None)
    shift = getattr(capability, "object_shift", None)
    frame = {
        key: getattr(dimensions, key, None)
        for key in ("left", "top", "original_left", "original_top")
    }
    frame["rotation"] = getattr(data, "rotation", None)
    offset = getattr(dimensions, "offset", None)
    if (
        type(lidar) is not bool
        or type(shift) is not bool
        or any(type(value) is not int for value in (*frame.values(), offset))
        or frame["rotation"] not in (0, 90, 180, 270)
    ):
        return None
    if lidar and shift:
        if frame["rotation"] in (0, 90):
            frame["left"] = frame["original_left"] - dimensions.grid_size
        if frame["rotation"] in (0, 270):
            frame["top"] = frame["original_top"] - dimensions.grid_size
    elif lidar:
        frame["left"] = frame["original_left"] - offset
        frame["top"] = frame["original_top"] - offset
    return frame


def _segment_identity(segments: dict[Any, Any]) -> dict[str, Any]:
    return {
        str(key): {
            "unique_id": getattr(value, "unique_id", None),
            "name": getattr(value, "name", None),
            "visibility": getattr(value, "visibility", None),
        }
        for key, value in segments.items()
    }


def saved_map_identity(coordinator: Any, source_map_id: Any) -> dict[str, Any] | None:
    """
    Read the registry-bound coordinator; never infer geometry from room boxes.

    The pinned Dreame camera JSON endpoint serializes this uint8 [x, y] mask.
    Its rendered half-cell origin is deliberately separate from the mask digest.
    No cloud, map manager update, optimizer, or robot command is invoked here.
    """
    data = _saved_map(coordinator, source_map_id)
    snapshot = _mask_snapshot(data)
    segments = getattr(data, "segments", None)
    index = getattr(data, "map_index", None)
    if snapshot is None or not isinstance(segments, dict) or not segments:
        return None
    if type(index) is not int or index <= 0:
        return None
    dimensions, pixels = snapshot
    frame = _render_frame(coordinator, data, dimensions)
    if frame is None:
        return None
    mask_digest = hashlib.sha256(pixels).hexdigest()
    signature = [
        str(source_map_id),
        frame,
        dimensions.width,
        dimensions.height,
        dimensions.grid_size,
        _segment_identity(segments),
        mask_digest,
    ]
    revision = hashlib.sha256(
        json.dumps(signature, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()[:24]
    return {
        "revision": revision,
        "source_map_id": str(source_map_id),
        "map_index": index,
        "mask": {
            **frame,
            "sha256": mask_digest,
            "width": dimensions.width,
            "height": dimensions.height,
            "grid_size": dimensions.grid_size,
        },
    }
