# Lumo Smooth Live Inference and Timing Design

**Date:** 2026-08-19
**Status:** Pending user review
**Scope:** Make the existing `추론 스트리밍` path display FX17e lines smoothly, align spectral-object boxes with their real captured lines, and schedule Lumo PLC output from a calibrated capture-time reference.

## 1. Objective

Pressing `추론 스트리밍` must start one coordinated pipeline with three independent responsibilities:

1. receive every FX17e line and keep the live preview responsive;
2. infer material objects from ordered 32-line reflectance windows;
3. associate each result with the original camera frame numbers and timestamps so display boxes and PLC timing remain deterministic.

The visible preview remains current rather than being intentionally delayed. An inference box may appear after inference completes, but it must be drawn over the object's current historical position in the scrolling 480-line view.

## 2. Confirmed Current Problems

### 2.1 Preview and inference block each other

The capture loop currently emits a preview batch and then performs reflectance calibration, Extra Trees prediction, objectization, and payload construction synchronously in the same `LumoStreamWorker` thread.

Observed evidence:

- camera receive rate: approximately 83 lines/s;
- UI display rate: approximately 2.6 updates/s;
- `83 / 2.6` is approximately 32 lines per display update;
- one 32-line window arrives every 0.386 seconds at 83 lines/s;
- the real reflectance model took approximately 0.414 seconds per 32-line synthetic benchmark window.

The measured processing stages were approximately:

- reflectance calibration: 0.180 seconds;
- Extra Trees pixel inference: 0.229 seconds;
- objectization and the currently unused rendered overlay: 0.005 seconds.

The UI therefore advances in inference-window-sized jumps. Merely allowing preview signals during inference cannot solve the blocking because the same thread remains occupied by model execution.

### 2.2 Object-local vertical coordinates are discarded

The inference payload reports each object as `[x, y, width, height]` within its 32-line window. The Lumo PLC/UI conversion currently keeps `x` and `width` but assigns every displayed object the top-level window `frame_start` and `frame_end`. The object's local `y` and `height` are not used for the displayed global line range.

Consequences:

- every accepted object's visible height becomes the full 32-line window;
- the vertical position begins at the window boundary instead of the classified region;
- the rolling-view conversion has an additional one-line offset;
- top-level window counters and native camera frame numbers can diverge after a dropped line.

### 2.3 PLC delay starts from inference completion

The Lumo PLC path currently passes the bbox-local center `y` into the legacy `calc_delay()` function. That function treats `y` as a position in a 640-pixel travel canvas and schedules a new timer after inference has already completed.

This is not a valid physical reference for a 32-line Lumo window:

- bbox-local `y` is a temporal row within the inference window, not the camera-to-nozzle distance;
- the configured `SCAN_LINE_TO_AIRSOL` value is logged but not used by `calc_delay()`;
- the elapsed reflectance and inference time is not subtracted;
- a fixed timer started after inference inherits all inference and queue jitter.

## 3. Selected Architecture

### 3.1 Capture and preview owner

The camera-facing worker remains the only owner of the Lumo source and native stream. Its hot path performs only bounded work:

1. pop the native frame;
2. copy the spectral line so the SDK cannot reuse its memory;
3. retain the native `frame_number` and monotonic capture timestamp;
4. append the RGB preview line;
5. emit preview batches at a 30 Hz maximum display cadence;
6. assemble immutable 32-line inference windows and submit them to the inference worker.

The preview path never waits for reflectance calibration, model prediction, objectization, PLC processing, or UI painting.

Thirty UI updates per second is the target because it is visually smooth while avoiding unnecessary full 640x480 pixmap reconstruction at 60 Hz. UI rendering may coalesce preview lines, but inference windows may not silently omit camera lines.

### 3.2 Immutable inference window contract

Each submitted window carries:

- monotonically increasing `window_index`;
- the 32 copied raw spectral lines;
- the 32 native camera frame numbers;
- the 32 monotonic capture timestamps;
- the RGB-band metadata required only for diagnostics;
- the configured window size and stride used to construct it.

The window is immutable after submission. Frame numbers and timestamps are data-plane values, not reconstructed later from a worker-local counter.

### 3.3 Dedicated inference worker

A dedicated inference worker loads or receives one immutable model runtime and processes windows in FIFO order. It performs:

1. reflectance calibration from the configured dark and white references;
2. the serialized model's band contract and preprocessing;
3. Extra Trees pixel probabilities;
4. class-map objectization;
5. compact result construction.

The worker emits metadata only. It does not build the unused colored 32-line overlay image or touch Qt display objects.

The reflectance implementation may cache reference-derived constants, including a validated inverse white-minus-dark denominator and validity mask, only if automated tests prove numerical equivalence with the shared runtime calibration path within the selected floating-point tolerance. Model preprocessing remains authoritative.

### 3.4 Throughput and queue safety

Inference windows use a bounded FIFO queue. Normal operation requires inference throughput to remain faster than the measured window acquisition period with operational headroom.

The initial performance acceptance targets are:

- median inference latency below the observed window period;
- p95 inference latency at or below 80% of the observed window period during the bounded validation run;
- queue depth normally zero or one after warm-up.

The queue capacity defaults to four windows, approximately 1.5 seconds of input at the observed rate and roughly 37 MB for four uint16 32x224x640 cubes. The queue must never discard a window while PLC output remains armed. If the queue reaches its safety limit:

1. keep the camera preview alive;
2. mark inference unhealthy;
3. disable Lumo inference-to-PLC forwarding for the rest of that streaming session;
4. emit an explicit overrun status and log containing queue depth, oldest-window age, receive rate, and inference rate;
5. require a clean streaming restart before PLC forwarding can be armed again.

This fail-safe behavior is preferable to silent object loss or late physical actuation.

## 4. Bounding-Box and Display Timing

### 4.1 Object result coordinates

For each object bbox `[x, y, width, height]`, the inference worker validates and clips the coordinates against the 640x32 class-map bounds. It then records:

- `x0 = x`;
- `x1_exclusive = x + width`;
- `start_frame = window.frame_numbers[y]`;
- `end_frame = window.frame_numbers[y + height - 1]`;
- `center_frame = window.frame_numbers[y + height // 2]`;
- `center_timestamp_monotonic_s = window.timestamps[y + height // 2]`.

Using the frame-number arrays directly preserves alignment when the native source reports a discontinuity.

### 4.2 Rolling-view placement

The UI continues to index its 480-line ring by the latest native camera frame number. When a result arrives, its box is placed at the object's current historical position:

`scene_y = max_lines - 1 - (current_frame - start_frame)`

The displayed height is `end_frame - start_frame + 1`, including any visible padding inserted for a native frame-number gap. Horizontal width uses the exclusive-x convention so `x1_exclusive - x0` equals the model bbox width.

The UI clips rectangles to the current scene. Results whose `end_frame` has already left the ring buffer are logged as stale and are not displayed. A stale display result does not independently authorize PLC output.

The box represents the connected material region produced by spectral pixel classification. It is not a promise to outline the full visible silhouette of the physical object. Visible-shape fusion or a separate detector remains out of scope.

## 5. PLC Timing Contract

### 5.1 Fixed calibrated transport time

For a constant-speed conveyor, the production timing source is a configured and field-calibrated total transport time from the spectral object's center-line capture to the desired valve effect at the object.

The Lumo path must not call the legacy bbox-y `calc_delay()` calculation. It computes:

`result_age = monotonic_now - center_timestamp_monotonic_s`

`remaining_delay = calibrated_transport_time_s - result_age - valve_lead_time_s`

The PLC timer is scheduled only for a positive, valid `remaining_delay`.

The calibrated transport time includes the fixed camera-to-nozzle geometry and constant conveyor motion. `valve_lead_time_s` accounts for PLC scan, valve opening, air travel, and any empirically measured lead requirement. These values must be stored in Lumo-specific configuration and must not change the legacy Breeze path.

### 5.2 Safety gates

No Lumo PLC pulse is scheduled when any of the following is true:

- the inference session is unhealthy or has overrun;
- capture timestamps are missing, non-monotonic, or from a different clock domain;
- the result is too old and `remaining_delay <= 0`;
- queue age exceeds the configured maximum;
- the model, reference calibration, stream, or PLC connection reports an error;
- monitoring is stopped before the timer fires.

Every skipped pulse logs the class, object frame range, result age, configured transport time, and skip reason. Timers must re-check the current monitoring session identifier before writing PLC bits so a result from an earlier stream cannot actuate after restart.

### 5.3 Variable-speed boundary

This design assumes constant conveyor speed during a run. If the conveyor speed changes materially or the belt slips under load, a fixed transport time is insufficient. Encoder or PLC speed feedback is a separate follow-up and must replace the fixed-time contract before variable-speed operation is considered safe.

## 6. User Interface and Observability

While `추론 스트리밍` is active, the FX17e status area reports:

- camera receive lines/s;
- UI display updates/s;
- inference windows/s;
- current inference queue depth;
- latest and rolling p95 inference latency over the most recent 50 completed windows;
- latest result age;
- PLC forwarding state: armed, disarmed, or overrun.

The preview remains current and smooth. A box appears only after its inference result arrives, at the current scrolling position of the captured object. The current-window text and historical boxes must be labeled clearly enough that `객체 0` for the newest window is not mistaken for the absence of older boxes still visible in the ring.

## 7. Lifecycle and Error Handling

Starting `추론 스트리밍` performs these steps in order:

1. validate model and reflectance references;
2. create the inference queue and inference worker;
3. open the Lumo camera and start capture;
4. begin preview and window submission;
5. arm PLC forwarding only after the worker reports healthy and all timestamp checks pass.

Stopping or closing performs the reverse order:

1. disarm PLC forwarding and invalidate the session identifier;
2. stop accepting inference windows;
3. drain or cancel queued work without emitting PLC-capable results;
4. join the inference worker;
5. stop the native stream and disconnect the camera;
6. clear preview and overlay state.

Model, calibration, inference, queue, or stream errors keep the preview behavior explicit: camera-only preview may continue when safe, but PLC forwarding remains disarmed until a clean restart.

## 8. Configuration

Add Lumo-specific inference timing settings under the existing hyperspectral inference configuration:

- `preview_max_fps`: default 30;
- `inference_queue_max_windows`: default 4;
- `calibrated_transport_time_s`: required before PLC arming;
- `valve_lead_time_s`: default 0 until field calibration;
- `max_result_age_s`: must be less than the calibrated transport time;
- `plc_timing_enabled`: false until dry-run validation is complete.

Invalid, missing, negative, or contradictory timing values leave PLC forwarding disarmed and produce an actionable status message. Existing saved configurations migrate safely by defaulting Lumo timestamp-based PLC timing to disabled rather than guessing a physical delay.

## 9. Verification Strategy

Implementation follows test-driven development.

### 9.1 Deterministic automated tests

Use fake clocks, fake camera frames, fake inference runtimes, and a recording PLC boundary to verify:

- preview batches continue at the selected cadence while inference is blocked;
- 32-line windows retain ordered native frame numbers and monotonic timestamps;
- a bbox `[10, 5, 20, 7]` in frames 100 through 131 maps to x `[10, 30)` and frames 105 through 111;
- frame-number gaps map through the stored frame-number array rather than arithmetic reconstruction;
- rolling-view y placement has no one-line offset;
- results are emitted and consumed in window order;
- queue overrun disarms PLC forwarding and never silently drops while armed;
- a result received 0.4 seconds after capture with a 1.0-second calibrated transport time schedules approximately 0.6 seconds of remaining delay, before valve lead adjustment;
- a result received after its target time does not write the PLC recorder;
- stopped or superseded sessions cannot fire old timers;
- cached reflectance calibration matches the shared runtime implementation within tolerance;
- legacy Breeze delay behavior is unchanged.

No automated test connects to the physical PLC.

### 9.2 Offline performance verification

Benchmark the real reflectance Extra Trees artifact and real dark/white references with 32x224x640 inputs. Record per-stage median and p95 timing after warm-up. The benchmark fails the performance acceptance gate if sustained throughput cannot keep pace with acquisition.

### 9.3 Camera-only hardware verification

With exactly one application or harness process owning the camera and with the PLC processor replaced by a recorder:

- stream a bounded number of real FX17e lines;
- verify receive and UI rates are independently reported;
- verify the preview remains visually smooth during inference;
- verify every submitted inference window produces an ordered result;
- verify boxes align with their classified historical regions;
- verify queue depth and result age remain inside limits;
- verify no PLC network write occurs.

### 9.4 PLC dry run and field calibration

The first application validation keeps `plc_timing_enabled` false and logs proposed target and remaining times. Field operators compare the proposed pulse times with an independent downstream sensor or high-speed recording, then set the calibrated transport and valve lead values.

Physical PLC output is enabled only after the user explicitly authorizes a controlled test. That test uses one object at a time, an emergency stop, known material, verified nozzle mapping, and recorded capture/result/schedule/pulse timestamps.

## 10. Rollout and Compatibility

This work initially changes only the dedicated `추론 스트리밍` path. `전체 시작` remains unchanged until the new pipeline and field timing are validated. The legacy Breeze path retains its existing model, event, and delay behavior.

The application must run as one process; multiple `app.py` processes are an explicit startup or operational warning because they can contend for the camera and CPU and invalidate timing measurements.

## 11. Rejected Alternatives

### Delay the visible preview by the inference latency

This can make boxes appear as objects enter the screen, but it makes monitoring intentionally stale and still requires variable-latency handling. Rejected in favor of a current preview with historical-coordinate box placement.

### Keep preview and inference synchronous

Emitting raw preview lines from the same loop cannot prevent inference from blocking the next emission. Rejected because measured UI updates collapse to the 32-line inference cadence.

### Keep only the latest inference window

This prevents backlog but silently skips material objects. Rejected while PLC output can be armed.

### Start a fixed delay after inference completion

This adds calibration, inference, queue, and scheduling jitter to the physical pulse time. Rejected in favor of capture-timestamp-based remaining-delay calculation.

### Reuse legacy bbox-y `calc_delay()` for Lumo

The local 32-line bbox y-coordinate is not the camera-to-nozzle travel distance, and the configured scan-to-air distance is not used by that function. Rejected for the Lumo path while preserving legacy compatibility.
