from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

import numpy as np

from camera.base import CameraInfo, CameraSettings
from camera.cube_assembler import AssembledCube, normalize_frame_indices
from common.paths import ensure_directory


def write_capture_session(
    session_dir: Path,
    assembled_cube: AssembledCube,
    camera_info: CameraInfo,
    settings: CameraSettings,
    requested_settings: CameraSettings | None = None,
    preview_filename: str | None = None,
    stream_stats: dict[str, object] | None = None,
    frame_filter_summary: dict[str, object] | None = None,
    capture_metadata: dict[str, object] | None = None,
    hsi_quality: dict[str, object] | None = None,
) -> Path:
    ensure_directory(session_dir)

    expected_cube_shape = (
        int(assembled_cube.frame_count),
        int(assembled_cube.band_count),
        int(assembled_cube.spatial_width),
    )
    if assembled_cube.cube.ndim != 3 or assembled_cube.cube.shape != expected_cube_shape:
        raise ValueError(
            "assembled cube dimensions do not match its cube shape: "
            f"declared={expected_cube_shape}, actual={assembled_cube.cube.shape}"
        )
    if (
        assembled_cube.timestamps_s.ndim != 1
        or assembled_cube.timestamps_s.shape[0] != int(assembled_cube.frame_count)
    ):
        raise ValueError("assembled cube timestamps must contain one value per frame")
    frame_indices = normalize_frame_indices(
        assembled_cube.frame_indices,
        frame_count=int(assembled_cube.frame_count),
    )
    index_provenance = str(assembled_cube.index_provenance or "provided").strip() or "provided"
    np.save(session_dir / "lines.npy", assembled_cube.cube, allow_pickle=False)
    np.save(session_dir / "timestamps.npy", assembled_cube.timestamps_s, allow_pickle=False)
    np.save(session_dir / "frame_indices.npy", frame_indices, allow_pickle=False)
    created_at_utc = datetime.now(timezone.utc).isoformat()

    actual_settings = _settings_payload_for_saved_cube(settings.to_dict(), assembled_cube)
    requested_payload = requested_settings.to_dict() if requested_settings is not None else settings.to_dict()
    runtime_settings = _settings_payload_for_saved_cube(requested_payload, assembled_cube)

    capture_metadata_payload = capture_metadata or {}
    frame_filter_summary_payload = frame_filter_summary or {}
    stream_stats_payload = _normalize_stream_stats(
        stream_stats or {},
        frame_filter_summary=frame_filter_summary_payload,
    )
    hsi_quality_payload = hsi_quality or {}

    manifest = {
        "created_at_utc": created_at_utc,
        "frame_count": assembled_cube.frame_count,
        "band_count": assembled_cube.band_count,
        "spatial_width": assembled_cube.spatial_width,
        "dtype": str(assembled_cube.cube.dtype),
        "files": {
            "lines": "lines.npy",
            "timestamps": "timestamps.npy",
            "frame_indices": "frame_indices.npy",
            "preview": preview_filename,
        },
        "camera_info": camera_info.to_dict(),
        "settings": runtime_settings,
        "requested_settings": dict(runtime_settings),
        "actual_settings": actual_settings,
        "stream_stats": stream_stats_payload,
        "index_provenance": index_provenance,
        "frame_lineage": _build_frame_lineage(
            stream_stats_payload,
            frame_indices=frame_indices,
            index_provenance=index_provenance,
        ),
        "frame_filter_summary": frame_filter_summary_payload,
        "capture_metadata": capture_metadata_payload,
        "hsi_quality": hsi_quality_payload,
        "metadata_schema_version": "capture-metadata.v1",
        "metadata": _build_metadata_summary(
            session_dir=session_dir,
            created_at_utc=created_at_utc,
            assembled_cube=assembled_cube,
            camera_info=camera_info,
            settings=requested_settings or settings,
            stream_stats=stream_stats_payload,
            capture_metadata=capture_metadata_payload,
            hsi_quality=hsi_quality_payload,
        ),
    }

    manifest_path = session_dir / "manifest.json"
    with manifest_path.open("w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2)
    return manifest_path


def _settings_payload_for_saved_cube(
    settings: Mapping[str, object],
    assembled_cube: AssembledCube,
) -> dict[str, object]:
    payload = dict(settings)
    payload["band_count"] = int(assembled_cube.band_count)
    payload["spatial_width"] = int(assembled_cube.spatial_width)
    payload["max_frames"] = int(assembled_cube.frame_count)
    return payload


def _build_metadata_summary(
    *,
    session_dir: Path,
    created_at_utc: str,
    assembled_cube: AssembledCube,
    camera_info: CameraInfo,
    settings: CameraSettings,
    stream_stats: Mapping[str, object],
    capture_metadata: Mapping[str, object],
    hsi_quality: Mapping[str, object],
) -> dict[str, object]:
    measurement_id = str(session_dir.name)
    files_size_bytes = (
        _safe_file_size(session_dir / "lines.npy")
        + _safe_file_size(session_dir / "timestamps.npy")
        + _safe_file_size(session_dir / "frame_indices.npy")
    )
    sensor_max = _safe_nested_float(hsi_quality, ("sensor_range", "max"))
    return {
        "measurement": {
            "measurement_id": measurement_id,
            "converted_to": str(capture_metadata.get("converted_to", "Absorbance")),
            "created_by": str(capture_metadata.get("created_by", "Unknown")),
            "created_at_utc": created_at_utc,
            "modified_at_utc": created_at_utc,
            "file_size_bytes": files_size_bytes,
        },
        "dimension": {
            "frames": int(assembled_cube.frame_count),
            "pixels_per_line": int(assembled_cube.spatial_width),
            "spectral_bands": int(assembled_cube.band_count),
            "resolution_mm_per_pixel": _safe_float(capture_metadata.get("resolution_mm_per_pixel")),
            "length_mm": _safe_float(capture_metadata.get("length_mm")),
        },
        "camera": {
            "dropped_frames": int(_safe_float(stream_stats.get("dropped_frames")) or 0),
            "app_queue_dropped_frames": _safe_nonnegative_int(
                stream_stats.get("app_queue_dropped_frames")
            ),
            "device_gap_dropped_frames": _safe_nonnegative_int(
                stream_stats.get("device_gap_dropped_frames")
            ),
            "native_dropped_frames": _safe_nonnegative_int(
                stream_stats.get("native_dropped_frames")
            ),
            "ring_buffer_dropped_frames": _safe_nonnegative_int(
                stream_stats.get("ring_buffer_dropped_frames")
            ),
            "filter_rejected_frames": _safe_nonnegative_int(
                stream_stats.get("filter_rejected_frames")
            ),
            "frame_index_ranges": _canonical_frame_index_ranges(stream_stats),
            "frame_rate_hz": float(settings.line_rate_hz),
            "integration_time_us": int(settings.integration_time_us),
            "exposure_time_us": int(settings.exposure_time_us),
            "max_signal": sensor_max,
            "serial_number": str(camera_info.serial_number),
            "type": str(camera_info.provider),
            "rgb_bands": [int(band) for band in settings.rgb_bands],
            "max_saturated_band_index": _safe_nested_float(
                hsi_quality, ("saturation", "max_saturated_band_index")
            ),
            "max_saturated_band_ratio": _safe_nested_float(
                hsi_quality, ("saturation", "max_saturated_band_ratio")
            ),
        },
        "references": {
            "white_reference": capture_metadata.get("white_reference", {}),
            "dark_reference": capture_metadata.get("dark_reference", {}),
        },
        "other": {
            "project_id": str(capture_metadata.get("project_id", "")),
            "project_name": str(capture_metadata.get("project_name", "")),
            "app_version": str(capture_metadata.get("app_version", "spectral-runtime-dev")),
        },
    }


def _normalize_stream_stats(
    stream_stats: Mapping[str, object],
    *,
    frame_filter_summary: Mapping[str, object],
) -> dict[str, object]:
    payload = dict(stream_stats)
    legacy_queue_drops = _safe_nonnegative_int(payload.get("dropped_frames"))
    if "app_queue_dropped_frames" in payload:
        app_queue_drops = _safe_nonnegative_int(payload.get("app_queue_dropped_frames"))
    else:
        app_queue_drops = legacy_queue_drops

    # Preserve the historical field while making its queue-only meaning clear.
    payload["dropped_frames"] = app_queue_drops
    payload["app_queue_dropped_frames"] = app_queue_drops
    for key in (
        "device_gap_dropped_frames",
        "native_dropped_frames",
        "ring_buffer_dropped_frames",
        "ring_buffer_lag_frames",
        "ring_buffer_lag_max_frames",
    ):
        payload[key] = _safe_nonnegative_int(payload.get(key))

    filter_fields = {
        "filter_rejected_frames": "rejected_frames",
        "filter_shape_mismatch_frames": "shape_mismatch_frames",
        "filter_dark_frames": "dark_frames",
        "filter_max_consecutive_rejected_frames": "max_consecutive_rejected_frames",
    }
    for stream_key, filter_key in filter_fields.items():
        value = payload.get(stream_key, frame_filter_summary.get(filter_key))
        payload[stream_key] = _safe_nonnegative_int(value)

    payload["device_gap_ranges"] = _normalize_exact_index_ranges(
        payload.get("device_gap_ranges"),
        field_name="device_gap_ranges",
        default_reason="source_index_gap",
        allowed_reasons={"source_index_gap"},
    )
    payload["app_queue_drop_ranges"] = _normalize_exact_index_ranges(
        payload.get("app_queue_drop_ranges"),
        field_name="app_queue_drop_ranges",
        default_reason="application_queue_full",
        allowed_reasons={"application_queue_full"},
    )
    payload["filter_reject_ranges"] = _normalize_exact_index_ranges(
        payload.get("filter_reject_ranges"),
        field_name="filter_reject_ranges",
        default_reason="filter_reject",
        allowed_reasons={"shape_mismatch", "dark", "filter_reject"},
    )

    raw_ranges = payload.get("frame_index_ranges")
    ranges = dict(raw_ranges) if isinstance(raw_ranges, Mapping) else {}
    for range_name, start_key, end_key in (
        ("source", "source_frame_index_start", "source_frame_index_end"),
        ("captured", "captured_frame_index_start", "captured_frame_index_end"),
    ):
        raw_range = ranges.get(range_name)
        range_payload = dict(raw_range) if isinstance(raw_range, Mapping) else {}
        first = payload.get(start_key, range_payload.get("first"))
        last = payload.get(end_key, range_payload.get("last"))
        payload[start_key] = _safe_optional_int(first)
        payload[end_key] = _safe_optional_int(last)
        ranges[range_name] = {
            "first": payload[start_key],
            "last": payload[end_key],
        }
    raw_enqueued_range = ranges.get("enqueued", ranges.get("app_queue"))
    enqueued_range = (
        dict(raw_enqueued_range) if isinstance(raw_enqueued_range, Mapping) else {}
    )
    queue_first = payload.get("queue_frame_index_start", enqueued_range.get("first"))
    queue_last = payload.get("queue_frame_index_end", enqueued_range.get("last"))
    payload["queue_frame_index_start"] = _safe_optional_int(queue_first)
    payload["queue_frame_index_end"] = _safe_optional_int(queue_last)
    normalized_enqueued_range = {
        "first": payload["queue_frame_index_start"],
        "last": payload["queue_frame_index_end"],
    }
    ranges["enqueued"] = dict(normalized_enqueued_range)
    # Preserve the pre-lineage key as an explicitly documented alias only.
    ranges["app_queue"] = dict(normalized_enqueued_range)
    payload["frame_index_ranges"] = ranges
    return payload


def _build_frame_lineage(
    stream_stats: Mapping[str, object],
    *,
    frame_indices: np.ndarray,
    index_provenance: str,
) -> dict[str, object]:
    canonical_ranges = _canonical_frame_index_ranges(stream_stats)
    persisted_index_range = {
        "first": int(frame_indices[0]) if frame_indices.size else None,
        "last": int(frame_indices[-1]) if frame_indices.size else None,
    }
    return {
        "index_provenance": str(index_provenance),
        "persisted_frame_indices": {
            "count": int(frame_indices.shape[0]),
            **persisted_index_range,
        },
        "drop_counters": {
            "device_gap": _safe_nonnegative_int(
                stream_stats.get("device_gap_dropped_frames")
            ),
            "native": _safe_nonnegative_int(stream_stats.get("native_dropped_frames")),
            "ring_buffer": _safe_nonnegative_int(
                stream_stats.get("ring_buffer_dropped_frames")
            ),
            "app_queue": _safe_nonnegative_int(
                stream_stats.get("app_queue_dropped_frames")
            ),
            "filter": _safe_nonnegative_int(stream_stats.get("filter_rejected_frames")),
        },
        "ring_buffer_lag": {
            "current_frames": _safe_nonnegative_int(
                stream_stats.get("ring_buffer_lag_frames")
            ),
            "max_frames": _safe_nonnegative_int(
                stream_stats.get("ring_buffer_lag_max_frames")
            ),
        },
        "frame_index_ranges": canonical_ranges,
        "device_gap_ranges": [
            dict(item)
            for item in stream_stats.get("device_gap_ranges", [])
            if isinstance(item, Mapping)
        ],
        "app_queue_drop_ranges": [
            dict(item)
            for item in stream_stats.get("app_queue_drop_ranges", [])
            if isinstance(item, Mapping)
        ],
        "filter_reject_ranges": [
            dict(item)
            for item in stream_stats.get("filter_reject_ranges", [])
            if isinstance(item, Mapping)
        ],
    }


def _normalize_exact_index_ranges(
    raw_ranges: object,
    *,
    field_name: str,
    default_reason: str,
    allowed_reasons: set[str],
) -> list[dict[str, object]]:
    if raw_ranges is None:
        return []
    if not isinstance(raw_ranges, (list, tuple)):
        raise ValueError(f"{field_name} must be a list of index ranges")

    normalized: list[dict[str, object]] = []
    for position, raw_range in enumerate(raw_ranges):
        if not isinstance(raw_range, Mapping):
            raise ValueError(f"{field_name}[{position}] must be an object")
        start = _strict_nonnegative_index(raw_range.get("start_index"))
        end = _strict_nonnegative_index(raw_range.get("end_index"))
        if start is None or end is None or end < start:
            raise ValueError(
                f"{field_name}[{position}] has an invalid start_index/end_index"
            )
        expected_count = end - start + 1
        raw_count = raw_range.get("count")
        if raw_count is not None and _strict_nonnegative_index(raw_count) != expected_count:
            raise ValueError(f"{field_name}[{position}] count does not match its range")
        reason = str(raw_range.get("reason") or default_reason).strip() or default_reason
        if reason not in allowed_reasons:
            reason = default_reason

        if normalized:
            previous = normalized[-1]
            previous_end = int(previous["end_index"])
            if start <= previous_end:
                raise ValueError(f"{field_name} must be strictly ordered and non-overlapping")
            if reason == previous["reason"] and start == previous_end + 1:
                previous["end_index"] = end
                previous["count"] = int(previous["end_index"]) - int(
                    previous["start_index"]
                ) + 1
                continue
        normalized.append(
            {
                "start_index": start,
                "end_index": end,
                "count": expected_count,
                "reason": reason,
            }
        )
    return normalized


def _canonical_frame_index_ranges(
    stream_stats: Mapping[str, object],
) -> dict[str, object]:
    raw_ranges = stream_stats.get("frame_index_ranges")
    ranges = dict(raw_ranges) if isinstance(raw_ranges, Mapping) else {}
    return {
        "source": ranges.get("source", {}),
        "enqueued": ranges.get("enqueued", ranges.get("app_queue", {})),
        "captured": ranges.get("captured", {}),
    }


def _safe_file_size(path: Path) -> int:
    try:
        return int(path.stat().st_size)
    except OSError:
        return 0


def _safe_float(value: object) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_optional_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _safe_nonnegative_int(value: object) -> int:
    parsed = _safe_optional_int(value)
    return max(0, parsed or 0)


def _strict_nonnegative_index(value: object) -> int | None:
    if value is None or isinstance(value, (bool, np.bool_)):
        return None
    try:
        numeric = float(value)
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not np.isfinite(numeric) or numeric != float(parsed) or parsed < 0:
        return None
    return parsed


def _safe_nested_float(payload: Mapping[str, object], path: tuple[str, str]) -> float | None:
    first = payload.get(path[0])
    if not isinstance(first, Mapping):
        return None
    return _safe_float(first.get(path[1]))
