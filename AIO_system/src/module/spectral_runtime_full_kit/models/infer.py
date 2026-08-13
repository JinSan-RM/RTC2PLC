from __future__ import annotations

import pickle
from pathlib import Path

import numpy as np

from models.classical import ClassicalPipeline
from models.pipeline import PlsdaPipeline
from models.plsda import PlsdaClassifier


Model = PlsdaPipeline | PlsdaClassifier | ClassicalPipeline


def load_model(path: Path) -> Model:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"model file not found: {path}")
    with path.open("rb") as handle:
        payload = pickle.load(handle)

    if isinstance(payload, PlsdaClassifier):
        return payload
    if not isinstance(payload, dict):
        raise ValueError(f"unsupported model payload type: {type(payload).__name__}")

    version = str(payload.get("version") or "")
    if version == "plsda-pipeline.v1":
        return PlsdaPipeline.load(path)
    if version == "plsda-classifier.v1":
        return PlsdaClassifier.from_payload(payload)
    if version == ClassicalPipeline.PAYLOAD_VERSION:
        return ClassicalPipeline.from_payload(payload)
    raise ValueError(f"unsupported model payload version: {version or '<missing>'}")


def predict(model: Model, X: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    predicted_indices = model.predict(X)
    probabilities = model.predict_proba(X)
    return predicted_indices, probabilities
