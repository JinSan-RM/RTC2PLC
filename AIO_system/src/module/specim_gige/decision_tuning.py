"""Shared foreground classification and optional guarded linear SVC correction."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import copy
from dataclasses import dataclass, field
from itertools import combinations
from math import isfinite
from numbers import Real
from types import MappingProxyType

import numpy as np
from sklearn.pipeline import Pipeline
from sklearn.svm import SVC

# Adapted from spectral-runtime 5f5bca3 for AIO's validated Selection.
from .inference import Selection

DECISION_TUNING_MARGIN_KIND = "uncalibrated_ovo_margin"


@dataclass(frozen=True, slots=True)
class DecisionTuning:
    """Bias and margin limits use raw OVO units. Thresholds use original class scores."""

    source_class: str
    target_class: str
    max_margin: float
    guard_class: str
    min_guard_margin: float
    class_weights: Mapping[str, float] = field(default_factory=dict)
    class_thresholds: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        names = ("source_class", "target_class", "guard_class")
        for name in names:
            object.__setattr__(self, name, _class_name(getattr(self, name)))
        if len({getattr(self, name) for name in names}) != len(names):
            raise ValueError("Decision tuning requires distinct source, target, and guard classes.")
        for name in ("max_margin", "min_guard_margin"):
            value = _finite_number(getattr(self, name), name)
            if value < 0:
                raise ValueError(f"{name} must be non-negative.")
            object.__setattr__(self, name, value)
        for name in ("class_weights", "class_thresholds"):
            values = getattr(self, name)
            if not isinstance(values, Mapping):
                raise ValueError(f"{name} must be an object keyed by model class name.")  # noqa: TRY004 - invalid JSON field, reported by CameraTab as ValueError
            normalized = {
                _class_name(key): _finite_number(value, f"{name}[{key!r}]")
                for key, value in values.items()
            }
            if len(normalized) != len(values):
                raise ValueError(f"{name} contains duplicate class names.")
            if name == "class_thresholds" and any(
                not 0 <= value <= 1 for value in normalized.values()
            ):
                raise ValueError("Class thresholds must be in [0, 1].")
            object.__setattr__(self, name, MappingProxyType(normalized))

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> DecisionTuning:
        if not isinstance(payload, Mapping):
            raise ValueError("Decision tuning must be a JSON object.")  # noqa: TRY004 - invalid JSON field, reported by CameraTab as ValueError
        try:
            return cls(**payload)
        except TypeError as exc:
            raise ValueError(f"Invalid decision tuning fields: {exc}") from exc

    def to_dict(self) -> dict[str, object]:
        return {
            "source_class": self.source_class,
            "target_class": self.target_class,
            "max_margin": self.max_margin,
            "guard_class": self.guard_class,
            "min_guard_margin": self.min_guard_margin,
            "class_weights": dict(self.class_weights),
            "class_thresholds": dict(self.class_thresholds),
        }

    def bind(self, context: Selection) -> BoundDecisionTuning:
        if not supports_decision_tuning(context):
            raise ValueError(
                "Decision tuning requires a RAW foreground linear SVC model with aligned "
                "class scores and no confidence calibrator."
            )
        model = context.model
        estimator = model._require_estimator()
        class_names = context.classes
        referenced = set(self.class_weights) | set(self.class_thresholds) | {
            self.source_class, self.target_class, self.guard_class,
        }
        unknown = referenced - set(class_names)
        if unknown:
            names = ", ".join(sorted(unknown))
            raise ValueError(f"Unknown decision tuning model class(es): {names}.")
        source, target, guard = (class_names.index(name) for name in (
            self.source_class, self.target_class, self.guard_class,
        ))
        svc = copy(_terminal_estimator(estimator))
        # Use the public OVO decision function through a separate estimator view.
        # Native prediction and confidence keep using the artifact's original OVR view.
        svc.decision_function_shape = "ovo"
        column_pairs = list(combinations(svc.classes_.tolist(), 2))
        prefix = (
            estimator[:-1] if isinstance(estimator, Pipeline) and len(estimator.steps) > 1 else None
        )
        return BoundDecisionTuning(
            settings=self,
            model=model,
            svc=svc,
            prefix=prefix,
            source_index=source,
            target_index=target,
            source_target=_pair_column(column_pairs, source, target),
            target_guard=_pair_column(column_pairs, target, guard),
        )


@dataclass(frozen=True, slots=True)
class BoundDecisionTuning:
    settings: DecisionTuning
    model: object
    svc: SVC
    prefix: Pipeline | None
    source_index: int
    target_index: int
    source_target: tuple[int, int]
    target_guard: tuple[int, int]

    def pair_margins(self, spectra: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        prepared = self.model._transform(spectra)
        if self.prefix is not None:
            prepared = self.prefix.transform(prepared)
        margins = self.svc.decision_function(prepared)
        source_column, source_sign = self.source_target
        guard_column, guard_sign = self.target_guard
        source_margin = margins[:, source_column] * source_sign
        guard_margin = margins[:, guard_column] * guard_sign
        if not np.isfinite(source_margin).all() or not np.isfinite(guard_margin).all():
            raise ValueError("Decision tuning received non-finite SVC margins.")
        return source_margin, guard_margin


def supports_decision_tuning(adapter: Selection) -> bool:
    from models.classical import ClassicalPipeline
    model = adapter.model
    if (
        not isinstance(model, ClassicalPipeline)
        or model.model_name != "linear_svm"
        or adapter.profile is None
        or str(model.training_input_kind).strip().lower() != "raw"
    ):
        return False
    svc = _terminal_estimator(model.estimator)
    return (
        isinstance(svc, SVC)
        and svc.kernel == "linear"
        and svc.decision_function_shape == "ovr"
        # scikit-learn 1.9 uses "deprecated" for the non-probability default.
        and svc.probability in (False, "deprecated")
        and len(adapter.classes) >= 3
        and np.array_equal(svc.classes_, np.arange(len(adapter.classes)))
    )


@dataclass(frozen=True, slots=True)
class ForegroundDecision:
    class_index: int
    predicted_class: str
    score: float
    status: str
    baseline_class: str | None = None
    decision_reason: str = "baseline_retained"
    accept_threshold: float = 0.0
    source_target_margin: float | None = None
    target_guard_margin: float | None = None

    def to_dict(self) -> dict[str, object]:
        payload = {
            "status": self.status,
            "predicted_class": self.predicted_class,
            "score": self.score,
        }
        if self.baseline_class is not None:
            payload.update(
                baseline_class=self.baseline_class,
                decision_reason=self.decision_reason,
                accept_threshold=self.accept_threshold,
            )
        if self.source_target_margin is not None:
            payload.update(
                source_target_margin=self.source_target_margin,
                target_guard_margin=self.target_guard_margin,
            )
        return payload


def classify_foreground_spectra(
    context: Selection,
    spectra: np.ndarray,
    *,
    threshold: float = 0.0,
    ignored_class_names: Sequence[str] = ("background",),
    tuning: BoundDecisionTuning | None = None,
) -> list[ForegroundDecision]:
    baseline, scores = _baseline_scores(context, spectra)
    predictions = baseline.copy()
    evidence: dict[int, tuple[float, float]] = {}
    class_thresholds = {} if tuning is None else tuning.settings.class_thresholds
    if tuning is not None:
        settings = tuning.settings
        shift = (
            settings.class_weights.get(settings.target_class, 0.0)
            - settings.class_weights.get(settings.source_class, 0.0)
        )
        candidates = np.flatnonzero(baseline == tuning.source_index)
        if shift > 0.0 and candidates.size:
            source_margin, guard_margin = tuning.pair_margins(spectra[candidates])
            flip = (
                (source_margin >= 0.0)
                & (source_margin <= settings.max_margin)
                & (source_margin < shift)
                & (guard_margin >= settings.min_guard_margin)
            )
            predictions[candidates[flip]] = tuning.target_index
            evidence = {
                int(row): (float(source), float(guard)) for row, source, guard in zip(
                    candidates, source_margin, guard_margin, strict=True,
                )
            }

    confidence = scores[np.arange(len(predictions)), predictions]
    if not np.all(np.isfinite(confidence)):
        raise ValueError("Foreground model returned non-finite confidence.")
    class_names = context.classes
    ignored = {name.strip().casefold() for name in ignored_class_names}
    decisions = []
    for row, (base_class, predicted, score) in enumerate(zip(
        baseline, predictions, confidence, strict=True,
    )):
        name = class_names[predicted]
        accept_threshold = max(threshold, class_thresholds.get(name, 0.0))
        status = "classified"
        if name.strip().casefold() in ignored:
            status = "predicted_background"
        elif score < accept_threshold:
            status = "low_confidence"
        source_margin, guard_margin = evidence.get(row, (None, None))
        decisions.append(ForegroundDecision(
            class_index=int(predicted),
            predicted_class=name,
            score=float(score),
            status=status,
            baseline_class=None if tuning is None else class_names[base_class],
            decision_reason="guarded_flip" if predicted != base_class else "baseline_retained",
            accept_threshold=accept_threshold,
            source_target_margin=source_margin,
            target_guard_margin=guard_margin,
        ))
    return decisions


def _baseline_scores(
    context: Selection, spectra: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    return context.model.predict(spectra), context.model.predict_proba(spectra)


def _terminal_estimator(estimator: object) -> object:
    if isinstance(estimator, Pipeline) and estimator.steps:
        return estimator.steps[-1][1]
    return estimator


def _pair_column(pairs: Sequence[tuple[int, int]], first: int, second: int) -> tuple[int, int]:
    if first < second:
        return pairs.index((first, second)), 1
    return pairs.index((second, first)), -1


def _class_name(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Decision tuning class names must be non-empty strings.")
    return value.strip()


def _finite_number(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{field_name} must be a finite number.")  # noqa: TRY004 - invalid JSON field, reported by CameraTab as ValueError
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError(f"{field_name} must be a finite number.") from exc
    if not isfinite(result):
        raise ValueError(f"{field_name} must be a finite number.")
    return result
