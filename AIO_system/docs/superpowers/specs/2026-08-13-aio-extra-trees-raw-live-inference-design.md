# AIO Extra Trees RAW Live Inference Design

**Date:** 2026-08-13  
**Status:** Approved for implementation  
**Scope:** Run the newest Extra Trees RAW model from the AIO application's existing `추론 스트리밍` control and verify the visible FX17e inference display.

## 1. Objective

The AIO application must load and run this existing local model:

`src/AI/model/20260625T084252Z-extra-trees-raw-model.pkl`

The model must receive raw 224-band FX17e spectra. Its serialized preprocessing metadata is the source of truth for feature preparation. The existing dedicated `추론 스트리밍` button remains the trigger; `전체 시작` must not begin spectral inference automatically as part of this change.

The live camera settings remain configuration-driven, with the approved FX17e exposure default and saved value of `5000us`.

## 2. Confirmed Current Failure

The selected artifact is a dictionary payload with:

- `version`: `classical-pipeline.v1`
- `model_name`: `extra_trees`
- `training_input_kind`: `raw`
- `training_input_band_count`: 224
- class names: `HDPE`, `PP`, `PS`, `background`
- estimator: `ExtraTreesClassifier`
- estimator feature count: 128

The current shared model loader only recognizes `plsda-pipeline.v1`. Every other dictionary is passed to `PlsdaClassifier.from_payload`, which expects a `config` key. Loading the Extra Trees payload therefore fails consistently with `KeyError: 'config'` before live inference begins.

The artifact was serialized with scikit-learn 1.8.0, while the current application requirements and environment use 1.5.2. Unpickling produces `InconsistentVersionWarning`; using the mismatched estimator is not an accepted production path.

## 3. Selected Architecture

### 3.1 Shared classical pipeline adapter

Add a small model adapter beside the existing PLS-DA model classes. The adapter owns:

- the serialized sklearn estimator;
- the restored `SpectrumPreprocessor`;
- ordered class names;
- `training_input_kind`;
- input-band and estimator-feature validation.

Its public interface matches the existing runtime contract:

- `predict(X)` accepts two-dimensional raw spectra;
- `predict_proba(X)` accepts the same raw spectra;
- both methods restore and apply the artifact's preprocessing before calling the estimator;
- `class_names` exposes the labels used by pixel inference and the display.

This keeps the monitoring UI, live runner, replay runner, objectization, and overlay code model-agnostic.

### 3.2 Explicit model dispatch

Update the shared `models.infer.load_model()` function to dispatch by payload version:

- `plsda-pipeline.v1` -> existing `PlsdaPipeline` path;
- `plsda-classifier.v1` -> existing `PlsdaClassifier` path;
- `classical-pipeline.v1` -> new classical adapter;
- an unsupported version -> a clear `ValueError` naming the version.

The loader must not treat an arbitrary dictionary as PLS-DA. Existing PLS-DA models remain supported.

### 3.3 Serialized preprocessing is authoritative

For the selected model, the adapter restores the payload's preprocessor instead of recalculating feature selection. The confirmed model pipeline is:

1. accept 224 raw FX17e bands;
2. trim 2 low-edge and 2 high-edge bands;
3. apply Savitzky-Golay processing with window 11 and polynomial order 2;
4. apply first derivative processing;
5. apply SNV normalization;
6. select the exact 128 bands stored in `selected_band_indices`;
7. call the Extra Trees estimator.

The adapter validates that the transformed feature count equals the estimator's expected feature count. It also validates that estimator classes are contiguous integer indices matching the class-name order expected by the pixel inference code.

### 3.4 Dependency alignment

Pin scikit-learn to `1.8.0`, matching the version that serialized the selected estimator. Install the updated project requirements into the application's existing `env` virtual environment before live verification.

The implementation must rerun the existing PLS-DA and FX17e tests after this dependency change so the upgrade does not silently regress the older model path.

## 4. Configuration

The default inference configuration and the active saved configuration must identify the newest raw model:

- `model_source`: `model_file`
- `model_path`: the newest Extra Trees RAW artifact
- `model_input_kind`: `raw`
- `reference_required`: `false`
- `use_bundle_runtime_params`: `false`

The model binary remains local and ignored by Git. Loader errors must identify a missing path or unsupported payload clearly; the binary itself is not committed.

The camera exposure continues to come from application configuration and remains `5000us`. No hard-coded runtime override may replace the saved setting.

## 5. User Interaction and Display

The user flow remains:

1. open the AIO application;
2. enter the monitoring page;
3. confirm the FX17e device is connected;
4. press `추론 스트리밍`;
5. see the raw hyperspectral preview transition to inference display;
6. see the model-ready status containing the selected filename;
7. after at least one 32-frame window, see the class overlay and inference/object status;
8. press `스트리밍 정지` or let the bounded verification capture finish.

`전체 시작` behavior is unchanged by this work.

## 6. Safety Boundary for Live Verification

The production UI currently forwards each inference payload to `process_lumo_inference_payload`, which can drive PLC behavior. The requested verification is for camera, model, inference, and visible UI output—not physical actuation.

During the verification harness only, replace the PLC payload processor with a no-op recorder. This must not modify the production application behavior or saved PLC configuration. The test records that an inference payload reached the UI boundary while preventing an external output command.

## 7. Error Handling

The application must report actionable failures for:

- model file missing;
- unsupported payload version or model name;
- invalid/missing preprocessor metadata;
- input band count other than the model contract;
- transformed feature count not matching the estimator;
- invalid estimator class ordering;
- incompatible or missing sklearn objects.

Errors continue through the existing worker error/status signals so the UI does not silently remain at `추론: 준비 중`.

## 8. Verification Strategy

Implementation follows test-driven development.

### 8.1 Automated regression tests

Add tests that first fail against the current loader and then pass after implementation:

- a `classical-pipeline.v1` payload loads through the shared loader;
- its preprocessor is restored rather than refitted;
- `predict` and `predict_proba` accept 224-band spectra and return aligned outputs;
- invalid band counts and incompatible class indices fail with explicit messages;
- existing PLS-DA payload loading remains valid;
- default inference configuration points to the newest RAW model and exposure stays 5000us.

Run the complete relevant test suite after the sklearn upgrade.

### 8.2 Real model validation

Load the actual local artifact in the application environment with no sklearn version warning. Confirm:

- adapter type and model metadata;
- 224 input bands;
- 128 transformed features;
- four ordered class names;
- valid prediction and probability shapes.

### 8.3 Real FX17e visible application validation

Run the actual AIO application with SpecSensor 2020.519 and the configured FX17e at 5000us. Start the same worker used by the `추론 스트리밍` button, collect enough lines for at least one inference window, and verify:

- camera connection is shown;
- model-ready status names the selected Extra Trees file;
- at least one inference payload is emitted;
- raw and overlay image dimensions match the live window;
- no frame-drop or timeout regression is reported for the bounded run;
- PLC processor is intercepted only by the verification harness;
- the application closes without leaving a camera-owning process.

Capture a screenshot of the visible monitoring page after the overlay is rendered and return that image to the user.

## 9. Rejected Alternatives

### UI-only Extra Trees branch

Loading and preprocessing Extra Trees directly inside `monitoring_page.py` would make live UI inference behave differently from replay and standalone runtime inference. It also couples model serialization details to a large UI module. Rejected in favor of shared loader support.

### Convert or retrain the artifact as PLS-DA

This would no longer use the user's selected Extra Trees model and could change predictions. Rejected.

### Continue on scikit-learn 1.5.2 despite the warning

Cross-version pickle loading is explicitly warning as potentially invalid. A visible result would not establish trustworthy inference. Rejected in favor of matching the artifact's 1.8.0 environment.

