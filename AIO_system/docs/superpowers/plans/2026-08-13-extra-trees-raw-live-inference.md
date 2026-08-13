# Extra Trees RAW Live Inference Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the AIO application's existing `추론 스트리밍` button load the newest Extra Trees RAW artifact, run real FX17e pixel inference at the configured 5000us exposure, and capture the visible overlay without issuing PLC outputs during verification.

**Architecture:** Add a focused `ClassicalPipeline` adapter behind the shared model loader so the UI, live runner, and replay runner keep their existing model-agnostic interface. Restore the preprocessing serialized in `classical-pipeline.v1`, align scikit-learn with the artifact's 1.8.0 version, and select the newest RAW model through configuration. Use a hardware demo harness that instantiates the real `App` and monitoring page, activates the real inference button, intercepts only the PLC boundary, and saves a screenshot after the first inference window.

**Tech Stack:** Python 3.11, NumPy, SciPy, scikit-learn 1.8.0, PySide6, unittest, SpecSensor 2020.519, FX17e.

## Global Constraints

- The model is `src/AI/model/20260625T084252Z-extra-trees-raw-model.pkl`.
- Model input is RAW with exactly 224 bands; no dark/white reference conversion is applied.
- Serialized preprocessing metadata is authoritative and must produce 128 estimator features.
- FX17e exposure comes from configuration and remains exactly 5000us.
- Inference starts only through `추론 스트리밍`; `전체 시작` behavior is unchanged.
- Existing PLS-DA payloads remain loadable.
- The model binary stays ignored by Git.
- Live verification must not send an inference payload to the production PLC processor.
- SpecSensor stays pinned to `C:\Program Files (x86)\Specim\SDKs\SpecSensor\2020_519`.

## File Structure

- Create `src/module/spectral_runtime_full_kit/models/classical.py`: deserialize and validate `classical-pipeline.v1`; expose the common prediction interface.
- Modify `src/module/spectral_runtime_full_kit/models/infer.py`: dispatch explicitly by payload version and include the classical adapter in type signatures.
- Create `test/test_classical_model_loading.py`: synthetic artifact regression tests for load, preprocessing, prediction, and validation failures.
- Modify `src/utils/config_util.py`: make the newest local Extra Trees RAW file the default model-file path.
- Modify `requirements.txt`: pin scikit-learn to 1.8.0.
- Create `test/test_spectral_inference_defaults.py`: lock the model selection, RAW input kind, and 5000us exposure defaults.
- Create `test/manual_fx17e_extra_trees_demo.py`: bounded visible-app demonstration with a no-op PLC manager and screenshot output.

---

### Task 1: Classical Pipeline Adapter and Loader Dispatch

**Files:**
- Create: `src/module/spectral_runtime_full_kit/models/classical.py`
- Modify: `src/module/spectral_runtime_full_kit/models/infer.py:1-31`
- Create: `test/test_classical_model_loading.py`

**Interfaces:**
- Consumes: `SpectrumPreprocessor.from_payload(payload: dict[str, object]) -> SpectrumPreprocessor`.
- Produces: `ClassicalPipeline.from_payload(payload: dict[str, object]) -> ClassicalPipeline`.
- Produces: `ClassicalPipeline.predict(X: np.ndarray) -> np.ndarray`.
- Produces: `ClassicalPipeline.predict_proba(X: np.ndarray) -> np.ndarray`.
- Produces: `ClassicalPipeline.class_names -> list[str]`.
- Updates: `models.infer.load_model(path: Path) -> PlsdaPipeline | PlsdaClassifier | ClassicalPipeline`.

- [ ] **Step 1: Write the synthetic artifact and loader tests**

Create `test/test_classical_model_loading.py` with a helper that fits a deterministic two-class Extra Trees estimator on two selected features and serializes the full classical payload:

```python
import importlib
import pickle
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from sklearn.ensemble import ExtraTreesClassifier


FULL_KIT_ROOT = Path(__file__).resolve().parents[1] / "src/module/spectral_runtime_full_kit"
if str(FULL_KIT_ROOT) not in sys.path:
    sys.path.insert(0, str(FULL_KIT_ROOT))

load_model = importlib.import_module("models.infer").load_model


def build_payload(*, classes=(0, 1)):
    X_raw = np.asarray(
        [[0.0, 9.0, 0.0], [0.1, 8.0, 0.2], [1.0, 7.0, 1.0], [1.1, 6.0, 1.2]],
        dtype=np.float32,
    )
    y = np.asarray([classes[0], classes[0], classes[1], classes[1]], dtype=np.int64)
    estimator = ExtraTreesClassifier(n_estimators=8, random_state=7).fit(X_raw[:, [0, 2]], y)
    return {
        "version": "classical-pipeline.v1",
        "model_name": "extra_trees",
        "training_input_kind": "raw",
        "training_input_band_count": 3,
        "class_names": ["left", "right"],
        "estimator": estimator,
        "preprocessor": {
            "config": {
                "edge_bands_low": 0,
                "edge_bands_high": 0,
                "use_savgol": False,
                "savgol_window_length": 11,
                "savgol_polyorder": 2,
                "derivative_order": 0,
                "use_snv": False,
                "top_k_bands": 2,
                "band_selection_method": "f_classif",
            },
            "trimmed_band_indices": [0, 1, 2],
            "selected_band_indices": [0, 2],
        },
    }
```

Add tests that pickle the payload to a temporary path and assert:

```python
class ClassicalModelLoadingTests(unittest.TestCase):
    def load_payload(self, payload):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model.pkl"
            with path.open("wb") as handle:
                pickle.dump(payload, handle)
            return load_model(path)

    def test_loads_classical_pipeline_and_applies_serialized_bands(self):
        model = self.load_payload(build_payload())
        X = np.asarray([[0.05, 999.0, 0.05], [1.05, -999.0, 1.05]], dtype=np.float32)
        predicted = model.predict(X)
        probabilities = model.predict_proba(X)
        self.assertEqual(model.class_names, ["left", "right"])
        self.assertEqual(model.training_input_kind, "raw")
        self.assertEqual(predicted.shape, (2,))
        self.assertEqual(probabilities.shape, (2, 2))
        np.testing.assert_allclose(probabilities.sum(axis=1), 1.0)

    def test_rejects_wrong_input_band_count(self):
        model = self.load_payload(build_payload())
        with self.assertRaisesRegex(ValueError, "expected 3 raw bands"):
            model.predict(np.zeros((1, 4), dtype=np.float32))

    def test_rejects_non_contiguous_estimator_classes(self):
        with self.assertRaisesRegex(ValueError, "contiguous class indices"):
            self.load_payload(build_payload(classes=(1, 2)))

    def test_rejects_unknown_dictionary_payload_version(self):
        with self.assertRaisesRegex(ValueError, "unsupported model payload version: unknown.v1"):
            self.load_payload({"version": "unknown.v1"})
```

- [ ] **Step 2: Run the new test to verify RED**

Run:

```powershell
$env:PYTHONPATH = "$PWD\src\module\spectral_runtime_full_kit"
& 'C:\Users\withwe\srccode\RTC2PLC\AIO_system\env\Scripts\python.exe' -m unittest discover -s test -p 'test_classical_model_loading.py' -v
```

Expected: ERROR because `models.infer.load_model()` sends `classical-pipeline.v1` to `PlsdaClassifier.from_payload()` and raises `KeyError: 'config'`.

- [ ] **Step 3: Implement the minimal validated adapter**

Create `models/classical.py` with this structure:

```python
from __future__ import annotations

from typing import Any

import numpy as np

from models.preprocess import SpectrumPreprocessor


class ClassicalPipeline:
    PAYLOAD_VERSION = "classical-pipeline.v1"
    SUPPORTED_MODELS = {"extra_trees"}

    def __init__(self, *, estimator: Any, preprocessor: SpectrumPreprocessor,
                 class_names: list[str], training_input_kind: str,
                 training_input_band_count: int, model_name: str) -> None:
        self.estimator = estimator
        self.preprocessor = preprocessor
        self._class_names = list(class_names)
        self.training_input_kind = str(training_input_kind)
        self.training_input_band_count = int(training_input_band_count)
        self.model_name = str(model_name)

    @property
    def class_names(self) -> list[str]:
        return list(self._class_names)

    @classmethod
    def from_payload(cls, payload: dict[str, object]) -> "ClassicalPipeline":
        version = str(payload.get("version") or "")
        if version != cls.PAYLOAD_VERSION:
            raise ValueError(f"unsupported classical payload version: {version or '<missing>'}")
        model_name = str(payload.get("model_name") or "").strip().lower()
        if model_name not in cls.SUPPORTED_MODELS:
            raise ValueError(f"unsupported classical model name: {model_name or '<missing>'}")
        input_kind = str(payload.get("training_input_kind") or "").strip().lower()
        if input_kind != "raw":
            raise ValueError(f"classical model input kind must be raw, got: {input_kind or '<missing>'}")
        try:
            band_count = int(payload["training_input_band_count"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("invalid training_input_band_count") from exc
        if band_count <= 0:
            raise ValueError("training_input_band_count must be positive")

        estimator = payload.get("estimator")
        if estimator is None or not callable(getattr(estimator, "predict", None)):
            raise ValueError("classical payload estimator must provide predict")
        if not callable(getattr(estimator, "predict_proba", None)):
            raise ValueError("classical payload estimator must provide predict_proba")

        preprocessor_payload = payload.get("preprocessor")
        if not isinstance(preprocessor_payload, dict):
            raise ValueError("classical payload preprocessor must be a mapping")
        preprocessor = SpectrumPreprocessor.from_payload(preprocessor_payload)

        class_names_payload = payload.get("class_names")
        if not isinstance(class_names_payload, list) or not class_names_payload:
            raise ValueError("classical payload class_names must be a non-empty list")
        class_names = [str(name) for name in class_names_payload]
        estimator_classes = np.asarray(getattr(estimator, "classes_", []), dtype=np.int64)
        expected_classes = np.arange(len(class_names), dtype=np.int64)
        if not np.array_equal(estimator_classes, expected_classes):
            raise ValueError("estimator classes must be contiguous class indices starting at zero")

        expected_features = int(getattr(estimator, "n_features_in_", 0))
        selected_features = int(preprocessor.selected_band_indices.size)
        if expected_features <= 0 or selected_features != expected_features:
            raise ValueError(
                "serialized preprocessor feature count does not match estimator: "
                f"{selected_features} != {expected_features}"
            )
        return cls(
            estimator=estimator,
            preprocessor=preprocessor,
            class_names=class_names,
            training_input_kind=input_kind,
            training_input_band_count=band_count,
            model_name=model_name,
        )

    def predict(self, X: np.ndarray) -> np.ndarray:
        return np.asarray(self.estimator.predict(self._transform(X)), dtype=np.int64)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        return np.asarray(self.estimator.predict_proba(self._transform(X)), dtype=np.float32)

    def _transform(self, X: np.ndarray) -> np.ndarray:
        X_array = np.asarray(X, dtype=np.float32)
        if X_array.ndim != 2:
            raise ValueError(f"expected a 2D spectral matrix, got shape={X_array.shape!r}")
        if X_array.shape[1] != self.training_input_band_count:
            raise ValueError(
                f"expected {self.training_input_band_count} raw bands, got {X_array.shape[1]}"
            )
        transformed = self.preprocessor.transform(X_array)
        expected_features = int(self.estimator.n_features_in_)
        if transformed.shape[1] != expected_features:
            raise ValueError(
                "transformed feature count does not match estimator: "
                f"{transformed.shape[1]} != {expected_features}"
            )
        return transformed
```

Do not fit or alter the serialized preprocessor or estimator.

Update `models/infer.py` to import `ClassicalPipeline`, define a union type alias, and dispatch only recognized versions:

```python
Model = PlsdaPipeline | PlsdaClassifier | ClassicalPipeline


def load_model(path: Path) -> Model:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"model file not found: {path}")
    with path.open("rb") as handle:
        payload = pickle.load(handle)

    if isinstance(payload, PlsdaClassifier):
        return payload
    if not isinstance(payload, dict):
        raise ValueError(f"unsupported model payload type: {type(payload).__name__}")

    version = str(payload.get("version") or "")
    if version == "plsda-pipeline.v1":
        return PlsdaPipeline.load(path)
    if version == "plsda-classifier.v1":
        return PlsdaClassifier.from_payload(payload)
    if version == ClassicalPipeline.PAYLOAD_VERSION:
        return ClassicalPipeline.from_payload(payload)
    raise ValueError(f"unsupported model payload version: {version or '<missing>'}")
```

- [ ] **Step 4: Run the adapter tests to verify GREEN**

Run the Step 2 command again.

Expected: four tests pass with no failures or errors.

- [ ] **Step 5: Run pixel-inference and PLS-DA regression coverage**

Run:

```powershell
$env:PYTHONPATH = "$PWD\src\module\spectral_runtime_full_kit"
& 'C:\Users\withwe\srccode\RTC2PLC\AIO_system\env\Scripts\python.exe' -m unittest discover -s src\module\spectral_runtime_full_kit\tests -p 'test_*.py' -v
```

Expected: the existing spectral runtime tests pass; any pre-existing environment-only skip is reported as SKIP rather than ERROR.

- [ ] **Step 6: Commit the adapter**

```powershell
git add -- src/module/spectral_runtime_full_kit/models/classical.py src/module/spectral_runtime_full_kit/models/infer.py test/test_classical_model_loading.py
git commit -m "feat: load classical spectral models"
```

---

### Task 2: Newest RAW Model Defaults and Compatible Runtime

**Files:**
- Modify: `src/utils/config_util.py:627-639`
- Modify: `requirements.txt:24-28`
- Create: `test/test_spectral_inference_defaults.py`

**Interfaces:**
- Consumes: `build_default_camera_connection_config() -> dict`.
- Produces: `DEFAULT_SPECTRAL_MODEL_PATH` ending in `src/AI/model/20260625T084252Z-extra-trees-raw-model.pkl`.
- Produces: default inference input kind `raw` and camera integration time `5000`.
- Produces: application dependency `scikit-learn==1.8.0`.

- [ ] **Step 1: Write the default-configuration regression test**

Create `test/test_spectral_inference_defaults.py`:

```python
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
```

- [ ] **Step 2: Run the default test to verify RED**

Run:

```powershell
& 'C:\Users\withwe\srccode\RTC2PLC\AIO_system\env\Scripts\python.exe' -m unittest discover -s test -p 'test_spectral_inference_defaults.py' -v
```

Expected: FAIL because the current default path ends in the PLS-DA bundle model.

- [ ] **Step 3: Point the default to the selected local RAW artifact**

In `config_util.py`, keep the bundle constant for bundle users and replace only `DEFAULT_SPECTRAL_MODEL_PATH`:

```python
DEFAULT_SPECTRAL_MODEL_PATH = str(
    Path(__file__).resolve().parents[1]
    / "AI"
    / "model"
    / "20260625T084252Z-extra-trees-raw-model.pkl"
)
```

Keep `integration_time_us: 5000`, `model_source: model_file`, and `model_input_kind: raw` unchanged.

- [ ] **Step 4: Pin the serializer-compatible sklearn version**

Change exactly this requirements line:

```text
scikit-learn==1.8.0
```

- [ ] **Step 5: Run the default test to verify GREEN**

Run the Step 2 command again.

Expected: one test passes.

- [ ] **Step 6: Install the pinned dependency in the application environment**

Run:

```powershell
& 'C:\Users\withwe\srccode\RTC2PLC\AIO_system\env\Scripts\python.exe' -m pip install 'scikit-learn==1.8.0'
& 'C:\Users\withwe\srccode\RTC2PLC\AIO_system\env\Scripts\python.exe' -c "import sklearn; print(sklearn.__version__)"
```

Expected: installation succeeds and the second command prints exactly `1.8.0`.

- [ ] **Step 7: Load and exercise the actual selected artifact**

Run from the worktree:

```powershell
$env:PYTHONPATH = "$PWD\src\module\spectral_runtime_full_kit"
@'
from pathlib import Path
import numpy as np
from models.infer import load_model

path = Path(r"C:\Users\withwe\srccode\RTC2PLC\AIO_system\src\AI\model\20260625T084252Z-extra-trees-raw-model.pkl")
model = load_model(path)
X = np.zeros((2, 224), dtype=np.float32)
predicted = model.predict(X)
probabilities = model.predict_proba(X)
print(type(model).__name__)
print(model.class_names)
print(predicted.shape, probabilities.shape)
print(model.preprocessor.transform(X).shape)
'@ | & 'C:\Users\withwe\srccode\RTC2PLC\AIO_system\env\Scripts\python.exe' -
```

Expected output includes `ClassicalPipeline`, `['HDPE', 'PP', 'PS', 'background']`, `(2,) (2, 4)`, and `(2, 128)`, with no `InconsistentVersionWarning`.

- [ ] **Step 8: Commit defaults and dependency alignment**

```powershell
git add -- requirements.txt src/utils/config_util.py test/test_spectral_inference_defaults.py
git commit -m "fix: select latest Extra Trees RAW model"
```

---

### Task 3: Visible Real-App FX17e Demonstration Harness

**Files:**
- Create: `test/manual_fx17e_extra_trees_demo.py`
- Runtime output: `log/fx17e-extra-trees-live.png` (ignored, not committed)
- Runtime output: `log/fx17e-extra-trees-live.json` (ignored, not committed)

**Interfaces:**
- Consumes: `app.App`, `MonitoringPage.lumo_inference_btn`, and `LumoStreamWorker.inference_ready`.
- Produces: a screenshot of the actual monitoring page after an inference overlay is rendered.
- Produces: JSON evidence containing status text, model filename, object counts, camera settings, and stream statistics.
- Replaces during this process only: `app.CommManager` with a no-thread `DemoCommManager` whose `process_lumo_inference_payload()` records payloads but performs no external I/O.

- [ ] **Step 1: Create the bounded demonstration harness**

Create a script that performs these concrete actions:

```python
class DemoCommManager:
    def __init__(self, _app):
        self.inference_payloads = []

    def start(self):
        return None

    def process_lumo_inference_payload(self, payload):
        self.inference_payloads.append(dict(payload))

    def quit(self):
        return None

    def join(self, timeout=None):
        return None

    def is_alive(self):
        return False
```

Before constructing `App`, assign `app_module.CommManager = DemoCommManager`. After construction, update only the in-memory hyperspectral configuration:

```python
hyperspectral["connection_mode"] = "breeze"
hyperspectral["camera"].update({
    "band_count": 224,
    "spatial_width": 640,
    "integration_time_us": 5000,
    "line_rate_hz": 100.0,
})
hyperspectral["lumo"].update({
    "sdk_root": r"C:\Program Files (x86)\Specim\SDKs\SpecSensor\2020_519",
    "sdk_version": "2020-519",
    "interface_name": "이더넷",
    "mac_address": "70-F8-E7-B0-11-1B",
    "ip_address": "169.254.97.250",
    "device_index": 2,
    "provider_mode": "native",
})
hyperspectral["inference"].update({
    "enabled": True,
    "model_source": "model_file",
    "model_path": str(SELECTED_MODEL),
    "model_input_kind": "raw",
    "reference_required": False,
})
```

Navigate to the monitoring page, show the maximized real main window, and click `page.lumo_inference_btn.click()`. Immediately connect the created worker's `inference_ready` and `scan_finished` signals to the harness.

On the first inference payload:

1. retain the payload;
2. wait 750ms for the queued overlay paint;
3. call `runtime.ui.grab().save(str(SCREENSHOT_PATH))`;
4. record `page.lumo_status_label.text()` and `page.hyper_camera.inference_status_label.text()`;
5. call `page.on_lumo_stop_scan()`;
6. close the main window and quit the Qt event loop after the worker finishes.

Add a 45-second failure timer that records a timeout, stops the worker, closes the app, and exits non-zero. In a `finally` block call `runtime.quit()` so the camera source and timers are closed. Serialize the recorded evidence to the JSON output path and return non-zero unless a payload and screenshot both exist.

- [ ] **Step 2: Syntax-check the harness without opening hardware**

Run:

```powershell
& 'C:\Users\withwe\srccode\RTC2PLC\AIO_system\env\Scripts\python.exe' -m py_compile test\manual_fx17e_extra_trees_demo.py
```

Expected: exit code 0 and no output.

- [ ] **Step 3: Commit the repeatable harness**

```powershell
git add -- test/manual_fx17e_extra_trees_demo.py
git commit -m "test: add FX17e inference screen demo"
```

---

### Task 4: Full Regression and Actual Screen Demonstration

**Files:**
- Verify: all files changed by Tasks 1-3.
- Read: `log/fx17e-extra-trees-live.json`.
- View: `log/fx17e-extra-trees-live.png`.

**Interfaces:**
- Consumes: the committed loader, defaults, dependency, and demo harness.
- Produces: fresh test output and visible proof of the real application inference path.

- [ ] **Step 1: Run all targeted automated tests**

Run:

```powershell
$env:PYTHONPATH = "$PWD\src\module\spectral_runtime_full_kit"
& 'C:\Users\withwe\srccode\RTC2PLC\AIO_system\env\Scripts\python.exe' -m unittest discover -s test -p 'test_*.py' -v
```

Expected: all discovered unit tests pass. Hardware-only files that are not unittest modules do not execute device operations during discovery.

- [ ] **Step 2: Verify working-tree scope**

Run:

```powershell
git status --short
git diff --check HEAD~3..HEAD
```

Expected: clean status and no whitespace errors.

- [ ] **Step 3: Run the real visible application demonstration**

Run:

```powershell
& 'C:\Users\withwe\srccode\RTC2PLC\AIO_system\env\Scripts\python.exe' test\manual_fx17e_extra_trees_demo.py
```

Expected: the actual AIO main window becomes visible, the real `추론 스트리밍` button starts the FX17e, an Extra Trees overlay appears after at least 32 lines, the screenshot and JSON evidence are created, and the process exits 0.

- [ ] **Step 4: Inspect evidence and the screenshot**

Run:

```powershell
Get-Content -LiteralPath 'log\fx17e-extra-trees-live.json' -Encoding utf8 -Raw
Get-Process python,pythonw -ErrorAction SilentlyContinue | Select-Object Id,ProcessName,Path
```

Accept the demonstration only if the JSON reports:

- selected model filename `20260625T084252Z-extra-trees-raw-model.pkl`;
- exposure `5000`;
- at least one inference payload;
- a non-empty class list containing `HDPE`, `PP`, `PS`, and `background`;
- screenshot saved successfully;
- no PLC output call outside `DemoCommManager`;
- no dropped-frame or timeout error in the bounded scan result;
- no remaining Python process whose path/cmdline identifies this worktree application.

Open `log/fx17e-extra-trees-live.png` with the local image viewer and confirm the monitoring page contains the hyperspectral inference overlay and status labels.

- [ ] **Step 5: Report the exact result and image**

Return the screenshot using its absolute path:

`C:\Users\withwe\srccode\RTC2PLC\.worktrees\fx17e-specsensor-2020\AIO_system\log\fx17e-extra-trees-live.png`

State the exact camera settings, model filename, payload count, classes, frame/drop statistics, and any remaining limitation. Do not claim success if any acceptance item above is missing.
