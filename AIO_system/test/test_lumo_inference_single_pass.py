import sys
import unittest
from pathlib import Path

import numpy as np


PROJECT_ROOT = Path(__file__).resolve().parents[1]
FULL_KIT_ROOT = PROJECT_ROOT / "src/module/spectral_runtime_full_kit"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(FULL_KIT_ROOT) not in sys.path:
    sys.path.insert(0, str(FULL_KIT_ROOT))

from runtime.calibration import RuntimeCalibrationContext
from runtime_module import InferenceRuntimeParams
from src.ui.page.monitoring_page import LiveInferenceRuntime, LumoStreamWorker


class _ProbabilityOnlyModel:
    class_names = ["material", "background"]

    def __init__(self):
        self.probability_calls = 0

    def predict(self, _X):
        raise AssertionError("live inference must not run a duplicate predict pass")

    def predict_proba(self, X):
        self.probability_calls += 1
        probabilities = np.empty((len(X), 2), dtype=np.float32)
        probabilities[:, 0] = 0.9
        probabilities[:, 1] = 0.1
        return probabilities


class LumoInferenceSinglePassTests(unittest.TestCase):
    def test_live_payload_uses_one_probability_pass(self):
        model = _ProbabilityOnlyModel()
        params = InferenceRuntimeParams(
            threshold=0.5,
            min_area=1,
            object_confidence_threshold=0.0,
            calibration_context=RuntimeCalibrationContext(input_kind="raw"),
        )
        runtime = LiveInferenceRuntime(
            model=model,
            params=params,
            calibration_context=params.calibration_context,
            rgb_bands=(32, 96, 160),
            line_buffer=[],
            timestamp_buffer=[],
        )
        worker = LumoStreamWorker({}, enable_inference=True)
        lines = [np.zeros((224, 4), dtype=np.uint16) for _ in range(2)]

        payload = worker._build_live_inference_payload(
            runtime=runtime,
            line_chunk=lines,
            timestamp_chunk=[1.0, 1.01],
            frame_start=0,
        )

        self.assertEqual(model.probability_calls, 1)
        self.assertEqual(payload["width"], 4)
        self.assertEqual(payload["height"], 2)
        self.assertEqual(payload["pixel_summary"]["class_names"], model.class_names)


if __name__ == "__main__":
    unittest.main()
