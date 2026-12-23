# Adapted from spectral-runtime 5f5bca3, src/calibration.
"""Read saved reference metadata and validate an exact library selection."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from .reference_qc import (
    ReferenceQcIssue,
    ReferenceQcThresholds,
    evaluate_reference_pair_qc,
    judge_reference_pair_qc,
)
from .reference_validation import (
    _effective_settings,
    _reference_acquisition_readback,
    reference_manifest_setting_mismatches,
)
from .reference_io import ReferenceBundle
from .profiles import normalize_camera_model

_VERDICT_RANK = {"pass": 0, "warn": 1, "unknown": 2, "fail": 3}
_REFERENCE_ERRORS = (OSError, ValueError, TypeError, OverflowError, EOFError, RuntimeError)


@dataclass(frozen=True, slots=True)
class ReferenceCandidate:
    path: Path
    kind: str
    created_at: str
    frame_count: int
    exposure_us: float | None
    gain: str
    verdict: str
    score: int | None
    issues: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LibraryPairEvaluation:
    verdict: str
    p01_dn: float | None
    low_dynamic_ratio: float | None
    issues: tuple[str, ...]
    can_activate: bool
    score: int | None


def list_reference_candidates(root: Path, *, camera_model: str) -> list[ReferenceCandidate]:
    """List complete saved bundles for the selected camera without loading arrays."""
    selected_model = normalize_camera_model(camera_model)
    root = Path(root).resolve()
    candidates = []
    seen: set[Path] = set()
    for manifest_path in root.glob("*/manifest.json"):
        if manifest_path.parent.name.startswith("."):
            continue
        try:
            path = manifest_path.parent.resolve()
            if path in seen or not path.is_relative_to(root):
                continue
            candidate = _read_candidate(path, selected_model)
            if candidate is not None:
                candidates.append(candidate)
                seen.add(path)
        except _REFERENCE_ERRORS:
            continue
    return sorted(
        candidates,
        key=lambda row: (
            _VERDICT_RANK[row.verdict],
            -(row.score if row.score is not None else -1),
            -row.frame_count,
            -_timestamp(row.created_at),
            str(row.path),
        ),
    )


def evaluate_library_pair(
    dark_bundle: ReferenceBundle, dark_manifest: Mapping[str, Any],
    white_bundle: ReferenceBundle, white_manifest: Mapping[str, Any],
    *, min_dynamic_range: float,
) -> LibraryPairEvaluation:
    """Compare the exact planes already loaded for the graph and inference."""
    if not math.isfinite(min_dynamic_range) or min_dynamic_range < 0:
        return _failed_pair(("Minimum dynamic range must be finite and non-negative.",))
    issues: list[str] = []
    individual_failed = any(
        _individual_qc(item)[0] == "fail" for item in (dark_manifest, white_manifest)
    )
    try:
        if dark_bundle.mean.shape != white_bundle.mean.shape:
            issues.append(
                f"Dark/White shape mismatch "
                f"({dark_bundle.mean.shape} vs {white_bundle.mean.shape})."
            )
            return _failed_pair(tuple(issues))
        mismatches = reference_manifest_setting_mismatches(dark_manifest, white_manifest)
        if _manifest_model(dark_manifest) != _manifest_model(white_manifest):
            mismatches.append("camera model differs between Dark and White.")
        issues.extend(f"Incompatible settings. {item}" for item in mismatches)

        default_limits = ReferenceQcThresholds()
        configured_limits = replace(default_limits, pair_min_dynamic_range=min_dynamic_range)
        report = evaluate_reference_pair_qc(
            dark_bundle.mean, white_bundle.mean, min_dynamic_range=min_dynamic_range
        )
        decision = judge_reference_pair_qc(report, thresholds=configured_limits)
        issues.extend(_pair_issue_message(item) for item in decision.issues)
        verdict, score = decision.verdict, decision.score
        if min_dynamic_range != default_limits.pair_min_dynamic_range:
            default_report = evaluate_reference_pair_qc(
                dark_bundle.mean,
                white_bundle.mean,
                min_dynamic_range=default_limits.pair_min_dynamic_range,
            )
            default_decision = judge_reference_pair_qc(default_report, thresholds=default_limits)
            if _VERDICT_RANK[default_decision.verdict] > _VERDICT_RANK[verdict]:
                verdict, score = default_decision.verdict, default_decision.score
                issues.extend(
                    f"Default calibration QC. {_pair_issue_message(item)}"
                    for item in default_decision.issues
                )
        if mismatches:
            verdict, score = "fail", None
    except _REFERENCE_ERRORS as exc:
        issues.append(f"Cannot evaluate Dark/White pair. {exc}")
        return _failed_pair(tuple(issues))

    return LibraryPairEvaluation(
        verdict=verdict,
        p01_dn=report.dynamic_range_p01,
        low_dynamic_ratio=report.low_dynamic_ratio,
        issues=tuple(issues),
        can_activate=verdict in {"pass", "warn"} and not individual_failed,
        score=score,
    )


def _validate_bundle_arrays(bundle: ReferenceBundle) -> None:
    declared_shape = (bundle.band_count, bundle.spatial_width)
    if declared_shape != bundle.mean.shape:
        raise ValueError(
            f"Reference manifest shape {declared_shape} differs from mean {bundle.mean.shape}."
        )
    if bundle.std.shape != bundle.mean.shape:
        raise ValueError(
            f"Reference std shape {bundle.std.shape} differs from mean {bundle.mean.shape}."
        )
    for name, plane in (("mean", bundle.mean), ("std", bundle.std)):
        if not np.isfinite(plane).all():
            raise ValueError(f"Reference {name} contains non-finite values.")


def _failed_pair(issues: tuple[str, ...]) -> LibraryPairEvaluation:
    return LibraryPairEvaluation("fail", None, None, issues, False, None)


def _pair_issue_message(issue: ReferenceQcIssue) -> str:
    if issue.code == "PAIR_P01_BELOW_PASS_THRESHOLD":
        return "White − Dark p01 is below the pass threshold."
    return issue.message


def _read_candidate(path: Path, camera_model: str) -> ReferenceCandidate | None:
    manifest = _read_manifest(path)
    kind = str(manifest.get("kind", "")).strip().lower()
    if kind not in {"dark", "white"} or _manifest_model(manifest) != camera_model:
        return None
    _check_bundle_files(path, manifest)
    return _make_candidate(path, kind, manifest)


def _read_manifest(path: Path) -> dict[str, Any]:
    with (path / "manifest.json").open(encoding="utf-8") as handle:
        manifest = json.load(handle)
    if not isinstance(manifest, dict):
        raise ValueError("Reference manifest must contain a JSON object.")
    return manifest


def _manifest_model(manifest: Mapping[str, Any]) -> str:
    return normalize_camera_model(
        manifest.get("camera_model") or _mapping(manifest.get("camera_info")).get("model")
    )


def _check_bundle_files(path: Path, manifest: Mapping[str, Any]) -> None:
    files = manifest.get("files", {})
    if not isinstance(files, Mapping):
        raise ValueError("Reference manifest files must contain a JSON object.")
    for name in ("mean", "std"):
        file_path = (path / str(files.get(name, f"{name}.npy"))).resolve()
        if not file_path.is_relative_to(path.resolve()) or not file_path.is_file():
            raise ValueError(f"Reference {name} file is missing from {path.name}.")


def _make_candidate(path: Path, kind: str, manifest: Mapping[str, Any]) -> ReferenceCandidate:
    actual = _effective_settings(manifest)
    readback = _reference_acquisition_readback(manifest)
    exposure = _first_number(
        readback.get("exposure_time_us"),
        actual.get("integration_time_us"),
        actual.get("exposure_time_us"),
    )
    gain = _first_number(readback.get("gain"), actual.get("gain"))
    digital_gain = _first_number(readback.get("digital_gain_code"), actual.get("digital_gain_code"))
    fine_gain = _first_number(
        readback.get("fine_gain_multiplier"), actual.get("fine_gain_multiplier")
    )
    if gain is not None:
        gain_display = f"{gain:g}"
    else:
        gain_parts = []
        if digital_gain is not None:
            gain_parts.append(f"digital {digital_gain:g}")
        if fine_gain is not None:
            gain_parts.append(f"fine {fine_gain:g}×")
        gain_display = " / ".join(gain_parts) or "—"
    verdict, score, issues = _individual_qc(manifest)
    return ReferenceCandidate(
        path=path,
        kind=kind,
        created_at=str(manifest.get("created_at_utc") or ""),
        frame_count=max(0, int(_first_number(manifest.get("frame_count")) or 0)),
        exposure_us=exposure,
        gain=gain_display,
        verdict=verdict,
        score=score,
        issues=issues,
    )


def _individual_qc(manifest: Mapping[str, Any]) -> tuple[str, int | None, tuple[str, ...]]:
    qc = _mapping(manifest.get("qc"))
    decision = _mapping(qc.get("decision"))
    verdict = str(decision.get("verdict") or qc.get("status") or "unknown").strip().lower()
    if verdict not in _VERDICT_RANK:
        verdict = "unknown"
    score = _first_number(decision.get("score"), qc.get("score"))
    raw_issues = decision.get("issues")
    messages: list[str] = []
    if isinstance(raw_issues, list):
        for item in raw_issues:
            if isinstance(item, Mapping):
                message = str(item.get("message") or item.get("code") or "").strip()
                if message:
                    messages.append(message)
    if not messages and isinstance(qc.get("warnings"), list):
        messages.extend(
            str(item).strip() for item in qc["warnings"] if isinstance(item, str) and item.strip()
        )
    return verdict, int(score) if score is not None else None, tuple(messages)


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _first_number(*values: object) -> float | None:
    for item in values:
        try:
            number = float(item)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(number):
            return number
    return None


def _timestamp(value: str) -> float:
    try:
        created = datetime.fromisoformat(value)
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return created.timestamp()
    except (ValueError, OSError, OverflowError):
        return float("-inf")
