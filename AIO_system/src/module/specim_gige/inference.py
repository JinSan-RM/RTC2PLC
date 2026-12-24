"""AIO adapter for spectral-runtime model input, source preflight and calibration.

The trusted model is deserialized only on explicit selection, check or use.
Use the portable kit so installed AIO does not depend on the runtime checkout.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
import sys
from typing import Any

import numpy as np

from . import reference_service as refs
from . import object_profile as profiles

KIT = Path(__file__).resolve().parents[1] / "spectral_runtime_full_kit"
REPORTS = Path(__file__).resolve().parents[3] / "output" / "inference-tests"


def ensure_runtime():
    if str(KIT) not in sys.path:
        sys.path.insert(0, str(KIT))


@dataclass
class Selection:
    module: Any
    model: Any
    kind: str
    bands: int
    selected: int
    classes: tuple[str, ...]
    features: dict
    profile: profiles.ForegroundReplayProfile | None = None
    artifact_id: str = ""

    @property
    def path(self):
        return self.module.bundle_dir or self.module.model_path

    @property
    def description(self):
        f = self.features
        steps = []
        if f.get("valid_band_first") is not None or f.get("valid_band_last") is not None:
            first = f.get("valid_band_first") or 0
            last = self.bands - 1 if f.get("valid_band_last") is None else f["valid_band_last"]
            steps.append(f"밴드 {first}–{last}")
        elif f.get("edge_bands_low") or f.get("edge_bands_high"):
            steps.append(f"양끝 제외 {f['edge_bands_low']}/{f['edge_bands_high']}")
        if f.get("use_savgol"):
            steps.append(f"Savitzky–Golay ({f['savgol_window_length']}, {f['savgol_polyorder']})")
        if f.get("derivative_order"):
            steps.append(f"{f['derivative_order']}차 미분")
        if f.get("use_snv"):
            steps.append("SNV")
        model_name = getattr(self.model, "model_name", "PLS-DA")
        if self.profile:
            model_name += " · RAW 객체 · " + ("실시간 및 재생" if self.profile.live_enabled else "재생 전용")
        return (
            f"{model_name}  ·  {self.kind}\n"
            f"입력 {self.bands}밴드  ·  선택 {self.selected}밴드\n"
            f"전처리  {' → '.join(steps) or '없음'}\n"
            f"클래스  {', '.join(self.classes)}"
        )

    def settings(self, paths, use_bundle):
        directory = self.module.bundle_dir
        return {
            "model_source": "bundle" if directory else "model_file",
            "model_path": str(self.module.model_path),
            "model_bundle_path": str(directory or ""),
            "model_input_kind": self.kind,
            "object_model_id": self.artifact_id,
            "reference_required": self.kind != "raw",
            "reference_paths": dict(paths),
            "use_bundle_runtime_params": bool(directory and use_bundle and not self.profile),
        }

    def validate_shape(self, shape):
        if len(shape) != 2 or shape[0] != self.bands or shape[1] < 1:
            raise ValueError(f"입력 밴드 수 불일치 · 모델 {self.bands}밴드, 수신 크기 {shape} (밴드, 폭)")


def _profile(module, model, fallback_kind):
    from runtime.calibration import normalize_runtime_input_kind

    manifest = module.bundle_manifest
    metadata = manifest.training_metadata if manifest else {}
    kinds = {normalize_runtime_input_kind(value) for value in (
        getattr(model, "training_input_kind", None), metadata.get("model_input_kind"),
        metadata.get("input_kind"), metadata.get("training_input_kind"),
    ) if value}
    if len(kinds) > 1:
        raise ValueError(
            "모델과 번들에 지정된 입력 방식이 다릅니다. "
            f"bundle model input kind mismatch: manifest={metadata.get('model_input_kind')}, "
            f"model={getattr(model, 'training_input_kind', None)}"
        )
    kind = next(iter(kinds)) if kinds else normalize_runtime_input_kind(fallback_kind)
    classifier = getattr(model, "classifier", model)
    classes = tuple(classifier.class_names)
    if (len(classes) < 2 or len(set(classes)) != len(classes) or not all(classes)
            or (metadata.get("class_names") and tuple(metadata["class_names"]) != classes)):
        raise ValueError("모델 클래스 이름 또는 순서를 확인하세요.")
    estimator = getattr(model, "estimator", None)
    if estimator is None:
        estimator = getattr(classifier, "_model", None)
    n_features = int(estimator.n_features_in_)
    if hasattr(estimator, "classes_") and set(estimator.classes_) != set(range(len(classes))):
        raise ValueError("모델 클래스 번호가 학습 정보와 다릅니다.")
    counts = [getattr(model, "training_input_band_count", None), metadata.get("input_band_count"),
              getattr(model, "band_contract", {}).get("source_band_count")]
    pre = getattr(model, "preprocessor", None)
    features = {}
    if pre is None:
        counts.append(n_features)
    else:
        saved = pre.to_dict()
        features = saved["config"]
        trimmed = saved["trimmed_band_indices"]
        selected = saved["selected_band_indices"]
        if not trimmed or not selected or len(set(selected)) != len(selected) or len(selected) != n_features:
            raise ValueError("전처리 선택 밴드와 모델 입력 특성 수가 다릅니다.")
        # Legacy edge-trim pipelines store the retained axis, not the original count.
        if features.get("valid_band_last") is None:
            high = 0 if features.get("valid_band_first") is not None else features["edge_bands_high"]
            counts.append(trimmed[-1] + 1 + high)
        if (metadata.get("selected_band_indices", selected) != selected
                or int(metadata.get("selected_band_count", n_features)) != n_features
                or metadata.get("trimmed_band_indices", trimmed) != trimmed):
            raise ValueError("모델과 번들의 밴드 선택 정보가 다릅니다.")
        for key, value in (metadata.get("feature_config") or {}).items():
            if key not in features or features[key] != value:
                raise ValueError(f"모델과 번들의 전처리 설정이 다릅니다 · {key}")
    counts = {int(v) for v in counts if v is not None}
    if len(counts) != 1 or not 1 <= min(counts) <= 65536:
        raise ValueError(f"학습 입력 밴드 수를 확인할 수 없거나 정보가 일치하지 않습니다 · {sorted(counts)}")
    bands = counts.pop()
    if pre is not None and pre._base_band_indices(bands).tolist() != trimmed:
        raise ValueError("학습 시 유효 밴드 범위와 전처리 설정이 다릅니다.")
    if pre is not None and model.feature_config.to_dict() != features:
        raise ValueError("저장된 전처리 정보가 학습 설정과 다릅니다.")
    # Check that the installed estimator can actually consume the declared axis.
    # Never run this probe through the monitoring or machine output path.
    sample = np.linspace(0.1, 0.9, bands, dtype=np.float32)[None, :]
    scores = model.predict_proba(sample)
    if scores.shape != (1, len(classes)) or not np.isfinite(scores).all():
        raise ValueError("모델의 출력 점수와 클래스 정보를 확인하세요.")
    return Selection(module, model, kind, bands, n_features, classes, features)


def open_model(value, fallback_kind="raw"):
    """Load a trusted AIO file or a verified runtime bundle, then read its training metadata."""
    if not value:
        raise ValueError("모델 파일 또는 번들을 선택하세요.")
    ensure_runtime()
    try:
        from models.infer import load_model
        from runtime_module import SpectralRuntimeModule

        path = Path(value).expanduser().resolve()
        if path.name == "model_bundle.json":
            path = path.parent
        if path.is_dir():
            module = SpectralRuntimeModule.from_bundle(path, verify_bundle=True)
        elif path.suffix.lower() == ".pkl":
            module = SpectralRuntimeModule.from_model(path)
        else:
            raise ValueError("모델은 .pkl 파일 또는 model_bundle.json이 있는 폴더여야 합니다.")
        profile = profiles.load_foreground_replay_profile(module.model_path)
        key = profiles.model_id(module.model_path) if profile else ""
        selected = _profile(module, load_model(module.model_path), fallback_kind)
        if profile:
            if selected.kind != "raw":
                raise ValueError("객체 프로필은 RAW 입력 모델에서만 사용할 수 있습니다.")
            selected.profile = profile
            selected.artifact_id = key
            profiles.validate_input(selected, None)
        return selected
    except Exception as exc:
        if "model input kind must be" in str(exc):
            raise ValueError(f"지원하지 않는 model input kind · {exc}") from exc
        raise ValueError(f"모델 확인 실패 · 모델 파일을 읽을 수 없습니다. {exc}") from exc


def reference_paths(selection, requested):
    if selection.kind == "raw":
        return {}
    paths = {key: value for key, value in (requested or {}).items()
             if key in ("dark_mean", "white_mean") and value}
    if not paths:
        context = selection.module.default_params().calibration_context
        paths = context.reference_paths if context else {}
    result = {}
    for side in ("dark", "white"):
        name = side + "_mean"
        value = paths.get(name)
        if not value:
            raise ValueError(f"{selection.kind} 모델에는 {side.title()} Reference가 필요합니다.")
        path = Path(value).expanduser().resolve()
        if path.is_dir():
            path /= "mean.npy"
        if not path.is_file() or path.suffix.lower() != ".npy":
            raise ValueError(f"{side.title()} Reference 파일을 확인하세요.\n{path}")
        result[name] = str(path)
    return result


def prepare(selection, config, shape, status=None):
    """Use the same preprocessing and thresholds for camera, settings and offline replay."""
    from runtime.calibration import RuntimeCalibrationContext
    from runtime_module import InferenceRuntimeParams

    selection.validate_shape(shape)
    inference = config["inference"]
    if selection.kind != inference.get("model_input_kind", "raw"):
        raise ValueError(f"학습 입력은 {selection.kind}입니다. 모델 확인 후 설정을 다시 적용하세요.")
    defaults = selection.module.default_params()
    context = defaults.calibration_context or RuntimeCalibrationContext()
    if selection.kind != "raw":
        paths = reference_paths(selection, inference.get("reference_paths"))
        means = refs.checked_means(config, paths, status)
        if means is None:
            means = {}
            for side in ("dark", "white"):
                try:
                    means[side] = np.load(paths[side + "_mean"], allow_pickle=False).astype(np.float32, copy=False)
                except Exception as exc:
                    raise ValueError(f"{side.title()} Reference를 읽을 수 없습니다 · {exc}") from exc
        for side, array in means.items():
            if array.shape != shape or not np.all(np.isfinite(array)):
                raise ValueError(f"{side.title()} Reference 크기 또는 신호 오류 · {array.shape}, 필요 {shape}")
        if not np.any(means["white"] > means["dark"]):
            raise ValueError("White와 Dark Reference의 신호와 순서를 확인하세요.")
        context = replace(context, input_kind=selection.kind, reference_paths=paths,
                          dark_reference=means["dark"], white_reference=means["white"])
    else:
        context = RuntimeCalibrationContext(input_kind="raw")
    if selection.profile:
        profiles.validate_input(selection, status)
        return InferenceRuntimeParams(
            window_size=8, stride=8, threshold=0.0, object_confidence_threshold=0.0,
            min_area=selection.profile.min_area, calibration_context=context,
        )
    if selection.module.bundle_dir and inference.get("use_bundle_runtime_params"):
        params = defaults
    else:
        params = InferenceRuntimeParams.from_mapping(inference)
    if not 0 <= (params.valid_x_min or 0) < (params.valid_x_max or shape[1]) <= shape[1]:
        raise ValueError("모델의 유효 X 범위가 영상 폭을 벗어났습니다.")
    return params.with_updates(calibration_context=context)


def configured_model(config):
    inference = config.get("inference", {})
    if not inference.get("enabled"):
        raise ValueError("카메라 설정에서 모델 추론을 켜고 모델을 적용하세요.")
    key = "model_bundle_path" if inference.get("model_source") == "bundle" else "model_path"
    model = open_model(inference.get(key), inference.get("model_input_kind"))
    expected = inference.get("object_model_id")
    if expected and expected != model.artifact_id:
        raise ValueError("객체 모델 또는 .replay.json이 변경되었습니다. 모델을 다시 확인하고 적용하세요.")
    if model.profile and not model.profile.live_enabled:
        raise ValueError("이 RAW 객체 모델은 재생 전용입니다. 카메라 설정의 추론 테스트를 사용하세요.")
    return model


def camera_shape(config, status=None):
    camera = config["camera"]
    status = status or {}
    return (int(status.get("bands") or status.get("band_count") or camera["band_count"]),
            int(status.get("width") or status.get("spatial_width") or camera["spatial_width"]))
