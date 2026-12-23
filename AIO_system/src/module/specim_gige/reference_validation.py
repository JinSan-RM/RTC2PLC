# Adapted from spectral-runtime 5f5bca3, src/calibration.
from __future__ import annotations

import math
from typing import Any, Mapping


def reference_manifest_setting_mismatches(
    dark_manifest: Mapping[str, Any],
    white_manifest: Mapping[str, Any],
) -> list[str]:
    mismatches = _setting_mismatches(
        _effective_settings(dark_manifest),
        _effective_settings(white_manifest),
        left_label="dark",
        right_label="white",
    )
    dark_camera = _as_mapping(dark_manifest.get("camera_info"))
    white_camera = _as_mapping(white_manifest.get("camera_info"))
    dark_source = _as_mapping(dark_manifest.get("source"))
    white_source = _as_mapping(white_manifest.get("source"))

    for key in ("provider", "model", "serial_number"):
        dark_value = str(dark_camera.get(key) or "").strip()
        white_value = str(white_camera.get(key) or "").strip()
        if dark_value and white_value and dark_value != white_value:
            mismatches.append(f"camera_info.{key}: dark={dark_value}, white={white_value}")

    dark_provider = str(dark_source.get("provider") or "").strip()
    white_provider = str(white_source.get("provider") or "").strip()
    if dark_provider and white_provider and dark_provider != white_provider:
        mismatches.append(f"source.provider: dark={dark_provider}, white={white_provider}")

    dark_readback = _reference_acquisition_readback(dark_manifest)
    white_readback = _reference_acquisition_readback(white_manifest)
    for key in (
        "gain", "digital_gain_code", "fine_gain_multiplier", "binning_spectral", "binning_spatial",
        "offset_x", "offset_y", "exposure_time_us", "acquisition_line_rate",
    ):
        dark_number = _coerce_float(dark_readback.get(key))
        white_number = _coerce_float(white_readback.get(key))
        if (
            dark_number is not None and math.isfinite(dark_number)
            and white_number is not None and math.isfinite(white_number)
            and abs(dark_number - white_number) > 1e-6
        ):
            mismatches.append(f"acquisition_readback.{key}: dark={dark_number}, white={white_number}")
    for key in ("gain_feature", "pixel_format"):
        dark_value = str(dark_readback.get(key) or "").strip()
        white_value = str(white_readback.get(key) or "").strip()
        if (
            dark_value.casefold() not in {"", "unknown"}
            and white_value.casefold() not in {"", "unknown"}
            and dark_value != white_value
        ):
            mismatches.append(f"acquisition_readback.{key}: dark={dark_value}, white={white_value}")
    return mismatches


def _reference_acquisition_readback(manifest: Mapping[str, Any]) -> dict[str, Any]:
    stream_stats = _as_mapping(manifest.get("stream_stats"))
    return {
        **_as_mapping(stream_stats.get("transport")),
        **_as_mapping(stream_stats.get("acquisition_readback")),
    }


def _setting_mismatches(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    *,
    left_label: str,
    right_label: str,
) -> list[str]:
    mismatches: list[str] = []
    for key in ("band_count", "spatial_width", "integration_time_us"):
        left_value = _first_present(left, key)
        right_value = _first_present(right, key)
        left_number = _coerce_float(left_value)
        right_number = _coerce_float(right_value)
        if left_number is not None and right_number is not None and int(left_number) != int(right_number):
            mismatches.append(
                f"{key}: {left_label}={left_value}, {right_label}={right_value}"
            )

    left_line_rate = _coerce_float(_first_present(left, "line_rate_hz"))
    right_line_rate = _coerce_float(_first_present(right, "line_rate_hz"))
    if left_line_rate is not None and right_line_rate is not None:
        if abs(left_line_rate - right_line_rate) > 1e-6:
            mismatches.append(
                f"line_rate_hz: {left_label}={left_line_rate}, {right_label}={right_line_rate}"
            )
    return mismatches


def _effective_settings(manifest: Mapping[str, Any]) -> dict[str, Any]:
    actual = _as_mapping(manifest.get("actual_settings"))
    if actual:
        return actual
    return _as_mapping(manifest.get("settings"))


def _as_mapping(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _first_present(mapping: Mapping[str, Any], key: str) -> Any | None:
    if key in mapping and mapping[key] is not None:
        return mapping[key]
    if key == "integration_time_us" and mapping.get("exposure_time_us") is not None:
        return mapping["exposure_time_us"]
    if key == "exposure_time_us" and mapping.get("integration_time_us") is not None:
        return mapping["integration_time_us"]
    return None


def _coerce_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
