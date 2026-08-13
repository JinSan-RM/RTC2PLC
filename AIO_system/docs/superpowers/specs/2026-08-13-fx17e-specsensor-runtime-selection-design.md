# FX17e SpecSensor Runtime Selection Design

## Goal

Make FX17e access deterministic by using the proven SpecSensor 2020.519 runtime and preventing accidental mixing with the incomplete Lumo Sensor SDK 2023.726 installation.

This specification addresses only issue 1: native SDK selection. Camera setting authority and connection-state semantics remain separate follow-up work.

## Verified Environment

The following runtime has opened the physical FX17e and captured `224 x 640` frames without drops:

- SDK root: `C:\Program Files (x86)\Specim\SDKs\SpecSensor\2020_519`
- Native library: `bin\x64\SpecSensor.dll`, file version `2020-519`
- FX17e transport: `bin\x64\grab016.dll`, file version `2020-519`
- Camera module: `bin\x64\PFCameraLib.dll`, file version `0.4.7`
- Profile: `profiles\FX17e.ssp`

The installed Lumo Sensor SDK 2023.726 must not be selected automatically. Its `grab014.dll` depends on Pleora eBUS libraries that are absent from this PC, resulting in `SI_Open` error `-604`.

## Installer Source

The local machine already contains:

`C:\Users\withwe\Downloads\SpecSensor_setup_2020_519.exe`

- Size: `106185950` bytes
- SHA-256: `5EC327C66A39FB18E0ACA31D060F87F18858E3F18B4563DCEEA2A6AF2EB86176`
- Authenticode status: unsigned

Because the local installer is unsigned, the application documentation must not claim its authenticity from the file signature alone. For another PC or a clean reinstall, obtain the matching legacy installer through the official Specim Community and request `SpecSensor 2020.519 for FX17e (64-bit), including the FX17e/grab016 runtime and Specim Qt5 Runtime 1.2`:

- Specim support: `https://www.specim.com/support/`
- Specim Community: `https://specim.my.site.com/community/s/`

Specim's support page states that software releases are provided through the Community/support-request workflow rather than a public anonymous download link.

## Configuration Contract

The application configuration will contain one authoritative runtime root under the Lumo section:

```json
{
  "camera_connection_config": {
    "hyperspectral": {
      "lumo": {
        "sdk_root": "C:\\Program Files (x86)\\Specim\\SDKs\\SpecSensor\\2020_519",
        "sdk_version": "2020-519"
      }
    }
  }
}
```

`sdk_root` selects the entire coherent runtime. The application must not accept independent DLL paths that could combine files from different SDK versions.

## Runtime Resolution

Before importing or enumerating native Lumo devices, the application will:

1. Resolve `sdk_root` from application configuration, falling back only to the documented SpecSensor 2020.519 default path.
2. Validate the four required files listed in **Verified Environment**.
3. Validate that `SpecSensor.dll` and `grab016.dll` report file version `2020-519`.
4. Register only the selected SDK `bin\x64` directory for this process.
5. Set the native library and profile lookup to the selected SDK.
6. Import the native bridge and enumerate devices only after validation succeeds.

The process must not scan every Specim SDK installation after an explicit runtime has been selected. No automatic fallback from 2020.519 to 2023.726 is allowed.

## Component Boundaries

### Application runtime resolver

A small resolver in `src/utils` owns path selection, version/file validation, and user-facing diagnostics. Settings and monitoring code call this resolver before device enumeration.

### Portable camera kit

The portable `specim_lumo_camera_kit` receives the resolved SDK root as configuration. Its native loader honors that explicit selection and does not append other installed Specim roots to the DLL search path.

### Full spectral runtime kit

The duplicated native bridge in `spectral_runtime_full_kit` follows the same explicit-root contract so that examples and the application do not behave differently.

## Error Handling

Validation failure must stop before `SI_Load` or `SI_Open`. The error identifies the exact missing or mismatched item.

Examples:

- `SpecSensor 2020.519 is not installed at <path>. Install SpecSensor 2020.519 and Specim Qt5 Runtime 1.2.`
- `FX17e transport is incomplete: grab016.dll is missing.`
- `Runtime version mismatch: expected 2020-519, found 2023-726.`
- `FX17e profile is missing: profiles\FX17e.ssp.`

The message includes the official Specim support/Community location, but the application does not download or execute installers automatically.

## UI Behavior

The camera settings/status UI shows the selected runtime as:

`SDK: SpecSensor 2020.519 (FX17e/grab016)`

If validation fails, native device search and camera connect controls report `SDK 준비 실패` rather than a generic camera connection failure.

## Tests

Automated tests use temporary fake SDK directories and mocked version reads to verify:

- The exact 2020.519 layout is accepted.
- Missing `SpecSensor.dll`, `grab016.dll`, `PFCameraLib.dll`, or `FX17e.ssp` is rejected with the correct filename.
- A `2023-726` version mismatch is rejected.
- An explicit SDK root prevents fallback to another installed root.
- Settings/status discovery configures the runtime before native import.

Physical-camera verification must prove:

- Loaded library path belongs to `SpecSensor\2020_519\bin\x64`.
- Selected FX17e path uses `grab016`/`FX17e.ssp` before initialization.
- At least 100 frames of shape `224 x 640` are captured with zero stream errors.
- Disconnect releases the camera, and a second connection in the same process succeeds.

## Out of Scope

- Changing exposure to `5000 us`.
- Making configured settings authoritative in capture metadata.
- Redefining network-detected versus camera-connected UI state.
- Installing or repairing Pleora eBUS for Lumo Sensor SDK 2023.726.
