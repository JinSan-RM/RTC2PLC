"""Device readback and isolated test acquisition for the AIO camera settings dialog.

Uses the same GenICam aliases, StreamWorker, exposure QC and spectrum math as
spectral-runtime's Workbench. No monitoring, model or PLC dependency.
"""
from __future__ import annotations

from collections import deque
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
import math
import time
from typing import Callable

import numpy as np

from .direct_backend import build_gige_provider
from .gige_control import GvcpClient, load_features
from .gige_provider import (
    _EXPOSURE, _FRAME_RATE, _GAIN, _HORIZONTAL_BINNING, _LINE_RATE, _VERTICAL_BINNING,
)
from .hsi_quality import compute_hsi_quality_summary, normalize_preview
from .local_network import normalize_mac_address
from .profiles import acquisition_defaults
from .stream_worker import StreamWorker


CAMERA_KEYS = ("band_count", "spatial_width", "integration_time_us", "line_rate_hz", "rgb_bands")
GIGE_KEYS = ("gain", "binning_spectral", "binning_spatial")
READBACK = {
    "band_count": "bands", "spatial_width": "width", "integration_time_us": "exposure_time_us",
    "line_rate_hz": "acquisition_line_rate", **{key: key for key in GIGE_KEYS},
}


def profile_key(config):
    identity = config.get("lumo") or {}
    mac = normalize_mac_address(identity.get("mac_address"))
    serial = str(identity.get("serial_number") or "").strip().casefold()
    if not mac and not serial:
        raise ValueError("먼저 장비 검색에서 카메라를 선택하세요.")
    return f"{config['camera_model']}/{mac or serial}"


def acquisition(config):
    defaults = acquisition_defaults(config.get("camera_model"))
    camera = config.get("camera") or {}
    gige = config.get("gige") or {}
    result = {k: deepcopy(camera.get(k, defaults[k])) for k in CAMERA_KEYS}
    result.update({k: gige.get(k, defaults[k]) for k in GIGE_KEYS})
    return result


def update_acquisition(config, values):
    """Patch acquisition only. A preset must never change the NIC, device or model."""
    out = deepcopy(config)
    for key in CAMERA_KEYS:
        if key in values:
            out["camera"][key] = deepcopy(values[key])
    for key in GIGE_KEYS:
        if key in values:
            out.setdefault("gige", {})[key] = values[key]
    return out


def validate(config):
    if config.get("camera_backend") != "gige" or config.get("connection_mode") != "spectral_runtime":
        raise ValueError("Spectral Runtime에서 GigE Vision을 선택하세요.")
    profile_key(config)
    values = acquisition(config)
    for key in ("band_count", "spatial_width", "integration_time_us", "line_rate_hz"):
        if not math.isfinite(values[key]) or values[key] <= 0:
            raise ValueError("해상도, 노출 시간, 라인 속도는 양수여야 합니다.")
    bands = values["rgb_bands"]
    if len(bands) != 3 or any(i < 0 or i >= values["band_count"] for i in bands):
        raise ValueError("RGB 밴드 번호가 카메라의 밴드 범위를 벗어났습니다.")
    if config["camera_model"] == "fx10plus" and values["spatial_width"] % 2:
        raise ValueError("FX10+의 가로 해상도는 짝수여야 합니다.")
    build_gige_provider(None, config)


def read_device_settings(config):
    """Read current settings without claiming control or calling provider.open()."""
    profile_key(config)
    device = build_gige_provider(None, config).find_device()
    rate = _FRAME_RATE if config["camera_model"] == "fx10plus" else _LINE_RATE + _FRAME_RATE
    fields = {
        "band_count": ("Height",), "spatial_width": ("Width",),
        "integration_time_us": _EXPOSURE, "line_rate_hz": rate,
        "gain": _GAIN, "binning_spectral": _VERTICAL_BINNING, "binning_spatial": _HORIZONTAL_BINNING,
    }
    values = {}
    with closing(GvcpClient(device.ip_address, device.local_ip, timeout_s=0.5)) as client:
        features = load_features(client)
        for key, aliases in fields.items():
            for alias in aliases:
                if not features.can_read(alias):
                    continue
                try:
                    value = float(features.read(alias))
                except (ValueError, KeyError):
                    continue
                if math.isfinite(value) and (key == "gain" or value > 0):
                    values[key] = value
                    break
    if not values:
        raise RuntimeError("읽을 수 있는 장비 설정이 없습니다. 카메라의 읽기 권한을 확인하세요.")
    return values, device.ip_address


def differences(config, actual):
    wanted = acquisition(config)
    return [
        key for key in READBACK if wanted[key] is not None
        and (actual.get(key) is None or not math.isclose(
            wanted[key], actual[key], rel_tol=1e-5,
            abs_tol=0.5 if key == "integration_time_us" else 1e-5,
        ))
    ]


@dataclass(frozen=True)
class Measurement:
    image: np.ndarray
    spectra: np.ndarray
    mean: np.ndarray
    envelope: np.ndarray
    quality: dict
    lines: int
    sampled: int
    fps: float | None
    discarded: int
    missing: int
    expected: int
    incomplete: int
    gaps: int
    pixel_rows: tuple

    def suggested_exposure(self, actual_us, target):
        peak = self.quality["intensity"]["p99"]
        if not actual_us or peak <= 0:
            return None
        return actual_us * target * self.quality["sensor_range"]["max"] / peak


def measure(cube, rgb_rows, timestamps, status, count, dropped, pixel_rows=None):
    """Adapted from StreamDiagnosticsWidget.set_capture, ordered as lines × bands × X."""
    elapsed = timestamps[-1] - timestamps[0]
    fps = (len(timestamps) - 1) / elapsed if elapsed > 1e-9 else None
    qc = compute_hsi_quality_summary(
        cube, manifest={"stream_stats": {"acquisition_readback": status}},
    )
    spectra = np.mean(cube, axis=0, dtype=np.float32)
    return Measurement(
        image=normalize_preview(np.asarray(rgb_rows, dtype=np.float32)),
        spectra=spectra, mean=np.mean(spectra, axis=1),
        envelope=np.percentile(cube, [1, 99], axis=(0, 2)),
        quality=qc, lines=count, sampled=len(cube), fps=fps, discarded=dropped,
        missing=status.get("gvsp_missing_packets", 0), expected=status.get("gvsp_expected_packets", 0),
        incomplete=status.get("gvsp_incomplete_frames", 0),
        gaps=status.get("device_gap_dropped_frames", 0),
        pixel_rows=tuple(cube) if pixel_rows is None else pixel_rows,
    )


def is_disconnect(error):
    # StreamWorker serializes the exception class into stats.error.
    if isinstance(error, (ConnectionError, TimeoutError)):
        return True
    message = str(error)
    return message.startswith(("TimeoutError:", "ConnectionError:", "ConnectionResetError:",
                               "No matching ", "수신이 중단되었습니다."))


def capture(config, limit, stop, publish: Callable, open_camera, *, save_raw=False):
    """One isolated session. Use a bounded rolling window for continuous preview."""
    validate(config)
    camera = config["camera"]
    pixels = camera["band_count"] * camera["spatial_width"]
    if limit is not None and not 1 <= limit <= 256:
        raise ValueError("테스트 라인 수는 1~256 사이로 입력하세요.")
    if pixels * (limit or 16) > 40_000_000 or pixels > 1_000_000:
        raise ValueError("진단 버퍼 범위를 초과했습니다. 해상도나 테스트 라인 수를 줄이세요.")
    if stop.is_set():
        return 0
    with closing(open_camera(config)) as source:
        if stop.is_set():
            return 0
        status = source.get_status()
        actual = {key: status.get(alias) for key, alias in READBACK.items()}
        publish("actual", (actual, status.get("ip_address")))
        worker = StreamWorker(source, queue_maxsize=64, close_source_on_stop=False)
        # The provider uses an initial probe. Exclude its counters from this run.
        counters = source.get_stream_lineage()
        buffer = deque(maxlen=limit or 16)
        # Retain the matching raw rows for pixel probes without keeping a full live cube.
        # The GigE decoder owns a fresh array per line. Limit continuous history to 32 MB.
        history = deque(maxlen=limit or max(16, min(192, 16_000_000 // pixels)))
        rgb = deque(maxlen=history.maxlen)
        stamps = deque(maxlen=limit or 128)
        indices = []
        count = 0
        last = time.monotonic()

        def send_measurement():
            current = source.get_status()
            for key, initial in counters.items():
                if key in current:
                    current[key] = max(0, current[key] - initial)
            publish("measurement", measure(np.stack(buffer), list(rgb), stamps, current, count,
                                           worker.stats.dropped_frames, tuple(history)))

        worker.start(max_frames=limit)
        try:
            while not stop.is_set():
                frame = worker.pop_frame(timeout_s=0.10)
                if frame is None:
                    if worker.stats.finished:
                        break
                    continue
                count += 1
                buffer.append(frame.data)
                history.append(frame.data)
                rgb.append(frame.data[list(source.settings.rgb_bands), :].T.copy())
                stamps.append(frame.timestamp_monotonic_s)
                if save_raw and limit:
                    indices.append(frame.index)
                now = time.monotonic()
                if now - last >= 0.30 and (not limit or count < min(limit, 16)):
                    send_measurement()
                    last = time.monotonic()
                if limit and count >= limit:
                    break
        finally:
            worker.stop(timeout_s=3.0)
        if count:
            send_measurement()
        if not stop.is_set():
            if worker.stats.error:
                raise RuntimeError(worker.stats.error)
            if not limit or count < limit:
                raise RuntimeError(f"수신이 중단되었습니다. {count}개 라인 수신")
            if save_raw and limit:
                from .raw_sessions import save_session
                saved = save_session(config, source, buffer, stamps, indices, worker.stats.to_dict(), stop)
                if saved is not None:
                    publish("saved", saved)
        return count
