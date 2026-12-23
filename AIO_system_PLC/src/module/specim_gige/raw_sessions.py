"""Save bounded AIO test captures in spectral-runtime's replay format."""
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import numpy as np

from .inference import ensure_runtime
from .base import CameraSettings
from .diagnostics import CAMERA_KEYS
from .reference_service import managed
from .local_network import normalize_mac_address

ROOT = Path(__file__).resolve().parents[3] / "output" / "raw"


def save_session(config, source, lines, stamps, indices, stats, stop):
    ensure_runtime()
    from camera.cube_assembler import AssembledCube
    from capture.writer import write_capture_session

    cube = np.stack(lines)
    assembled = AssembledCube(cube, np.asarray(stamps, dtype=np.float64), *cube.shape,
                              frame_indices=np.asarray(indices), index_provenance="line_frame_index")
    requested = CameraSettings(**{key: config["camera"][key] for key in CAMERA_KEYS})
    requested.mirror_line = config["breeze_compat"]["mirror_line"]
    stats.update(captured_frames=len(lines), acquisition_readback=source.get_status())
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    name = f"{stamp}-{config['camera_model']}-{uuid4().hex[:6]}"
    ROOT.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=ROOT, prefix=".capture-") as temp:
        staging = Path(temp) / name
        write_capture_session(
            staging, assembled, source.camera_info, source.settings, requested_settings=requested,
            stream_stats=stats, capture_metadata={"converted_to": "Raw", "created_by": "AIO"},
        )
        if stop.is_set():
            return None
        staging.rename(ROOT / name)
    return ROOT / name


def replay_source(session_dir, config):
    """Read the stored axes and acquisition state, even if the camera is now offline."""
    ensure_runtime()
    from capture.replay import load_manifest, _validate_replay_arrays, _load_replay_frame_indices

    root = Path(session_dir).resolve()
    manifest = load_manifest(root)
    files = manifest.get("files", {})
    for key in ("lines", "timestamps", "frame_indices"):
        if key == "frame_indices" and not files.get(key):
            continue
        path = (root / files.get(key, key + ".npy")).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f"원본 세션의 {key} 파일을 확인하세요.")
    cube, times = (np.load(root / files.get(key, key + ".npy"), mmap_mode="r", allow_pickle=False)
                   for key in ("lines", "timestamps"))
    _validate_replay_arrays(cube, times)
    if (not len(cube) or cube.dtype.kind not in "uif" or times.dtype.kind not in "uif"
            or not np.isfinite(times).all() or np.any(np.diff(times.astype(np.float64)) < 0)):
        raise ValueError("원본 데이터 또는 촬영 시간 순서를 확인하세요.")
    if files.get("frame_indices") is not None:
        _load_replay_frame_indices(session_dir=root, manifest=manifest, files=files, frame_count=len(cube))
    for key, size in zip(("frame_count", "band_count", "spatial_width"), cube.shape):
        if key in manifest and int(manifest[key]) != size:
            raise ValueError(f"세션 {key} 정보와 원본 크기가 다릅니다.")
    actual = manifest.get("actual_settings") or manifest.get("settings") or {}
    readback = (manifest.get("stream_stats") or {}).get("acquisition_readback") or {}
    info = manifest.get("camera_info") or {}
    status = {**actual, **{k: v for k, v in readback.items() if v is not None}}
    status.update(frame_count=cube.shape[0], bands=cube.shape[1], width=cube.shape[2])
    if "integration_time_us" in actual:
        status.setdefault("exposure_time_us", actual["integration_time_us"])
    if "line_rate_hz" in actual:
        status.setdefault("acquisition_line_rate", actual["line_rate_hz"])
    if managed(config["inference"].get("reference_paths")):
        identity = config["lumo"]
        mac = normalize_mac_address(status.get("mac_address"))
        serial = str(info.get("serial_number") or "").casefold()
        if mac and identity.get("mac_address") and mac != normalize_mac_address(identity["mac_address"]):
            raise ValueError("원본 세션과 Reference의 장비 MAC 주소가 다릅니다.")
        if serial and identity.get("serial_number") and serial != identity["serial_number"].casefold():
            raise ValueError("원본 세션과 Reference의 장비 시리얼 번호가 다릅니다.")
        if "mirror_line" in actual and bool(actual["mirror_line"]) != bool(config["breeze_compat"]["mirror_line"]):
            raise ValueError("원본 세션과 Reference의 좌우 반전 설정이 다릅니다.")
    return cube.shape[1:], status
