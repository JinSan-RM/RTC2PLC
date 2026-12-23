"""Foreground settings packaged with models trained on object spectra."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

_FOREGROUND_PROFILE_SCHEMA = "foreground-replay.v1"
SETTINGS_SCHEMA = "spectral-runtime.object-decision-settings.v1"


@dataclass(frozen=True, slots=True)
class ForegroundReplayProfile:
    display_name: str
    foreground_threshold: float
    spectrum_method: str
    min_area: int
    live_enabled: bool = False


def replay_profile_path(model_path: Path) -> Path:
    return model_path.with_suffix(".replay.json")


def load_foreground_replay_profile(model_path: Path) -> ForegroundReplayProfile | None:
    path = replay_profile_path(model_path)
    try:
        profile = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read replay profile {path}: {exc}") from exc
    return _parse_profile(profile, path)


def _parse_profile(profile: object, path: Path) -> ForegroundReplayProfile:
    if not isinstance(profile, dict) or profile.get("schema_version") != _FOREGROUND_PROFILE_SCHEMA:
        raise ValueError(f"Unsupported replay profile schema: {path}")

    name = profile.get("display_name")
    threshold = profile.get("foreground_threshold")
    method = profile.get("spectrum_method")
    area = profile.get("min_area")
    live_enabled = profile.get("live_enabled", False)
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"Replay profile requires a display name: {path}")
    if type(threshold) not in (int, float) or not math.isfinite(threshold) or threshold <= 0:
        raise ValueError(f"Replay profile requires a positive foreground threshold: {path}")
    if method not in ("mean", "mid-intensity"):
        raise ValueError(f"Replay profile has an unsupported spectrum method: {path}")
    if type(area) is not int or area < 1:
        raise ValueError(f"Replay profile requires a positive integer minimum area: {path}")
    if not isinstance(live_enabled, bool):
        raise ValueError(f"Replay profile live_enabled must be true or false: {path}")  # noqa: TRY004 - invalid JSON field, reported by CameraTab as ValueError
    return ForegroundReplayProfile(name.strip(), float(threshold), method, area, live_enabled)


def model_id(path):
    digest = sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_tuning(selection, config):
    """Return (saved policy, enabled, origin). AIO overrides never edit the training project."""
    key = selection.artifact_id
    if not key:
        return None, False, ""
    from .decision_tuning import DecisionTuning

    overrides = config["inference"].get("object_tuning", {})
    if not isinstance(overrides, dict):
        raise ValueError("AIO 모델별 보정 설정을 확인하세요.")  # noqa: TRY004 - invalid JSON field, reported by CameraTab as ValueError
    if key in overrides:
        saved = overrides[key]
        origin = "AIO"
    else:
        directory = Path(selection.module.model_path).parent
        project = directory.parent if directory.name.lower() == "models" else directory
        path = project / ".runtime-decision-tuning" / (key + ".json")
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None, False, ""
        except (OSError, ValueError) as exc:
            raise ValueError(f"Runtime 판정 보정 파일을 확인하세요. {exc}") from exc
        origin = "Runtime"
    if (
        not isinstance(saved, dict)
        or saved.get("schema_version") != SETTINGS_SCHEMA
        or saved.get("model_artifact_sha256") != key
        or type(saved.get("enabled")) is not bool
    ):
        raise ValueError("모델 식별값 또는 판정 보정 형식이 다릅니다.")
    policy = DecisionTuning.from_dict(saved.get("policy"))
    policy.bind(selection)
    return policy, saved["enabled"], origin


def validate_input(selection, status):
    if selection.profile.spectrum_method != "mid-intensity":
        return
    if selection.bands != 100:
        raise ValueError("중간 밝기 스펙트럼은 100밴드 RAW 모델에만 사용할 수 있습니다.")
    from .foreground import validate_foreground_sensor_format
    from .hsi_quality import _capture_sensor_bits

    source = status or {}
    bits, _ = _capture_sensor_bits({"stream_stats": {"acquisition_readback": source}})
    limit = source.get("sensor_max")
    if bits is not None:
        limit = (1 << bits) - 1
    validate_foreground_sensor_format("mid-intensity", limit)
