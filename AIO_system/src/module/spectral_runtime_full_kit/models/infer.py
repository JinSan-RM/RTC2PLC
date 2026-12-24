from __future__ import annotations

import pickle
from pathlib import Path

import numpy as np

from models.classical import ClassicalPipeline
from models.pipeline import PlsdaPipeline
from models.plsda import PlsdaClassifier


def load_model(path: Path) -> PlsdaPipeline | PlsdaClassifier | ClassicalPipeline:
    path = Path(path)
    with path.open("rb") as handle:
        payload = pickle.load(handle)

    if isinstance(payload, dict) and payload.get("version") == "plsda-pipeline.v1":
        return PlsdaPipeline.from_payload(payload)
    if isinstance(payload, dict) and payload.get("version") == "classical-pipeline.v1":
        return ClassicalPipeline.from_payload(payload)
    if isinstance(payload, dict):
        if payload.get("version") != "plsda-classifier.v1":
            raise ValueError(f"unsupported model payload version: {payload.get('version') or '<missing>'}")
        return PlsdaClassifier.from_payload(payload)
    if isinstance(payload, PlsdaClassifier):
        return payload
    raise ValueError(f"Unsupported model payload type: {type(payload)}")


def predict(model: PlsdaPipeline | PlsdaClassifier | ClassicalPipeline, X: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    predicted_indices = model.predict(X)
    probabilities = model.predict_proba(X)
    return predicted_indices, probabilities
