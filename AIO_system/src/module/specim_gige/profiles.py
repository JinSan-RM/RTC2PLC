"""Camera families supported by AIO direct connections."""

from __future__ import annotations

CAMERA_MODELS = {"fx17e": "FX17E", "fx10plus": "FX10+"}


def normalize_camera_model(value: object = "fx17e") -> str:
    normalized = str(value or "fx17e").strip().lower().replace(" ", "").replace("_", "")
    if normalized in {"fx10+", "fx10plus", "fx10", "fx10e"}:
        return "fx10plus"
    if normalized in {"fx17", "fx17e", "fx17e-sim"}:
        return "fx17e"
    raise ValueError(f"Unsupported camera model: {value!r}")
