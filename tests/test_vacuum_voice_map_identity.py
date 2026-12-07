# Copyright (C) 2026 alex-mextner
"""A changed saved-map cell invalidates plans even when room boxes are unchanged."""

from __future__ import annotations

import hashlib
import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace as Item


class Mask:
    """Minimal array protocol supplied by Dreame's already-loaded uint8 array."""

    shape = (3, 2)

    def __init__(self, pixels: bytes) -> None:
        """Retain a synthetic column-major fixture."""
        self.pixels = pixels

    def tobytes(self, *, order: str) -> bytes:
        """Mirror NumPy's documented C-order byte export, without importing it."""
        if order != "C":
            raise AssertionError(order)
        return self.pixels


class MapIdentityTests(unittest.TestCase):
    """No camera label, bounding box, or frame timestamp substitutes for cells."""

    def setUp(self) -> None:
        """Load the pure helper and one artificial saved map."""
        path = (
            Path(__file__).resolve().parents[1]
            / "custom_components/vacuum_voice/map_identity.py"
        )
        spec = importlib.util.spec_from_file_location("map_identity_fixture", path)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.data = Item(
            map_id=7,
            map_index=1,
            empty_map=False,
            temporary_map=False,
            pixel_type=Mask(bytes([1, 1, 1, 2, 2, 2])),
            dimensions=Item(
                left=-100,
                top=200,
                original_left=-100,
                original_top=200,
                offset=25,
                width=3,
                height=2,
                grid_size=50,
            ),
            segments={
                1: Item(unique_id="stable-one", name="One", visibility=True),
                2: Item(unique_id="stable-two", name="Two", visibility=True),
            },
            rotation=0,
            frame_id=1,
        )
        self.status = Item(selected_map=self.data, map_data_list={7: self.data})
        self.capability = Item(lidar_navigation=True, object_shift=False)
        self.coordinator = Item(
            device=Item(status=self.status, capability=self.capability)
        )

    def test_native_selection_precedes_stale_entity_identity(self) -> None:
        for selected in (None, Item(map_id=8)):
            with self.subTest(selected=selected):
                self.status.selected_map = selected
                self.assertIsNone(self.module.saved_map_identity(self.coordinator, 7))
        self.status.selected_map = self.data
        self.assertIsNotNone(self.module.saved_map_identity(self.coordinator, 7))

    def test_render_frame_matches_native_offsets_and_changes_revision(self) -> None:
        before = self.module.saved_map_identity(self.coordinator, 7)
        self.assertEqual(before["mask"]["left"], -125)
        self.assertEqual(before["mask"]["top"], 175)
        self.assertEqual(before["mask"]["original_left"], -100)
        self.assertEqual(before["mask"]["original_top"], 200)
        self.data.dimensions.original_left += 1000
        after = self.module.saved_map_identity(self.coordinator, 7)
        self.assertNotEqual(before["revision"], after["revision"])
        self.assertEqual(before["mask"]["sha256"], after["mask"]["sha256"])
        self.data.dimensions.original_left -= 1000
        self.capability.object_shift = True
        for rotation, left, top in (
            (0, -150, 150),
            (90, -150, 200),
            (180, -100, 200),
            (270, -100, 150),
        ):
            with self.subTest(rotation=rotation):
                self.data.rotation = rotation
                mask = self.module.saved_map_identity(self.coordinator, 7)["mask"]
                self.assertEqual((mask["left"], mask["top"]), (left, top))
                self.assertEqual(mask["rotation"], rotation)
        self.capability.lidar_navigation = False
        mask = self.module.saved_map_identity(self.coordinator, 7)["mask"]
        self.assertEqual((mask["left"], mask["top"]), (-100, 200))

    def test_mask_change_changes_identity_without_a_bounding_box_change(self) -> None:
        before = self.module.saved_map_identity(self.coordinator, "7")
        self.assertEqual(
            before["mask"]["sha256"],
            hashlib.sha256(self.data.pixel_type.pixels).hexdigest(),
        )
        self.data.pixel_type.pixels = bytes([1, 1, 2, 2, 2, 2])
        after = self.module.saved_map_identity(self.coordinator, "7")
        self.assertNotEqual(before["revision"], after["revision"])

    def test_frame_and_cleaning_setting_updates_do_not_invalidate_geometry(
        self,
    ) -> None:
        before = self.module.saved_map_identity(self.coordinator, 7)
        self.data.frame_id += 1
        self.data.segments[1].suction_level = 3
        self.assertEqual(before, self.module.saved_map_identity(self.coordinator, 7))

    def test_remap_identity_rotation_and_missing_mask_are_fail_closed(self) -> None:
        before = self.module.saved_map_identity(self.coordinator, 7)
        self.data.segments[1].unique_id = "reused-segment-id"
        self.assertNotEqual(before, self.module.saved_map_identity(self.coordinator, 7))
        self.data.rotation = 90
        self.assertNotEqual(before, self.module.saved_map_identity(self.coordinator, 7))
        self.assertIsNone(self.module.saved_map_identity(self.coordinator, 8))
        self.data.pixel_type = None
        self.assertIsNone(self.module.saved_map_identity(self.coordinator, 7))
        self.assertIsNone(self.module.saved_map_identity(None, 7))


if __name__ == "__main__":
    unittest.main()
