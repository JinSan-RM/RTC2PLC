import json
import os
import pickle
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FULL_KIT_ROOT = PROJECT_ROOT / "src/module/spectral_runtime_full_kit"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(FULL_KIT_ROOT) not in sys.path:
    sys.path.insert(0, str(FULL_KIT_ROOT))

from PySide6.QtWidgets import QApplication

from models.pipeline import PlsdaPipeline
from models.plsda import PlsdaConfig
from models.preprocess import FeatureConfig
from src.ui.page.settings.camera_tab import CameraTab
from test_classical_model_loading import build_payload


class FakeApp:
    def __init__(self):
        self.config = {}
        self.popups = []
        self.save_count = 0

    def _save_config(self):
        self.save_count += 1

    def on_popup(self, level, title, message):
        self.popups.append((level, title, message))


class CameraModelInputDetectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QApplication.instance() or QApplication([])

    def test_apply_uses_reflectance_kind_from_direct_model_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model_path = root / "reflectance-model.pkl"
            with model_path.open("wb") as handle:
                pickle.dump(build_payload(input_kind="reflectance"), handle)

            dark_path = root / "dark" / "mean.npy"
            white_path = root / "white" / "mean.npy"
            dark_path.parent.mkdir()
            white_path.parent.mkdir()
            np.save(dark_path, np.zeros((2, 3), dtype=np.float32))
            np.save(white_path, np.ones((2, 3), dtype=np.float32))

            app = FakeApp()
            tab = CameraTab(app)
            tab.model_bundle_path.setText(str(model_path))
            tab.model_input_kind.setCurrentIndex(tab.model_input_kind.findData("raw"))
            tab.dark_reference_path.setText(str(dark_path))
            tab.white_reference_path.setText(str(white_path))

            tab.on_apply_hyperspectral()

            inference = app.config["camera_connection_config"]["hyperspectral"]["inference"]
            self.assertEqual(inference["model_input_kind"], "reflectance")
            self.assertTrue(inference["reference_required"])
            self.assertEqual(inference["reference_paths"]["dark_mean"], str(dark_path.resolve()))
            self.assertEqual(inference["reference_paths"]["white_mean"], str(white_path.resolve()))
            self.assertEqual(tab.model_input_kind.currentData(), "reflectance")
            self.assertEqual(app.save_count, 1)
            self.assertFalse([popup for popup in app.popups if popup[0] == "warning"])

    def test_model_check_updates_input_controls_from_model_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model_path = root / "reflectance-model.pkl"
            with model_path.open("wb") as handle:
                pickle.dump(build_payload(input_kind="reflectance"), handle)

            dark_path = root / "dark" / "mean.npy"
            white_path = root / "white" / "mean.npy"
            dark_path.parent.mkdir()
            white_path.parent.mkdir()
            np.save(dark_path, np.zeros((2, 3), dtype=np.float32))
            np.save(white_path, np.ones((2, 3), dtype=np.float32))

            app = FakeApp()
            tab = CameraTab(app)
            tab.model_bundle_path.setText(str(model_path))
            tab.model_input_kind.setCurrentIndex(tab.model_input_kind.findData("raw"))
            tab.dark_reference_path.setText(str(dark_path))
            tab.white_reference_path.setText(str(white_path))

            tab.on_test_model_bundle()

            self.assertEqual(tab.model_input_kind.currentData(), "reflectance")
            self.assertEqual(tab.model_reference_mode.text(), "사용")
            self.assertTrue(tab.dark_reference_path.isEnabled())
            self.assertTrue(tab.white_reference_path.isEnabled())
            self.assertEqual(tab.hyper_status.text(), "모델 확인됨")
            self.assertFalse([popup for popup in app.popups if popup[0] == "warning"])

    def test_apply_uses_bundle_model_kind_when_control_is_raw(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            bundle.mkdir()
            model_path = bundle / "model.pkl"
            with model_path.open("wb") as handle:
                pickle.dump(build_payload(input_kind="reflectance"), handle)

            dark_path = bundle / "calibration" / "dark.npy"
            white_path = bundle / "calibration" / "white.npy"
            dark_path.parent.mkdir()
            np.save(dark_path, np.zeros((2, 3), dtype=np.float32))
            np.save(white_path, np.ones((2, 3), dtype=np.float32))
            manifest = {
                "bundle_id": "reflectance-test",
                "model": {"path": "model.pkl"},
                "training_metadata": {"model_input_kind": "reflectance"},
                "calibration": {
                    "dark": {"mean": {"path": "calibration/dark.npy"}},
                    "white": {"mean": {"path": "calibration/white.npy"}},
                },
            }
            (bundle / "model_bundle.json").write_text(
                json.dumps(manifest),
                encoding="utf-8",
            )

            app = FakeApp()
            tab = CameraTab(app)
            tab.model_bundle_path.setText(str(bundle))
            tab.model_input_kind.setCurrentIndex(tab.model_input_kind.findData("raw"))

            tab.on_apply_hyperspectral()

            inference = app.config["camera_connection_config"]["hyperspectral"]["inference"]
            self.assertEqual(inference["model_source"], "bundle")
            self.assertEqual(inference["model_input_kind"], "reflectance")
            self.assertTrue(inference["reference_required"])
            self.assertEqual(inference["reference_paths"]["dark_mean"], str(dark_path.resolve()))
            self.assertEqual(inference["reference_paths"]["white_mean"], str(white_path.resolve()))
            self.assertEqual(tab.model_input_kind.currentData(), "reflectance")
            self.assertFalse([popup for popup in app.popups if popup[0] == "warning"])

    def test_apply_rejects_bundle_manifest_model_input_kind_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            bundle.mkdir()
            model_path = bundle / "model.pkl"
            with model_path.open("wb") as handle:
                pickle.dump(build_payload(input_kind="reflectance"), handle)

            dark_path = bundle / "calibration" / "dark.npy"
            white_path = bundle / "calibration" / "white.npy"
            dark_path.parent.mkdir()
            np.save(dark_path, np.zeros((2, 3), dtype=np.float32))
            np.save(white_path, np.ones((2, 3), dtype=np.float32))
            manifest = {
                "bundle_id": "mismatched-input-kind",
                "model": {"path": "model.pkl"},
                "training_metadata": {"model_input_kind": "raw"},
                "calibration": {
                    "dark": {"mean": {"path": "calibration/dark.npy"}},
                    "white": {"mean": {"path": "calibration/white.npy"}},
                },
            }
            (bundle / "model_bundle.json").write_text(
                json.dumps(manifest),
                encoding="utf-8",
            )

            app = FakeApp()
            tab = CameraTab(app)
            tab.model_bundle_path.setText(str(bundle))

            tab.on_apply_hyperspectral()

            warnings = [popup for popup in app.popups if popup[0] == "warning"]
            self.assertEqual(app.save_count, 0)
            self.assertEqual(len(warnings), 1)
            self.assertIn("bundle model input kind mismatch", warnings[0][2])

    def test_model_check_reports_corrupt_pickle_as_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            model_path = Path(tmp) / "corrupt-model.pkl"
            model_path.write_bytes(b"this is not a pickle")

            app = FakeApp()
            tab = CameraTab(app)
            tab.model_bundle_path.setText(str(model_path))

            tab.on_test_model_bundle()

            warnings = [popup for popup in app.popups if popup[0] == "warning"]
            self.assertEqual(tab.hyper_status.text(), "모델 확인 실패")
            self.assertEqual(len(warnings), 1)
            self.assertIn("모델 파일을 읽을 수 없습니다", warnings[0][2])

    def test_raw_bundle_path_keeps_bundle_params_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "raw-bundle"
            bundle.mkdir()
            (bundle / "model_bundle.json").write_text("{}", encoding="utf-8")

            tab = CameraTab(FakeApp())
            tab.model_input_kind.setCurrentIndex(tab.model_input_kind.findData("raw"))
            tab.model_bundle_path.setText(str(bundle))
            tab._sync_reference_controls()

            self.assertTrue(tab._is_bundle_path_selected())
            self.assertTrue(tab.model_use_bundle_params.isEnabled())

    def test_model_check_rejects_invalid_declared_input_kind(self):
        with tempfile.TemporaryDirectory() as tmp:
            model_path = Path(tmp) / "invalid-input-kind.pkl"
            model = PlsdaPipeline(
                feature_config=FeatureConfig(
                    use_savgol=False,
                    use_snv=False,
                    top_k_bands=None,
                ),
                model_config=PlsdaConfig(n_components=1),
            ).fit(
                np.asarray(
                    [
                        [0.0, 0.1, 0.2],
                        [0.1, 0.2, 0.3],
                        [0.8, 0.9, 1.0],
                        [0.9, 1.0, 1.1],
                    ],
                    dtype=np.float32,
                ),
                np.asarray([0, 0, 1, 1], dtype=np.int64),
                class_names=["left", "right"],
            )
            model.training_input_kind = "invalid-kind"
            model.save(model_path)

            app = FakeApp()
            tab = CameraTab(app)
            tab.model_bundle_path.setText(str(model_path))

            tab.on_test_model_bundle()

            warnings = [popup for popup in app.popups if popup[0] == "warning"]
            self.assertEqual(tab.hyper_status.text(), "모델 확인 실패")
            self.assertEqual(len(warnings), 1)
            self.assertIn("지원하지 않는 model input kind", warnings[0][2])


if __name__ == "__main__":
    unittest.main()
