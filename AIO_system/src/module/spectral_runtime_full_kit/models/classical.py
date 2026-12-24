"""Inference subset of spectral-runtime models.classical (5f5bca3)."""
from __future__ import annotations

from typing import Any

import numpy as np

from models.preprocess import FeatureConfig, SpectrumPreprocessor


SUPPORTED_CLASSICAL_MODEL_NAMES: tuple[str, ...] = (
    "linear_svm",
    "rbf_svm",
    "logistic_regression",
    "random_forest",
    "extra_trees",
)


class ClassicalPipeline:
    def __init__(
        self,
        *,
        model_name: str,
        feature_config: FeatureConfig | None = None,
        random_state: int = 42,
        model_params: dict[str, object] | None = None,
    ) -> None:
        self.model_name = normalize_classical_model_name(model_name)
        self.feature_config = feature_config or FeatureConfig()
        self.random_state = int(random_state)
        self.model_params = dict(model_params or {})
        self.preprocessor: SpectrumPreprocessor | None = None
        self.estimator: Any | None = None
        self._class_names: list[str] | None = None
        self.training_input_kind: str = "raw"
        self.training_input_band_count: int | None = None
        self.band_contract: dict[str, object] = {}

    @property
    def class_names(self) -> list[str]:
        if self._class_names is None:
            raise RuntimeError("Model is not fitted yet.")
        return self._class_names

    def predict(self, X: np.ndarray) -> np.ndarray:
        estimator = self._require_estimator()
        X_prepared = self._transform(X)
        return np.asarray(estimator.predict(X_prepared), dtype=np.int64)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        estimator = self._require_estimator()
        X_prepared = self._transform(X)
        probabilities = estimator_probabilities(estimator, X_prepared)
        return align_probability_columns(
            probabilities=probabilities,
            estimator_classes=np.asarray(getattr(estimator, "classes_", np.arange(probabilities.shape[1]))),
            n_classes=len(self.class_names),
        )

    @classmethod
    def from_payload(cls, payload: dict[str, object]) -> "ClassicalPipeline":
        if not isinstance(payload, dict):
            raise ValueError("Invalid classical pipeline payload.")
        if payload.get("version") != "classical-pipeline.v1":
            raise ValueError(f"Unsupported classical pipeline payload version: {payload.get('version')}")

        feature_config_payload = payload.get("feature_config", {})
        if not isinstance(feature_config_payload, dict):
            raise ValueError("Invalid classical pipeline feature_config.")
        model = cls(
            model_name=str(payload.get("model_name", "")),
            feature_config=FeatureConfig(**feature_config_payload),
            random_state=int(payload.get("random_state", 42)),
            model_params=dict(payload.get("model_params", {}) or {}),
        )
        preprocessor_payload = payload.get("preprocessor", {})
        if not isinstance(preprocessor_payload, dict):
            raise ValueError("Invalid classical pipeline preprocessor payload.")
        model.preprocessor = SpectrumPreprocessor.from_payload(preprocessor_payload)
        if "feature_config" not in payload:
            # Older models store the feature settings only inside the preprocessor.
            model.feature_config = model.preprocessor.config
        model.estimator = payload.get("estimator")
        class_names = payload.get("class_names")
        if not isinstance(class_names, list):
            raise ValueError("Invalid classical pipeline class_names.")
        if not callable(getattr(model.estimator, "predict", None)):
            raise ValueError("classical estimator must provide predict")
        indices = np.asarray(getattr(model.estimator, "classes_", np.arange(len(class_names))))
        if not np.array_equal(np.sort(indices), np.arange(len(class_names))):
            raise ValueError("expected contiguous class indices starting at zero")
        model._class_names = [str(name) for name in class_names]
        model.training_input_kind = str(payload.get("training_input_kind") or "")
        raw_band_count = payload.get("training_input_band_count")
        model.training_input_band_count = int(raw_band_count) if raw_band_count is not None else None
        raw_band_contract = payload.get("band_contract", {})
        model.band_contract = dict(raw_band_contract) if isinstance(raw_band_contract, dict) else {}
        return model

    def _transform(self, X: np.ndarray) -> np.ndarray:
        bands = self.training_input_band_count
        if bands is not None and (np.ndim(X) != 2 or np.shape(X)[1] != bands):
            raise ValueError(f"expected {bands} raw bands, got shape {np.shape(X)}")
        preprocessor = self._require_preprocessor()
        return preprocessor.transform(X)

    def _require_preprocessor(self) -> SpectrumPreprocessor:
        if self.preprocessor is None:
            raise RuntimeError("Pipeline is not fitted yet (missing preprocessor).")
        return self.preprocessor

    def _require_estimator(self) -> Any:
        if self.estimator is None:
            raise RuntimeError("Pipeline is not fitted yet (missing estimator).")
        return self.estimator


def estimator_probabilities(estimator: Any, X: np.ndarray) -> np.ndarray:
    if hasattr(estimator, "predict_proba"):
        probabilities = np.asarray(estimator.predict_proba(X), dtype=np.float32)
        return normalize_probability_rows(probabilities)

    if hasattr(estimator, "decision_function"):
        scores = np.asarray(estimator.decision_function(X), dtype=np.float32)
        if scores.ndim == 1:
            scores = np.column_stack([-scores, scores]).astype(np.float32, copy=False)
        return softmax(scores)

    predicted = np.asarray(estimator.predict(X), dtype=np.int64)
    classes = np.asarray(getattr(estimator, "classes_", np.unique(predicted)), dtype=np.int64)
    probabilities = np.zeros((predicted.shape[0], len(classes)), dtype=np.float32)
    class_to_column = {int(label): index for index, label in enumerate(classes.tolist())}
    for row_index, label in enumerate(predicted.tolist()):
        column = class_to_column.get(int(label))
        if column is not None:
            probabilities[row_index, column] = 1.0
    return probabilities


def align_probability_columns(
    *,
    probabilities: np.ndarray,
    estimator_classes: np.ndarray,
    n_classes: int,
) -> np.ndarray:
    aligned = np.zeros((probabilities.shape[0], int(n_classes)), dtype=np.float32)
    for source_column, raw_label in enumerate(estimator_classes.tolist()):
        label = int(raw_label)
        if 0 <= label < n_classes and source_column < probabilities.shape[1]:
            aligned[:, label] = probabilities[:, source_column]
    return normalize_probability_rows(aligned)


def normalize_probability_rows(probabilities: np.ndarray) -> np.ndarray:
    values = np.nan_to_num(probabilities, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32, copy=False)
    row_sums = np.sum(values, axis=1, keepdims=True)
    return np.divide(values, np.where(row_sums <= 0.0, 1.0, row_sums)).astype(np.float32, copy=False)


def softmax(scores: np.ndarray) -> np.ndarray:
    stabilized = scores - np.max(scores, axis=1, keepdims=True)
    exp_scores = np.exp(stabilized)
    denominator = np.sum(exp_scores, axis=1, keepdims=True)
    return exp_scores / denominator


def normalize_classical_model_name(value: str) -> str:
    normalized = str(value or "").strip().lower().replace("-", "_")
    aliases = {
        "linearsvc": "linear_svm",
        "linearsvm": "linear_svm",
        "linear_svc": "linear_svm",
        "svc_linear": "linear_svm",
        "rbfsvm": "rbf_svm",
        "svc_rbf": "rbf_svm",
        "logreg": "logistic_regression",
        "logistic": "logistic_regression",
        "randomforest": "random_forest",
        "rf": "random_forest",
        "extratrees": "extra_trees",
        "et": "extra_trees",
    }
    normalized = aliases.get(normalized, normalized)
    if normalized not in SUPPORTED_CLASSICAL_MODEL_NAMES:
        supported = ", ".join(SUPPORTED_CLASSICAL_MODEL_NAMES)
        raise ValueError(f"Unsupported classical model {value!r}. Supported: {supported}")
    return normalized
