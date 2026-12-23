"""Isolated GigE reference capture, runtime-format storage and calibration checks."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
import math
import re

import numpy as np

from . import diagnostics as diag
from . import reference_library as library
from .local_network import normalize_mac_address
from .reference_io import ReferenceBundle, load_reference_bundle, normalize_reference_kind, save_reference_bundle
from .reference_qc import (
    DEFAULT_REFERENCE_PAIR_MIN_DN,
    build_reference_qc_payload, evaluate_reference_qc,
)
from .stream_worker import StreamWorker

ROOT = Path(__file__).resolve().parents[3] / "output" / "references"
KINDS = ("dark", "white")
FIELD_NAMES = {
    "band_count": "밴드 수", "spatial_width": "가로 폭", "integration_time_us": "노출 시간",
    "line_rate_hz": "라인 속도", "gain": "Gain", "binning_spectral": "분광 비닝",
    "binning_spatial": "공간 비닝", "offset_x": "X 오프셋", "offset_y": "Y 오프셋",
    "digital_gain_code": "디지털 게인", "fine_gain_multiplier": "미세 게인",
}


def reference_root(config):
    model = config["camera_model"]
    if model not in ("fx10plus", "fx17e"):
        raise ValueError("지원하지 않는 카메라 모델입니다.")
    identity = diag.profile_key(config).split("/", 1)[1]
    folder = re.sub(r"[^a-zA-Z0-9_-]", "_", identity)
    return ROOT / model / ("device-" + folder)


def active(config):
    try:
        return config.get("reference_pairs", {}).get(diag.profile_key(config), {})
    except (KeyError, ValueError):
        return {}


def list_saved(config):
    candidates = library.list_reference_candidates(reference_root(config), camera_model=config["camera_model"])
    return sorted(candidates, key=lambda item: item.created_at, reverse=True)


def _capture_lines(source, count, stop, progress):
    """Accumulate population mean/std online, preserving dark lines and mirror direction."""
    expected_shape = (source.settings.band_count, source.settings.spatial_width)
    mean = np.zeros(expected_shape, np.float64)
    m2 = np.zeros_like(mean)
    worker = StreamWorker(source, queue_maxsize=64, close_source_on_stop=False)
    worker.start(max_frames=count)
    received = 0
    try:
        while received < count and not stop.is_set():
            frame = worker.pop_frame(timeout_s=0.1)
            if frame is None:
                if worker.stats.finished:
                    break
                continue
            values = np.asarray(frame.data)
            if values.shape != expected_shape or not np.isfinite(values).all():
                raise ValueError("수신 라인의 크기 또는 신호값이 올바르지 않습니다.")
            received += 1
            delta = values - mean
            mean += delta / received
            m2 += delta * (values - mean)
            if received % max(1, count // 100) == 0 or received == count:
                progress(received)
    finally:
        worker.stop(timeout_s=5)
    if stop.is_set():
        return None
    if worker.stats.error or received != count:
        raise RuntimeError(worker.stats.error or f"촬영 중단 · {received}/{count} 라인 수신")
    stats = worker.stats.to_dict()
    stats["acquisition_readback"] = source.get_status()
    stats["captured_frames"] = received
    return mean.astype(np.float32), np.sqrt(np.maximum(m2 / received, 0)).astype(np.float32), stats


def capture(config, kind, count, stop, progress, open_camera):
    """Acquire from the selected camera only. GigE Dark uses a manually covered lens."""
    kind = normalize_reference_kind(kind)
    diag.validate(config)
    if not 1 <= count <= 10000:
        raise ValueError("촬영 라인 수는 1~10000 범위여야 합니다.")
    if stop.is_set():
        return None
    with closing(open_camera(config)) as source:
        if stop.is_set():
            return None
        result = _capture_lines(source, count, stop, progress)
        if result is None:
            return None
        mean, std, stats = result
        actual = source.settings.to_dict()
        info = source.camera_info.to_dict()
    if stop.is_set():
        return None
    bundle = ReferenceBundle(kind, mean, std, count, *mean.shape)
    qc = build_reference_qc_payload(kind, evaluate_reference_qc(mean))
    requested = {**diag.acquisition(config), "mirror_line": actual["mirror_line"]}
    root = reference_root(config)
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    target = root / f"{stamp}-{kind}-gige-{uuid4().hex[:6]}"
    with TemporaryDirectory(dir=root, prefix=".capture-") as temp:
        staged = Path(temp) / "capture"
        save_reference_bundle(
            staged, bundle, camera_info=info, settings=actual, requested_settings=requested,
            source_provider="gige_raw", source_session=None, stream_stats=stats, qc=qc,
        )
        if stop.is_set():
            return None
        staged.rename(target)
    return target


def _check_device(config, manifest, live):
    info = manifest["camera_info"]
    settings = manifest["actual_settings"]
    readback = manifest["stream_stats"]["acquisition_readback"]
    target = config["lumo"]
    if library._manifest_model(manifest) != config["camera_model"]:
        raise ValueError("카메라 모델이 다릅니다.")
    if target.get("mac_address") and normalize_mac_address(target["mac_address"]) != normalize_mac_address(readback.get("mac_address")):
        raise ValueError("촬영한 장비의 MAC 주소가 다릅니다.")
    if target.get("serial_number") and target["serial_number"].casefold() != str(info.get("serial_number")).casefold():
        raise ValueError("카메라 시리얼 번호가 다릅니다.")
    if bool(settings.get("mirror_line")) != bool(config.get("breeze_compat", {}).get("mirror_line")):
        raise ValueError("좌우 반전 설정이 다릅니다.")
    wanted = diag.acquisition(config)
    mismatches = []
    for key, name in FIELD_NAMES.items():
        alias = diag.READBACK.get(key, key)
        saved = readback.get(alias, settings.get(key))
        expected = wanted.get(key)
        if live is not None and live.get(alias) is not None:
            expected = live[alias]
        if expected is None:
            continue
        if saved is None and key.startswith("binning_") and manifest.get("requested_settings", {}).get(key) == expected:
            continue
        if saved is None or not math.isclose(float(expected), float(saved), rel_tol=1e-5,
                                              abs_tol=0.5 if key == "integration_time_us" else 1e-5):
            mismatches.append(name)
    if mismatches:
        raise ValueError("촬영 조건이 다릅니다 · " + ", ".join(mismatches))


def read_side(config, path, kind, live=None):
    path = Path(path).resolve()
    if path.parent != reference_root(config).resolve():
        raise ValueError("현재 장비에 저장된 기준 파일을 선택하세요.")
    candidate = library._read_candidate(path, config["camera_model"])
    if candidate is None or candidate.kind != kind:
        raise ValueError(f"{kind.title()} 기준 파일을 확인하세요.")
    bundle, manifest = load_reference_bundle(path)
    library._validate_bundle_arrays(bundle)
    if bundle.mean.shape != (config["camera"]["band_count"], config["camera"]["spatial_width"]):
        raise ValueError("밴드 수 또는 가로 폭이 다릅니다.")
    if np.any(bundle.std < 0) or bundle.frame_count < 1:
        raise ValueError("촬영 통계가 올바르지 않습니다.")
    _check_device(config, manifest, live)
    return candidate, bundle, manifest


@dataclass
class Review:
    paths: dict
    means: dict
    status: str
    message: str
    minimum: float
    p01: float | None = None
    low_ratio: float | None = None

    @property
    def usable(self):
        return self.status in {"pass", "warn"} and len(self.means) == 2


def review(config, paths, minimum=DEFAULT_REFERENCE_PAIR_MIN_DN, live=None):
    """Re-read both bundles before activation, including QC against the runtime floor."""
    rows, means, notes = {}, {}, []
    issues = []
    failed = False
    warned = False
    for kind in KINDS:
        value = paths.get(kind + "_mean")
        if not value:
            notes.append(f"{kind.title()} 기준을 촬영하거나 선택하세요.")
            continue
        try:
            path = Path(value).resolve()
            if path.name != "mean.npy":
                raise ValueError("mean.npy 파일을 선택하세요.")
            row, bundle, manifest = read_side(config, path.parent, kind, live)
            rows[kind] = (bundle, manifest)
            means[kind] = bundle.mean
            qc = build_reference_qc_payload(kind, evaluate_reference_qc(bundle.mean))
            if "fail" in (qc["status"], row.verdict) or row.verdict == "unknown":
                failed = True
                issues.append("Dark 차광 상태를 확인하고 다시 촬영하세요." if kind == "dark"
                              else "White 기준판과 조명, 노출을 확인하고 다시 촬영하세요.")
            elif "warn" in (qc["status"], row.verdict):
                warned = True
                issues.append(f"{kind.title()} 신호 주의 · " + ("차광 상태를 확인하세요." if kind == "dark" else "밝기와 균일도를 확인하세요."))
        except (OSError, ValueError, RuntimeError, EOFError, TypeError, KeyError, AttributeError) as error:
            failed = True
            issues.append(f"{kind.title()} · {error}")
    if len(rows) < 2:
        return Review(paths, means, "fail" if failed else "empty", " ".join(issues + notes), minimum)
    pair = library.evaluate_library_pair(*rows["dark"], *rows["white"], min_dynamic_range=minimum)
    if not pair.can_activate:
        failed = True
        if not issues:
            issues.append("두 기준의 촬영 조건과 White - Dark 신호 차이를 확인하세요.")
    elif pair.verdict == "warn":
        warned = True
        issues.append("White - Dark 신호 차이가 낮은 구간이 있습니다.")
    status = "fail" if failed else "warn" if warned else "pass"
    message = " ".join(issues) or "두 기준의 촬영 조건과 신호 품질이 적합합니다."
    return Review(paths, means, status, message, minimum, pair.p01_dn, pair.low_dynamic_ratio)


def managed(paths):
    return any(value and Path(value).resolve().is_relative_to(ROOT.resolve())
               for key, value in (paths or {}).items() if key in ("dark_mean", "white_mean"))


def checked_means(config, paths, live=None):
    """Keep external legacy means working. Validate AIO captures against the current source."""
    if not managed(paths):
        return None
    if config.get("camera_backend") != "gige" or config.get("connection_mode") != "spectral_runtime":
        raise ValueError("GigE 기준은 해당 장비의 직접 연결에서 사용하세요.")
    current = active(config)
    checked = review(config, paths, current.get("minimum", DEFAULT_REFERENCE_PAIR_MIN_DN), live)
    if not checked.usable:
        raise ValueError("Reference를 다시 선택하세요. " + checked.message)
    return checked.means
