# FX17e SpecSensor Runtime Selection Implementation Plan

> **Execution rule:** Use `superpowers:executing-plans` in this session and implement the tasks sequentially. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make every AIO FX17e entry point load the verified SpecSensor 2020.519 runtime and fail with a precise installation diagnostic instead of silently selecting Lumo Sensor SDK 2023.726.

**Architecture:** Add a focused application runtime resolver that validates one coherent SDK root and configures the native loader before device enumeration. Pass the selected root through application configuration, make both native bridge copies honor explicit selection exclusively, and keep user-facing discovery errors separate from camera/network errors.

**Tech Stack:** Python 3.11, standard-library `ctypes`, `unittest`, PySide6 application code, Specim SpecSensor native SDK on Windows.

## Global Constraints

- Required SDK root: `C:\Program Files (x86)\Specim\SDKs\SpecSensor\2020_519`.
- Required version: `2020-519` for `SpecSensor.dll` and `grab016.dll`.
- Required files: `bin\x64\SpecSensor.dll`, `bin\x64\grab016.dll`, `bin\x64\PFCameraLib.dll`, and `profiles\FX17e.ssp`.
- Do not fall back automatically to Lumo Sensor SDK 2023.726.
- Do not combine DLL directories from multiple Specim SDK roots in one process.
- Do not download or execute an installer automatically.
- Keep exposure/line-rate authority and connection-state semantics out of this implementation; they are follow-up issues 2 and 3.

---

### Task 1: Validate and configure one SpecSensor runtime

**Files:**
- Create: `src/utils/lumo_sdk_runtime.py`
- Create: `test/test_lumo_sdk_runtime.py`

**Interfaces:**
- Consumes: a Lumo mapping containing optional `sdk_root` and `sdk_version` strings.
- Produces: `LumoSdkRuntime`, `LumoSdkRuntimeError`, `resolve_lumo_sdk_runtime()`, and `configure_lumo_sdk_runtime()`.

- [ ] **Step 1: Write failing resolver tests**

```python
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
    def make_runtime(self, root: Path) -> None:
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

    def test_rejects_each_missing_required_file(self):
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
                with self.assertRaisesRegex(LumoSdkRuntimeError, "expected 2020-519"):
                    resolve_lumo_sdk_runtime({"sdk_root": str(root)})

    def test_configure_exports_only_selected_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_runtime(root)
            with patch(
                "src.utils.lumo_sdk_runtime.read_windows_file_version",
                return_value="2020-519",
            ), patch.dict(os.environ, {}, clear=False):
                runtime = configure_lumo_sdk_runtime({"sdk_root": str(root)})
                self.assertEqual(os.environ["LUMO_SDK_ROOT"], str(runtime.root))
                self.assertEqual(os.environ["LUMO_SDK_BIN"], str(runtime.bin_dir))
                self.assertEqual(os.environ["LUMO_NATIVE_DLL"], str(runtime.native_dll))
```

- [ ] **Step 2: Run the tests and confirm the new module is missing**

Run: `env\Scripts\python.exe -m unittest test.test_lumo_sdk_runtime -v`

Expected: FAIL with `ModuleNotFoundError: No module named 'src.utils.lumo_sdk_runtime'`.

- [ ] **Step 3: Implement the resolver and Windows file-version reader**

```python
from __future__ import annotations

import ctypes
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping


DEFAULT_LUMO_SDK_ROOT = Path(
    r"C:\Program Files (x86)\Specim\SDKs\SpecSensor\2020_519"
)
DEFAULT_LUMO_SDK_VERSION = "2020-519"
SPECIM_COMMUNITY_URL = "https://specim.my.site.com/community/s/"
_DLL_DIRECTORY_HANDLES: list[Any] = []


class LumoSdkRuntimeError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class LumoSdkRuntime:
    root: Path
    bin_dir: Path
    native_dll: Path
    grabber_dll: Path
    camera_module_dll: Path
    profile: Path
    version: str


def resolve_lumo_sdk_runtime(
    lumo_config: Mapping[str, Any] | None = None,
) -> LumoSdkRuntime:
    config = lumo_config if isinstance(lumo_config, Mapping) else {}
    root = Path(config.get("sdk_root") or DEFAULT_LUMO_SDK_ROOT).expanduser().resolve()
    expected = str(config.get("sdk_version") or DEFAULT_LUMO_SDK_VERSION)
    runtime = LumoSdkRuntime(
        root=root,
        bin_dir=root / "bin" / "x64",
        native_dll=root / "bin" / "x64" / "SpecSensor.dll",
        grabber_dll=root / "bin" / "x64" / "grab016.dll",
        camera_module_dll=root / "bin" / "x64" / "PFCameraLib.dll",
        profile=root / "profiles" / "FX17e.ssp",
        version=expected,
    )
    for path in (
        runtime.native_dll,
        runtime.grabber_dll,
        runtime.camera_module_dll,
        runtime.profile,
    ):
        if not path.is_file():
            raise LumoSdkRuntimeError(
                f"SpecSensor {expected} runtime is incomplete: {path} is missing. "
                f"Obtain the FX17e runtime from {SPECIM_COMMUNITY_URL}"
            )
    for path in (runtime.native_dll, runtime.grabber_dll):
        actual = read_windows_file_version(path)
        if actual != expected:
            raise LumoSdkRuntimeError(
                f"Runtime version mismatch for {path.name}: expected {expected}, found {actual or '<unknown>'}."
            )
    return runtime


def configure_lumo_sdk_runtime(
    lumo_config: Mapping[str, Any] | None = None,
) -> LumoSdkRuntime:
    runtime = resolve_lumo_sdk_runtime(lumo_config)
    os.environ["LUMO_SDK_ROOT"] = str(runtime.root)
    os.environ["LUMO_SDK_BIN"] = str(runtime.bin_dir)
    os.environ["LUMO_NATIVE_DLL"] = str(runtime.native_dll)
    os.environ["LUMO_SETUP_FILE"] = str(runtime.profile)
    existing = [part for part in os.environ.get("PATH", "").split(os.pathsep) if part]
    os.environ["PATH"] = os.pathsep.join(
        [str(runtime.bin_dir)] + [part for part in existing if Path(part) != runtime.bin_dir]
    )
    if os.name == "nt" and hasattr(os, "add_dll_directory"):
        _DLL_DIRECTORY_HANDLES.append(os.add_dll_directory(str(runtime.bin_dir)))
    return runtime
```

Implement `read_windows_file_version(path: Path) -> str` with `GetFileVersionInfoSizeW`, `GetFileVersionInfoW`, and `VerQueryValueW`. Format the fixed-file-info fields as `major-minor` so installed values such as `2020-519` compare directly with configuration.

- [ ] **Step 4: Run resolver tests**

Run: `env\Scripts\python.exe -m unittest test.test_lumo_sdk_runtime -v`

Expected: all resolver tests PASS.

- [ ] **Step 5: Commit the resolver**

```powershell
git add AIO_system/src/utils/lumo_sdk_runtime.py AIO_system/test/test_lumo_sdk_runtime.py
git commit -m "fix: validate FX17e SpecSensor runtime"
```

### Task 2: Put SDK selection in application configuration and discovery flow

**Files:**
- Modify: `src/utils/config_util.py:670-681`
- Modify: `src/utils/lumo_camera_service.py:13-58`
- Modify: `src/utils/lumo_camera_service.py:167-185`
- Modify: `src/ui/page/monitoring_page.py:150-170`
- Modify: `src/ui/page/settings/camera_tab.py:1305-1306`
- Test: `test/test_lumo_camera_service.py`

**Interfaces:**
- Consumes: `configure_lumo_sdk_runtime(lumo_config)` from Task 1.
- Produces: `ensure_lumo_module_path(lumo_config=None) -> LumoSdkRuntime` and `list_lumo_devices(lumo_config=None)` that always configure the runtime before importing the camera kit.

- [ ] **Step 1: Write failing service-order tests**

```python
import unittest
from unittest.mock import patch

from src.utils.config_util import build_default_camera_connection_config
from src.utils import lumo_camera_service


class LumoCameraServiceRuntimeTests(unittest.TestCase):
    def test_default_config_pins_specsensor_2020_519(self):
        lumo = build_default_camera_connection_config()["hyperspectral"]["lumo"]
        self.assertEqual(lumo["sdk_version"], "2020-519")
        self.assertTrue(lumo["sdk_root"].endswith(r"SpecSensor\2020_519"))

    def test_ensure_configures_runtime_before_camera_import(self):
        order = []
        with patch.object(
            lumo_camera_service,
            "configure_lumo_sdk_runtime",
            side_effect=lambda _config: order.append("configure") or object(),
        ), patch.object(
            lumo_camera_service,
            "_import_camera_module",
            side_effect=lambda: order.append("import") or object(),
        ):
            lumo_camera_service.ensure_lumo_module_path({"sdk_version": "2020-519"})
        self.assertEqual(order, ["configure", "import"])
```

- [ ] **Step 2: Run service tests and confirm they fail**

Run: `env\Scripts\python.exe -m unittest test.test_lumo_camera_service -v`

Expected: FAIL because `sdk_root`, `sdk_version`, and the configure-before-import hook do not exist.

- [ ] **Step 3: Add pinned defaults and wire every application entry point**

Add these keys under the default `hyperspectral.lumo` mapping:

```python
"sdk_root": str(DEFAULT_LUMO_SDK_ROOT),
"sdk_version": DEFAULT_LUMO_SDK_VERSION,
```

Update service functions to configure before importing:

```python
def _import_camera_module():
    from specim_lumo_camera_kit import SpecimLumoCameraModule

    return SpecimLumoCameraModule


def ensure_lumo_module_path(lumo_config: Mapping[str, Any] | None = None) -> LumoSdkRuntime:
    runtime = configure_lumo_sdk_runtime(lumo_config)
    module_root = Path(__file__).resolve().parents[1] / "module" / "specim_lumo_camera_kit"
    module_path = str(module_root)
    if module_root.exists() and module_path not in sys.path:
        sys.path.insert(0, module_path)
    _import_camera_module()
    return runtime


def list_lumo_devices(lumo_config: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    ensure_lumo_module_path(lumo_config)
    SpecimLumoCameraModule = _import_camera_module()
    return SpecimLumoCameraModule.list_devices()
```

Pass the `lumo` mapping from `lumo_status_snapshot()` and `LumoStreamWorker.run()` into `ensure_lumo_module_path()` and `list_lumo_devices()`. Settings-page discovery may use the default pinned mapping until unsaved UI fields are applied.

- [ ] **Step 4: Run resolver and service tests together**

Run: `env\Scripts\python.exe -m unittest test.test_lumo_sdk_runtime test.test_lumo_camera_service -v`

Expected: all tests PASS and no native DLL loads occur in unit tests.

- [ ] **Step 5: Commit application wiring**

```powershell
git add AIO_system/src/utils/config_util.py AIO_system/src/utils/lumo_camera_service.py AIO_system/src/ui/page/monitoring_page.py AIO_system/src/ui/page/settings/camera_tab.py AIO_system/test/test_lumo_camera_service.py
git commit -m "fix: pin FX17e discovery to SpecSensor 2020.519"
```

### Task 3: Prevent both native bridge copies from mixing SDK roots

**Files:**
- Modify: `src/module/specim_lumo_camera_kit/specim_lumo_camera_kit/specim_lumo_native.py:197-260`
- Modify: `src/module/specim_lumo_camera_kit/specim_lumo_camera_kit/specim_lumo_native.py:390-445`
- Modify: `src/module/spectral_runtime_full_kit/specim_lumo_native.py:197-260`
- Modify: `src/module/spectral_runtime_full_kit/specim_lumo_native.py:390-445`
- Test: `test/test_specim_lumo_native_paths.py`

**Interfaces:**
- Consumes: `LUMO_SDK_ROOT`, `LUMO_SDK_BIN`, and `LUMO_NATIVE_DLL` set by Task 1.
- Produces: deterministic `_candidate_library_paths()` and `_prepare_runtime_search_paths()` behavior in both bridge copies.

- [ ] **Step 1: Write failing explicit-root isolation tests**

```python
import importlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class NativePathIsolationTests(unittest.TestCase):
    def assert_explicit_root_isolated(self, module_name: str):
        module = importlib.import_module(module_name)
        with tempfile.TemporaryDirectory() as selected, tempfile.TemporaryDirectory() as other:
            selected_root = Path(selected)
            selected_dll = selected_root / "bin/x64/SpecSensor.dll"
            selected_dll.parent.mkdir(parents=True)
            selected_dll.write_bytes(b"selected")
            other_root = Path(other)
            other_dll = other_root / "bin/x64/SpecSensor.dll"
            other_dll.parent.mkdir(parents=True)
            other_dll.write_bytes(b"other")
            with patch.dict(os.environ, {
                "LUMO_SDK_ROOT": str(selected_root),
                "LUMO_SDK_BIN": str(selected_dll.parent),
                "LUMO_NATIVE_DLL": str(selected_dll),
            }, clear=False), patch.object(module, "_SPECIM_ROOTS", (other_root,)):
                paths = [Path(path) for path in module._candidate_library_paths()]
            self.assertIn(selected_dll, paths)
            self.assertNotIn(other_dll, paths)

    def test_camera_kit_bridge_isolates_explicit_root(self):
        self.assert_explicit_root_isolated(
            "src.module.specim_lumo_camera_kit.specim_lumo_camera_kit.specim_lumo_native"
        )

    def test_full_kit_bridge_isolates_explicit_root(self):
        self.assert_explicit_root_isolated(
            "src.module.spectral_runtime_full_kit.specim_lumo_native"
        )
```

- [ ] **Step 2: Run the isolation tests and observe other roots leaking in**

Run: `env\Scripts\python.exe -m unittest test.test_specim_lumo_native_paths -v`

Expected: FAIL because `_candidate_library_paths()` still appends `_SPECIM_ROOTS` after explicit environment candidates.

- [ ] **Step 3: Implement explicit-root mode identically in both bridge copies**

Add a helper whose non-empty result suppresses automatic installed-root scanning:

```python
def _explicit_runtime_paths() -> list[Path]:
    paths: list[Path] = []
    for key in ("LUMO_NATIVE_DLL", "LUMO_SDK_BIN", "LUMO_SDK_ROOT"):
        value = str(os.environ.get(key) or "").strip().strip('"')
        if value:
            paths.append(Path(value))
    return paths
```

When `_explicit_runtime_paths()` is non-empty, `_candidate_library_paths()` and `_prepare_runtime_search_paths()` must derive candidates only from those paths plus Windows system directories. They must skip `_SPECIM_ROOTS` entirely. Keep both native bridge files byte-for-byte aligned for these helpers.

- [ ] **Step 4: Run the complete unit suite**

Run: `env\Scripts\python.exe -m unittest discover -s test -p "test_*.py" -v`

Expected: all tests PASS.

- [ ] **Step 5: Commit native-loader isolation**

```powershell
git add AIO_system/src/module/specim_lumo_camera_kit/specim_lumo_camera_kit/specim_lumo_native.py AIO_system/src/module/spectral_runtime_full_kit/specim_lumo_native.py AIO_system/test/test_specim_lumo_native_paths.py
git commit -m "fix: isolate selected SpecSensor native runtime"
```

### Task 4: Repair the Windows launcher and verify the physical FX17e

**Files:**
- Modify: `run_app.bat`
- Modify: `README.md`

**Interfaces:**
- Consumes: deterministic application runtime configuration from Tasks 1-3.
- Produces: a relocatable launcher and documented recovery/install instructions.

- [ ] **Step 1: Replace stale absolute launcher paths**

Use a launcher based on its own directory:

```bat
@echo off
setlocal
set "APP_ROOT=%~dp0"
"%APP_ROOT%env\Scripts\python.exe" "%APP_ROOT%app.py"
endlocal
```

- [ ] **Step 2: Document SDK verification and official recovery source**

Add a concise FX17e runtime section to `README.md` listing:

- Required SpecSensor 2020.519 files and install root.
- Official support URL `https://www.specim.com/support/`.
- Official Community URL `https://specim.my.site.com/community/s/`.
- Request text: `SpecSensor 2020.519 for FX17e, Windows 64-bit, including FX17e/grab016 and Specim Qt5 Runtime 1.2`.
- A warning that Lumo Sensor SDK 2023.726 is not an automatic fallback for this application.

- [ ] **Step 3: Run static and unit verification**

Run:

```powershell
env\Scripts\python.exe -m compileall -q src test
env\Scripts\python.exe -m unittest discover -s test -p "test_*.py" -v
git diff --check
```

Expected: all commands exit `0`.

- [ ] **Step 4: Run physical-camera verification without manual SDK environment variables**

Run a fresh Python process that imports `lumo_camera_service`, resolves the network/device, connects, captures 100 frames, disconnects, and reconnects for 5 more frames. Do not set `LUMO_*` variables in the shell.

Expected evidence:

- Loaded native library is `C:\Program Files (x86)\Specim\SDKs\SpecSensor\2020_519\bin\x64\SpecSensor.dll`.
- First capture is exactly `100 x 224 x 640`.
- Second capture returns 5 frames.
- Dropped frames and stream errors are zero.
- No camera-owning process or UDP endpoint remains after disconnect.

- [ ] **Step 5: Commit launcher and documentation**

```powershell
git add AIO_system/run_app.bat AIO_system/README.md
git commit -m "docs: document FX17e SpecSensor runtime"
```

## Plan Self-Review

- Spec coverage: runtime validation, pinned configuration, native-path isolation, precise diagnostics, UI discovery integration, launcher repair, documentation, unit tests, and physical verification are assigned to Tasks 1-4.
- Scope: exposure authority and connection-state semantics remain explicitly excluded.
- Type consistency: all later tasks consume `LumoSdkRuntime`, `resolve_lumo_sdk_runtime()`, and `configure_lumo_sdk_runtime()` exactly as defined in Task 1.
- Test framework: the existing environment lacks `pytest`; all automated tests use standard-library `unittest`.
