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


def acquisition_defaults(camera_model: object) -> dict:
    """Fresh GigE input values from spectral-runtime's camera.<model>.yaml."""
    fx10 = normalize_camera_model(camera_model) == "fx10plus"
    return {
        "integration_time_us": 4000,
        "line_rate_hz": 50 if fx10 else 100,
        "gain": None,
        "binning_spectral": 2 if fx10 else 1,
        "binning_spatial": 1,
        "band_count": 100 if fx10 else 224,
        "spatial_width": 1024 if fx10 else 640,
        "rgb_bands": [42, 25, 8] if fx10 else [32, 96, 160],
        "mirror_line": False,
    }
