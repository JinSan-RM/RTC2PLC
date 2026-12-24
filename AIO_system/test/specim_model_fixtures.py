"""Small, reproducible spectral-runtime artifacts for AIO's offline tests."""
from pathlib import Path
import json

import numpy as np

from src.module.specim_gige import inference as ai


def write_model(root, kind="raw", bands=100, *, first=None, last=None):
    ai.ensure_runtime()
    from models.pipeline import PlsdaPipeline
    from models.plsda import PlsdaConfig
    from models.preprocess import FeatureConfig

    rng = np.random.default_rng(491)
    labels = np.arange(36) % 2
    x = rng.normal(0.3, 0.02, (len(labels), bands))
    x[:, bands // 3:bands * 2 // 3] += labels[:, None] * 0.45
    model = PlsdaPipeline(
        feature_config=FeatureConfig(edge_bands_low=2, edge_bands_high=2, use_savgol=False,
                                     valid_band_first=first, valid_band_last=last, top_k_bands=8),
        model_config=PlsdaConfig(n_components=2),
    ).fit(x.astype(np.float32), labels, class_names=["PE", "PP"])
    model.training_input_kind = kind
    return model.save(root / f"fixture-{kind}.pkl")


def write_bundle(root, kind="raw", bands=100, width=1024, *, model_path=None):
    path = model_path if model_path is not None else write_model(root, kind, bands)
    from models.bundle import (
        CalibrationRef, CalibrationSideRef, ModelBundleManifest,
        combine_sha256, make_bundle_file_ref, write_bundle_manifest,
    )
    sides = {}
    for side, value in [("dark", 50), ("white", 3300)]:
        folder = root / side
        folder.mkdir()
        (folder / "manifest.json").write_text(json.dumps(dict(kind=side)))
        np.save(folder / "mean.npy", np.full((bands, width), value, dtype=np.float32))
        np.save(folder / "std.npy", np.ones((bands, width), dtype=np.float32))
        files = [make_bundle_file_ref(folder / file, relative_to=root)
                 for file in ("manifest.json", "mean.npy", "std.npy")]
        sides[side] = CalibrationSideRef(side, side, combine_sha256([f.sha256 for f in files]), *files)
    manifest = ModelBundleManifest.create(
        bundle_id="offline", model=make_bundle_file_ref(path, relative_to=root),
        calibration=CalibrationRef(**sides), source={},
        runtime_params=dict(window_size=8, stride=8, min_area=4, connectivity=8,
                            threshold=0.2, object_confidence_threshold=0.3),
        training_metadata=dict(input_band_count=bands, model_input_kind=kind,
                               calibration_params=dict(clip_max=1.13)),
    )
    return write_bundle_manifest(root, manifest)
