import unittest

from src.utils.config_util import build_default_camera_connection_config


class SpectralInferenceDefaultsTests(unittest.TestCase):
    def test_defaults_select_newest_extra_trees_raw_model_at_5000us(self):
        hyperspectral = build_default_camera_connection_config()["hyperspectral"]
        inference = hyperspectral["inference"]

        self.assertEqual(hyperspectral["camera"]["integration_time_us"], 5000)
        self.assertEqual(inference["model_source"], "model_file")
        self.assertEqual(inference["model_input_kind"], "raw")
        self.assertFalse(inference["reference_required"])
        self.assertTrue(
            inference["model_path"].replace("\\", "/").endswith(
                "src/AI/model/20260625T084252Z-extra-trees-raw-model.pkl"
            )
        )


if __name__ == "__main__":
    unittest.main()
