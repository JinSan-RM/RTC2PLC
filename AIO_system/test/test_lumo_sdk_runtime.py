import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.utils.lumo_sdk_runtime import (
    LumoSdkRuntimeError,
    configure_lumo_sdk_runtime,
    resolve_lumo_sdk_runtime,
)


class LumoSdkRuntimeTests(unittest.TestCase):
    @staticmethod
    def make_runtime(root: Path) -> None:
        for relative in (
            "bin/x64/SpecSensor.dll",
            "bin/x64/grab016.dll",
            "bin/x64/PFCameraLib.dll",
            "profiles/FX17e.ssp",
        ):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture")

    def test_accepts_complete_2020_519_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_runtime(root)
            with patch(
                "src.utils.lumo_sdk_runtime.read_windows_file_version",
                return_value="2020-519",
            ):
                runtime = resolve_lumo_sdk_runtime(
                    {"sdk_root": str(root), "sdk_version": "2020-519"}
                )

            self.assertEqual(runtime.root, root.resolve())
            self.assertEqual(runtime.native_dll.name, "SpecSensor.dll")

    def test_rejects_missing_grabber_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_runtime(root)
            (root / "bin/x64/grab016.dll").unlink()

            with self.assertRaisesRegex(LumoSdkRuntimeError, "grab016.dll"):
                resolve_lumo_sdk_runtime({"sdk_root": str(root)})

    def test_rejects_mismatched_runtime_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_runtime(root)
            with patch(
                "src.utils.lumo_sdk_runtime.read_windows_file_version",
                return_value="2023-726",
            ):
                with self.assertRaisesRegex(
                    LumoSdkRuntimeError, "expected 2020-519"
                ):
                    resolve_lumo_sdk_runtime({"sdk_root": str(root)})

    def test_configure_exports_selected_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_runtime(root)
            other_bin = Path(tmp) / "Specim" / "SDKs" / "Lumo_Sensor_SDK" / "bin" / "x64"
            with patch(
                "src.utils.lumo_sdk_runtime.read_windows_file_version",
                return_value="2020-519",
            ), patch.dict(
                os.environ,
                {"PATH": os.pathsep.join((str(other_bin), r"C:\Windows\System32"))},
                clear=False,
            ):
                runtime = configure_lumo_sdk_runtime({"sdk_root": str(root)})

                self.assertEqual(os.environ["LUMO_SDK_ROOT"], str(runtime.root))
                self.assertEqual(os.environ["LUMO_SDK_BIN"], str(runtime.bin_dir))
                self.assertEqual(
                    os.environ["LUMO_NATIVE_DLL"], str(runtime.native_dll)
                )
                self.assertEqual(
                    os.environ["LUMO_SETUP_FILE"], str(runtime.profile)
                )
                self.assertEqual(
                    os.environ["LUMO_SETUP_FILE_PATH"], str(runtime.profile)
                )
                path_entries = os.environ["PATH"].split(os.pathsep)
                self.assertEqual(path_entries[0], str(runtime.bin_dir))
                self.assertNotIn(str(other_bin), path_entries)


if __name__ == "__main__":
    unittest.main()
