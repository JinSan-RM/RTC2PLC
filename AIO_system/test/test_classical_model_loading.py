import importlib
import pickle
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from sklearn.ensemble import ExtraTreesClassifier


FULL_KIT_ROOT = Path(__file__).resolve().parents[1] / "src/module/spectral_runtime_full_kit"
if str(FULL_KIT_ROOT) not in sys.path:
    sys.path.insert(0, str(FULL_KIT_ROOT))

load_model = importlib.import_module("models.infer").load_model


def build_payload(*, classes=(0, 1), input_kind="raw"):
    X_raw = np.asarray(
        [[0.0, 9.0, 0.0], [0.1, 8.0, 0.2], [1.0, 7.0, 1.0], [1.1, 6.0, 1.2]],
        dtype=np.float32,
    )
    y = np.asarray([classes[0], classes[0], classes[1], classes[1]], dtype=np.int64)
    estimator = ExtraTreesClassifier(n_estimators=8, random_state=7).fit(X_raw[:, [0, 2]], y)
    return {
        "version": "classical-pipeline.v1",
        "model_name": "extra_trees",
        "training_input_kind": input_kind,
        "training_input_band_count": 3,
        "class_names": ["left", "right"],
        "estimator": estimator,
        "preprocessor": {
            "config": {
                "edge_bands_low": 0,
                "edge_bands_high": 0,
                "valid_band_first": None,
                "valid_band_last": None,
                "band_contract_mode": "edge_trim",
                "use_savgol": False,
                "savgol_window_length": 11,
                "savgol_polyorder": 2,
                "derivative_order": 0,
                "use_snv": False,
                "top_k_bands": 2,
                "band_selection_method": "f_classif",
            },
            "trimmed_band_indices": [0, 1, 2],
            "selected_band_indices": [0, 2],
        },
    }


class ClassicalModelLoadingTests(unittest.TestCase):
    def load_payload(self, payload):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model.pkl"
            with path.open("wb") as handle:
                pickle.dump(payload, handle)
            return load_model(path)

    def test_loads_classical_pipeline_and_applies_serialized_bands(self):
        model = self.load_payload(build_payload())
        X = np.asarray([[0.05, 999.0, 0.05], [1.05, -999.0, 1.05]], dtype=np.float32)

        predicted = model.predict(X)
        probabilities = model.predict_proba(X)

        self.assertEqual(model.class_names, ["left", "right"])
        self.assertEqual(model.training_input_kind, "raw")
        self.assertEqual(model.preprocessor.config.band_contract_mode, "edge_trim")
        self.assertEqual(predicted.shape, (2,))
        self.assertEqual(probabilities.shape, (2, 2))
        np.testing.assert_allclose(probabilities.sum(axis=1), 1.0)

    def test_loads_reflectance_classical_pipeline(self):
        model = self.load_payload(build_payload(input_kind="reflectance"))

        probabilities = model.predict_proba(
            np.asarray([[0.05, 0.25, 0.05], [1.05, 0.75, 1.05]], dtype=np.float32)
        )

        self.assertEqual(model.training_input_kind, "reflectance")
        self.assertEqual(probabilities.shape, (2, 2))
        np.testing.assert_allclose(probabilities.sum(axis=1), 1.0)

    def test_loads_absorbance_classical_pipeline(self):
        model = self.load_payload(build_payload(input_kind="absorbance"))

        probabilities = model.predict_proba(
            np.asarray([[0.05, 0.25, 0.05], [1.05, 0.75, 1.05]], dtype=np.float32)
        )

        self.assertEqual(model.training_input_kind, "absorbance")
        self.assertEqual(probabilities.shape, (2, 2))
        np.testing.assert_allclose(probabilities.sum(axis=1), 1.0)

    def test_auto_reference_qc_contract_uses_inclusive_valid_band_range(self):
        payload = build_payload(input_kind="reflectance")
        payload["training_input_band_count"] = 5
        payload["preprocessor"]["config"].update(
            {
                "valid_band_first": 1,
                "valid_band_last": 3,
                "band_contract_mode": "auto_from_reference_qc",
            }
        )
        payload["preprocessor"]["trimmed_band_indices"] = [1, 2, 3]
        payload["preprocessor"]["selected_band_indices"] = [1, 3]
        model = self.load_payload(payload)

        transformed = model.preprocessor.transform(
            np.asarray([[100.0, 0.1, 999.0, 0.2, -100.0]], dtype=np.float32)
        )

        np.testing.assert_allclose(
            transformed,
            np.asarray([[0.1, 0.2]], dtype=np.float32),
        )

    def test_rejects_wrong_input_band_count(self):
        model = self.load_payload(build_payload())

        with self.assertRaisesRegex(ValueError, "expected 3 raw bands"):
            model.predict(np.zeros((1, 4), dtype=np.float32))

    def test_rejects_non_contiguous_estimator_classes(self):
        with self.assertRaisesRegex(ValueError, "contiguous class indices"):
            self.load_payload(build_payload(classes=(1, 2)))

    def test_rejects_unknown_dictionary_payload_version(self):
        with self.assertRaisesRegex(ValueError, "unsupported model payload version: unknown.v1"):
            self.load_payload({"version": "unknown.v1"})


if __name__ == "__main__":
    unittest.main()
