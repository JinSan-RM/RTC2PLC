from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import numpy as np

from camera.base import LineFrame


@dataclass(slots=True)
class AssembledCube:
    cube: np.ndarray
    timestamps_s: np.ndarray
    frame_count: int
    band_count: int
    spatial_width: int
    frame_indices: np.ndarray | None = None
    index_provenance: str | None = None

    def __post_init__(self) -> None:
        if self.cube.ndim != 3:
            raise ValueError("cube must be a 3D array shaped (frames, bands, spatial_width).")
        expected_shape = (
            int(self.frame_count),
            int(self.band_count),
            int(self.spatial_width),
        )
        if self.cube.shape != expected_shape:
            raise ValueError(
                "AssembledCube dimensions do not match cube shape: "
                f"declared={expected_shape}, actual={self.cube.shape}"
            )
        if self.timestamps_s.ndim != 1 or self.timestamps_s.shape[0] != int(self.frame_count):
            raise ValueError(
                "timestamps_s must be a 1D array with one value per cube frame. "
                f"timestamps_shape={self.timestamps_s.shape}, frames={self.frame_count}"
            )

        indices_were_missing = self.frame_indices is None
        self.frame_indices = normalize_frame_indices(
            self.frame_indices,
            frame_count=int(self.frame_count),
        )
        provenance = str(self.index_provenance or "").strip()
        if not provenance:
            provenance = "synthetic_default" if indices_were_missing else "provided"
        self.index_provenance = provenance


class LineCubeAssembler:
    def __init__(self) -> None:
        self._lines: list[np.ndarray] = []
        self._timestamps_s: list[float] = []
        self._frame_indices: list[int] = []

    @property
    def frame_count(self) -> int:
        return len(self._lines)

    def append(self, frame: LineFrame) -> None:
        self._lines.append(frame.data.copy())
        self._timestamps_s.append(frame.timestamp_monotonic_s)
        self._frame_indices.append(int(frame.index))

    def build(self) -> AssembledCube:
        if not self._lines:
            raise ValueError("No frames have been appended.")

        cube = np.stack(self._lines, axis=0)
        timestamps_s = np.asarray(self._timestamps_s, dtype=np.float64)
        frame_indices = np.asarray(self._frame_indices, dtype=np.int64)
        return AssembledCube(
            cube=cube,
            timestamps_s=timestamps_s,
            frame_count=cube.shape[0],
            band_count=cube.shape[1],
            spatial_width=cube.shape[2],
            frame_indices=frame_indices,
            index_provenance="line_frame_index",
        )


def normalize_frame_indices(
    frame_indices: Sequence[int] | np.ndarray | None,
    *,
    frame_count: int,
) -> np.ndarray:
    """Return validated, strictly increasing source frame indices."""

    expected_count = int(frame_count)
    if expected_count < 0:
        raise ValueError("frame_count must be non-negative.")
    if frame_indices is None:
        return np.arange(expected_count, dtype=np.int64)

    raw = np.asarray(frame_indices)
    if raw.ndim != 1:
        raise ValueError("frame_indices must be a 1D array.")
    if raw.shape[0] != expected_count:
        raise ValueError(
            "frame_indices length must match cube frame axis. "
            f"indices={raw.shape[0]}, frames={expected_count}"
        )

    values: list[int] = []
    for position, raw_value in enumerate(raw.tolist()):
        if isinstance(raw_value, (bool, np.bool_)):
            raise ValueError(f"frame_indices[{position}] must be an integer, not bool.")
        try:
            numeric = float(raw_value)
            parsed = int(raw_value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"frame_indices[{position}] must be an integer.") from exc
        if not np.isfinite(numeric) or numeric != float(parsed):
            raise ValueError(
                f"frame_indices[{position}] must be an integer, got {raw_value!r}."
            )
        if parsed < 0:
            raise ValueError(
                f"frame_indices[{position}] must be non-negative, got {parsed}."
            )
        values.append(parsed)

    indices = np.asarray(values, dtype=np.int64)
    if indices.size > 1 and np.any(np.diff(indices) <= 0):
        raise ValueError("frame_indices must be strictly increasing and unique.")
    return indices
