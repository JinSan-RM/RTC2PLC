# Ported from spectral-runtime 5f5bca3, src/runtime/live_foreground.py
"""Bounded, causal RAW foreground extraction for an ongoing line stream."""

from __future__ import annotations

import math
from dataclasses import dataclass
from operator import index

import numpy as np
from scipy import ndimage

from .foreground import (
    _NEIGHBORHOOD,
    DEFAULT_FOREGROUND_THRESHOLD,
    ForegroundComponent,
    _clean_foreground,
    _validate_spectrum_method,
    pool_foreground_spectrum,
)


@dataclass(frozen=True, slots=True)
class _ActiveLine:
    dense: int
    raw: np.ndarray
    mask: np.ndarray


class StreamingForegroundDetector:
    """Detect objects after calibrating the first lines on an empty belt.

    A foreground stage closes after consecutive blank lines. Any accepted
    connected components in it are emitted together and in scan order. If a
    stage spans more than the pending limit, the entire stage is discarded
    through its closing blank run. Opening and spectral pooling match replay.

    Calls must provide adjacent dense ranges until finish. Process returned
    components before using pending_dense_start to release source metadata.
    """

    def __init__(
        self,
        *,
        threshold: float = DEFAULT_FOREGROUND_THRESHOLD,
        min_area: int = 256,
        spectrum_method: str = "mid-intensity",
        warmup_lines: int = 32,
        closure_lines: int = 4,
        max_pending_lines: int = 256,
    ) -> None:
        self._threshold = float(threshold)
        if not math.isfinite(self._threshold) or self._threshold <= 0:
            raise ValueError("Foreground threshold must be finite and positive.")
        if spectrum_method not in {"mean", "mid-intensity"}:
            raise ValueError(f"Unsupported foreground spectrum method: {spectrum_method!r}")
        self._spectrum_method = spectrum_method
        self._min_area = _positive_integer(min_area, "min_area")
        self._warmup_remaining = _positive_integer(warmup_lines, "warmup_lines")
        self._closure_lines = _positive_integer(closure_lines, "closure_lines")
        self._max_pending_lines = _positive_integer(max_pending_lines, "max_pending_lines")
        self._shape: tuple[int, int] | None = None
        self._next_dense: int | None = None
        self._finished = False
        self._warmup: list[np.ndarray] = []
        self._belt: np.ndarray | None = None
        self._belt_scale: np.ndarray | None = None
        self._row_reference = 0.0
        self._pending: list[_ActiveLine] = []
        self._trailing_blank = 0
        self._discarding_stage = False
        self._dropped_stage_count = 0

    @property
    def warmup_remaining(self) -> int:
        return self._warmup_remaining

    @property
    def pending_dense_start(self) -> int | None:
        """Earliest dense line that can still be used by a future emission."""
        return self._pending[0].dense if self._pending else None

    @property
    def pending_line_count(self) -> int:
        """Span between the first and last retained active lines, including interior gaps."""
        if not self._pending:
            return 0
        return self._pending[-1].dense - self._pending[0].dense + 1

    @property
    def pending_count(self) -> int:
        """Alias for pending_line_count."""
        return self.pending_line_count

    @property
    def max_pending_lines(self) -> int:
        return self._max_pending_lines

    @property
    def dropped_stage_count(self) -> int:
        return self._dropped_stage_count

    def push(self, cube: np.ndarray, *, dense_start: int) -> list[ForegroundComponent]:
        """Consume the next RAW cube in (frame, band, spatial-x) order."""
        if self._finished:
            raise RuntimeError("The foreground stream has already finished.")
        start = _positive_integer(dense_start, "dense_start", minimum=0)
        if self._next_dense is not None and start != self._next_dense:
            raise ValueError(f"Noncontiguous dense start {start}; expected {self._next_dense}.")
        raw = np.asarray(cube)
        if raw.ndim != 3 or 0 in raw.shape or raw.dtype.kind not in "uif":
            raise ValueError("Expected a nonempty numeric RAW (frame, band, spatial) cube.")
        _validate_spectrum_method(self._spectrum_method, raw.shape[1])
        shape = (raw.shape[1], raw.shape[2])
        if self._shape is not None and shape != self._shape:
            raise ValueError(f"RAW band/spatial shape changed from {self._shape} to {shape}.")
        intensity = raw.mean(axis=1, dtype=np.float32)
        if not np.isfinite(intensity).all():
            raise ValueError("RAW cube contains nonfinite intensities.")

        self._shape = shape
        self._next_dense = start + len(raw)
        warm = self._consume_warmup(intensity)
        if warm == len(raw):
            return []
        if self._belt is None or self._belt_scale is None:
            raise RuntimeError("Foreground belt calibration is incomplete.")
        contrast = (intensity[warm:] - self._belt) / self._belt_scale
        line_baseline = np.percentile(contrast, 10, axis=1, keepdims=True).astype(np.float32)
        masks = contrast - (line_baseline - self._row_reference) >= self._threshold
        completed: list[ForegroundComponent] = []
        for offset, (line, mask, active) in enumerate(
            zip(raw[warm:], masks, _has_horizontal_support(masks), strict=True), start + warm
        ):
            if active:
                self._accept_active(offset, line, mask)
            elif self._pending or self._discarding_stage:
                self._trailing_blank += 1
                if self._trailing_blank == self._closure_lines:
                    completed.extend(self._flush_stage())
                    self._discarding_stage = False
                    self._trailing_blank = 0
        return completed

    def finish(self) -> list[ForegroundComponent]:
        """Flush the pending stage at end of stream and make later calls harmless."""
        if self._finished:
            return []
        self._finished = True
        self._warmup.clear()
        return self._flush_stage()

    def discard_pending(self) -> bool:
        """Drop an unfinished stage at a source gap without resetting dense input or belt state."""
        discarded = bool(self._pending)
        if discarded:
            self._pending.clear()
            self._dropped_stage_count += 1
        self._trailing_blank = 0
        return discarded

    def _consume_warmup(self, intensity: np.ndarray) -> int:
        count = min(len(intensity), self._warmup_remaining)
        if count == 0:
            return 0
        self._warmup.append(intensity[:count].copy())
        self._warmup_remaining -= count
        if self._warmup_remaining == 0:
            belt_lines = np.concatenate(self._warmup, axis=0)
            self._warmup.clear()
            self._belt = np.percentile(belt_lines, 25, axis=0).astype(np.float32)
            self._belt_scale = np.maximum(np.abs(self._belt), 1.0)
            contrast = (belt_lines - self._belt) / self._belt_scale
            line_baseline = np.percentile(contrast, 10, axis=1).astype(np.float32)
            self._row_reference = float(np.median(line_baseline))
        return count

    def _accept_active(self, dense: int, raw: np.ndarray, mask: np.ndarray) -> None:
        self._trailing_blank = 0
        if self._discarding_stage:
            return
        if self._pending and dense - self._pending[0].dense >= self._max_pending_lines:
            self._pending.clear()
            self._discarding_stage = True
            self._dropped_stage_count += 1
            return
        self._pending.append(_ActiveLine(dense=dense, raw=raw.copy(), mask=mask.copy()))

    def _flush_stage(self) -> list[ForegroundComponent]:
        if not self._pending:
            return []
        start = self._pending[0].dense
        span = self.pending_line_count
        width = len(self._pending[0].mask)
        # The first line before this stage was belt. Use the real trailing belt
        # condition if observed, and the shared boundary padding at stream end.
        stage = np.zeros((1 + span + int(self._trailing_blank > 0), width), dtype=np.bool_)
        raw_by_row = {}
        for line in self._pending:
            row = line.dense - start
            stage[row + 1] = line.mask
            raw_by_row[row] = line.raw
        self._pending.clear()
        cleaned = _clean_foreground(stage)[1 : span + 1]
        labels, _ = ndimage.label(cleaned, structure=_NEIGHBORHOOD)
        areas = np.bincount(labels.ravel())
        components = []
        for label, bounds in enumerate(ndimage.find_objects(labels), start=1):
            if bounds is None or areas[label] < self._min_area:
                continue
            rows, cols = bounds
            mask = labels[bounds] == label
            y, x = start + rows.start, cols.start
            pixels = [
                raw_by_row[rows.start + row][:, cols].T[selection]
                for row, selection in enumerate(mask)
                if selection.any()
            ]
            yy, xx = np.nonzero(mask)
            components.append(
                ForegroundComponent(
                    bbox_xywh=(x, y, mask.shape[1], mask.shape[0]),
                    pixel_count=int(areas[label]),
                    centroid_xy=(x + float(xx.mean()), y + float(yy.mean())),
                    frame_range=(y, start + rows.stop),
                    mean_spectrum=pool_foreground_spectrum(
                        np.concatenate(pixels, axis=0), method=self._spectrum_method
                    ),
                    mask=mask,
                )
            )
        return components


def _has_horizontal_support(masks: np.ndarray) -> np.ndarray:
    # A row without a horizontal erosion seed cannot contribute to a 3x3
    # opening. At the first and last column, replay repeats the edge pixel.
    seeds = masks.copy()
    seeds[:, 1:] &= masks[:, :-1]
    seeds[:, :-1] &= masks[:, 1:]
    return seeds.any(axis=1)


def _positive_integer(value: int, name: str, *, minimum: int = 1) -> int:
    try:
        parsed = index(value)
    except TypeError as exc:
        raise ValueError(f"{name} must be an integer.") from exc
    if parsed < minimum:
        raise ValueError(f"{name} must be at least {minimum}.")
    return parsed
