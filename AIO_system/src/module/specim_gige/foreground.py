# Ported from spectral-runtime 5f5bca3, src/runtime/foreground.py
"""Class-independent foreground detection for complete RAW replay cubes."""

from __future__ import annotations

import math
from dataclasses import dataclass
from operator import index

import numpy as np
from scipy import ndimage

DEFAULT_FOREGROUND_THRESHOLD = 0.15
_NEIGHBORHOOD = ndimage.generate_binary_structure(2, 2)


def validate_foreground_sensor_format(spectrum_method: str, sensor_max: int | None) -> None:
    """Allow unknown sensor metadata and enforce the mid-intensity DN scale when known."""
    if spectrum_method == "mid-intensity" and sensor_max not in (None, 4095):
        raise ValueError(
            f"Mid-intensity requires 12-bit RAW input; source sensor maximum is {sensor_max}."
        )


@dataclass(frozen=True, slots=True)
class ForegroundComponent:
    bbox_xywh: tuple[int, int, int, int]
    pixel_count: int
    centroid_xy: tuple[float, float]
    frame_range: tuple[int, int]
    mean_spectrum: np.ndarray
    mask: np.ndarray | None = None


def extract_foreground_components(
    cube: np.ndarray,
    *,
    threshold: float = DEFAULT_FOREGROUND_THRESHOLD,
    min_area: int = 32,
    valid_x_min: int | None = None,
    valid_x_max: int | None = None,
    spectrum_method: str = "mean",
) -> list[ForegroundComponent]:
    """Detect bright objects against the belt in (frame, band, spatial-x) RAW DN.

    The lower temporal quartile estimates the belt intensity separately at
    each column. The threshold is fractional brightness above that baseline
    after subtracting each line's low-percentile deviation from the recording.
    This assumes the belt is visible in at least a quarter of the frames at
    each column and across at least a tenth of each scan line.

    The optional x window and the output frame ranges are half-open. The mask
    is relative to the output bounding box. Spectra retain the cube's RAW scale.
    """
    array = np.asarray(cube)
    if array.ndim != 3 or any(length == 0 for length in array.shape):
        raise ValueError("RAW cube must have nonempty (frame, band, spatial) dimensions.")
    _validate_spectrum_method(spectrum_method, array.shape[1])
    if not math.isfinite(threshold) or threshold <= 0:
        raise ValueError("Foreground threshold must be finite and positive.")
    width = array.shape[2]
    try:
        left = 0 if valid_x_min is None else index(valid_x_min)
        right = width if valid_x_max is None else index(valid_x_max)
        min_pixels = index(min_area)
    except TypeError as exc:
        raise ValueError("Foreground minimum area and x bounds must be integers.") from exc
    if min_pixels < 1 or not (0 <= left < right <= width):
        raise ValueError("Foreground minimum area or x window is outside the valid range.")

    contrast = _relative_belt_contrast(array)
    foreground = _clean_foreground(contrast[:, left:right] >= threshold)
    component_map, _ = ndimage.label(foreground, structure=_NEIGHBORHOOD)
    areas = np.bincount(component_map.ravel())
    spectra = np.swapaxes(array, 1, 2)
    components: list[ForegroundComponent] = []
    for component_index, bounds in enumerate(ndimage.find_objects(component_map), start=1):
        if bounds is None or areas[component_index] < min_pixels:
            continue
        rows, cols = bounds
        mask = component_map[bounds] == component_index
        x, y = left + cols.start, rows.start
        height, span = mask.shape
        pixel_rows, pixel_cols = np.nonzero(mask)
        component_data = spectra[rows, x : x + span][mask]
        components.append(
            ForegroundComponent(
                bbox_xywh=(x, y, span, height),
                pixel_count=int(areas[component_index]),
                centroid_xy=(x + float(pixel_cols.mean()), y + float(pixel_rows.mean())),
                frame_range=(y, rows.stop),
                mean_spectrum=pool_foreground_spectrum(component_data, method=spectrum_method),
                mask=mask,
            )
        )
    return components


def pool_foreground_spectrum(pixel_spectra: np.ndarray, *, method: str = "mean") -> np.ndarray:
    """Pool (pixel, band) RAW spectra using a plain or mid-brightness mean.

    The mid-intensity contract is for 100-band, 12-bit RAW captures. It filters
    near-saturated pixels when unsaturated pixels are available and keeps the
    central 35th to 72nd percentiles by the mean DN over bands 20 through 83.
    All bands are retained in the pooled spectrum.
    """
    pixels = np.asarray(pixel_spectra)
    if pixels.ndim != 2 or 0 in pixels.shape:
        raise ValueError("Foreground spectra must have nonempty (pixel, band) dimensions.")
    _validate_spectrum_method(method, pixels.shape[1])
    if method == "mid-intensity":
        pixels = pixels.astype(np.float32, copy=False)
        unsaturated = pixels[:, 2:98].max(axis=1) < 4054
        if np.any(unsaturated):
            pixels = pixels[unsaturated]
        brightness = pixels[:, 20:84].mean(axis=1)
        lower, upper = np.quantile(brightness, [0.35, 0.72])
        central = (brightness >= lower) & (brightness <= upper)
        if np.any(central):
            pixels = pixels[central]
    return pixels.mean(axis=0, dtype=np.float32)


def _validate_spectrum_method(method: str, band_count: int) -> None:
    if method not in {"mean", "mid-intensity"}:
        raise ValueError(f"Unsupported foreground spectrum method: {method!r}")
    if method == "mid-intensity" and band_count != 100:
        raise ValueError("Mid-intensity foreground pooling requires a 100-band RAW cube.")


def _relative_belt_contrast(cube: np.ndarray) -> np.ndarray:
    intensity = cube.mean(axis=1, dtype=np.float32)
    if not np.all(np.isfinite(intensity)):
        raise ValueError("RAW cube contains nonfinite intensities.")
    background = np.percentile(intensity, 25, axis=0).astype(np.float32)
    contrast = (intensity - background) / np.maximum(np.abs(background), 1.0)
    line_background = np.percentile(contrast, 10, axis=1, keepdims=True).astype(np.float32)
    return contrast - (line_background - np.median(line_background))


def _clean_foreground(mask: np.ndarray) -> np.ndarray:
    # Edge padding keeps otherwise valid objects that meet the scan or x window boundary.
    padded = np.pad(mask, 1, mode="edge")
    return ndimage.binary_opening(padded, structure=_NEIGHBORHOOD)[1:-1, 1:-1]
