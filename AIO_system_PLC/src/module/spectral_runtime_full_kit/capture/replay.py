from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping

import numpy as np

from camera.base import (
    CameraInfo,
    CameraProvider,
    CameraSettings,
    FrameSource,
    LineFrame,
    camera_info_from_mapping,
    camera_settings_from_mapping,
)
from camera.cube_assembler import normalize_frame_indices


class ReplayFrameSource(FrameSource):
    # Saved frames already include the capture-time orientation.
    mirror_already_applied = True

    def __init__(self, session_dir: Path) -> None:
        self._session_dir = session_dir
        self._manifest = load_manifest(session_dir)
        files = self._manifest.get("files")
        if not isinstance(files, dict):
            raise ValueError("Replay manifest files entry must be an object.")
        lines_path = session_dir / str(files["lines"])
        timestamps_path = session_dir / str(files["timestamps"])
        self._cube = np.load(lines_path, allow_pickle=False)
        self._timestamps_s = np.load(timestamps_path, allow_pickle=False)
        _validate_replay_arrays(self._cube, self._timestamps_s)
        self._frame_indices, self._index_provenance = _load_replay_frame_indices(
            session_dir=session_dir,
            manifest=self._manifest,
            files=files,
            frame_count=int(self._cube.shape[0]),
        )
        self._settings = _resolve_replay_settings(self._manifest, self._cube)
        self._camera_info = camera_info_from_mapping(self._manifest["camera_info"])
        self._closed = False

    @property
    def camera_info(self) -> CameraInfo:
        return self._camera_info

    @property
    def settings(self) -> CameraSettings:
        return self._settings

    @property
    def frame_indices(self) -> np.ndarray:
        return self._frame_indices.copy()

    @property
    def index_provenance(self) -> str:
        return self._index_provenance

    def get_status(self) -> dict[str, object]:
        stream_stats = self._manifest.get("stream_stats")
        readback = (
            stream_stats.get("acquisition_readback") if isinstance(stream_stats, Mapping) else None
        )
        return dict(readback) if isinstance(readback, Mapping) else {}

    def frames(self, max_frames: int | None = None):
        total_frames = self._cube.shape[0]
        if max_frames is not None:
            total_frames = min(total_frames, max_frames)

        for position in range(total_frames):
            if self._closed:
                break
            yield LineFrame(
                index=int(self._frame_indices[position]),
                timestamp_monotonic_s=float(self._timestamps_s[position]),
                data=self._cube[position],
            )

    def close(self) -> None:
        self._closed = True


class ReplayCameraProvider(CameraProvider):
    def __init__(self, session_dir: Path) -> None:
        self._session_dir = session_dir

    def open(self, settings: CameraSettings | None = None) -> FrameSource:
        return ReplayFrameSource(self._session_dir)


def load_manifest(session_dir: Path) -> dict[str, Any]:
    manifest_path = session_dir / "manifest.json"
    with manifest_path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"Invalid manifest payload in {manifest_path}")
    return payload


def _validate_replay_arrays(cube: np.ndarray, timestamps_s: np.ndarray) -> None:
    if cube.ndim != 3:
        raise ValueError("Replay lines array must be 3D (frames, bands, spatial_width).")
    if timestamps_s.ndim != 1:
        raise ValueError("Replay timestamps array must be 1D.")
    if timestamps_s.shape[0] != cube.shape[0]:
        raise ValueError(
            "Replay timestamps length must match cube frame axis. "
            f"timestamps={timestamps_s.shape[0]}, frames={cube.shape[0]}"
        )


def _load_replay_frame_indices(
    *,
    session_dir: Path,
    manifest: dict[str, Any],
    files: dict[str, Any],
    frame_count: int,
) -> tuple[np.ndarray, str]:
    frame_indices_filename = files.get("frame_indices")
    if frame_indices_filename is None:
        # Legacy sessions remain read-only. Synthesize only in memory and make
        # the provenance explicit so downstream code cannot mistake it for SDK
        # frame numbering.
        return np.arange(frame_count, dtype=np.int64), "synthetic_legacy"
    if not isinstance(frame_indices_filename, str) or not frame_indices_filename.strip():
        raise ValueError("Replay manifest files.frame_indices must be a non-empty string.")

    raw_indices = np.load(session_dir / frame_indices_filename, allow_pickle=False)
    frame_indices = normalize_frame_indices(raw_indices, frame_count=frame_count)
    raw_provenance = manifest.get("index_provenance")
    if raw_provenance is None:
        raw_lineage = manifest.get("frame_lineage")
        if isinstance(raw_lineage, dict):
            raw_provenance = raw_lineage.get("index_provenance")
    provenance = str(raw_provenance or "persisted_unspecified").strip()
    return frame_indices, provenance or "persisted_unspecified"


def _resolve_replay_settings(manifest: dict[str, Any], cube: np.ndarray) -> CameraSettings:
    raw_settings = manifest.get("settings", {})
    if not isinstance(raw_settings, dict):
        raw_settings = {}

    settings = camera_settings_from_mapping(raw_settings)
    if cube.ndim != 3:
        return settings

    frame_count, band_count, spatial_width = cube.shape
    if settings.band_count == band_count and settings.spatial_width == spatial_width:
        return settings

    # manifest 설정이 낡은 경우를 위해 실제 저장 cube shape로 보정하게 함.
    return replace(
        settings,
        band_count=int(band_count),
        spatial_width=int(spatial_width),
        max_frames=int(frame_count),
    )
