"""Resolve and configure the native SpecSensor runtime used by FX17e."""
from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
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
    """Raised when the selected native FX17e runtime is unusable."""


@dataclass(frozen=True, slots=True)
class LumoSdkRuntime:
    root: Path
    bin_dir: Path
    native_dll: Path
    grabber_dll: Path
    camera_module_dll: Path
    profile: Path
    version: str


class _VsFixedFileInfo(ctypes.Structure):
    _fields_ = [
        ("dwSignature", wintypes.DWORD),
        ("dwStrucVersion", wintypes.DWORD),
        ("dwFileVersionMS", wintypes.DWORD),
        ("dwFileVersionLS", wintypes.DWORD),
        ("dwProductVersionMS", wintypes.DWORD),
        ("dwProductVersionLS", wintypes.DWORD),
        ("dwFileFlagsMask", wintypes.DWORD),
        ("dwFileFlags", wintypes.DWORD),
        ("dwFileOS", wintypes.DWORD),
        ("dwFileType", wintypes.DWORD),
        ("dwFileSubtype", wintypes.DWORD),
        ("dwFileDateMS", wintypes.DWORD),
        ("dwFileDateLS", wintypes.DWORD),
    ]


def read_windows_file_version(path: Path) -> str:
    """Return a native DLL fixed-file version formatted as ``major-minor``."""
    if os.name != "nt":
        return ""

    version = ctypes.WinDLL("version", use_last_error=True)
    size = version.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        return ""

    data = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(str(path), 0, size, data):
        return ""

    value = ctypes.c_void_p()
    value_length = wintypes.UINT()
    if not version.VerQueryValueW(
        data, "\\", ctypes.byref(value), ctypes.byref(value_length)
    ):
        return ""
    if value_length.value < ctypes.sizeof(_VsFixedFileInfo) or not value.value:
        return ""

    info = ctypes.cast(value, ctypes.POINTER(_VsFixedFileInfo)).contents
    major = int(info.dwFileVersionMS >> 16)
    minor = int(info.dwFileVersionMS & 0xFFFF)
    return f"{major}-{minor}"


def resolve_lumo_sdk_runtime(
    lumo_config: Mapping[str, Any] | None = None,
) -> LumoSdkRuntime:
    """Validate one coherent SpecSensor runtime without loading native code."""
    config = lumo_config if isinstance(lumo_config, Mapping) else {}
    root = Path(config.get("sdk_root") or DEFAULT_LUMO_SDK_ROOT).expanduser().resolve()
    expected = str(config.get("sdk_version") or DEFAULT_LUMO_SDK_VERSION)
    bin_dir = root / "bin" / "x64"
    runtime = LumoSdkRuntime(
        root=root,
        bin_dir=bin_dir,
        native_dll=bin_dir / "SpecSensor.dll",
        grabber_dll=bin_dir / "grab016.dll",
        camera_module_dll=bin_dir / "PFCameraLib.dll",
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
                f"Runtime version mismatch for {path.name}: expected {expected}, "
                f"found {actual or '<unknown>'}."
            )
    return runtime


def _is_other_specim_sdk_path(path_text: str, selected_bin: Path) -> bool:
    try:
        candidate = Path(path_text).resolve()
    except (OSError, RuntimeError):
        return False
    if os.path.normcase(str(candidate)) == os.path.normcase(str(selected_bin)):
        return False
    normalized = str(candidate).replace("/", "\\").lower()
    return "\\specim\\sdks\\" in normalized


def configure_lumo_sdk_runtime(
    lumo_config: Mapping[str, Any] | None = None,
) -> LumoSdkRuntime:
    """Select the validated FX17e runtime for all subsequent native imports."""
    runtime = resolve_lumo_sdk_runtime(lumo_config)
    os.environ["LUMO_SDK_ROOT"] = str(runtime.root)
    os.environ["LUMO_SDK_BIN"] = str(runtime.bin_dir)
    os.environ["LUMO_NATIVE_DLL"] = str(runtime.native_dll)
    os.environ["LUMO_SETUP_FILE"] = str(runtime.profile)
    os.environ["LUMO_SETUP_FILE_PATH"] = str(runtime.profile)

    existing = [part for part in os.environ.get("PATH", "").split(os.pathsep) if part]
    retained = [
        part
        for part in existing
        if not _is_other_specim_sdk_path(part, runtime.bin_dir)
        and os.path.normcase(str(Path(part)))
        != os.path.normcase(str(runtime.bin_dir))
    ]
    os.environ["PATH"] = os.pathsep.join((str(runtime.bin_dir), *retained))

    if os.name == "nt" and hasattr(os, "add_dll_directory"):
        _DLL_DIRECTORY_HANDLES.append(os.add_dll_directory(str(runtime.bin_dir)))
    return runtime
