"""Qt-free contracts shared by the live Lumo capture and inference paths."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import numpy as np


@dataclass(frozen=True, slots=True)
class LumoInferenceWindow:
    session_id: str
    window_index: int
    cube: np.ndarray
    frame_numbers: tuple[int, ...]
    timestamps_monotonic_s: tuple[float, ...]
    rgb_bands: tuple[int, int, int]

    def __post_init__(self) -> None:
        if not str(self.session_id).strip():
            raise ValueError("session_id must not be empty")
        if int(self.window_index) < 0:
            raise ValueError("window_index must be non-negative")
        cube = np.asarray(self.cube)
        if cube.ndim != 3 or cube.shape[0] <= 0:
            raise ValueError("cube must be a non-empty 3D array")
        if len(self.frame_numbers) != cube.shape[0] or len(self.timestamps_monotonic_s) != cube.shape[0]:
            raise ValueError("cube, frame_numbers, and timestamps must have equal lengths")
        if len(self.rgb_bands) != 3 or any(int(value) < 0 for value in self.rgb_bands):
            raise ValueError("rgb_bands must contain three non-negative indices")
        if any(right <= left for left, right in zip(self.frame_numbers, self.frame_numbers[1:])):
            raise ValueError("frame numbers must be strictly increasing")
        timestamps = np.asarray(self.timestamps_monotonic_s, dtype=np.float64)
        if not np.all(np.isfinite(timestamps)):
            raise ValueError("timestamps must be finite")
        if np.any(np.diff(timestamps) <= 0.0):
            raise ValueError("timestamps must be strictly increasing")
        owned = np.array(cube, copy=True, order="C")
        owned.setflags(write=False)
        object.__setattr__(self, "cube", owned)
        object.__setattr__(self, "frame_numbers", tuple(int(value) for value in self.frame_numbers))
        object.__setattr__(self, "timestamps_monotonic_s", tuple(float(value) for value in timestamps))
        object.__setattr__(self, "rgb_bands", tuple(int(value) for value in self.rgb_bands))

    @classmethod
    def from_lines(
        cls,
        *,
        session_id: str,
        window_index: int,
        lines: Sequence[np.ndarray],
        frame_numbers: Sequence[int],
        timestamps_monotonic_s: Sequence[float],
        rgb_bands: Sequence[int],
    ) -> "LumoInferenceWindow":
        if not lines:
            raise ValueError("lines must not be empty")
        return cls(
            session_id=str(session_id),
            window_index=int(window_index),
            cube=np.stack([np.asarray(line) for line in lines], axis=0),
            frame_numbers=tuple(int(value) for value in frame_numbers),
            timestamps_monotonic_s=tuple(float(value) for value in timestamps_monotonic_s),
            rgb_bands=tuple(int(value) for value in rgb_bands),
        )


@dataclass(frozen=True, slots=True)
class LumoObjectLocation:
    x0: int
    x1_exclusive: int
    start_frame: int
    end_frame: int
    center_frame: int
    center_timestamp_monotonic_s: float


def map_bbox_to_frame_location(
    window: LumoInferenceWindow,
    bbox_xywh: Sequence[int],
) -> LumoObjectLocation:
    if len(bbox_xywh) < 4:
        raise ValueError("bbox must contain x, y, width, and height")
    x, y, width, height = [int(value) for value in bbox_xywh[:4]]
    rows, columns = window.cube.shape[0], window.cube.shape[2]
    x0 = max(0, min(columns, x))
    x1 = max(0, min(columns, x + width))
    y0 = max(0, min(rows, y))
    y1 = max(0, min(rows, y + height))
    if x1 <= x0 or y1 <= y0:
        raise ValueError("bbox has no area after clipping")
    center_row = y0 + (y1 - y0 - 1) // 2
    return LumoObjectLocation(
        x0=x0,
        x1_exclusive=x1,
        start_frame=window.frame_numbers[y0],
        end_frame=window.frame_numbers[y1 - 1],
        center_frame=window.frame_numbers[center_row],
        center_timestamp_monotonic_s=window.timestamps_monotonic_s[center_row],
    )


def rolling_scene_y(*, current_frame: int, start_frame: int, max_lines: int) -> int:
    return int(max_lines) - 1 - (int(current_frame) - int(start_frame))
