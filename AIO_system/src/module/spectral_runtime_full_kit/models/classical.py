from __future__ import annotations

from typing import Any

import numpy as np

from models.preprocess import SpectrumPreprocessor


class ClassicalPipeline:
    PAYLOAD_VERSION = "classical-pipeline.v1"
    SUPPORTED_MODELS = {"extra_trees"}

    def __init__(
        self,
        *,
        estimator: Any,
        preprocessor: SpectrumPreprocessor,
        class_names: list[str],
        training_input_kind: str,
        training_input_band_count: int,
        model_name: str,
    ) -> None:
        self.estimator = estimator
        self.preprocessor = preprocessor
        self._class_names = list(class_names)
        self.training_input_kind = str(training_input_kind)
        self.training_input_band_count = int(training_input_band_count)
        self.model_name = str(model_name)

    @property
    def class_names(self) -> list[str]:
        return list(self._class_names)

    @classmethod
    def from_payload(cls, payload: dict[str, object]) -> "ClassicalPipeline":
        version = str(payload.get("version") or "")
        if version != cls.PAYLOAD_VERSION:
            raise ValueError(f"unsupported classical payload version: {version or '<missing>'}")

        model_name = str(payload.get("model_name") or "").strip().lower()
        if model_name not in cls.SUPPORTED_MODELS:
            raise ValueError(f"unsupported classical model name: {model_name or '<missing>'}")

        input_kind = str(payload.get("training_input_kind") or "").strip().lower()
        if input_kind not in {"raw", "reflectance", "absorbance"}:
            raise ValueError(
                "classical model input kind must be one of raw, reflectance, absorbance; "
                f"got: {input_kind or '<missing>'}"
            )

        try:
            band_count = int(payload["training_input_band_count"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("invalid training_input_band_count") from exc
        if band_count <= 0:
            raise ValueError("training_input_band_count must be positive")

        estimator = payload.get("estimator")
        if estimator is None or not callable(getattr(estimator, "predict", None)):
            raise ValueError("classical payload estimator must provide predict")
        if not callable(getattr(estimator, "predict_proba", None)):
            raise ValueError("classical payload estimator must provide predict_proba")

        preprocessor_payload = payload.get("preprocessor")
        if not isinstance(preprocessor_payload, dict):
            raise ValueError("classical payload preprocessor must be a mapping")
        preprocessor = SpectrumPreprocessor.from_payload(preprocessor_payload)

        class_names_payload = payload.get("class_names")
        if not isinstance(class_names_payload, list) or not class_names_payload:
            raise ValueError("classical payload class_names must be a non-empty list")
        class_names = [str(name) for name in class_names_payload]

        try:
            estimator_classes = np.asarray(getattr(estimator, "classes_", []), dtype=np.int64)
        except (TypeError, ValueError) as exc:
            raise ValueError("estimator classes must be integer class indices") from exc
        expected_classes = np.arange(len(class_names), dtype=np.int64)
        if not np.array_equal(estimator_classes, expected_classes):
            raise ValueError("estimator classes must be contiguous class indices starting at zero")

        expected_features = int(getattr(estimator, "n_features_in_", 0))
        selected_features = int(preprocessor.selected_band_indices.size)
        if expected_features <= 0 or selected_features != expected_features:
            raise ValueError(
                "serialized preprocessor feature count does not match estimator: "
                f"{selected_features} != {expected_features}"
            )

        return cls(
            estimator=estimator,
            preprocessor=preprocessor,
            class_names=class_names,
            training_input_kind=input_kind,
            training_input_band_count=band_count,
            model_name=model_name,
        )

    def predict(self, X: np.ndarray) -> np.ndarray:
        return np.asarray(self.estimator.predict(self._transform(X)), dtype=np.int64)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        return np.asarray(self.estimator.predict_proba(self._transform(X)), dtype=np.float32)

    def _transform(self, X: np.ndarray) -> np.ndarray:
        X_array = np.asarray(X, dtype=np.float32)
        if X_array.ndim != 2:
            raise ValueError(f"expected a 2D spectral matrix, got shape={X_array.shape!r}")
        if X_array.shape[1] != self.training_input_band_count:
            raise ValueError(
                f"expected {self.training_input_band_count} {self.training_input_kind} bands, "
                f"got {X_array.shape[1]}"
            )

        transformed = self.preprocessor.transform(X_array)
        expected_features = int(self.estimator.n_features_in_)
        if transformed.shape[1] != expected_features:
            raise ValueError(
                "transformed feature count does not match estimator: "
                f"{transformed.shape[1]} != {expected_features}"
            )
        return transformed
