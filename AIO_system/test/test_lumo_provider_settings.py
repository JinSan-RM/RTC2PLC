import importlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from src.module.specim_lumo_camera_kit.specim_lumo_camera_kit import lumo_provider


FULL_KIT_ROOT = Path(__file__).resolve().parents[1] / "src/module/spectral_runtime_full_kit"
if str(FULL_KIT_ROOT) not in sys.path:
    sys.path.insert(0, str(FULL_KIT_ROOT))
full_kit_lumo_provider = importlib.import_module("camera.lumo_provider")


class _ChangingNativeModule:
    def __init__(self):
        self.started = False

    def lumo_open(self, _device, _settings_json):
        return 7

    def lumo_start(self, _handle):
        self.started = True
        return 0

    def lumo_stop(self, _handle):
        return 0

    def lumo_close(self, _handle):
        return 0

    def lumo_get_status(self, _handle):
        return {
            "connected": True,
            "streaming": self.started,
            "bands": 224,
            "width": 640,
            "exposure_time_us": 5000 if self.started else 2000,
            "acquisition_line_rate": 100.0 if self.started else 20.0,
            "shutter_is_open": True,
        }


class NativeLumoSettingsTests(unittest.TestCase):
    def test_source_settings_refresh_after_stream_start(self):
        for provider in (lumo_provider, full_kit_lumo_provider):
            with self.subTest(provider=provider.__name__):
                native = _ChangingNativeModule()
                requested = provider.CameraSettings(
                    band_count=224,
                    spatial_width=640,
                    integration_time_us=5000,
                    line_rate_hz=100.0,
                )

                with patch.object(provider, "_import_native_module", return_value=native):
                    source = provider.NativeLumoFrameSource(
                        requested,
                        ip_address="169.254.97.250",
                        device_index=0,
                        skip_scan=True,
                    )
                try:
                    self.assertEqual(source.settings.integration_time_us, 5000)
                    self.assertEqual(source.settings.line_rate_hz, 100.0)
                finally:
                    source.close()


if __name__ == "__main__":
    unittest.main()
