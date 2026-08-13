import importlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


BRIDGE_MODULES = (
    "src.module.specim_lumo_camera_kit.specim_lumo_camera_kit.specim_lumo_native",
    "src.module.spectral_runtime_full_kit.specim_lumo_native",
)


class NativePathIsolationTests(unittest.TestCase):
    def make_runtime_paths(self, root: Path) -> tuple[Path, Path]:
        dll = root / "bin/x64/SpecSensor.dll"
        dll.parent.mkdir(parents=True)
        dll.write_bytes(b"fixture")
        return dll.parent, dll

    def test_explicit_runtime_excludes_installed_fallback_roots(self):
        for module_name in BRIDGE_MODULES:
            with self.subTest(module=module_name), tempfile.TemporaryDirectory() as selected, tempfile.TemporaryDirectory() as other:
                module = importlib.import_module(module_name)
                selected_bin, selected_dll = self.make_runtime_paths(Path(selected))
                _other_bin, other_dll = self.make_runtime_paths(Path(other))
                environment = {
                    "LUMO_SDK_ROOT": selected,
                    "LUMO_SDK_BIN": str(selected_bin),
                    "LUMO_NATIVE_DLL": str(selected_dll),
                }

                with patch.dict(os.environ, environment, clear=False), patch.object(
                    module, "_SPECIM_ROOTS", (Path(other),)
                ):
                    candidates = [Path(path) for path in module._candidate_library_paths()]

                self.assertIn(selected_dll, candidates)
                self.assertNotIn(other_dll, candidates)

    def test_explicit_runtime_search_path_excludes_installed_fallback_roots(self):
        for module_name in BRIDGE_MODULES:
            with self.subTest(module=module_name), tempfile.TemporaryDirectory() as selected, tempfile.TemporaryDirectory() as other:
                module = importlib.import_module(module_name)
                selected_bin, selected_dll = self.make_runtime_paths(Path(selected))
                other_bin, _other_dll = self.make_runtime_paths(Path(other))
                environment = {
                    "PATH": "",
                    "LUMO_SDK_ROOT": selected,
                    "LUMO_SDK_BIN": str(selected_bin),
                    "LUMO_NATIVE_DLL": str(selected_dll),
                }

                with patch.dict(os.environ, environment, clear=False), patch.object(
                    module, "_SPECIM_ROOTS", (Path(other),)
                ), patch.object(module, "_RUNTIME_PATHS_PREPARED", False):
                    module._prepare_runtime_search_paths()
                    path_entries = os.environ["PATH"].split(os.pathsep)

                self.assertIn(str(selected_bin), path_entries)
                self.assertNotIn(str(other_bin), path_entries)


if __name__ == "__main__":
    unittest.main()
