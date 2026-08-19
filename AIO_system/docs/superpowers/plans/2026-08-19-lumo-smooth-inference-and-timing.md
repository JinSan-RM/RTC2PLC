# Lumo Smooth Live Inference and Timing Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the dedicated `추론 스트리밍` path keep the FX17e preview current at up to 30 display updates/s, place each spectral bounding box on its true native camera lines, and compute any Lumo PLC actuation from the object's monotonic capture timestamp rather than inference completion time.

**Architecture:** Keep camera ownership and preview batching in `LumoStreamWorker`, but submit immutable 32-line windows to a dedicated bounded FIFO `LumoInferenceWorker`. Put frame/bbox/timing contracts in a Qt-free module shared by the UI and `CommManager`; let the UI consume object metadata independently from PLC filtering. Prepare reflectance constants once, emit metadata-only inference results, and guard PLC scheduling with validated Lumo timing configuration plus a per-stream session identifier.

**Tech Stack:** Python 3, PySide6 `QThread`/signals, NumPy, scikit-learn Extra Trees, OpenCV connected components/objectization, `unittest`, Specim Lumo native stream SDK.

**Spec:** `docs/superpowers/specs/2026-08-19-lumo-smooth-inference-and-timing-design.md`

## Global Constraints

- Preserve the user's unrelated `src/function/XGT_run.py` changes; do not edit, revert, stage, or commit that file.
- Preserve existing uncommitted model-input work in `models/classical.py`, `models/preprocess.py`, `camera_tab.py`, `monitoring_page.py`, and their tests. Make new edits on top of it and inspect diffs before each commit.
- Scope production behavior changes to the dedicated `추론 스트리밍` button. Leave `전체 시작` and the legacy Breeze event/delay path unchanged.
- Automated tests must never instantiate the physical `XGTTester` or write to the PLC. Hardware validation must replace `CommManager` with a recording/no-op boundary.
- `calibrated_transport_time_s` must never receive a guessed default. Existing configurations migrate with `plc_timing_enabled=false`.
- Use native `frame.index` and `frame.timestamp_monotonic_s`; do not reconstruct either value from a worker-local line counter.
- Use one monotonic clock domain (`time.monotonic`) for capture timestamp age, queue age, scheduling, and test fakes. Use wall-clock time only for human-readable logs.
- Run only one application/harness process while the FX17e camera is open.
- Use `.\env\Scripts\python.exe` for every test and benchmark command; this environment does not depend on `pytest`.

---

## Task 1: Add immutable window, bbox mapping, display placement, and timing contracts

**Files:**

- Create: `src/module/lumo_live_pipeline.py`
- Create: `test/test_lumo_live_pipeline.py`

- [ ] **Step 1: Write failing tests for immutable window construction**

  Add `LumoInferenceWindowTests` covering:

  - `from_lines()` copies a list of 32 `(224, 640)` `uint16` arrays into one C-contiguous `(32, 224, 640)` cube;
  - mutation of an original line after construction does not change the window;
  - `window.cube.flags.writeable` is false;
  - frame numbers and timestamps preserve their exact submitted order;
  - mismatched lengths, non-3D cubes, duplicate/decreasing frame numbers, non-finite timestamps, and non-increasing timestamps raise `ValueError`.

  Define the expected public contract in the test:

  ```python
  @dataclass(frozen=True, slots=True)
  class LumoInferenceWindow:
      session_id: str
      window_index: int
      cube: np.ndarray
      frame_numbers: tuple[int, ...]
      timestamps_monotonic_s: tuple[float, ...]
      rgb_bands: tuple[int, int, int]
  ```

  `from_lines(...)` is the only constructor used by capture code; direct construction remains
  available to deterministic tests after the same invariants are satisfied.

- [ ] **Step 2: Run the new test and verify the expected import failure**

  Run:

  ```powershell
  .\env\Scripts\python.exe test/test_lumo_live_pipeline.py -v
  ```

  Expected: FAIL because `src.module.lumo_live_pipeline` does not exist.

- [ ] **Step 3: Implement `LumoInferenceWindow` with strict validation and ownership**

  In `src/module/lumo_live_pipeline.py`, normalize lines with `np.stack`, make a C-contiguous owned copy, call `cube.setflags(write=False)`, and store frame/timestamp arrays as tuples. Reject an empty `session_id`, negative `window_index`, invalid `rgb_bands`, and any non-strictly-increasing native frame/timestamp sequence.

- [ ] **Step 4: Write failing bbox and rolling-view coordinate tests**

  Test this exact example:

  ```python
  location = map_bbox_to_frame_location(window, [10, 5, 20, 7])
  self.assertEqual(location.x0, 10)
  self.assertEqual(location.x1_exclusive, 30)
  self.assertEqual(location.start_frame, 105)
  self.assertEqual(location.end_frame, 111)
  self.assertEqual(location.center_frame, 108)
  self.assertEqual(location.center_timestamp_monotonic_s, timestamps[8])
  ```

  Also cover clipping at all four class-map edges, a zero/negative clipped area rejection, and a window with frame numbers `(100, 101, 104, ...)` to prove mapping uses the stored array. Test `rolling_scene_y(current_frame=131, start_frame=105, max_lines=480) == 453` and stale detection when the object's `end_frame` is more than 480 native lines behind.

- [ ] **Step 5: Implement object-location and display helpers**

  Add:

  ```python
  @dataclass(frozen=True, slots=True)
  class LumoObjectLocation:
      x0: int
      x1_exclusive: int
      start_frame: int
      end_frame: int
      center_frame: int
      center_timestamp_monotonic_s: float

  def map_bbox_to_frame_location(
      window: LumoInferenceWindow,
      bbox_xywh: Sequence[int],
  ) -> LumoObjectLocation:
      """Clip one xywh bbox and map its y rows through the window metadata."""

  def rolling_scene_y(*, current_frame: int, start_frame: int, max_lines: int) -> int:
      return max_lines - 1 - (current_frame - start_frame)
  ```

  Use half-open horizontal coordinates and inclusive native start/end frame coordinates.

- [ ] **Step 6: Write failing timing-decision tests with a fake monotonic time**

  Define tests for:

  - capture `10.0`, now `10.4`, transport `1.0`, lead `0.0` -> `result_age_s=0.4`, `remaining_delay_s=0.6`, eligible;
  - lead `0.1` -> remaining `0.5`;
  - missing/NaN capture time, clock reversal, age above `max_result_age_s`, zero/negative remaining delay, disabled timing, unhealthy session, and mismatched session -> ineligible with a stable reason code;
  - invalid configuration: missing/non-positive transport, negative lead/age, age not less than transport -> invalid and never armed.

- [ ] **Step 7: Implement pure timing validation and decision functions**

  Add immutable `LumoTimingConfig`, `LumoTimingDecision`, and:

  ```python
  def parse_lumo_timing_config(
      inference_config: Mapping[str, object],
  ) -> LumoTimingConfig:
      """Parse values and retain an explicit validation reason when unsafe."""

  def compute_lumo_timing_decision(
      *, capture_timestamp_monotonic_s: float,
      now_monotonic_s: float,
      result_session_id: str,
      active_session_id: str | None,
      session_healthy: bool,
      config: LumoTimingConfig,
  ) -> LumoTimingDecision:
      """Return an eligible delay or one stable fail-safe reason code."""
  ```

  Return reason codes such as `timing_disabled`, `invalid_timing_config`, `session_unhealthy`, `session_mismatch`, `invalid_timestamp`, `clock_reversal`, `result_too_old`, and `target_already_passed`. Do not clamp an invalid remaining delay to zero and schedule it.

- [ ] **Step 8: Run the contract tests**

  Run:

  ```powershell
  .\env\Scripts\python.exe test/test_lumo_live_pipeline.py -v
  ```

  Expected: all tests PASS.

- [ ] **Step 9: Commit the pure contracts**

  ```powershell
  git add src/module/lumo_live_pipeline.py test/test_lumo_live_pipeline.py
  git commit -m "feat: add lumo live pipeline contracts"
  ```

---

## Task 2: Prepare reflectance calibration once and build metadata-only inference results

**Files:**

- Modify: `src/module/spectral_runtime_full_kit/runtime/calibration.py`
- Create: `src/ui/lumo_inference_worker.py`
- Modify: `test/test_lumo_inference_single_pass.py`

- [ ] **Step 1: Write failing numerical-equivalence tests for prepared calibration**

  In `test/test_lumo_inference_single_pass.py`, compare the current `apply_runtime_calibration()` result with a new prepared path on deterministic random `uint16` cubes for `raw`, `reflectance`, and `absorbance` contexts. Use the real `(32, 224, 640)` shape for one test and small arrays for edge cases including invalid/negative denominators.

  Require:

  ```python
  np.testing.assert_allclose(prepared_result, shared_result.cube, rtol=1e-6, atol=1e-6)
  self.assertEqual(prepared_result.dtype, np.float32)  # calibrated paths
  self.assertTrue(prepared_result.flags.c_contiguous)
  ```

- [ ] **Step 2: Run the focused test and verify failure**

  Run:

  ```powershell
  .\env\Scripts\python.exe test/test_lumo_inference_single_pass.py -v
  ```

  Expected: FAIL because `prepare_runtime_calibration` is not implemented.

- [ ] **Step 3: Implement the prepared calibration path**

  In `runtime/calibration.py`, add `PreparedRuntimeCalibration` and `prepare_runtime_calibration(context)`. Cache normalized dark, `safe_denominator = where(valid_mask, white-dark, 1.0)`, the validity mask, and scalar clip/absorbance parameters once. `apply(cube)` performs NumPy subtract/divide/fill/clip operations without rebuilding denominator statistics and percentile summaries on every live window.

  Keep `apply_runtime_calibration()` unchanged for offline diagnostics. The prepared path is an explicit live optimization and must preserve its numerical cube result within the test tolerance.

- [ ] **Step 4: Write failing processor tests using a fake model/runtime**

  Specify `LumoInferenceProcessor` in `src/ui/lumo_inference_worker.py` with:

  ```python
  class LumoInferenceProcessor:
      def __init__(self, *, model, params, calibration_context, monotonic=time.monotonic):
          """Prepare calibration and retain the immutable model runtime."""

      def process(self, window: LumoInferenceWindow) -> dict[str, object]:
          """Infer one window and return compact frame-aligned metadata."""
  ```

  Test that it:

  - processes one immutable cube once;
  - emits no `data_body` or colored overlay image;
  - emits top-level `session_id`, `window_index`, `frame_start`, `frame_end`, `captured_at_monotonic_s`, `completed_at_monotonic_s`, `inference_latency_s`, and object summaries;
  - enriches every object with `x0`, `x1_exclusive`, `start_frame`, `end_frame`, `center_frame`, and `center_timestamp_monotonic_s` from Task 1;
  - preserves model preprocessing as authoritative by calling the existing `infer_pixel_map_from_probabilities()` path;
  - emits the same object class/bbox as the existing single-pass fixture.

- [ ] **Step 5: Implement `LumoInferenceProcessor`**

  Move the non-Qt processing body currently in `LumoStreamWorker._build_live_inference_payload()` into the processor. Prepare calibration in `__init__`, time each window with the injected monotonic clock, call existing pixel inference and objectization, and build compact metadata only. Delete live calls to `build_pseudo_rgb_preview`, `build_pixel_overlay`, `_draw_live_inference_boxes`, and `summarize_pixel_map` unless a specific compact summary field is used by the status UI.

- [ ] **Step 6: Run calibration and processor tests**

  Run:

  ```powershell
  .\env\Scripts\python.exe test/test_lumo_inference_single_pass.py -v
  ```

  Expected: all focused tests PASS.

- [ ] **Step 7: Commit prepared calibration and processor**

  ```powershell
  git add src/module/spectral_runtime_full_kit/runtime/calibration.py src/ui/lumo_inference_worker.py test/test_lumo_inference_single_pass.py
  git commit -m "perf: prepare lumo reflectance inference"
  ```

---

## Task 3: Add the bounded FIFO inference thread and prove capture independence

**Files:**

- Modify: `src/ui/lumo_inference_worker.py`
- Modify: `src/ui/page/monitoring_page.py`
- Create: `test/test_lumo_inference_worker.py`
- Modify: `test/test_lumo_inference_single_pass.py`

- [ ] **Step 1: Write failing FIFO, status, and shutdown tests**

  Use a blocking fake processor and Qt event processing to test this public worker contract:

  ```python
  class LumoInferenceWorker(QThread):
      result_ready = Signal(object)
      health_ready = Signal(object)
      overrun_ready = Signal(object)
      error_ready = Signal(str)

      def submit(self, window: LumoInferenceWindow) -> bool:
          """Queue one window or emit one terminal overrun for the session."""
      def stop_accepting(self) -> None:
          """Reject all later submissions."""
      def stop(self, *, drain: bool = False) -> None:
          """Stop immediately or finish accepted work without capable late results."""
      def queue_depth(self) -> int:
          """Return the number of windows waiting behind the active one."""
  ```

  Verify FIFO result order, queue depth, rolling p95 over the last 50 latencies, stop without post-stop results, and `finished` after a bounded join.

- [ ] **Step 2: Write a failing overrun safety test**

  With queue capacity one and the fake processor blocked, fill the active item plus queued item, submit one more window, and assert:

  - `submit()` returns false;
  - one `overrun_ready` payload contains session id, capacity, queue depth, oldest age, receive rate, and inference rate;
  - the worker rejects all later windows for that session;
  - no later result is marked PLC-capable.

- [ ] **Step 3: Implement `LumoInferenceWorker`**

  Use `queue.Queue(maxsize=queue_max_windows)`, a `threading.Event` for stop/acceptance, `put_nowait`, and a single FIFO consumer loop. Do not use a “latest only” replacement queue. Include health snapshots with `inference_windows_per_s`, `queue_depth`, `latest_latency_s`, and `p95_latency_s`.

- [ ] **Step 4: Write a failing capture-independence test around `LumoStreamWorker`**

  Refactor dependencies just enough to inject a fake frame source/stream and fake inference submitter. Feed 96 lines at controlled timestamps while the fake inference processor is blocked. Assert all 96 lines reach preview batches at the configured cadence and three ordered 32-line windows are submitted without the capture loop waiting for processing.

- [ ] **Step 5: Refactor `LumoStreamWorker` to assemble and submit immutable windows**

  Replace `LiveInferenceRuntime.line_buffer/timestamp_buffer` and synchronous `_process_live_inference_frame()` with:

  - copied spectral line ownership (`np.array(frame.data, copy=True, order="C")`);
  - deques for line arrays, native frame numbers, and native monotonic timestamps;
  - `LumoInferenceWindow.from_lines()` at the configured `window_size` and `stride`;
  - non-blocking `inference_worker.submit(window)`;
  - 30 Hz default preview batch emission using `preview_max_fps`;
  - actual native frame numbers in every preview line.

  Create and start the inference worker before opening the camera. Relay its result, health, overrun, and error signals through the existing Lumo stream boundary. Keep the camera/source exclusively owned by `LumoStreamWorker`.

- [ ] **Step 6: Implement ordered stop lifecycle**

  On stop/error: mark the session inactive, stop accepting inference windows, stop/join the inference worker, then stop the native stream and disconnect the camera. Ensure late worker signals include the old session id so the monitoring page can discard them.

- [ ] **Step 7: Run worker and existing live tests**

  Run:

  ```powershell
  .\env\Scripts\python.exe test/test_lumo_inference_worker.py -v
  .\env\Scripts\python.exe test/test_lumo_inference_single_pass.py -v
  ```

  Expected: all tests PASS, and the capture-independence test completes while inference remains blocked.

- [ ] **Step 8: Commit the asynchronous worker integration**

  ```powershell
  git add src/ui/lumo_inference_worker.py src/ui/page/monitoring_page.py test/test_lumo_inference_worker.py test/test_lumo_inference_single_pass.py
  git commit -m "feat: decouple lumo preview from inference"
  ```

---

## Task 4: Add safe Lumo timing configuration and settings validation

**Files:**

- Modify: `src/utils/config_util.py`
- Modify: `src/ui/page/settings/camera_tab.py`
- Modify: `test/test_camera_model_input_detection.py`

- [ ] **Step 1: Write failing default-migration tests**

  Assert `build_default_camera_connection_config()["hyperspectral"]["inference"]` contains:

  ```python
  {
      "preview_max_fps": 30.0,
      "inference_queue_max_windows": 4,
      "calibrated_transport_time_s": None,
      "valve_lead_time_s": 0.0,
      "max_result_age_s": None,
      "plc_timing_enabled": False,
  }
  ```

  Build `CameraTab` with an old saved config missing these keys and assert it initializes without enabling PLC timing or inventing a transport time.

- [ ] **Step 2: Write failing apply-validation tests**

  Cover valid persistence and these rejected combinations:

  - timing enabled with blank transport or max age;
  - transport `<= 0`;
  - lead `< 0`;
  - max age `<= 0` or `>= transport`;
  - preview FPS outside `1..60`;
  - queue capacity outside `1..32`.

  The invalid path must show a warning and leave the previously saved config unchanged.

- [ ] **Step 3: Add defaults and settings controls**

  In `config_util.py`, add the safe keys above only to the Lumo inference configuration. In `camera_tab.py`, add fields below the existing bbox controls:

  - `Preview Max FPS`;
  - `Inference Queue Windows`;
  - `Transport Time` in seconds;
  - `Valve Lead` in seconds;
  - `Max Result Age` in seconds;
  - `PLC Timestamp Timing` toggle.

  Parse all values into local variables, validate the entire combination with `parse_lumo_timing_config()`, and only then mutate `inference_config` and save. A disabled toggle permits blank transport/max-age values and stores them as `None`.

- [ ] **Step 4: Run settings tests**

  Run:

  ```powershell
  .\env\Scripts\python.exe test/test_camera_model_input_detection.py -v
  .\env\Scripts\python.exe test/test_lumo_live_pipeline.py -v
  ```

  Expected: all tests PASS.

- [ ] **Step 5: Commit safe configuration migration**

  ```powershell
  git add src/utils/config_util.py src/ui/page/settings/camera_tab.py test/test_camera_model_input_detection.py
  git commit -m "feat: configure safe lumo transport timing"
  ```

---

## Task 5: Integrate live boxes and observability without coupling display to PLC

**Files:**

- Modify: `src/ui/page/monitoring_page.py`
- Modify: `src/function/comm_manager.py`
- Modify: `test/test_lumo_inference_single_pass.py`
- Modify: `test/test_lumo_inference_worker.py`

- [ ] **Step 1: Write failing UI mapping tests**

  Feed an inference payload containing one object with `x0=10`, `x1_exclusive=30`, `start_frame=105`, and `end_frame=111` while the rolling view's current native frame is 131. Assert the created `QGraphicsRectItem` is `(10, 453, 20, 7)`. Cover clipping at scene top/bottom and stale results that have already left the 480-line ring.

- [ ] **Step 2: Write a failing PLC/UI separation test**

  Use a fake `CommManager` that rejects or ignores PLC forwarding. Call `MonitoringPage.on_lumo_inference_frame()` and assert the box/counter still updates exactly once. Assert `CommManager.process_lumo_inference_payload()` is still called once. Remove the `app.on_obj_detected()` callback from the real Lumo payload method in `comm_manager.py` and retain it only for the legacy Breeze path, preventing duplicate boxes/counters before Task 6 changes its timing logic.

- [ ] **Step 3: Consume enriched object metadata directly in the monitoring page**

  In `on_lumo_inference_frame()`:

  1. reject results whose `session_id` differs from the active Lumo stream;
  2. append one UI overlay entry per valid inference object using its enriched global coordinates;
  3. update material counters once;
  4. forward the unchanged payload to `CommManager` only after display handling.

  Remove reliance on top-level window `frame_start/frame_end` for object height. Keep the raw/current preview visible in inference mode.

- [ ] **Step 4: Correct and centralize rolling-view y placement**

  Replace the current formula with `rolling_scene_y()` from Task 1. Use `x1_exclusive - x0` for width and `end_frame - start_frame + 1` for height. Clip the rectangle to the current scene and log stale-result skips with object frames and current frame.

- [ ] **Step 5: Add inference health signals and status text**

  Display one compact line while inference streaming:

  ```text
  RX 83.0 l/s | UI 29.8 fps | INF 2.8 w/s | Q 0/4 | LAT 0.25s p95 0.29s | AGE 0.27s | PLC disarmed
  ```

  Update at a bounded cadence rather than per received line. Distinguish `armed`, `disarmed`, and `overrun`; preserve the most recent actionable error text.

- [ ] **Step 6: Handle overrun and error state in the page**

  On worker overrun/error, keep the preview running, mark the active session unhealthy, stop forwarding every later result from that session to `CommManager`, and display/log the supplied queue metrics. Require a stop/start to create a new session id; do not re-arm the same session automatically. Task 6 will additionally invalidate any timer that was scheduled before the overrun.

- [ ] **Step 7: Run focused UI/worker tests**

  Run:

  ```powershell
  .\env\Scripts\python.exe test/test_lumo_inference_single_pass.py -v
  .\env\Scripts\python.exe test/test_lumo_inference_worker.py -v
  ```

  Expected: all tests PASS; object display succeeds even with PLC forwarding disabled.

- [ ] **Step 8: Commit box placement and live status**

  ```powershell
  git add src/ui/page/monitoring_page.py src/function/comm_manager.py test/test_lumo_inference_single_pass.py test/test_lumo_inference_worker.py
  git commit -m "fix: align lumo boxes with live camera frames"
  ```

---

## Task 6: Replace Lumo bbox-y PLC delay with capture-time scheduling and session guards

**Files:**

- Modify: `src/function/comm_manager.py`
- Modify: `src/ui/page/monitoring_page.py`
- Create: `test/test_lumo_plc_timing.py`

- [ ] **Step 1: Build a recording PLC boundary without constructing `CommManager.__init__`**

  In tests, construct the manager with `CommManager.__new__`, inject a fake app/config, locks, tracking state, a fake monotonic clock, and a recording scheduler/writer. This avoids creating the physical `XGTTester`.

- [ ] **Step 2: Write failing eligible-scheduling tests**

  Feed a payload object with a center capture timestamp of `10.0`, fake now `10.4`, transport `1.0`, and lead `0.0`. Assert the recorder schedules once at `0.6s`, retains class/size/address fields, and records capture/result/target timestamps in tracking/log metadata. Assert the legacy `calc_delay()` mock is never called for Lumo.

- [ ] **Step 3: Write failing safety and stale-timer tests**

  Cover:

  - timing disabled/missing configuration;
  - overrun/unhealthy session;
  - session mismatch;
  - invalid timestamp/clock reversal;
  - result older than max age;
  - target time already passed;
  - monitoring stopped after scheduling but before timer execution;
  - session replaced after scheduling but before timer execution;
  - duplicate Lumo event;
  - no actual recording PLC writes for every rejected case.

- [ ] **Step 4: Add explicit Lumo session state to `CommManager`**

  Add lock-protected methods:

  ```python
  def start_lumo_inference_session(self, session_id: str, *, healthy: bool) -> None:
      """Replace any prior session and evaluate whether timing can arm."""
  def set_lumo_inference_session_health(self, session_id: str, *, healthy: bool, reason: str) -> None:
      """Update only the matching active session; unhealthy is terminal."""
  def stop_lumo_inference_session(self, session_id: str) -> None:
      """Invalidate the matching session and every pending callback."""
  def lumo_plc_forwarding_state(self, session_id: str) -> str:
      """Return armed, disarmed, or overrun for status display."""
  ```

  Store the active id, health, reason, and parsed timing configuration. Starting a new stream invalidates old timers.

- [ ] **Step 5: Wire monitoring lifecycle to the session APIs**

  In `MonitoringPage`, call `start_lumo_inference_session()` only after the inference worker reports ready and timestamp/config validation succeeds. Call `set_lumo_inference_session_health(..., healthy=False, reason=...)` on overrun or inference/stream error. Call `stop_lumo_inference_session()` before stopping/joining workers. The status line must read the resulting `armed`, `disarmed`, or `overrun` state from `CommManager`.

- [ ] **Step 6: Change `process_lumo_inference_payload()` to use object metadata**

  Read `center_frame`, `center_timestamp_monotonic_s`, `start_frame`, and `end_frame` from each enriched object. Keep x-based size classification and duplicate suppression. Remove `calc_delay(y_position)` from only this Lumo path and call `compute_lumo_timing_decision()` with an injected/default `time.monotonic` clock.

  Do not call `app.on_obj_detected()` here; Task 5 owns display and counts. Keep legacy Breeze uses of `calc_delay()` untouched.

- [ ] **Step 7: Guard timer execution before PLC writes**

  Extend `ObjectInfo` or introduce a Lumo-specific scheduled-event dataclass containing `session_id`, object frame range, capture timestamp, and target monotonic timestamp. The timer callback must acquire the Lumo session lock and re-check:

  - matching active session;
  - healthy/armed state;
  - `app.monitoring_enabled`;
  - object still scheduled;

  before calling `_send_plc_pulse()`. Log a structured skip reason otherwise.

- [ ] **Step 8: Preserve the small-object matching path safely**

  For small objects, calculate `expected_cross_time` in the monotonic domain from the capture-based target timestamp. Do not mix `time.time()` with monotonic target values. Ensure existing matching tolerances operate on values from the same clock.

- [ ] **Step 9: Add a legacy Breeze regression assertion**

  Test the existing Breeze scheduling method with a mocked `calc_delay()` and assert it still uses the old y-based result. This is the compatibility gate for the initial rollout.

- [ ] **Step 10: Run PLC timing tests**

  Run:

  ```powershell
  .\env\Scripts\python.exe test/test_lumo_plc_timing.py -v
  ```

  Expected: all tests PASS and the recording writer has no unapproved writes.

- [ ] **Step 11: Commit timestamp-based PLC scheduling**

  ```powershell
  git add src/function/comm_manager.py src/ui/page/monitoring_page.py test/test_lumo_plc_timing.py
  git commit -m "fix: schedule lumo plc from capture time"
  ```

---

## Task 7: Add repeatable performance and camera-only safety validation

**Files:**

- Create: `test/benchmark_lumo_live_inference.py`
- Modify: `test/manual_fx17e_extra_trees_demo.py`
- Modify: `docs/superpowers/specs/2026-08-19-lumo-smooth-inference-and-timing-design.md`

- [ ] **Step 1: Create the offline real-artifact benchmark**

  Implement a non-`test_` script that loads:

  - `src/AI/model/20260625T084252Z-extra-trees-reflectance-model.pkl`;
  - the configured dark/white `mean.npy` references;
  - deterministic `(32, 224, 640)` representative input windows.

  Warm up twice, measure at least 20 windows, and output JSON containing calibration, prediction, objectization, total median/p95, observed window period, and queue-throughput projection. Exit nonzero when median is not below the observed period or p95 exceeds 80% of it.

- [ ] **Step 2: Run the benchmark and inspect the performance gate**

  Run:

  ```powershell
  .\env\Scripts\python.exe test/benchmark_lumo_live_inference.py --rx-lines-per-second 83 --windows 20
  ```

  Expected: exit 0, median below approximately `0.386s`, and p95 at or below approximately `0.309s`. If it fails, do not weaken the threshold; profile the prepared calibration/prediction path and optimize before hardware validation.

- [ ] **Step 3: Update the existing manual camera harness to the approved reflectance pipeline**

  Keep `DemoCommManager` as a recorder that never opens PLC communication. Change the selected artifact/reference settings to the real reflectance model and collect:

  - received line count/rate;
  - UI update rate;
  - submitted/completed window indices;
  - queue maximum depth and overrun count;
  - median/p95 latency and result age;
  - sample enriched bbox/frame metadata;
  - screenshot and JSON evidence paths;
  - explicit `plc_boundary: recording only` evidence.

  Set a bounded run target of at least 640 received lines and stop cleanly. Do not persist temporary timing enablement to `src/utils/config.json`; restore in-memory configuration on exit.

- [ ] **Step 4: Verify only one app/harness process owns the camera**

  Before opening hardware, list matching Python/app command lines and stop if more than one candidate is active. Do not kill another process automatically; report the conflict and resolve it explicitly.

- [ ] **Step 5: Run camera-only validation with PLC recording**

  Run:

  ```powershell
  .\env\Scripts\python.exe test/manual_fx17e_extra_trees_demo.py
  ```

  Expected evidence:

  - no native dropped frames or inference overrun;
  - preview UI near the configured 30 fps rather than one update per 32-line window;
  - ordered submitted/completed window indices;
  - queue depth normally zero or one after warm-up;
  - correctly enriched bbox native frames;
  - no PLC network write.

- [ ] **Step 6: Record measured evidence in the design document**

  Add a dated implementation-validation section with the exact benchmark command/result and the camera-only evidence JSON/screenshot paths. Leave `plc_timing_enabled=false` and state that physical PLC timing still requires explicit field authorization and calibration.

- [ ] **Step 7: Commit benchmark and safe camera validation harness**

  ```powershell
  git add test/benchmark_lumo_live_inference.py test/manual_fx17e_extra_trees_demo.py docs/superpowers/specs/2026-08-19-lumo-smooth-inference-and-timing-design.md
  git commit -m "test: validate smooth lumo inference pipeline"
  ```

---

## Task 8: Run full regression and perform final safety review

**Files:**

- Review only: all files changed by Tasks 1-7

- [ ] **Step 1: Run the complete unit-test suite**

  Run:

  ```powershell
  .\env\Scripts\python.exe -m unittest discover -s test -p "test_*.py" -v
  ```

  Expected: all tests PASS. Investigate failures individually; do not dismiss unrelated failures without proving they pre-existed.

- [ ] **Step 2: Re-run the real-artifact benchmark after the full integration**

  Run:

  ```powershell
  .\env\Scripts\python.exe test/benchmark_lumo_live_inference.py --rx-lines-per-second 83 --windows 20
  ```

  Expected: performance acceptance still passes after integration.

- [ ] **Step 3: Inspect scope and safety invariants**

  Run:

  ```powershell
  git status --short
  git diff --check
  git diff -- src/function/comm_manager.py src/ui/page/monitoring_page.py src/ui/lumo_inference_worker.py src/module/lumo_live_pipeline.py src/utils/config_util.py src/ui/page/settings/camera_tab.py
  ```

  Confirm:

  - `src/function/XGT_run.py` remains untouched by this plan's commits;
  - `전체 시작` still calls `_start_lumo_scan_worker()` without inference;
  - legacy Breeze still uses `calc_delay()`;
  - Lumo never uses bbox-local y for transport timing;
  - timing defaults remain disabled/blank;
  - overrun and stopped/superseded sessions cannot fire PLC;
  - UI boxes use object-native frames and are independent of PLC mapping.

- [ ] **Step 4: Request code review before any physical PLC test**

  Use `superpowers:requesting-code-review` against the approved design and this implementation plan. Resolve all correctness or safety findings and repeat Steps 1-3.

- [ ] **Step 5: Report the completed software/camera validation boundary**

  Hand off:

  - automated test count and result;
  - benchmark median/p95 and acceptance threshold;
  - camera receive/UI/inference/queue evidence;
  - screenshot/JSON paths;
  - confirmation that PLC remained a recorder;
  - the exact field values still required before `plc_timing_enabled` may be enabled.

  Do not perform a physical PLC pulse in this plan. That requires a separate explicit user authorization after reviewing the dry-run evidence.
