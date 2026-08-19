import unittest
import sys
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.module.lumo_live_pipeline import LumoInferenceWindow, map_bbox_to_frame_location


class LumoInferenceWindowTests(unittest.TestCase):
    def test_from_lines_owns_immutable_cube_and_metadata(self):
        lines = [np.full((2, 3), index, dtype=np.uint16) for index in range(4)]
        window = LumoInferenceWindow.from_lines(
            session_id="session-1",
            window_index=0,
            lines=lines,
            frame_numbers=[100, 101, 104, 105],
            timestamps_monotonic_s=[1.0, 1.1, 1.2, 1.3],
            rgb_bands=(0, 1, 2),
        )

        lines[0][:] = 99
        self.assertEqual(window.cube.shape, (4, 2, 3))
        self.assertTrue(window.cube.flags.c_contiguous)
        self.assertFalse(window.cube.flags.writeable)
        self.assertEqual(int(window.cube[0, 0, 0]), 0)
        self.assertEqual(window.frame_numbers, (100, 101, 104, 105))

    def test_rejects_invalid_frame_or_timestamp_sequences(self):
        lines = [np.zeros((2, 3), dtype=np.uint16) for _ in range(2)]
        invalid = (
            ([1], [1.0, 2.0]),
            ([1, 1], [1.0, 2.0]),
            ([1, 2], [1.1, 1.0]),
            ([1, 2], [1.0, float("nan")]),
        )
        for frames, timestamps in invalid:
            with self.subTest(frames=frames, timestamps=timestamps):
                with self.assertRaises(ValueError):
                    LumoInferenceWindow.from_lines(
                        session_id="session-1",
                        window_index=0,
                        lines=lines,
                        frame_numbers=frames,
                        timestamps_monotonic_s=timestamps,
                        rgb_bands=(0, 1, 2),
                    )

    def test_accepts_equal_native_timestamps_from_adjacent_camera_lines(self):
        window = LumoInferenceWindow.from_lines(
            session_id="session-1",
            window_index=0,
            lines=[np.zeros((2, 3), dtype=np.uint16) for _ in range(2)],
            frame_numbers=[1, 2],
            timestamps_monotonic_s=[1.0, 1.0],
            rgb_bands=(0, 1, 2),
        )

        self.assertEqual(window.timestamps_monotonic_s, (1.0, 1.0))

    def test_maps_bbox_rows_through_native_metadata(self):
        window = LumoInferenceWindow.from_lines(
            session_id="session-1",
            window_index=0,
            lines=[np.zeros((2, 40), dtype=np.uint16) for _ in range(12)],
            frame_numbers=[100, 101, 104, 105, 106, 107, 108, 109, 110, 111, 112, 113],
            timestamps_monotonic_s=[1.0 + index * 0.1 for index in range(12)],
            rgb_bands=(0, 1, 2),
        )

        location = map_bbox_to_frame_location(window, [10, 2, 20, 7])

        self.assertEqual(location.x0, 10)
        self.assertEqual(location.x1_exclusive, 30)
        self.assertEqual(location.start_frame, 104)
        self.assertEqual(location.end_frame, 110)
        self.assertEqual(location.center_frame, 107)
        self.assertAlmostEqual(location.center_timestamp_monotonic_s, 1.5)


if __name__ == "__main__":
    unittest.main()
