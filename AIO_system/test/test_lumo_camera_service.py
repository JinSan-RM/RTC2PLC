import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.utils.config_util import build_default_camera_connection_config
from src.utils import lumo_camera_service


class LumoCameraServiceRuntimeTests(unittest.TestCase):
    def test_default_payload_pins_working_fx17e_runtime(self):
        defaults = build_default_camera_connection_config()
        app_config = {"camera_connection_config": defaults}

        lumo = lumo_camera_service.lumo_camera_payload(app_config)["lumo"]

        self.assertEqual(lumo["sdk_version"], "2020-519")
        self.assertTrue(lumo["sdk_root"].endswith(r"SpecSensor\2020_519"))

    def test_legacy_payload_without_sdk_fields_gets_pinned_runtime(self):
        app_config = {
            "camera_connection_config": {
                "hyperspectral": {"lumo": {"provider_mode": "native"}}
            }
        }

        lumo = lumo_camera_service.lumo_camera_payload(app_config)["lumo"]

        self.assertEqual(lumo["sdk_version"], "2020-519")
        self.assertTrue(lumo["sdk_root"].endswith(r"SpecSensor\2020_519"))

    def test_ensure_configures_runtime_before_camera_module_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for relative in (
                "bin/x64/SpecSensor.dll",
                "bin/x64/grab016.dll",
                "bin/x64/PFCameraLib.dll",
                "profiles/FX17e.ssp",
            ):
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"fixture")

            def import_camera_module():
                self.assertEqual(os.environ["LUMO_SDK_ROOT"], str(root.resolve()))
                self.assertEqual(
                    os.environ["LUMO_NATIVE_DLL"],
                    str(root.resolve() / "bin/x64/SpecSensor.dll"),
                )
                return object()

            with patch(
                "src.utils.lumo_sdk_runtime.read_windows_file_version",
                return_value="2020-519",
            ), patch.dict(os.environ, {}, clear=False), patch.object(
                lumo_camera_service,
                "_import_camera_module",
                side_effect=import_camera_module,
            ):
                runtime = lumo_camera_service.ensure_lumo_module_path(
                    {"sdk_root": str(root), "sdk_version": "2020-519"}
                )

            self.assertEqual(runtime.root, root.resolve())


if __name__ == "__main__":
    unittest.main()
