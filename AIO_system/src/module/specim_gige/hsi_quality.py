"""RAW sensor QC and pseudo-RGB normalization from spectral-runtime 5f5bca3."""
from __future__ import annotations

import re
from typing import Any, Mapping

import numpy as np

from .base import CameraInfo

_SCHEMA_VERSION = "hsi_quality.v2"


def compute_hsi_quality_summary(
    cube: np.ndarray,
    *,
    manifest: Mapping[str, Any] | None = None,
    high_clip_ratio: float = 0.99,
    low_clip_ratio: float = 0.01,
    dead_band_std_epsilon: float = 1e-6,
    head_count: int = 12,
) -> dict[str, object]:
    array = np.asarray(cube)
    if array.ndim != 3:
        raise ValueError(f"Expected 3D cube (frame, band, spatial), got shape={array.shape!r}")

    frame_count, band_count, spatial_width = array.shape
    if frame_count <= 0 or band_count <= 0 or spatial_width <= 0:
        raise ValueError(f"Invalid cube shape for quality summary: {array.shape!r}")

    values = array.astype(np.float32, copy=False)
    frame_means = np.mean(values, axis=(1, 2))
    band_means = np.mean(values, axis=(0, 2))
    band_stds = np.std(values, axis=(0, 2))
    flat = values.reshape(-1)

    dtype = array.dtype
    sensor_bits, range_source = _capture_sensor_bits(manifest or {})
    sensor_ceiling = None
    if sensor_bits is not None:
        sensor_min = 0.0
        sensor_ceiling = (1 << sensor_bits) - 1
        sensor_max = float(sensor_ceiling)
    elif np.issubdtype(dtype, np.integer):
        info = np.iinfo(dtype)
        sensor_min = float(info.min)
        sensor_ceiling = int(info.max)
        sensor_max = float(sensor_ceiling)
        sensor_bits = int(info.bits)
        range_source = "dtype"
    else:
        sensor_min = float(np.min(flat))
        sensor_max = float(np.max(flat))
        range_source = "observed"

    high_ratio = float(np.clip(high_clip_ratio, 0.0, 1.0))
    low_ratio = float(np.clip(low_clip_ratio, 0.0, 1.0))
    if low_ratio > high_ratio:
        low_ratio, high_ratio = high_ratio, low_ratio
    sensor_span = max(sensor_max - sensor_min, 1e-12)
    high_threshold = sensor_min + sensor_span * high_ratio
    low_threshold = sensor_min + sensor_span * low_ratio

    sat_low_ratio = float(np.mean(values <= low_threshold))
    band_high_count = np.count_nonzero(values >= high_threshold, axis=(0, 2))
    high_count = int(band_high_count.sum())
    sat_high_ratio = high_count / array.size
    band_high_saturation_ratio = band_high_count / (frame_count * spatial_width)
    sensor_max_count = (
        int(np.count_nonzero(array == sensor_ceiling)) if sensor_ceiling is not None else None
    )

    p01, p50, p99 = np.percentile(flat, [1.0, 50.0, 99.0]).tolist()
    used_dynamic_range = max(0.0, p99 - p01)
    dynamic_range_ratio = float(used_dynamic_range / sensor_span) if sensor_span > 0 else 0.0

    frame_mean_mean = float(np.mean(frame_means))
    frame_mean_std = float(np.std(frame_means))
    frame_mean_cv = float(frame_mean_std / max(abs(frame_mean_mean), 1e-12))

    dead_band_count = int(np.sum(band_stds <= float(dead_band_std_epsilon)))
    dead_band_ratio = float(dead_band_count / max(1, band_count))
    max_saturated_band_index = int(np.argmax(band_high_saturation_ratio))
    max_saturated_band_ratio = float(band_high_saturation_ratio[max_saturated_band_index])

    exposure_status = _resolve_exposure_status(
        sat_high_ratio=sat_high_ratio,
        sat_low_ratio=sat_low_ratio,
        dynamic_range_ratio=dynamic_range_ratio,
    )

    head = max(1, min(int(head_count), band_count))
    return {
        "schema_version": _SCHEMA_VERSION,
        "shape": {
            "frame_count": frame_count,
            "band_count": band_count,
            "spatial_width": spatial_width,
        },
        "dtype": str(dtype),
        "sensor_range": {
            "min": sensor_min,
            "max": sensor_max,
            "bits": sensor_bits,
            "source": range_source,
        },
        "intensity": {
            "min": float(np.min(flat)),
            "max": float(np.max(flat)),
            "mean": float(np.mean(flat)),
            "std": float(np.std(flat)),
            "p01": p01,
            "p50": p50,
            "p99": p99,
        },
        "saturation": {
            "high_threshold": high_threshold,
            "low_threshold": low_threshold,
            "high_ratio": sat_high_ratio,
            "high_count": high_count,
            "low_ratio": sat_low_ratio,
            "sensor_max_count": sensor_max_count,
            "sensor_max_ratio": (
                sensor_max_count / array.size if sensor_max_count is not None else None
            ),
            "max_saturated_band_index": max_saturated_band_index,
            "max_saturated_band_ratio": max_saturated_band_ratio,
            "band_high_ratio_head": [
                float(v) for v in band_high_saturation_ratio[:head].tolist()
            ],
        },
        "dynamic_range": {
            "used": used_dynamic_range,
            "total": sensor_span,
            "used_ratio": dynamic_range_ratio,
        },
        "temporal": {
            "frame_mean_min": float(np.min(frame_means)),
            "frame_mean_max": float(np.max(frame_means)),
            "frame_mean_std": frame_mean_std,
            "frame_mean_cv": frame_mean_cv,
        },
        "spectral": {
            "dead_band_count": dead_band_count,
            "dead_band_ratio": dead_band_ratio,
            "band_mean_head": [float(v) for v in band_means[:head].tolist()],
            "band_std_head": [float(v) for v in band_stds[:head].tolist()],
        },
        "exposure_status": exposure_status,
    }


def _capture_sensor_bits(manifest: Mapping[str, Any]) -> tuple[int | None, str | None]:
    stream_stats = manifest.get("stream_stats")
    readback = (
        stream_stats.get("acquisition_readback") if isinstance(stream_stats, Mapping) else None
    )
    pixel_format_value = readback.get("pixel_format") if isinstance(readback, Mapping) else None
    pixel_format = str(pixel_format_value or "").strip().casefold()
    if pixel_format:
        match = re.fullmatch(r"mono(8|10|12|14|16)(?:p|packed)?", pixel_format)
        return (int(match[1]), "pixel_format") if match else (None, None)

    info = manifest.get("camera_info")
    if isinstance(info, CameraInfo):
        info = info.to_dict()
    if isinstance(info, Mapping) and info.get("provider") == "gige_raw":
        # Both direct GigE profiles only accept 12-bit GVSP pixel formats.
        model = str(info.get("model", "")).strip().casefold()
        if model in {"fx10+", "fx10plus", "fx17e"}:
            return 12, "gige_camera_profile"
    return None, None


def _resolve_exposure_status(
    *,
    sat_high_ratio: float,
    sat_low_ratio: float,
    dynamic_range_ratio: float,
) -> str:
    if sat_high_ratio >= 0.01:
        return "high_clip_risk"
    if sat_low_ratio >= 0.60:
        return "low_clip_risk"
    if dynamic_range_ratio < 0.10:
        return "low_contrast"
    return "ok"



def normalize_preview(image: np.ndarray) -> np.ndarray:
    if image.ndim != 3 or image.shape[-1] != 3:
        raise ValueError("Expected a preview image with shape (..., ..., 3).")

    normalized = image.copy()
    for channel_index in range(3):
        channel = normalized[..., channel_index]
        low = float(np.percentile(channel, 1.0))
        high = float(np.percentile(channel, 99.0))
        if high <= low:
            normalized[..., channel_index] = 0.0
            continue
        normalized[..., channel_index] = (channel - low) / (high - low)

    normalized = np.clip(normalized, 0.0, 1.0)
    return np.round(normalized * 255.0).astype(np.uint8)
