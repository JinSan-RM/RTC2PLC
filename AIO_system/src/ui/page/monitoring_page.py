"""
모니터링 페이지 - 카메라 스트림
"""
import traceback
import sys
import time
import copy

from collections import deque
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import cv2
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QLabel, QPushButton, QScrollArea, QFrame, QComboBox,
    QLineEdit, QSizePolicy,
    QGraphicsView, QGraphicsScene, QGraphicsPixmapItem, QGraphicsRectItem
)
from PySide6.QtCore import Qt, QTimer, QRegularExpression, QThread, Signal
from PySide6.QtGui import (
    QPixmap, QImage, QRegularExpressionValidator, QPen, QColor
)

# from PIL import Image, ImageTk

# from src.AI.predict_AI import AIPlasticDetectionSystem
# from src.AI.cam.camera_thread_old import CameraThread
from src.AI.cam.camera_thread import CameraThread
from src.AI.AI_manager import BatchAIManager
from src.utils.logger import log
from src.utils.config_util import (
    UI_PATH, MAX_IMG_LINES, clear_layout, CAMERA_CONFIGS
)
from src.module.specim_gige import inference as spectral
from src.function.spectral_plc import SpectralSession, describe
from src.utils.equipment_mode import INTEGRATED, PLC, is_integrated
from src.utils.config_util import PLC_CAMERA_CONFIGS
from src.utils.lumo_camera_service import (
    open_gige_camera,
    ensure_lumo_module_path,
    find_lumo_device_index,
    find_lumo_network,
    list_lumo_devices,
    lumo_camera_payload,
    lumo_line_to_rgb_bytes,
    lumo_status_snapshot,
    sanitize_lumo_interface_name,
)
from src.module.lumo_live_pipeline import LumoInferenceWindow
from src.ui.lumo_inference_worker import LumoInferenceProcessor, LumoInferenceWorker

DEFAULT_PLASTIC_LEGEND_INFO = [
    {"Name": "PET", "Color": "#258FD0"},
    {"Name": "PE", "Color": "#1CB786"},
    {"Name": "PP", "Color": "#E43C3C"},
    {"Name": "PS", "Color": "#F5A50F"},
    {"Name": "PVC", "Color": "#BE5EC3"},
    {"Name": "Others", "Color": "#878787"},
]


@dataclass
class HyperSpectralWidget:
    """초분광 관련 PySide 위젯"""
    view: QGraphicsView = None
    img_item: QGraphicsPixmapItem = None
    scene: QGraphicsScene = None


@dataclass
class HyperSpectralData:
    """초분광 관련 속성"""
    max_lines: int
    line_buffer: deque = None
    current_line: int = 0
    last_update_time: float = 0.0
    update_interval: float = 0.0
    overlay_items: list = None
    overlay_info: deque = None
    inference_buffer: deque = None
    inference_last_update_time: float = 0.0
    source_fps: float = 0.0
    display_fps: float = 0.0
    display_fps_window_start: float = 0.0
    display_frame_count: int = 0
    skipped_display_frames: int = 0


@dataclass
class LiveInferenceRuntime:
    """Runtime objects and rolling buffers for live UI inference preview."""
    model: Any
    params: Any
    calibration_context: Any
    rgb_bands: tuple[int, int, int]
    line_buffer: list
    timestamp_buffer: list
    source_shape: tuple[int, int] | None = None
    number_buffer: list = field(default_factory=list)
    buffer_start_index: int = 0
    next_window_start: int = 0
    window_index: int = 0
    object_stream: Any = None


class LumoWindowAssembler:
    """Own copied lines and submit complete immutable inference windows."""

    def __init__(self, *, session_id, window_size, stride, rgb_bands, submit):
        self.session_id = str(session_id)
        self.window_size = max(1, int(window_size))
        self.stride = max(1, int(stride))
        self.rgb_bands = tuple(int(value) for value in rgb_bands)
        self.submit = submit
        self.lines = deque()
        self.frame_numbers = deque()
        self.timestamps = deque()
        self.window_index = 0

    def append(self, line, *, frame_number, timestamp_monotonic_s):
        self.lines.append(np.array(line, copy=True, order="C"))
        self.frame_numbers.append(int(frame_number))
        self.timestamps.append(float(timestamp_monotonic_s))
        if len(self.lines) < self.window_size:
            return None
        window = LumoInferenceWindow.from_lines(
            session_id=self.session_id,
            window_index=self.window_index,
            lines=list(self.lines)[: self.window_size],
            frame_numbers=list(self.frame_numbers)[: self.window_size],
            timestamps_monotonic_s=list(self.timestamps)[: self.window_size],
            rgb_bands=self.rgb_bands,
        )
        accepted = self.submit(window)
        self.window_index += 1
        remove_count = min(self.stride, len(self.lines))
        for _ in range(remove_count):
            self.lines.popleft()
            self.frame_numbers.popleft()
            self.timestamps.popleft()
        return accepted


class LumoStatusWorker(QThread):
    """Probe the selected Specim camera using the configured transport."""

    status_ready = Signal(object)
    error_ready = Signal(str)

    def __init__(self, app_config):
        super().__init__()
        self.app_config = copy.deepcopy(app_config or {})

    def run(self):
        try:
            self.status_ready.emit(lumo_status_snapshot(self.app_config))
        except Exception as exc:  # noqa: BLE001
            self.error_ready.emit(str(exc))


class LumoStreamWorker(QThread):
    """Stream Specim lines from GigE Vision or Lumo SDK into the monitoring view."""

    line_ready = Signal(object)
    line_batch_ready = Signal(object)
    inference_line_received = Signal()
    device_ready = Signal(object, object)
    inference_ready = Signal(object)
    inference_status_ready = Signal(str)
    status_ready = Signal(str)
    scan_finished = Signal(object)
    error_ready = Signal(str)

    def __init__(self, app_config, frames=None, enable_inference=False):
        super().__init__()
        self.app_config = copy.deepcopy(app_config or {})
        self.frames = None if frames is None else int(frames)
        self.enable_inference = bool(enable_inference)
        config = self.app_config.get("camera_connection_config", {}).get("hyperspectral", {})
        direct = self.app_config.get("equipment_mode") == INTEGRATED
        self.plc_session = SpectralSession(config, preview_only=direct) if self.enable_inference else None
        self._stop_requested = False
        self._camera = None
        self._stream_worker = None
        self._inference_worker = None

    def stop(self):
        self._stop_requested = True
        if self.plc_session is not None:
            self.plc_session.stop()
        inference_worker = self._inference_worker
        if inference_worker is not None:
            inference_worker.stop_accepting()
        worker = self._stream_worker
        if worker is not None and self._camera is not None:
            try:
                worker.stop(timeout_s=2.0)
            except Exception:
                pass
        camera = self._camera
        if camera is not None:
            try:
                camera.disconnect()
            except Exception:
                pass

    def _open_sdk(self, payload):
        ensure_lumo_module_path(payload.get("lumo"))
        from specim_lumo_camera_kit import SpecimLumoCameraModule
        from specim_lumo_camera_kit.stream_worker import StreamWorker

        lumo = payload.setdefault("lumo", {})
        manual_ip = str(lumo.get("ip_address") or "").strip()
        interface_name = sanitize_lumo_interface_name(lumo.get("interface_name"))
        network, _candidates = find_lumo_network(
            interface_name=interface_name, mac_address=lumo.get("mac_address", ""), lumo_config=lumo
        )
        if network:
            lumo["interface_name"] = str(network.get("interface_alias") or "")
            lumo["ip_address"] = str(network.get("ip_address") or "")

        devices = list_lumo_devices(lumo)
        device_index = find_lumo_device_index(
            devices,
            mac_address=lumo.get("mac_address", ""),
            ip_address=str(network.get("ip_address", "")) if network else "",
        )
        if device_index is not None:
            lumo["device_index"] = int(device_index)
        if network is None and manual_ip and not interface_name:
            lumo["auto_from_local_network"] = False
            lumo["interface_name"] = ""
            lumo["mac_address"] = ""
            lumo["target_mac_address"] = ""
            lumo["skip_scan"] = False
        elif network is None and not manual_ip:
            raise RuntimeError(
                "Lumo 카메라 네트워크를 찾을 수 없습니다. "
                "이더넷 연결/어댑터 이름을 확인하거나 Camera IP를 수동 입력해주세요."
            )

        self.status_ready.emit("카메라 연결 중")
        camera = SpecimLumoCameraModule.from_config_payload(payload)
        self._camera = camera
        if network:
            camera.config.ip_address = str(network.get("ip_address") or "") or None
        elif manual_ip:
            camera.config.interface_name = interface_name
            camera.config.ip_address = manual_ip
            if not interface_name:
                camera.config.mac_address = None
            camera.config.device_index = int(device_index or lumo.get("device_index", 0))
            camera.config.skip_scan = False
        elif device_index is not None:
            camera.config.interface_name = None
            camera.config.ip_address = None
            camera.config.mac_address = None
            camera.config.device_index = int(device_index)
            camera.config.skip_scan = False

        status = camera.connect()
        source = camera.source
        if source is None:
            raise RuntimeError("Lumo camera source was not opened.")

        return source, status, network, device_index, StreamWorker

    def run(self):
        self.status_ready.emit("스트리밍 준비")
        stream_worker = None
        gige_source = None
        try:
            payload = lumo_camera_payload(self.app_config)
            selected = None
            gige = payload.get("camera_backend") == "gige"
            if self.enable_inference and gige:
                self.inference_status_ready.emit("추론 모델 확인 중")
                config = self.app_config["camera_connection_config"]["hyperspectral"]
                selected = spectral.configured_model(config)
                spectral.prepare(selected, config, spectral.camera_shape(config))
                if selected.profile:
                    spectral.profiles.read_tuning(selected, config)
                    self.inference_status_ready.emit("RAW 객체 · 빈 벨트에서 시작하세요")
                if self._stop_requested:
                    self.scan_finished.emit({"frame_count": 0, "stopped": True})
                    return
            if gige:
                from src.module.specim_gige.stream_worker import StreamWorker

                self.status_ready.emit("GigE 카메라 연결 중")
                gige_source = source = open_gige_camera(payload)
                status = source.get_status()
                device_index = status.get("model")
                network = {"ip_address": status.get("ip_address"), "interface_alias": status.get("interface_name")}
            else:
                source, status, network, device_index, StreamWorker = self._open_sdk(payload)
            if self._stop_requested:
                self.scan_finished.emit({"frame_count": 0, "stopped": True})
                return
            rgb_bands = tuple(getattr(source.settings, "rgb_bands", (32, 96, 160)))
            inference_runtime = None
            inference_worker = None
            inference_assembler = None
            if self.enable_inference:
                readback = dict(status or {})
                readback.setdefault("bands", getattr(source.settings, "band_count", None))
                readback.setdefault("width", getattr(source.settings, "spatial_width", None))
                inference_runtime = self._build_inference_runtime(rgb_bands, readback, selected)

            self.device_ready.emit(network, device_index)
            self.status_ready.emit("수신 대기")
            last_reception_notice = None
            # SDK pixel inference runs on its own queue. GigE and RAW object
            # streams retain their line numbers and the shared calibration path.
            async_pixels = (not gige and inference_runtime is not None
                            and inference_runtime.object_stream is None)
            if async_pixels:
                inference_config = self._hyperspectral_inference_config()
                processor = LumoInferenceProcessor(
                    model=inference_runtime.model,
                    params=inference_runtime.params,
                    calibration_context=inference_runtime.calibration_context,
                )
                inference_worker = LumoInferenceWorker(
                    processor=processor,
                    queue_max_windows=max(1, int(inference_config.get("inference_queue_max_windows", 4))),
                )
                self._inference_worker = inference_worker
                inference_worker.result_ready.connect(self._on_async_inference_result)
                inference_worker.overrun_ready.connect(self._on_async_inference_overrun)
                inference_worker.error_ready.connect(self._on_async_inference_error)
                inference_assembler = LumoWindowAssembler(
                    session_id=self.plc_session.id,
                    window_size=max(1, int(getattr(inference_runtime.params, "window_size", 32))),
                    stride=max(1, int(getattr(inference_runtime.params, "stride", 32))),
                    rgb_bands=rgb_bands,
                    submit=inference_worker.submit,
                )

            frame_count = 0
            timeout_frames = 0
            last_frame_received_at = time.monotonic()
            frame_timeout_s = 0.5
            max_idle_seconds = 30.0
            inference_config = self._hyperspectral_inference_config()
            preview_max_fps = float(inference_config.get("preview_max_fps", 30.0) or 30.0)
            ui_emit_interval_s = 1.0 / max(1.0, min(60.0, preview_max_fps))
            preview_batch = []
            last_preview_emit_at = time.monotonic()
            measured_rx_fps = 0.0
            rx_window_started_at = time.monotonic()
            rx_window_frames = 0
            last_rate_log_at = rx_window_started_at
            stream_worker = StreamWorker(source, queue_maxsize=64)
            self._stream_worker = stream_worker
            if inference_runtime is not None:
                identity = dict(readback)
                if hasattr(source.settings, "mirror_line"):
                    identity.setdefault("mirror_line", source.settings.mirror_line)
                serial = getattr(getattr(source, "camera_info", None), "serial_number", "")
                if serial and not identity.get("serial_number"):
                    identity["serial_number"] = serial
                self.plc_session.bind(inference_runtime.source_shape[1], identity, stream_worker.stats)
                log(f"[INFO] {self.plc_session.label} · {self.plc_session.calibration}",
                    ui_message=f"[INFO] {self.plc_session.label}")
            if inference_worker is not None:
                inference_worker.start()
            stream_worker.start(max_frames=self.frames)

            def flush_preview_batch(*, force=False):
                nonlocal preview_batch, last_preview_emit_at
                if not preview_batch:
                    return
                now = time.monotonic()
                if not force and now - last_preview_emit_at < ui_emit_interval_s:
                    return
                self.line_batch_ready.emit(
                    {
                        "lines": preview_batch,
                        "source_fps": float(measured_rx_fps),
                        "frame_count": int(frame_count),
                        "queue_drops": int(stream_worker.stats.dropped_frames),
                    }
                )
                preview_batch = []
                last_preview_emit_at = now

            while not self._stop_requested:
                frame = stream_worker.pop_frame(timeout_s=frame_timeout_s)
                if frame is None:
                    if stream_worker.stats.finished:
                        break
                    timeout_frames += 1
                    if frame_count and self.plc_session is not None and self.plc_session.enabled:
                        self.plc_session.stop("라인 수신 시간 초과")
                    idle_seconds = time.monotonic() - last_frame_received_at
                    if idle_seconds > max_idle_seconds:
                        raise RuntimeError(
                            "live stream idle timeout exceeded: "
                            f"idle={idle_seconds:.3f}s, max_idle={max_idle_seconds:.3f}s"
                        )
                    continue

                if self._stop_requested:
                    break
                frame_count += 1
                last_frame_received_at = time.monotonic()
                rx_window_frames += 1
                rx_elapsed = last_frame_received_at - rx_window_started_at
                if rx_elapsed >= 1.0:
                    measured_rx_fps = rx_window_frames / rx_elapsed
                    rx_window_started_at = last_frame_received_at
                    rx_window_frames = 0

                frame_data = np.asarray(frame.data)
                frame_number = int(getattr(frame, "index", frame_count))
                timestamp_s = float(getattr(frame, "timestamp_monotonic_s", float("nan")))
                if self.plc_session is not None:
                    if getattr(frame, "index", None) is None:
                        self.plc_session.stop("라인 번호 없음")
                    # GigE stamps completed lines on the host. Lumo SDK stamps
                    # elapsed time relative to the acquisition generator start.
                    if gige_source is None and inference_runtime is not None:
                        timestamp_s += getattr(source, "capture_clock_origin_s", float("nan"))
                    self.plc_session.observe(frame_number, timestamp_s, last_frame_received_at)

                if inference_runtime is None or async_pixels:
                    display_width = int(frame_data.shape[1]) if frame_data.ndim == 2 else 640
                    preview_batch.append(
                        {
                            "frame_number": frame_number,
                            "width": display_width,
                            "data_body": lumo_line_to_rgb_bytes(frame_data, rgb_bands),
                            "timestamp_s": timestamp_s,
                        }
                    )
                    flush_preview_batch()

                if inference_assembler is not None:
                    if frame_data.shape != inference_runtime.source_shape:
                        raise ValueError("카메라 라인 크기가 설정과 다릅니다.")
                    accepted = inference_assembler.append(
                        frame_data, frame_number=frame_number, timestamp_monotonic_s=timestamp_s,
                    )
                    if accepted is False:
                        self.plc_session.stop("추론 처리 지연")
                elif inference_runtime is not None:
                    # Inference can take many lines to produce the first image.
                    if (frame_data.shape == inference_runtime.source_shape and
                            (last_reception_notice is None or last_frame_received_at - last_reception_notice >= 1)):
                        self.inference_line_received.emit()
                        last_reception_notice = last_frame_received_at
                    self._process_live_inference_frame(
                        inference_runtime,
                        frame_data,
                        timestamp_s,
                        frame_count,
                        frame_number=frame_number,
                    )
                elif last_frame_received_at - last_rate_log_at >= 5.0:
                    log(
                        "[INFO] Lumo stream rate: "
                        f"rx={measured_rx_fps:.1f}fps, "
                        f"frames={frame_count}, "
                        f"queue_drops={stream_worker.stats.dropped_frames}"
                    )
                    last_rate_log_at = last_frame_received_at

            if inference_runtime is not None and not self._stop_requested and not stream_worker.stats.error:
                self._finish_object_stream(inference_runtime)
            if inference_runtime is None or async_pixels:
                flush_preview_batch(force=True)
            if inference_worker is not None and not self._stop_requested:
                inference_worker.stop(drain=True)
                inference_worker.wait()
            if gige_source is not None and self._stop_requested:
                gige_source.request_stream_stop()
            stream_worker.wait(timeout_s=2.0)
            if stream_worker.stats.error and not self._stop_requested:
                raise RuntimeError(str(stream_worker.stats.error))

            self.scan_finished.emit(
                {
                    "frame_count": frame_count,
                    "status": dict(status) if isinstance(status, dict) else {},
                    "stopped": bool(self._stop_requested),
                    "network": network,
                    "device_index": device_index,
                    "timeout_frames": int(timeout_frames),
                    "stream_stats": stream_worker.stats.to_dict(),
                }
            )
        except Exception as exc:  # noqa: BLE001
            self.error_ready.emit(str(exc))
        finally:
            if self.plc_session is not None:
                self.plc_session.stop("스트리밍 종료")
            inference_worker = self._inference_worker
            self._inference_worker = None
            if inference_worker is not None:
                inference_worker.stop(drain=False)
                inference_worker.wait()
            worker = self._stream_worker
            self._stream_worker = None
            if worker is not None:
                try:
                    worker.stop(timeout_s=2.0)
                except Exception as exc:
                    log(f"[ERROR] Camera stream cleanup failed: {exc}")
            elif gige_source is not None:
                try:
                    gige_source.close()
                except Exception as exc:
                    log(f"[ERROR] GigE camera cleanup failed: {exc}")
            camera = self._camera
            self._camera = None
            if camera is not None:
                try:
                    camera.disconnect()
                except Exception:
                    pass

    def _on_async_inference_result(self, payload):
        total = int(payload.get("total_objects", 0)) if isinstance(payload, dict) else 0
        window_index = int(payload.get("window_index", 0)) + 1 if isinstance(payload, dict) else 0
        self.inference_ready.emit(payload)
        self.inference_status_ready.emit(f"추론: 객체 {total} / window {window_index}")
        if total > 0:
            log(
                "[INFO] Lumo inference objects: "
                f"window={window_index}, total={total}, "
                f"objects={payload.get('objects', [])}"
            )

    def _on_async_inference_overrun(self, payload):
        depth = payload.get("queue_depth", 0) if isinstance(payload, dict) else 0
        self.inference_status_ready.emit(f"추론 과부하: 대기 {depth} (PLC 전달 중지 필요)")
        log(f"[ERROR] Lumo inference queue overrun: {payload}")

    def _on_async_inference_error(self, message):
        if self.plc_session is not None:
            self.plc_session.stop("추론 처리 오류")
        self.inference_status_ready.emit(f"추론 오류: {message}")
        log(f"[ERROR] live spectral inference failed: {message}")

    def _hyperspectral_inference_config(self):
        app_config = self.app_config if isinstance(self.app_config, dict) else {}
        camera_config = app_config.get("camera_connection_config", {})
        if not isinstance(camera_config, dict):
            return {}
        hyper_config = camera_config.get("hyperspectral", {})
        if not isinstance(hyper_config, dict):
            return {}
        inference_config = hyper_config.get("inference", {})
        return dict(inference_config) if isinstance(inference_config, dict) else {}

    def _ensure_spectral_runtime_path(self):
        spectral.ensure_runtime()

    def _build_inference_runtime(self, rgb_bands, status=None, selected=None):
        config = self.app_config["camera_connection_config"]["hyperspectral"]
        selected = selected or spectral.configured_model(config)
        if "camera" not in config:
            # Older SDK-only profiles provided dimensions through reference images.
            inference = dict(config["inference"], model_input_kind=selected.kind)
            dark = inference.get("reference_paths", {}).get("dark_mean")
            width = np.load(dark, allow_pickle=False, mmap_mode="r").shape[1] if dark else 640
            config = dict(config, inference=inference,
                          camera={"band_count": selected.bands, "spatial_width": width})
        shape = spectral.camera_shape(config, status)
        params = spectral.prepare(selected, config, shape, status)
        self.inference_status_ready.emit(f"추론 준비 · {selected.kind} · {selected.bands}밴드")
        log(f"[INFO] spectral model {selected.module.model_path.name} · {selected.description}")
        object_stream = None
        if selected.profile:
            from src.module.specim_gige.object_inference import ObjectStream
            object_stream = ObjectStream(selected, config, rgb_bands)
            self.inference_status_ready.emit(object_stream.status())
            log(f"[INFO] {object_stream.classifier.mode} · {selected.profile.display_name}")
        return LiveInferenceRuntime(
            object_stream=object_stream,
            model=selected.model,
            params=params,
            calibration_context=params.calibration_context,
            rgb_bands=tuple(int(item) for item in rgb_bands),
            source_shape=shape,
            line_buffer=[],
            timestamp_buffer=[],
            number_buffer=[],
        )

    def _process_live_inference_frame(self, runtime, frame_data, timestamp_s, frame_counter, *, frame_number=None):
        if np.shape(frame_data) != runtime.source_shape:
            raise ValueError(f"추론 중 입력 크기 변경 · 예상 {runtime.source_shape}, 수신 {np.shape(frame_data)}")
        if runtime.object_stream is not None:
            number = frame_counter - 1 if frame_number is None else int(frame_number)
            payload = runtime.object_stream.add(frame_data, number, float(timestamp_s))
            self._emit_object_result(runtime.object_stream, payload)
            return
        runtime.line_buffer.append(np.asarray(frame_data))
        runtime.timestamp_buffer.append(float(timestamp_s))
        runtime.number_buffer.append(frame_counter - 1 if frame_number is None else int(frame_number))

        window_size = max(1, int(getattr(runtime.params, "window_size", 32)))
        stride = max(1, int(getattr(runtime.params, "stride", window_size)))
        while (runtime.next_window_start + window_size) <= int(frame_counter):
            start_offset = runtime.next_window_start - runtime.buffer_start_index
            end_offset = start_offset + window_size
            if start_offset < 0 or end_offset > len(runtime.line_buffer):
                break

            try:
                payload = self._build_live_inference_payload(
                    runtime=runtime,
                    line_chunk=runtime.line_buffer[start_offset:end_offset],
                    timestamp_chunk=runtime.timestamp_buffer[start_offset:end_offset],
                    number_chunk=runtime.number_buffer[start_offset:end_offset],
                )
                if payload['total_objects'] != 0:
                    counts = ", ".join(f"{name} {n}" for name, n in payload["objects_per_class"].items())
                    log(
                        "[INFO] live inference result: "
                        f"window={runtime.window_index + 1}, "
                        f"frames={payload['frame_start']}-{payload['frame_end']}, "
                        f"objects={payload['total_objects']}, "
                        f"classes={payload['objects_per_class']}, "
                        f"boxes={payload['objects']}",
                        ui_message=f"[추론] 라인 {payload['frame_start']}-{payload['frame_end']} · "
                                   f"객체 {payload['total_objects']}개 · {counts}",
                    )
                self.inference_ready.emit(payload)
                self.inference_status_ready.emit(
                    f"{runtime.calibration_context.input_kind} · 객체 {payload['total_objects']} · {self.plc_session.label}"
                )
            except Exception as exc:  # noqa: BLE001
                self.inference_status_ready.emit(f"추론 오류: {exc}")
                log(f"[ERROR] live spectral inference failed: {exc}")
                raise

            runtime.window_index += 1
            runtime.next_window_start += stride
            self._prune_inference_buffers(runtime, frame_counter)

    def _finish_object_stream(self, runtime):
        if runtime.object_stream is not None:
            self._emit_object_result(runtime.object_stream, runtime.object_stream.finish())

    def _emit_object_result(self, stream, payload):
        if payload is None or self._stop_requested:
            return
        payload["session_id"] = self.plc_session.id
        for obj in payload["objects"]:
            info = obj["classification"]
            base = info.get("baseline_class", info["predicted_class"])
            reason = info.get("decision_reason", info["status"])
            if info["status"] != "classified":
                reason = info["status"]
            log(f"[INFO] RAW 객체 {obj['start_frame']}-{obj['end_frame']} · "
                f"{base} → {obj['class']} · {info['score']:.3f} · {reason}")
        self.inference_ready.emit(payload)
        self.inference_status_ready.emit(f"{stream.status()} · {self.plc_session.label}")

    def _build_live_inference_payload(self, *, runtime, line_chunk, timestamp_chunk, number_chunk=None, frame_start=0):
        if number_chunk is None:
            number_chunk = range(frame_start, frame_start + len(line_chunk))
        self._ensure_spectral_runtime_path()
        from features.bands import build_pseudo_rgb_preview
        from runtime.calibration import apply_runtime_calibration
        from runtime.objectizer import objectize_class_map
        from runtime.pixel_inference import (
            build_pixel_overlay,
            infer_pixel_map_from_probabilities,
            summarize_pixel_map,
        )

        cube_window = np.stack([np.asarray(line) for line in line_chunk], axis=0)
        calibration_result = apply_runtime_calibration(cube_window, runtime.calibration_context)
        inference_cube = calibration_result.cube
        params = runtime.params
        pixel_result = infer_pixel_map_from_probabilities(
            model=runtime.model,
            cube=inference_cube,
            confidence_threshold=float(getattr(params, "threshold", 0.5)),
            valid_x_min=getattr(params, "valid_x_min", None),
            valid_x_max=getattr(params, "valid_x_max", None),
        )
        object_result = objectize_class_map(
            class_map=pixel_result.class_map,
            confidence_map=pixel_result.confidence_map,
            class_names=pixel_result.class_names,
            min_area=max(1, int(getattr(params, "min_area", 25))),
            connectivity=int(getattr(params, "connectivity", 8)),
            opening_size=max(0, int(getattr(params, "opening_size", 0))),
            closing_size=max(0, int(getattr(params, "closing_size", 0))),
            min_bbox_width=max(1, int(getattr(params, "min_bbox_width", 1))),
            min_bbox_height=max(1, int(getattr(params, "min_bbox_height", 1))),
            max_bbox_aspect_ratio=getattr(params, "max_bbox_aspect_ratio", None),
            min_class_fraction=float(getattr(params, "min_class_fraction", 0.0)),
            object_confidence_threshold=float(getattr(params, "object_confidence_threshold", 0.0)),
            suppress_iou_threshold=getattr(params, "suppress_iou_threshold", None),
            suppress_containment_threshold=getattr(params, "suppress_containment_threshold", None),
            suppress_across_classes=bool(getattr(params, "suppress_across_classes", False)),
            timestamps_s=np.asarray(timestamp_chunk, dtype=np.float64),
        )
        preview = build_pseudo_rgb_preview(cube_window, rgb_bands=runtime.rgb_bands)
        display_class_map = np.full_like(pixel_result.class_map, int(pixel_result.unknown_index))
        for item in object_result.objects:
            display_class_map[object_result.object_map == int(item.object_id)] = int(item.class_index)
        overlay = build_pixel_overlay(
            preview=preview,
            class_map=display_class_map,
            confidence_map=pixel_result.confidence_map,
            alpha=0.65,
            unknown_index=pixel_result.unknown_index,
        )
        overlay = self._draw_live_inference_boxes(overlay, object_result.objects)
        overlay = np.ascontiguousarray(overlay.astype(np.uint8, copy=False))

        objects_per_class = {}
        objects = []
        for item in object_result.objects:
            class_name = str(item.class_name)
            objects_per_class[class_name] = objects_per_class.get(class_name, 0) + 1
            _, y, _, h = (int(value) for value in item.bbox_xywh)
            middle = y + h // 2
            objects.append(
                {
                    "start_frame": number_chunk[y],
                    "end_frame": number_chunk[y + h - 1],
                    "center_frame": number_chunk[middle],
                    "center_timestamp_monotonic_s": timestamp_chunk[middle],
                    "class": class_name,
                    "confidence": float(item.object_confidence),
                    "bbox": [int(value) for value in item.bbox_xywh],
                }
            )

        height, width = overlay.shape[:2]
        return {
            "session_id": self.plc_session.id,
            "frame_start": number_chunk[0],
            "frame_end": number_chunk[-1],
            "width": int(width),
            "height": int(height),
            "data_body": overlay.tobytes(),
            "total_objects": int(len(objects)),
            "objects_per_class": objects_per_class,
            "objects": objects,
            "calibration": calibration_result.summary,
            "pixel_summary": summarize_pixel_map(pixel_result),
            "object_summary": object_result.to_dict(),
        }

    def _draw_live_inference_boxes(self, image, objects):
        output = np.asarray(image, dtype=np.uint8).copy()
        for item in objects:
            x0, y0, width, height = [int(value) for value in item.bbox_xywh]
            if width <= 0 or height <= 0:
                continue
            color = self._class_color(int(item.class_index))
            x1 = max(0, min(output.shape[1] - 1, x0 + width - 1))
            y1 = max(0, min(output.shape[0] - 1, y0 + height - 1))
            x0 = max(0, min(output.shape[1] - 1, x0))
            y0 = max(0, min(output.shape[0] - 1, y0))
            shadow_color = (10, 10, 10)
            cv2.rectangle(output, (x0, y0), (x1, y1), shadow_color, 5)
            cv2.rectangle(output, (x0, y0), (x1, y1), color, 3)
            label = f"{item.class_name} {float(item.object_confidence):.2f}"
            label_y = y0 - 4 if y0 >= 12 else y0 + 12
            text_scale = 0.42
            text_thickness = 1
            text_size, baseline = cv2.getTextSize(
                label,
                cv2.FONT_HERSHEY_SIMPLEX,
                text_scale,
                text_thickness,
            )
            text_x = x0
            text_y = max(text_size[1] + 2, label_y)
            bg_x1 = min(output.shape[1] - 1, text_x + text_size[0] + 6)
            bg_y0 = max(0, text_y - text_size[1] - baseline - 4)
            bg_y1 = min(output.shape[0] - 1, text_y + baseline + 2)
            cv2.rectangle(output, (text_x, bg_y0), (bg_x1, bg_y1), shadow_color, -1)
            cv2.putText(
                output,
                label,
                (text_x + 3, text_y),
                cv2.FONT_HERSHEY_SIMPLEX,
                text_scale,
                (255, 255, 255),
                text_thickness,
                cv2.LINE_AA,
            )
        return output

    def _class_color(self, class_index):
        colors = (
            (230, 57, 70),
            (29, 53, 87),
            (69, 123, 157),
            (42, 157, 143),
            (233, 196, 106),
            (244, 162, 97),
            (38, 70, 83),
        )
        return colors[int(class_index) % len(colors)]

    def _prune_inference_buffers(self, runtime, frame_counter):
        prune_until = min(int(frame_counter), int(runtime.next_window_start))
        drop_count = prune_until - int(runtime.buffer_start_index)
        if drop_count <= 0:
            return
        del runtime.line_buffer[:drop_count]
        del runtime.timestamp_buffer[:drop_count]
        del runtime.number_buffer[:drop_count]
        runtime.buffer_start_index += drop_count


class _SpectralImageView(QGraphicsView):
    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fitInView(self.sceneRect(), Qt.KeepAspectRatio)


class CameraView(QFrame):
    """카메라 뷰 위젯"""
    reception_changed = Signal(bool)

    def __init__(
        self, camera_id, camera_name, camera_index,
        app, ai_manager=None,
        is_hyperspectral=False
    ):
        super().__init__()
        self.app = app
        self.camera_id = camera_id
        self.camera_name = camera_name
        self.camera_index = camera_index
        self.ai_manager = ai_manager
        self.is_hyperspectral = is_hyperspectral
        if self.is_hyperspectral:
            self.img_data = HyperSpectralData(max_lines=MAX_IMG_LINES)
            self.img_data.line_buffer = deque(maxlen=self.img_data.max_lines)
            self.img_data.inference_buffer = deque(maxlen=self.img_data.max_lines)
            self.img_data.overlay_info = deque(maxlen=self.img_data.max_lines * 10)
            self.img_data.overlay_items = []
            self.img_data.update_interval = 0.033
            self.config = None
        else:
            self.img_data = None
            profiles = CAMERA_CONFIGS if is_integrated(app) else PLC_CAMERA_CONFIGS
            self.config = profiles.get(camera_index, {})

        self.image_label = None
        self.inference_status_label = None
        self.hyperspectral_display_mode = "raw"
        self.detector = None
        self.detector_frame_generator = None
        self._stopping = False
        self._frame_timeout = QTimer(self)
        self._frame_timeout.setSingleShot(True)
        self._frame_timeout.setInterval(3000)
        self._frame_timeout.timeout.connect(self._on_frame_timeout)

        self.camera_thread = None
        # 카메라 동작 상태
        self.is_running = False

        self._init_ui()

    def _init_ui(self):
        """UI 초기화"""
        self.setObjectName("camera_view")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # 헤더
        header_layout = QHBoxLayout()
        header_layout.setAlignment(Qt.AlignLeft)

        # 카메라 이름
        self.camera_title = QLabel(self.camera_name)
        self.camera_title.setObjectName("camera_title")
        header_layout.addWidget(self.camera_title)

        header_layout.addSpacing(15)

        # 상태 표시
        self.status = QLabel()
        self.status.setObjectName("camera_status")
        self._set_status("대기")
        header_layout.addWidget(self.status)

        layout.addLayout(header_layout)

        layout.addSpacing(15)

        # 카메라 화면
        if not self.is_hyperspectral:
            # 스크롤 영역으로 감싸기
            scroll_area = QScrollArea()
            scroll_area.setWidgetResizable(False)
            scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            scroll_area.setStyleSheet("""
                QScrollArea {
                    border: 1px solid #E2E2E2;
                    border-radius: 7px;
                    background-color: #FAFAFA;
                }
                QScrollBar:vertical {
                    border: none;
                    background: #F3F4F6;
                    width: 8px;
                    margin: 2px;
                }
                QScrollBar::handle:vertical {
                    background: #C0C0C0;
                    min-height: 30px;
                    border-radius: 4px;
                }
                QScrollBar::handle:vertical:hover {
                    background: #A0A0A0;
                }
            """)

            self.image_label = QLabel()
            self.image_label.setObjectName("camera_frame")
            self.image_label.setAlignment(Qt.AlignTop | Qt.AlignHCenter)
            self.image_label.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            self.image_label.setText("카메라 대기 중...")
            self.image_label.setStyleSheet(
                """
                background-color: #FAFAFA;
                color: #B9B9B9;
                font-size: 14px;
                font-weight: 500;
                """
            )

            scroll_area.setWidget(self.image_label)
            scroll_area.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
            layout.addWidget(scroll_area, 1)
        else:
            self.hyper_widget = HyperSpectralWidget()
            (
                self.hyper_widget.scene,
                self.hyper_widget.img_item,
                self.hyper_widget.view,
            ) = self._create_hyperspectral_graphics_view()
            layout.addWidget(self.hyper_widget.view, 1)

        # 하단 정보
        info_layout = QHBoxLayout()
        info_layout.setContentsMargins(10, 6, 10, 6)

        self.fps_label = QLabel("FPS: 0")
        footer_style = "color: #616161; font-size: 12px; font-weight: normal;"
        self.fps_label.setStyleSheet(footer_style)
        info_layout.addWidget(self.fps_label)
        info_layout.addStretch()

        self.resolution = QLabel("해상도: 1920x1080")
        self.resolution.setStyleSheet(footer_style)
        info_layout.addWidget(self.resolution)

        layout.addLayout(info_layout)

        if self.is_hyperspectral:
            self.inference_status_label = QLabel("추론: 대기")
            self.inference_status_label.setStyleSheet("color: #333333; font-size: 14px; font-weight: 500;")
            self.inference_status_label.setContentsMargins(10, 0, 10, 6)
            self.inference_status_label.setWordWrap(True)
            layout.addWidget(self.inference_status_label)

    def _create_hyperspectral_graphics_view(self):
        scene = QGraphicsScene(0, 0, 640, 480, self)
        img_item = QGraphicsPixmapItem()
        scene.addItem(img_item)

        view = _SpectralImageView(scene, self)
        # Avoid a resize loop when fitInView changes the image scale.
        view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        view.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        view.setObjectName("camera_frame")
        view.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        view.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        return scene, img_item, view

    def set_hyperspectral_display_mode(self, mode):
        normalized = str(mode or "raw").strip().lower()
        if normalized not in {"raw", "inference"}:
            normalized = "raw"
        self.hyperspectral_display_mode = normalized
        if self.img_data:
            self.img_data.line_buffer.clear()
            if self.img_data.inference_buffer:
                self.img_data.inference_buffer.clear()
            self.img_data.overlay_info.clear()
            for item in self.img_data.overlay_items:
                if self.hyper_widget and self.hyper_widget.scene:
                    self.hyper_widget.scene.removeItem(item)
            self.img_data.overlay_items.clear()
        if self.hyper_widget and self.hyper_widget.img_item:
            self.hyper_widget.img_item.setPixmap(QPixmap())
        if self.inference_status_label:
            self.inference_status_label.setText("화면: 추론" if normalized == "inference" else "화면: 원본")

    def start_camera(self):
        """카메라 시작"""
        if self.is_running:
            log(f"{self.camera_name} 이미 실행 중")
            return

        try:
            log(f"{self.camera_name} 시작 (인덱스: {self.camera_index})")

            # Starting a worker only means that the view is accepting frames.
            self._stopping = False
            self.is_running = True
            self._set_status("수신 대기", "#a76700")
            if self.is_hyperspectral:
                log(f"{self.camera_name} 시작 완료 (CommManager 수신 대기)")
                return

            check_type = self.config.get('type') if self.config else None

            if is_integrated(self.app) or check_type == 'box':
                airknife_callback = self.app.airknife_on
            elif check_type == 'entrance':
                airknife_callback = self.app.blow_block
            elif check_type == 'line':
                airknife_callback = self.app.on_small_material_cross

            else:
                raise ValueError("RGB 카메라 역할을 확인하세요.")
            thread_type = getattr(self.app, "rgb_thread_type", CameraThread)
            self.camera_thread = thread_type(
                camera_index=self.camera_index,
                airknife_callback=airknife_callback,
                app=self.app,
                ai_manager=self.ai_manager,
            )

            # 시그널 연결
            self.camera_thread.frame_ready.connect(self.update_frame)
            self.camera_thread.error_occurred.connect(self.on_error)
            self.camera_thread.finished.connect(self._on_camera_finished)
            self.camera_thread.start()
            log(f"{self.camera_name} 시작 완료")

        except Exception as e:
            log(f"[ERROR] 카메라 시작 오류: {e}")
            traceback.print_exc()
            self.is_running = False
            self._set_status("오류", "#d14038")

    def begin_stop(self):
        self._stopping = True
        self._frame_timeout.stop()
        self._set_status("정지 중", "#a76700")

    def stop_camera(self, *, failed=False):
        """카메라 정지"""
        if not self.is_running:
            return

        self.begin_stop()
        try:
            log(f"{self.camera_name} 정지 중...")

            if self.camera_thread:
                self.camera_thread.stop()
                self.camera_thread.wait(5000)  # 최대 5초 대기

                if self.camera_thread.isRunning():
                    log(f"{self.camera_name} 강제 종료")
                    self.camera_thread.terminate()
                    self.camera_thread.wait(1000)

            if self.is_hyperspectral:
                if self.hyper_widget and self.hyper_widget.img_item:
                    self.hyper_widget.img_item.setPixmap(QPixmap())
                if self.img_data:
                    self.img_data.current_line = 0
                    self.img_data.last_update_time = 0.0
                    self.img_data.inference_last_update_time = 0.0
                    self.img_data.source_fps = 0.0
                    self.img_data.display_fps = 0.0
                    self.img_data.display_fps_window_start = 0.0
                    self.img_data.display_frame_count = 0
                    self.img_data.skipped_display_frames = 0
                    for item in self.img_data.overlay_items:
                        if self.hyper_widget and self.hyper_widget.scene:
                            self.hyper_widget.scene.removeItem(item)
                    self.img_data.overlay_items.clear()
                    self.img_data.overlay_info.clear()
                    self.img_data.line_buffer.clear()
                    if self.img_data.inference_buffer:
                        self.img_data.inference_buffer.clear()
                if self.inference_status_label:
                    self.inference_status_label.setText("추론: 대기")
                if self.fps_label:
                    self.fps_label.setText("FPS: 0")
            else:
                self.image_label.setText("카메라 대기 중...")
                self.image_label.setPixmap(QPixmap())

            log(f"{self.camera_name} 정지 완료")
        except Exception as e:
            failed = True
            log(f"[ERROR] 카메라 정지 오류: {e}")
        finally:
            self.is_running = False
            if failed:
                self._set_status("오류", "#d14038")
            else:
                self._set_status("정지")

    def update_frame(self, frame):
        """프레임 업데이트 (시그널로 호출됨)"""
        if not self._accept_rgb_event():
            return
        try:
            if is_integrated(self.app) and not self.is_hyperspectral:
                # The integrated Basler thread already emits RGB in sensor orientation.
                rgb_frame = frame
            else:
                rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                if not self.is_hyperspectral:
                    rgb_frame = cv2.rotate(rgb_frame, cv2.ROTATE_90_CLOCKWISE)

            h, w, ch = rgb_frame.shape
            bytes_per_line = ch * w
            qt_image = QImage(rgb_frame.data, w, h, bytes_per_line, QImage.Format_RGB888)
            pixmap = QPixmap.fromImage(qt_image)

            if not self.is_hyperspectral:
                # RGB 카메라: 부모 영역에 맞춰 fit

                parent_size = self.image_label.parent().size()
                available_width = parent_size.width() - 20   # 여백
                available_height = parent_size.height() - 20

                scaled_pixmap = pixmap.scaled(
                    available_width, available_height,
                    Qt.KeepAspectRatio,
                    Qt.SmoothTransformation
                )

                self.image_label.setFixedSize(
                    scaled_pixmap.width(),
                    scaled_pixmap.height()
                )
                self.image_label.setPixmap(scaled_pixmap)
            else:
                if self.hyper_widget and self.hyper_widget.img_item and self.hyper_widget.view:
                    scaled_pixmap = pixmap.scaled(
                        self.hyper_widget.view.viewport().size(),
                        Qt.KeepAspectRatio,
                        Qt.SmoothTransformation
                    )
                    self.hyper_widget.img_item.setPixmap(scaled_pixmap)

            self.note_frame()
            if self.camera_thread:
                fps = self.camera_thread.current_fps
                self.fps_label.setText(f"FPS: {fps}")

        except Exception as e:
            log(f"프레임 업데이트 오류: {e}")

    def _record_hyperspectral_display_update(self):
        if not self.is_hyperspectral or self.img_data is None:
            return

        now = time.monotonic()
        if self.img_data.display_fps_window_start <= 0.0:
            self.img_data.display_fps_window_start = now
            self.img_data.display_frame_count = 0

        self.img_data.display_frame_count += 1
        elapsed = now - self.img_data.display_fps_window_start
        if elapsed >= 1.0:
            self.img_data.display_fps = self.img_data.display_frame_count / elapsed
            self.img_data.display_fps_window_start = now
            self.img_data.display_frame_count = 0
        self._refresh_hyperspectral_fps_label()

    def _refresh_hyperspectral_fps_label(self):
        if not self.is_hyperspectral or self.img_data is None or self.fps_label is None:
            return

        rx_fps = float(self.img_data.source_fps or 0.0)
        ui_fps = float(self.img_data.display_fps or 0.0)
        skipped = int(self.img_data.skipped_display_frames or 0)
        if skipped > 0:
            self.fps_label.setText(f"RX: {rx_fps:.1f} fps | UI: {ui_fps:.1f} fps | skip: {skipped}")
        else:
            self.fps_label.setText(f"RX: {rx_fps:.1f} fps | UI: {ui_fps:.1f} fps")

    def _set_status(self, text, color="#66727f"):
        self.status.setText(text)
        self.status.setStyleSheet(f"color: {color}; font-size: 12px; font-weight: bold;")

    def note_frame(self):
        if not self.is_running or self._stopping:
            return
        if not self._frame_timeout.isActive():
            self._set_status("연결됨", "#168560")
            self.reception_changed.emit(True)
        self._frame_timeout.start()

    def _on_frame_timeout(self):
        if self.is_running and not self._stopping:
            self._frame_timeout.stop()
            self._set_status("수신 지연", "#a76700")
            self.reception_changed.emit(False)

    def _accept_rgb_event(self):
        # A queued frame or error from the previous thread may arrive after a restart.
        sender = self.sender()
        return self.is_running and not self._stopping and (sender is None or sender is self.camera_thread)

    def _on_camera_finished(self):
        if not self._accept_rgb_event():
            return
        self._frame_timeout.stop()
        self.is_running = False
        self._set_status("연결 끊김", "#d14038")
        log(f"[WARNING] {self.camera_name} 영상 수신 종료")

    def on_error(self, error_msg):
        if not self._accept_rgb_event():
            return
        log(f"[ERROR] {self.camera_name} 오류: {error_msg}")
        self._frame_timeout.stop()
        self.image_label.setText(f"오류:\n{error_msg}")
        self.is_running = False
        self._set_status("오류", "#d14038")

    def process_hyperspectral_line(self, info):
        """라인 데이터 처리"""
        self.process_hyperspectral_line_batch(
            {
                "lines": [info],
                "source_fps": info.get("source_fps", 0.0) if isinstance(info, dict) else 0.0,
            }
        )

    def process_hyperspectral_line_batch(self, info):
        """여러 라인을 버퍼에 반영하고 화면은 한 번만 갱신한다."""
        if (
            self.img_data is None
            or self.hyperspectral_display_mode not in {"raw", "inference"}
        ):
            return

        if isinstance(info, dict):
            lines = info.get("lines", [])
            source_fps = info.get("source_fps", 0.0)
        elif isinstance(info, list):
            lines = info
            source_fps = 0.0
        else:
            lines = [info]
            source_fps = 0.0

        if not lines:
            return

        if source_fps:
            self.img_data.source_fps = float(source_fps)

        appended_count = 0
        skipped_frames = 0
        try:
            for line_info in lines:
                if not isinstance(line_info, dict):
                    continue
                if line_info.get("source_fps"):
                    self.img_data.source_fps = float(line_info.get("source_fps"))
                skipped_frames += int(line_info.get("display_skipped_frames") or 0)
                if self._append_hyperspectral_line(line_info):
                    appended_count += 1

            if appended_count <= 0:
                self._refresh_hyperspectral_fps_label()
                return

            if hasattr(self, "note_frame"):
                self.note_frame()
            self.img_data.skipped_display_frames = skipped_frames
            self.update_hyperspectral_image()
            self.update_hyperspectral_overlay()
            self.img_data.last_update_time = time.time()
            self._record_hyperspectral_display_update()

        except Exception as e:
            log(f"라인 처리 오류: {str(e)}")
            log(traceback.format_exc())

    def _append_hyperspectral_line(self, info):
        cur_line = int(info["frame_number"])
        line_data = info["data_body"]
        line_width = int(info.get("width") or 640)
        if line_width <= 0:
            line_width = 640

        try:
            line_array = np.frombuffer(line_data, dtype=np.uint8)
            if not line_array.size:
                return False
            if len(line_array) == line_width:
                # Grayscale line_width 픽셀
                # 색상 반전 (검정↔흰색) + 밝기 증폭
                line_array = 255 - (line_array * 36)  # 0→255, 7→3 (반전 후 증폭)
                line_array = np.clip(line_array, 0, 255).astype(np.uint8)
                # 이 줄만 쓰면 픽셀 변환 그대로
                line_rgb = np.stack([line_array, line_array, line_array], axis=1)
            elif len(line_array) == line_width * 3:
                # RGB line_width*3 픽셀
                line_rgb = line_array.reshape(line_width, 3)
            elif len(line_array) % 3 == 0:
                line_width = len(line_array) // 3
                line_rgb = line_array.reshape(line_width, 3)
            else:
                log(f"잘못된 라인 크기: {len(line_array)} (예상: {line_width} 또는 {line_width * 3})")
                return False

            if self.img_data.line_buffer and self.img_data.line_buffer[-1].shape[0] != line_rgb.shape[0]:
                self.img_data.line_buffer.clear()

            prev_line = self.img_data.current_line
            if prev_line != 0:
                line_gap = cur_line - prev_line - 1
                if 0 < line_gap < 500:
                    padding_line = (
                        self.img_data.line_buffer[-1]
                        if self.img_data.line_buffer
                        else np.zeros((line_rgb.shape[0], 3), dtype=np.uint8)
                    )
                    for _ in range(line_gap):
                        self.img_data.line_buffer.append(padding_line)

            # deque에 라인 추가 (자동으로 오래된 라인 제거)
            self.img_data.line_buffer.append(line_rgb)
            self.img_data.current_line = cur_line
            return True

        except Exception as e:
            log(f"라인 처리 오류: {str(e)}")
            log(traceback.format_exc())
            return False

    def process_hyperspectral_inference(self, info):
        """SDK pixels use smooth preview batches. GigE and RAW render annotated rows."""
        if (
            self.img_data is None
            or self.img_data.inference_buffer is None
            or ("objects" in info and "session_id" not in info and "inference_mode" not in info)
            or self.hyperspectral_display_mode != "inference"
        ):
            return

        try:
            width = int(info.get("width", 0))
            height = int(info.get("height", 0))
            data_body = info.get("data_body", b"")
            if width <= 0 or height <= 0:
                return

            frame_array = np.frombuffer(data_body, dtype=np.uint8)
            expected_size = width * height * 3
            if frame_array.size != expected_size:
                log(f"잘못된 추론 이미지 크기: {frame_array.size} (예상: {expected_size})")
                return

            image = frame_array.reshape(height, width, 3)
            # Final object boxes can cover several already displayed 8-line batches.
            replace = min(len(self.img_data.inference_buffer), int(info.get("replace_rows", 0)))
            for _ in range(replace):
                self.img_data.inference_buffer.pop()
            self.note_frame()
            for row in image:
                self.img_data.inference_buffer.append(np.ascontiguousarray(row))

            current_time = time.time()
            if replace or current_time - self.img_data.inference_last_update_time >= self.img_data.update_interval:
                self.update_hyperspectral_inference_image()
                self.img_data.inference_last_update_time = current_time
        except Exception as e:
            log(f"추론 이미지 처리 오류: {str(e)}")
            log(traceback.format_exc())

    # def update_stats(self):
    #     """통계 업데이트"""
    #     self.stats_label.config(
    #         text=f"수신된 라인: {self.img_data.current_line} | FPS: {self.statistics_data.fps:.1f}"
    #     )

    def update_hyperspectral_image(self):
        """이미지 표시 업데이트 - 스크롤 효과"""
        try:
            if len(self.img_data.line_buffer) == 0:
                return

            # deque → numpy array (최신 라인이 아래로)
            img_data = np.array(list(self.img_data.line_buffer), dtype=np.uint8)

            # 라인이 480개 미만이면 위쪽을 검은색으로 채움
            if len(img_data) < self.img_data.max_lines:
                padding = np.zeros(
                    (self.img_data.max_lines - len(img_data), img_data.shape[1], 3),
                    dtype=np.uint8
                )
                img_data = np.vstack([padding, img_data])

            # 가이드라인 영역을 빨간색으로 표시
            # img_data[:, GUIDELINE_MIN_X:GUIDELINE_MAX_X, :] = [255, 0, 0]

            # QImage로 변환
            h, w, ch = img_data.shape
            bytes_per_line = 3 * w
            q_img = QImage(
                img_data.data,
                w,
                h,
                bytes_per_line,
                QImage.Format_RGB888
            ).copy()
            pixmap = QPixmap.fromImage(q_img)

            if isinstance(self.image_label, QLabel):
                # QLabel 기반 렌더 경로
                scaled = pixmap.scaled(
                    self.image_label.size(),
                    Qt.KeepAspectRatio,
                    Qt.FastTransformation
                )
                self.image_label.setPixmap(scaled)
            elif getattr(self, "hyper_widget", None) and self.hyper_widget.img_item is not None:
                # QGraphicsScene 기반 렌더 경로
                self.hyper_widget.img_item.setPixmap(pixmap)
                # 비율 맞춰 늘리기
                self.hyper_widget.scene.setSceneRect(pixmap.rect())
                self.hyper_widget.view.fitInView(
                    self.hyper_widget.img_item,
                    Qt.KeepAspectRatio
                )

        except Exception as e:
            log(f"이미지 업데이트 오류: {str(e)}")
            log(traceback.format_exc())

    def update_hyperspectral_inference_image(self):
        """추론 이미지 표시 업데이트 - 원본 스트림과 별도 버퍼 사용"""
        try:
            if not self.img_data or not self.img_data.inference_buffer:
                return

            img_data = np.array(list(self.img_data.inference_buffer), dtype=np.uint8)
            width = int(img_data.shape[1])
            if len(img_data) < self.img_data.max_lines:
                padding = np.zeros(
                    (self.img_data.max_lines - len(img_data), width, 3),
                    dtype=np.uint8
                )
                img_data = np.vstack([padding, img_data])

            h, w, _ch = img_data.shape
            q_img = QImage(
                img_data.data,
                w,
                h,
                3 * w,
                QImage.Format_RGB888
            ).copy()
            pixmap = QPixmap.fromImage(q_img)

            if (
                getattr(self, "hyper_widget", None)
                and self.hyper_widget.img_item is not None
                and self.hyper_widget.view is not None
            ):
                self.hyper_widget.img_item.setPixmap(pixmap)
                self.hyper_widget.scene.setSceneRect(pixmap.rect())
                self.hyper_widget.view.fitInView(
                    self.hyper_widget.img_item,
                    Qt.KeepAspectRatio
                )
        except Exception as e:
            log(f"추론 이미지 업데이트 오류: {str(e)}")
            log(traceback.format_exc())

    def update_hyperspectral_overlay(self):
        """물체 감지 오버레이"""
        if self.hyperspectral_display_mode not in {"raw", "inference"}:
            return
        # 현재 화면 범위를 벗어난 오래된 오버레이 정보 정리
        while self.img_data.overlay_info:
            oldest = self.img_data.overlay_info[0]
            end_frame = oldest.get("end_frame", 0)
            if self.img_data.current_line - end_frame > self.img_data.max_lines:
                self.img_data.overlay_info.popleft()
            else:
                break

        # 1. 기존 오버레이 삭제 (간단한 구현을 위해 일단 모두 제거)
        for item in self.img_data.overlay_items:
            self.hyper_widget.scene.removeItem(item)
        self.img_data.overlay_items.clear()

        # 점선 펜 설정
        pen = QPen(QColor("white"), 2)
        pen.setStyle(Qt.DashLine)

        for info in self.img_data.overlay_info:
            start_frame = info.get("start_frame")
            end_frame = info.get("end_frame")
            x0 = info.get("x0")
            x1 = info.get("x1")
            if start_frame is None or end_frame is None or x0 is None or x1 is None:
                continue

            if self.img_data.current_line < start_frame:
                continue

            y0 = self.img_data.max_lines - (self.img_data.current_line - start_frame)
            height = end_frame - start_frame + 1
            if height <= 0:
                continue
            if y0 > self.img_data.max_lines or y0 + height < 0:
                continue

            # 2. RectItem 생성 및 추가
            rect_item = QGraphicsRectItem(x0, y0, x1 - x0, height)
            rect_item.setPen(pen)

            self.hyper_widget.scene.addItem(rect_item)
            self.img_data.overlay_items.append(rect_item)


class MonitoringPage(QWidget):
    """  페이지 - 카메라 스트림"""
    def __init__(self, app):
        super().__init__()
        self.app = app
        self.rgb_cameras = []
        self.hyper_camera = None
        self.stats_frame = None
        self.plastic_counts = {}
        self.total_count = None
        self.lumo_status_worker = None
        self.lumo_scan_worker = None
        self._lumo_shutting_down = False
        self._lumo_last_plc_ui_log = {}
        self._lumo_inference_monitoring_override = False
        integrated = is_integrated(app)
        engine = getattr(app, "rgb_engine_type", BatchAIManager)
        self.ai_manager = engine(
            num_cameras=2,
            confidence_threshold=0.6 if integrated else 0.1,
            img_size=640,
            max_det=50,
        )
        model_root = UI_PATH.parent / "AI" / "model"
        rgb_model = model_root / ("best.engine" if integrated else "weights/best_new.engine")
        model_path = str(rgb_model)
        if not self.ai_manager.initialize(model_path):
            log("AI 매니저 초기화 실패")
            # 초기화 실패해도 UI는 표시
        else:
            log("BatchAIManager 초기화 완료!")

        self._init_ui()
        self._set_lumo_status_text("상태: 대기", "#8b949e")

    def shutdown(self):
        self._lumo_shutting_down = True
        for camera in self.rgb_cameras:
            if camera.is_running:
                camera.stop_camera()
        if self.ai_manager and getattr(self.ai_manager, "running", False):
            self.ai_manager.stop()

        scan_worker = self.lumo_scan_worker
        if scan_worker is not None and scan_worker.isRunning():
            scan_worker.stop()
            if not scan_worker.wait(5000):
                log("[WARNING] Lumo test scan worker did not stop before shutdown")

        status_worker = self.lumo_status_worker
        if status_worker is not None and status_worker.isRunning():
            if not status_worker.wait(6000):
                log("[WARNING] Lumo status worker did not stop before shutdown")

    def _init_ui(self):
        """UI 초기화"""
        # 사이드바
        self.side_widget = QFrame(self)
        side_layout = QVBoxLayout(self.side_widget)
        side_layout.setSpacing(0)
        side_layout.setContentsMargins(0, 0, 0, 0)

        self._create_side_bar(side_layout)

        side_layout.addStretch()

        # 컨텐츠 영역
        self.main_widget = QFrame(self)
        main_layout = QVBoxLayout(self.main_widget)
        main_layout.setSpacing(0)
        main_layout.setContentsMargins(0, 0, 0, 0)

        # 스크롤
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)

        scroll_content = QWidget()
        scroll_content.setObjectName("scroll_content")
        scroll_content.setMaximumWidth(1610)

        scroll_layout = QVBoxLayout(scroll_content)
        scroll_layout.setSpacing(8)
        scroll_layout.setContentsMargins(0, 8, 0, 4)

        # 상단: 제어 패널
        self._create_control_panel(scroll_layout)

        camera_layout = QHBoxLayout()
        camera_layout.setSpacing(12)

        # 왼쪽: Specim FX
        self._create_hyperspectral_camera(camera_layout)

        # 가운데: RGB 카메라
        self._create_rgb_cameras(camera_layout)

        # 오른쪽: 실시간 분류 통계
        self._create_statistics_panel(camera_layout)

        # 초분광, RGB, 통계 폭 비율을 유지하고 제어부 아래의 남은 높이를 사용한다.
        camera_layout.setStretch(0, 2)
        camera_layout.setStretch(1, 2 if is_integrated(self.app) else 1)
        camera_layout.setStretch(2, 1)
        scroll_layout.addLayout(camera_layout, 10)

        scroll.setWidget(scroll_content)
        main_layout.addWidget(scroll)

        self.apply_styles()

    def _create_side_bar(self, parent_layout):
        title_layout = QHBoxLayout()
        title_layout.setSpacing(0)
        title_layout.setContentsMargins(0, 0, 0, 0)

        title_layout.addSpacing(30)

        img_label = QLabel()
        img_label.setObjectName("side_title_logo")
        logo_img = QPixmap(str(UI_PATH / "logo/monitoring_page.png"))
        img_label.setPixmap(logo_img)
        img_label.setScaledContents(True)
        img_label.setFixedSize(16, 16)
        title_layout.addWidget(img_label)

        title_layout.addSpacing(10)

        title_label = QLabel("실시간 모니터링")
        title_label.setObjectName("side_title_label")
        title_layout.addWidget(title_label)

        parent_layout.addLayout(title_layout)

    @staticmethod
    def _add_control_button(layout, button, width, height, stretch=1):
        button.setMinimumHeight(40)
        button.setMaximumSize(width, height)
        button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        layout.addWidget(button, stretch)

    def _create_control_panel(self, parent_layout):
        """제어 패널"""
        control_box = QFrame()
        control_box.setObjectName("control_box")
        layout = QHBoxLayout(control_box)
        control_box.setMaximumHeight(122)
        layout.setSpacing(8)
        layout.setContentsMargins(12, 6, 12, 6)

        # 전체 시작/정지
        self.start_all_btn = QPushButton("전체 시작")
        self.start_all_btn.setObjectName("control_btn_start")
        self.start_all_btn.clicked.connect(self.on_start_all)
        self._add_control_button(layout, self.start_all_btn, 199, 60, 2)

        self.stop_all_btn = QPushButton("전체 정지")
        self.stop_all_btn.setObjectName("control_btn_stop")
        self.stop_all_btn.clicked.connect(self.on_stop_all)
        self._add_control_button(layout, self.stop_all_btn, 199, 60, 2)

        # 녹화
        self.record_btn = QPushButton("녹화 시작")
        self.record_btn.setObjectName("control_btn_record")
        self.record_btn.setCheckable(True)
        self.record_btn.clicked.connect(self.on_record)
        self._add_control_button(layout, self.record_btn, 199, 60, 2)

        # 스냅샷
        self.snapshot_btn = QPushButton("스냅샷")
        self.snapshot_btn.setObjectName("control_btn_snapshot")
        self.snapshot_btn.clicked.connect(self.on_snapshot)
        self._add_control_button(layout, self.snapshot_btn, 199, 60, 2)

        # 해상도 선택
        res_title = QLabel("해상도:")
        res_title.setStyleSheet(
            """
            color: #000000;
            font-size: 16px;
            font-weight: normal;
            """
        )
        layout.addWidget(res_title)

        self.resolution_combo = QComboBox()
        self.resolution_combo.setObjectName("combo_box")
        self.resolution_combo.setFixedHeight(40)
        self.resolution_combo.setMaximumWidth(220)
        self.resolution_combo.addItems(["1920x1080", "1280x720", "640x480"])
        layout.addWidget(self.resolution_combo, 2)

        # 배출 순서 제어
        layout.addWidget(QLabel("배출 순서 제어:"))

        _saved_seq = self.app.config.get("air_sequence", [])
        _prev = "".join([str(n) for n in _saved_seq])
        self.sequence_edit = QLineEdit(f"{_prev}")
        _rx = QRegularExpression("^[1-3]*$")
        self.sequence_edit.setValidator(QRegularExpressionValidator(_rx, layout))
        self.sequence_edit.setPlaceholderText("예: 123")
        self.sequence_edit.setToolTip("1 ~ 3 의 값을 연속 입력 가능")
        self.sequence_edit.setObjectName("input_field")
        self.sequence_edit.setMaximumWidth(300)
        self.sequence_edit.setAlignment(Qt.AlignLeft)
        self.sequence_edit.returnPressed.connect(self._on_set_sequence)
        layout.addWidget(self.sequence_edit, 2)

        sequence_set_btn = QPushButton("설정")
        sequence_set_btn.setObjectName("setting_btn")
        sequence_set_btn.setMinimumSize(60, 40)
        sequence_set_btn.setMaximumHeight(60)
        sequence_set_btn.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)
        sequence_set_btn.clicked.connect(self._on_set_sequence)
        layout.addWidget(sequence_set_btn)

        self.toggle_btn = QPushButton("미사용")
        self.toggle_btn.setObjectName("toggle_btn")
        self.toggle_btn.setCheckable(True)
        self.toggle_btn.setChecked(False)
        self.toggle_btn.setMinimumSize(60, 40)
        self.toggle_btn.setMaximumHeight(60)
        self.toggle_btn.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)
        self.toggle_btn.clicked.connect(lambda checked: self._on_use_sequence(checked))
        layout.addWidget(self.toggle_btn)

        parent_layout.addWidget(control_box, 2)
        self._create_hyperspectral_control_panel(parent_layout)

    def _create_hyperspectral_control_panel(self, parent_layout):
        """초분광 연결 상태 및 스트리밍 제어"""
        control_box = QFrame()
        control_box.setObjectName("control_box")
        layout = QHBoxLayout(control_box)
        control_box.setMaximumHeight(88)
        layout.setSpacing(8)
        layout.setContentsMargins(12, 6, 12, 6)

        title = QLabel("초분광 연결")
        title.setObjectName("camera_title")
        layout.addWidget(title)

        self.lumo_status_label = QLabel("상태: 확인 중")
        self.lumo_status_label.setObjectName("camera_status")
        self.lumo_status_label.setMaximumWidth(170)
        layout.addWidget(self.lumo_status_label, 1)

        self.lumo_ip_label = QLabel("IP: -")
        self.lumo_ip_label.setObjectName("camera_status")
        self.lumo_ip_label.setMaximumWidth(180)
        layout.addWidget(self.lumo_ip_label, 1)

        self.lumo_device_label = QLabel("Device: -")
        self.lumo_device_label.setObjectName("camera_status")
        self.lumo_device_label.setMaximumWidth(120)
        layout.addWidget(self.lumo_device_label, 1)

        self.lumo_check_btn = QPushButton("장치 확인")
        self.lumo_check_btn.setObjectName("setting_btn")
        self.lumo_check_btn.clicked.connect(self.on_lumo_check_now)
        self._add_control_button(layout, self.lumo_check_btn, 140, 50)

        self.lumo_connect_btn = QPushButton("스트리밍 시작")
        self.lumo_connect_btn.setObjectName("control_btn_start")
        self.lumo_connect_btn.clicked.connect(self.on_lumo_connect)
        self._add_control_button(layout, self.lumo_connect_btn, 140, 50)

        self.lumo_inference_btn = QPushButton("추론 스트리밍")
        self.lumo_inference_btn.setObjectName("control_btn_start")
        self.lumo_inference_btn.clicked.connect(self.on_lumo_inference_connect)
        self._add_control_button(layout, self.lumo_inference_btn, 140, 50)

        self.lumo_stop_scan_btn = QPushButton("스트리밍 정지")
        self.lumo_stop_scan_btn.setObjectName("control_btn_stop")
        self.lumo_stop_scan_btn.setEnabled(False)
        self.lumo_stop_scan_btn.clicked.connect(self.on_lumo_stop_scan)
        self._add_control_button(layout, self.lumo_stop_scan_btn, 140, 50)

        layout.addStretch()
        parent_layout.addWidget(control_box, 1)

    def showEvent(self, event):
        super().showEvent(event)
        if self.hyper_camera and not self._is_lumo_worker_running():
            self._refresh_camera_title()

    def _refresh_camera_title(self):
        title = "Specim FX17"
        if self._is_lumo_runtime_mode():
            hyper = self.app.config["camera_connection_config"]["hyperspectral"]
            model = "FX10+" if hyper.get("camera_model") == "fx10plus" else "FX17e"
            backend = "GigE Vision" if hyper.get("camera_backend") == "gige" else "Lumo SDK"
            title = f"Specim {model} · {backend}"
        self.hyper_camera.camera_name = title
        self.hyper_camera.camera_title.setText(title)

    def _is_lumo_runtime_mode(self):
        app_config = getattr(self.app, "config", {}) or {}
        camera_config = app_config.get("camera_connection_config", {})
        if not isinstance(camera_config, dict):
            return False
        hyper_config = camera_config.get("hyperspectral", {})
        if not isinstance(hyper_config, dict):
            return False
        return str(hyper_config.get("connection_mode", "breeze") or "breeze").lower() == "spectral_runtime"

    def _is_lumo_worker_running(self):
        return self.lumo_scan_worker is not None and self.lumo_scan_worker.isRunning()

    def _run_lumo_status_check_once(self):
        if self._lumo_shutting_down:
            return
        if self.lumo_status_worker is not None and self.lumo_status_worker.isRunning():
            return
        self.lumo_status_worker = LumoStatusWorker(self.app.config)
        self.lumo_status_worker.status_ready.connect(self.on_lumo_status_ready)
        self.lumo_status_worker.error_ready.connect(self.on_lumo_status_error)
        self.lumo_status_worker.finished.connect(self._on_lumo_status_worker_finished)
        self.lumo_status_worker.finished.connect(self.lumo_status_worker.deleteLater)
        self.lumo_status_worker.start()

    def _show_stream_device(self, network, device_index):
        ip = network.get("ip_address") if isinstance(network, dict) else None
        self.lumo_ip_label.setText(f"IP: {ip or '-'}")
        self.lumo_device_label.setText(f"Device: {device_index if device_index is not None else '-'}")

    def _on_hyper_reception(self, receiving):
        if self._lumo_shutting_down or self.lumo_scan_worker is None:
            return
        if receiving:
            self._set_lumo_status_text("상태: 스트리밍 중", "#168560")
            log(f"[INFO] {self.hyper_camera.camera_name} 영상 수신 중")
        else:
            self._set_lumo_status_text("상태: 수신 지연", "#d29922")
            log(f"[WARNING] {self.hyper_camera.camera_name} 영상 수신 지연")

    def on_lumo_check_now(self):
        if self.lumo_scan_worker is not None:
            return
        self._set_lumo_status_text("상태: 확인 중", "#d29922")
        self._run_lumo_status_check_once()

    def on_lumo_status_ready(self, payload):
        if self._lumo_shutting_down or self.lumo_scan_worker is not None:
            return
        network = payload.get("network") if isinstance(payload, dict) else None
        devices = payload.get("devices", []) if isinstance(payload, dict) else []
        device_index = payload.get("device_index") if isinstance(payload, dict) else None
        connected = bool(payload.get("connected")) if isinstance(payload, dict) else False
        manual_ip = str(payload.get("manual_ip") or "").strip() if isinstance(payload, dict) else ""
        device_found = device_index is not None

        if payload.get("camera_backend") == "gige" and device_found:
            self._set_lumo_status_text("상태: GigE 검색됨", "#3fb950")
        elif network and device_found:
            self._set_lumo_status_text("상태: 장치 확인됨", "#3fb950")
        elif manual_ip:
            self._set_lumo_status_text("상태: 수동 IP 사용", "#d29922")
        elif device_found:
            self._set_lumo_status_text("상태: 네트워크 미확인", "#f85149")
        elif network:
            self._set_lumo_status_text("상태: IP 확인됨", "#d29922")
        else:
            self._set_lumo_status_text("상태: 미확인", "#f85149")

        self._show_stream_device(network or {"ip_address": manual_ip}, device_index)
        self.lumo_connect_btn.setEnabled(connected)
        self.lumo_inference_btn.setEnabled(connected)
        self._refresh_camera_title()
        log(
            "[INFO] Lumo status: "
            f"network={network}, device_index={device_index}, devices={len(devices) if isinstance(devices, list) else 0}"
        )

    def on_lumo_status_error(self, message):
        if self._lumo_shutting_down or self.lumo_scan_worker is not None:
            return
        self._show_stream_device(None, None)
        self._set_lumo_status_text("상태: 확인 실패", "#f85149")
        self.lumo_connect_btn.setEnabled(False)
        self.lumo_inference_btn.setEnabled(False)
        log(f"[WARNING] Lumo status check failed: {message}")

    def _set_lumo_status_text(self, text, color):
        if not hasattr(self, "lumo_status_label"):
            return
        self.lumo_status_label.setText(text)
        self.lumo_status_label.setStyleSheet(f"color: {color}; font-size: 12px; font-weight: bold;")

    def _log_lumo_plc_ui_skip(self, key: str, message: str, *, interval_s: float = 2.0):
        now = time.time()
        last_logged = float(self._lumo_last_plc_ui_log.get(key, 0.0))
        if now - last_logged < float(interval_s):
            return
        self._lumo_last_plc_ui_log[key] = now
        log(message)

    def _enable_lumo_inference_monitoring_gate(self):
        if getattr(self.app, "monitoring_enabled", False):
            self._lumo_inference_monitoring_override = False
            return
        self.app.monitoring_enabled = True
        self._lumo_inference_monitoring_override = True
        log("[INFO] Lumo inference temporarily enabled monitoring gate")

    def _disable_lumo_inference_monitoring_gate(self):
        if not self._lumo_inference_monitoring_override:
            return
        self._lumo_inference_monitoring_override = False
        overall_running = hasattr(self, "start_all_btn") and not self.start_all_btn.isEnabled()
        if overall_running:
            log("[INFO] Lumo inference monitoring gate kept enabled by overall monitoring")
            return
        self.app.monitoring_enabled = False
        log("[INFO] Lumo inference temporarily disabled monitoring gate")

    def _start_lumo_scan_worker(self, *, frames=None, enable_inference=False):
        if self._lumo_shutting_down:
            return False
        if self.lumo_scan_worker is not None:
            return False
        hyper = self.app.config.get("camera_connection_config", {}).get("hyperspectral", {})
        if not hyper.get("enabled", True):
            self._set_lumo_status_text("상태: 초분광 사용 안 함", "#8b949e")
            return False
        if self.hyper_camera:
            self._refresh_camera_title()
            self.hyper_camera.set_hyperspectral_display_mode("inference" if enable_inference else "raw")
            self.hyper_camera.start_camera()
        self.lumo_connect_btn.setEnabled(False)
        self.lumo_inference_btn.setEnabled(False)
        self.lumo_check_btn.setEnabled(False)
        self._show_stream_device(None, None)
        self.lumo_stop_scan_btn.setEnabled(True)
        self.lumo_stop_scan_btn.setText("스트리밍 정지")
        self._set_lumo_status_text("상태: 스트리밍 준비", "#d29922")
        if self.hyper_camera and self.hyper_camera.inference_status_label:
            self.hyper_camera.inference_status_label.setText(
                "추론: 준비 중" if enable_inference else "화면: 원본"
            )

        snapshot = dict(self.app.config, equipment_mode=getattr(self.app, "equipment_mode", PLC))
        self.lumo_scan_worker = LumoStreamWorker(
            snapshot,
            frames=frames,
            enable_inference=enable_inference,
        )
        self.lumo_scan_worker.status_ready.connect(self.on_lumo_scan_status)
        self.lumo_scan_worker.device_ready.connect(self._show_stream_device)
        self.lumo_scan_worker.line_ready.connect(self.on_lumo_scan_line)
        self.lumo_scan_worker.line_batch_ready.connect(self.on_lumo_scan_line_batch)
        self.lumo_scan_worker.inference_line_received.connect(self.hyper_camera.note_frame)
        self.lumo_scan_worker.inference_ready.connect(self.on_lumo_inference_frame)
        self.lumo_scan_worker.inference_status_ready.connect(self.on_lumo_inference_status)
        self.lumo_scan_worker.scan_finished.connect(self.on_lumo_scan_finished)
        self.lumo_scan_worker.error_ready.connect(self.on_lumo_scan_error)
        self.lumo_scan_worker.finished.connect(self._on_lumo_scan_worker_finished)
        self.lumo_scan_worker.finished.connect(self.lumo_scan_worker.deleteLater)
        manager = getattr(getattr(self.app, "managers", None), "comm_manager", None)
        begin_session = getattr(manager, "begin_spectral_session", None)
        if enable_inference and not is_integrated(self.app) and callable(begin_session):
            begin_session(self.lumo_scan_worker.plc_session)
        self.lumo_scan_worker.start()
        return True

    def on_lumo_connect(self):
        self._start_lumo_scan_worker(enable_inference=False)

    def on_lumo_inference_connect(self):
        self._enable_lumo_inference_monitoring_gate()
        if not self._start_lumo_scan_worker(enable_inference=True):
            self._disable_lumo_inference_monitoring_gate()

    def on_lumo_stop_scan(self):
        worker = self.lumo_scan_worker
        is_inference = bool(getattr(worker, "enable_inference", False))
        if worker is not None and worker.isRunning():
            self.hyper_camera.begin_stop()
            self._set_lumo_status_text("상태: 정지 중", "#d29922")
            worker.stop()
        self.lumo_stop_scan_btn.setEnabled(False)
        if is_inference:
            self._disable_lumo_inference_monitoring_gate()

    def on_lumo_scan_status(self, message):
        if self._lumo_shutting_down or getattr(self.lumo_scan_worker, "_stop_requested", False):
            return
        self._set_lumo_status_text(f"상태: {message}", "#d29922")
        log(f"[INFO] 초분광 · {message}")

    def on_lumo_scan_line(self, info):
        if self._lumo_shutting_down:
            return
        if self.hyper_camera and self.hyper_camera.is_running:
            self.hyper_camera.process_hyperspectral_line(info)

    def on_lumo_scan_line_batch(self, info):
        if self._lumo_shutting_down:
            return
        if self.hyper_camera and self.hyper_camera.is_running:
            self.hyper_camera.process_hyperspectral_line_batch(info)

    def on_lumo_inference_frame(self, info):
        if self._lumo_shutting_down:
            return
        if not self.hyper_camera:
            self._log_lumo_plc_ui_skip(
                "no_hyper_camera",
                "[WARNING] Lumo PLC skip: hyper_camera unavailable",
            )
            return
        if not self.hyper_camera.is_running:
            self._log_lumo_plc_ui_skip(
                "hyper_camera_not_running",
                "[WARNING] Lumo PLC skip: hyper_camera is not running",
            )
            return

        is_object = info.get("inference_mode") == "foreground_first"
        integrated = is_integrated(self.app)
        if is_object or integrated or "window_index" in info:
            worker = self.lumo_scan_worker
            if (worker is None or worker._stop_requested or not worker.plc_session
                    or worker.plc_session.id != info.get("session_id")):
                return

        try:
            self.hyper_camera.process_hyperspectral_inference(info)
        except Exception as exc:
            log(f"[ERROR] Lumo inference display update failed: {exc}")

        if not is_object and "data_body" not in info:
            self._display_lumo_inference_payload(info)

        managers = getattr(self.app, "managers", None)
        comm_manager = getattr(managers, "comm_manager", None)
        if is_object:
            for obj in info["objects"]:
                self._increment_count("Others" if obj["class"] == "Unknown" else obj["class"])
            # Keep the object preview independent from PLC routing. Empty preview
            # batches must not advance the PLC window before a long object closes.
            accepted = [o for o in info["objects"] if o["classification"]["status"] == "classified"]
            if not accepted:
                return
            info = dict(info, objects=accepted, total_objects=len(accepted))
        if integrated:
            if not is_object and "data_body" in info:
                for obj in info["objects"]:
                    self._increment_count(obj["class"])
            # Integrated equipment has its own RGB/airknife path. Hyperspectral
            # results can preview timing, never schedule or drive an output.
            session = worker.plc_session
            if session.preview_only and info["objects"] and session.accept_window(info):
                for obj in info["objects"]:
                    try:
                        pulse = describe(obj, info["width"], info["height"], session.mirrored, session.calibration)
                    except (KeyError, TypeError, ValueError, OverflowError):
                        continue
                    state = session.offer(pulse, time.monotonic())
                    log(f"[일체형 좌표 {state}] {pulse.material} X={pulse.sensor_x} "
                        f"라인={pulse.start}-{pulse.end} 목표={pulse.target:.6f}")
            return
        processor = getattr(comm_manager, "process_lumo_inference_payload", None)
        if callable(processor):
            try:
                plc_payload = dict(info) if isinstance(info, dict) else info
                if "data_body" not in info:
                    plc_payload["_ui_consumed"] = True
                processor(plc_payload)
            except Exception as exc:
                log(f"[ERROR] Lumo PLC payload processing failed: {exc}")
        else:
            self._log_lumo_plc_ui_skip(
                "processor_unavailable",
                "[WARNING] Lumo PLC processor unavailable",
            )

    def _display_lumo_inference_payload(self, payload):
        if not isinstance(payload, dict):
            return
        objects = payload.get("objects", [])
        if not isinstance(objects, list):
            return
        frame_start = int(payload.get("frame_start", 0) or 0)
        for obj in objects:
            if not isinstance(obj, dict):
                continue
            classification = str(obj.get("class", "")).strip().upper()
            bbox = obj.get("bbox", [])
            if not classification or not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
                continue
            try:
                x, y, width, height = [int(value) for value in bbox]
                x0 = int(obj.get("x0", x))
                x1 = int(obj.get("x1_exclusive", x + width))
                start_frame = int(obj.get("start_frame", frame_start + y))
                end_frame = int(obj.get("end_frame", start_frame + height - 1))
            except (TypeError, ValueError):
                continue
            if x1 <= x0 or end_frame < start_frame:
                continue
            self.on_object_detected(
                {
                    "x0": x0,
                    "x1": x1,
                    "y0": y,
                    "y1": y + height,
                    "start_frame": start_frame,
                    "end_frame": end_frame,
                },
                classification,
            )

    def on_lumo_inference_status(self, message):
        if self._lumo_shutting_down:
            return
        if self.hyper_camera and self.hyper_camera.inference_status_label:
            self.hyper_camera.inference_status_label.setText(str(message))

    def on_lumo_scan_finished(self, payload):
        if self._lumo_shutting_down:
            return
        self._disable_lumo_inference_monitoring_gate()
        stopped = bool(payload.get("stopped")) if isinstance(payload, dict) else False
        self._set_lumo_status_text("상태: 스트리밍 정지" if stopped else "상태: 스트리밍 종료", "#66727f")
        if self.hyper_camera and self.hyper_camera.is_running:
            self.hyper_camera.stop_camera()
        self.lumo_connect_btn.setEnabled(True)
        self.lumo_inference_btn.setEnabled(True)
        self.lumo_stop_scan_btn.setEnabled(False)
        self.lumo_stop_scan_btn.setText("스트리밍 정지")
        if self.hyper_camera and self.hyper_camera.inference_status_label:
            self.hyper_camera.inference_status_label.setText("추론: 정지" if stopped else "추론: 종료")
        if isinstance(payload, dict):
            stats = payload.get("stream_stats") or {}
            log(
                "[INFO] Lumo stream finished: "
                f"frames={payload.get('frame_count')}, "
                f"timeouts={payload.get('timeout_frames')}, "
                f"stats={payload.get('stream_stats')}",
                ui_message=f"[INFO] 초분광 스트리밍 종료 · {payload.get('frame_count', 0)}라인 · "
                           f"수신 시간 초과 {payload.get('timeout_frames', 0)}회 · "
                           f"버퍼 누락 {stats.get('dropped_frames', 0)}라인",
            )
            self._show_stream_device(payload.get("network"), payload.get("device_index"))

    def on_lumo_scan_error(self, message):
        if self._lumo_shutting_down:
            return
        self._disable_lumo_inference_monitoring_gate()
        self._set_lumo_status_text("상태: 스트리밍 실패", "#f85149")
        if self.hyper_camera and self.hyper_camera.is_running:
            self.hyper_camera.stop_camera(failed=True)
        self.lumo_connect_btn.setEnabled(True)
        self.lumo_inference_btn.setEnabled(True)
        self.lumo_stop_scan_btn.setEnabled(False)
        self.lumo_stop_scan_btn.setText("스트리밍 정지")
        if self.hyper_camera and self.hyper_camera.inference_status_label:
            self.hyper_camera.inference_status_label.setText("추론: 중단")
        log(f"[ERROR] Lumo stream failed: {message}",
            ui_message=f"[ERROR] 초분광 스트리밍 실패 · {message}")
        title = "초분광 스트리밍"
        self.app.on_popup("warning", title, f"{title} 실패: {message}")

    def _on_lumo_status_worker_finished(self):
        self.lumo_status_worker = None

    def _on_lumo_scan_worker_finished(self):
        worker = self.sender()
        session = getattr(worker, "plc_session", None)
        manager = getattr(getattr(self.app, "managers", None), "comm_manager", None)
        finish_session = getattr(manager, "end_spectral_session", None)
        if session is not None and callable(finish_session):
            finish_session(session)
        if worker is self.lumo_scan_worker:
            self.lumo_check_btn.setEnabled(True)
            self._disable_lumo_inference_monitoring_gate()
            self.lumo_scan_worker = None

    def _create_rgb_cameras(self, parent_layout):
        """RGB 카메라 그리드"""
        rgb_layout = QVBoxLayout()
        rgb_layout.setContentsMargins(0, 0, 0, 0)
        rgb_layout.setSpacing(10)

        # rgb_layout.setMinimumHeight(0, 800)
        # rgb_layout.setStretch(0, 1)

        self.rgb_cameras = []
        cameras = [("RGB 카메라 1", 0)]
        if is_integrated(self.app):
            cameras.append(("RGB 카메라 2", 1))
            rgb_layout.setDirection(QVBoxLayout.LeftToRight)

        for name, camera_index in cameras:
            cam = CameraView(
                camera_id=f"rgb_{camera_index}",
                camera_name=name,
                camera_index=camera_index,
                app=self.app,
                ai_manager=self.ai_manager
            )
            rgb_layout.addWidget(cam)
            self.rgb_cameras.append(cam)

        parent_layout.addLayout(rgb_layout)

    def _create_statistics_box(self, legend_info_list):
        if not self.stats_frame:
            return
        old_layout = self.stats_frame.layout()
        clear_layout(old_layout)

        stats_frame_layout = QVBoxLayout()
        stats_frame_layout.setContentsMargins(8, 3, 8, 3)
        stats_frame_layout.setSpacing(0)

        # 플라스틱 종류별 카운트
        self.plastic_counts = {}
        # plastics = ["PET", "PE", "PP", "PS", "PVC", "기타"]
        # colors = ["#258FD0", "#1CB786", "#E43C3C", "#F5A50F", "#BE5EC3", "#878787"]

        for _info in legend_info_list:
            name = _info["Name"]
            color = _info["Color"]

            count_layout = QHBoxLayout()

            label = QLabel(name)
            label.setStyleSheet(
                f"""
                color: {color};
                font-size: 16px;
                font-weight: 500;
                """
            )
            count_layout.addWidget(label)

            count_layout.addStretch()

            count = QLabel("0")
            count.setStyleSheet(
                f"""
                color: {color};
                font-size: 16px;
                font-weight: 500;
                """
            )
            self.plastic_counts[name] = count
            count_layout.addWidget(count)

            stats_frame_layout.addLayout(count_layout, 1)

        # 총 처리량
        total_layout = QHBoxLayout()
        total_label = QLabel("총 처리량:")
        total_label.setStyleSheet(
            """
            color: #000000;
            font-size: 16px;
            font-weight: 500;
            """
        )
        total_layout.addWidget(total_label)

        total_layout.addStretch()

        self.total_count = QLabel("0")
        self.total_count.setStyleSheet(
            """
            color: #000000;
            font-size: 20px;
            font-weight: 500;
            """
        )
        total_layout.addWidget(self.total_count)

        stats_frame_layout.addLayout(total_layout, 1)

        # 리셋 버튼
        reset_btn = QPushButton("카운터 리셋")
        reset_btn.setObjectName("reset_btn")
        reset_btn.setMinimumHeight(40)
        reset_btn.setMaximumHeight(60)
        reset_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        reset_btn.clicked.connect(self.on_reset_counter)
        stats_frame_layout.addWidget(reset_btn, 2)

        self.stats_frame.setLayout(stats_frame_layout)

    def _create_statistics_panel(self, parent_layout):
        stats_layout = QVBoxLayout()
        stats_layout.setSpacing(0)
        stats_layout.setContentsMargins(0, 0, 0, 0)

        stats_title = QLabel("실시간 분류 통계")
        stats_title.setStyleSheet(
            """
            color: #000000;
            font-size: 16px;
            font-weight: medium;
            """
        )
        stats_layout.addWidget(stats_title)

        stats_layout.addSpacing(10)

        self.stats_frame = QFrame()
        self.stats_frame.setObjectName("stats_frame")
        stats_layout.addWidget(self.stats_frame, 1)
        self._create_statistics_box(DEFAULT_PLASTIC_LEGEND_INFO)

        parent_layout.addLayout(stats_layout)

    def _create_hyperspectral_camera(self, parent_layout):
        """초분광 카메라"""
        hyper_layout = QVBoxLayout()
        hyper_layout.setContentsMargins(0, 0, 0, 0)
        hyper_layout.setSpacing(0)
        self.hyper_camera = CameraView(
            "hyperspectral",
            "Specim FX",
            camera_index=0,
            app=self.app,
            ai_manager=None,
            is_hyperspectral=True
        )
        self.hyper_camera.reception_changed.connect(self._on_hyper_reception)
        hyper_layout.addWidget(self.hyper_camera)

        parent_layout.addLayout(hyper_layout)

    def on_start_all(self):
        """전체 시작"""
        if not self.start_all_btn.isEnabled():
            return
        log("모든 카메라 시작")
        self.app.on_monitoring_start()
        self.start_all_btn.setEnabled(False)
        self.app.on_popup("info", "전체 시작", "모니터링이 전체 시작되었습니다.")

        if self.ai_manager:
            self.ai_manager.start()

        rgb = self.app.config.get("camera_connection_config", {}).get("rgb_cameras", {})
        for camera in self.rgb_cameras:
            if rgb.get(str(camera.camera_index), {}).get("enabled", True):
                camera.start_camera()

        hyper = self.app.config.get("camera_connection_config", {}).get("hyperspectral", {})
        if hyper.get("enabled", True):
            if self._is_lumo_runtime_mode():
                self._start_lumo_scan_worker()
            elif self.hyper_camera:
                self.hyper_camera.start_camera()

    def on_stop_all(self):
        """전체 정지"""
        if not self.start_all_btn.isEnabled() or self._is_lumo_worker_running():
            log("모든 카메라 정지")
            self.app.on_monitoring_stop()
            self.start_all_btn.setEnabled(True)
            self.app.on_popup("info", "전체 정지", "모니터링이 전체 정지되었습니다.")
            if self.ai_manager:
                self.ai_manager.stop()

            for camera in self.rgb_cameras:
                camera.stop_camera()

            if self._is_lumo_worker_running():
                self.on_lumo_stop_scan()

            if self.hyper_camera:
                self.hyper_camera.stop_camera()

    def on_hypercam_updated(self, info):
        """초분광 카메라 스트리밍 출력"""
        if self.hyper_camera and self.hyper_camera.is_running:
            self.hyper_camera.process_hyperspectral_line(info)

    def on_object_detected(self, info, classification):
        """물체 감지됨"""
        if self.hyper_camera and self.hyper_camera.is_running and self.hyper_camera.img_data:
            payload = dict(info)
            payload["classification"] = classification
            self.hyper_camera.img_data.overlay_info.append(payload)

            self._increment_count(classification)

    def _increment_count(self, classification):
        count_label = self.plastic_counts.get(classification)
        if count_label is None and classification in {"HDPE", "LDPE"}:
            count_label = self.plastic_counts.get("PE")
        if count_label is None:
            self._log_lumo_plc_ui_skip(
                f"missing_counter:{classification}",
                f"[WARNING] classification counter unavailable: {classification}",
                interval_s=5.0,
            )
        else:
            cur_count = int(count_label.text())
            count_label.setText(f"{cur_count+1}")

        if self.total_count is not None:
            total_count = int(self.total_count.text())
            self.total_count.setText(f"{total_count+1}")

    # def update_cameras(self):
    #     """카메라 프레임 업데이트"""
    #     # RGB 카메라들 업데이트
    #     for camera in self.rgb_cameras:
    #         camera.update_frame()

    def on_snapshot(self):
        """스냅샷"""
        if not self.start_all_btn.isEnabled():
            log("스냅샷 저장")
            # TODO: 현재 프레임 저장
            self.app.on_popup("info", "스냅샷", "스냅샷이 저장되었습니다.")

    def on_record(self, checked):
        """녹화"""
        if not self.start_all_btn.isEnabled():
            if checked:
                self.record_btn.setText("녹화 중지")
                log("녹화 시작")
                # TODO: 녹화 시작
                self.app.on_popup("info", "녹화 시작", "녹화가 시작되었습니다.")
            else:
                self.record_btn.setText("녹화 시작")
                log("녹화 중지")
                # TODO: 녹화 중지
                self.app.on_popup("info", "녹화 중지", "녹화가 중지되었습니다.")

    def on_reset_counter(self):
        """카운터 리셋"""
        log("분류 카운터 리셋")
        for count_label in getattr(self, "plastic_counts", {}).values():
            count_label.setText("0")
        if self.total_count is not None:
            self.total_count.setText("0")
        # TODO: 실제 카운터 리셋
        self.app.on_popup("info", "카운터 리셋", "카운터가 리셋되었습니다.")

    def _on_set_sequence(self):
        if self.app.use_air_sequence:
            log("배출 제어 순서 사용 도중에는 순서를 변경할 수 없습니다.")
            self.app.on_popup("warning", "경고", "배출 제어 순서 사용 도중에는 순서를 변경할 수 없습니다.")
            return

        air_pattern = self.sequence_edit.text()
        self.app.config["air_sequence"] = [int(c) for c in air_pattern] if air_pattern else []
        self.app.set_air_sequence_index()
        if self.app.config['air_sequence']:
            log(f"배출 제어 순서 저장됨. {self.app.config['air_sequence']}")
            self.app.on_popup("info", "설정", f"배출 제어 순서 저장됨. {self.app.config['air_sequence']}")
        else:
            self.app.on_popup("warning", "경고", "배출 순서 제어의 값을 확인해 주세요. (1~3의 값 연속 입력 가능)")

    def _on_use_sequence(self, onoff):
        _pattern = self.app.config.get("air_sequence", [])
        if onoff and not _pattern:
            log("지정된 배출 제어 순서가 없습니다.")
            self.app.on_popup("warning", "경고", "지정된 배출 제어 순서가 없습니다.")
            self.toggle_btn.setChecked(False)
            return

        state = "사용" if onoff else "미사용"
        self.toggle_btn.setText(state)
        self.app.use_air_sequence = onoff
        log(f"배출 제어 순서 {state}")
        self.app.on_popup("info", "알림", f"배출 제어 순서 {state}")

    def on_legend_info(self, legend_info_list):
        """재질 별 범례 설정"""
        self._create_statistics_box(legend_info_list)

    def update_values(self, values):
        """모니터링 값 업데이트"""
        # if len(values) >= 8:
        #     # 인버터 상태 업데이트
        #     self.freq_value.setText(f"{values[3]:.2f}")
        #     self.current_value.setText(f"{values[2]:.1f}")
        #     self.voltage_value.setText(f"{values[4]}")
        #     self.power_value.setText(f"{values[6]:.1f}")

        #     # 운전상태 업데이트
        #     status = values[7]
        #     if status & (1 << 0):
        #         status_text, color = "정지", "#6e7681"
        #     elif status & (1 << 1):
        #         status_text, color = "정방향", "#3fb950"
        #     elif status & (1 << 2):
        #         status_text, color = "역방향", "#58a6ff"
        #     elif status & (1 << 3):
        #         status_text, color = "Fault", "#f85149"
        #     elif status & (1 << 4):
        #         status_text, color = "가속중", "#d29922"
        #     elif status & (1 << 5):
        #         status_text, color = "감속중", "#d29922"
        #     else:
        #         status_text, color = "알 수 없음", "#6e7681"

        #     self.status_value.setText(status_text)
        #     self.status_value.setStyleSheet(
        #         f"""
        #         color: {color};
        #         font-size: 16px;
        #         font-weight: bold;
        #         """
        #     )

    def apply_styles(self):
        """스타일시트 적용"""
        self.side_widget.setStyleSheet(
            """
            /* 사이드바 제목 */
            #side_title_label {
                color: #000000;
                font-size: 16px;
                font-weight: 500;
            }
            """
        )
        self.main_widget.setStyleSheet(
            """
            /* 스크롤바 */
            QScrollArea {
                border: none;
                background-color: transparent;
            }

            QScrollBar:vertical {
                border: none;
                background: #F3F4F6;
                width: 5px;
                margin: 0px;
            }

            QScrollBar::handle:vertical {
                background: #E2E2E2;
                min-height: 20px;
                border-radius: 5px;
            }

            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }

            #scroll_content {
                background-color: transparent;
            }

            #control_box {
                background-color: #FAFAFA;
                border: 1px solid #E2E2E2;
                border-radius: 7px;
            }

            #camera_view {
                background-color: transparent;
                border: none;
            }

            #camera_title {
                color: #000000;
                font-size: 16px;
                font-weight: 500;
            }

            #camera_status {
                color: #616161;
                font-size: 14px;
                font-weight: normal;
            }

            #stats_frame {
                background-color: #FAFAFA;
                border: 1px solid #E2E2E2;
                border-radius: 7px;
                padding: 6px;
            }

            #combo_box {
                background-color: #FFFFFF;
                border: 1px solid #D4D4D4;
                border-radius: 4px;
                padding: 5px 10px;
                color: #4B4B4B;
            }

            #combo_box:hover {
                border-color: #58a6ff;
            }

            #combo_box::drop-down {
                border: none;
            }

            #combo_box QAbstractItemView {
                background-color: #FFFFFF;
                border: 1px solid #D4D4D4;
                color: #4B4B4B;
                selection-background-color: #FFFFFF;
            }

            #control_btn_start {
                background-color: #353535;
                color: #FFFFFF;
                border: none;
                border-radius: 4px;
                font-size: 16px;
                font-weight: 500;
            }

            #control_btn_start:hover {
                background-color: #555555;
            }

            #control_btn_stop {
                background-color: #FF2427;
                color: #FFFFFF;
                border: none;
                border-radius: 4px;
                font-size: 16px;
                font-weight: 500;
            }

            #control_btn_stop:hover {
                background-color: #FF6467;
            }

            #control_btn_record {
                background-color: #2DB591;
                color: #FFFFFF;
                border: none;
                border-radius: 4px;
                font-size: 16px;
                font-weight: 500;
            }

            #control_btn_record:hover {
                background-color: #45CAA6;
            }

            #control_btn_record:checked {
                background-color: #FF2427;
            }

            #control_btn_snapshot {
                background-color: #54B9DE;
                color: #FFFFFF;
                border: none;
                border-radius: 4px;
                font-size: 16px;
                font-weight: 500;
            }

            #control_btn_snapshot:hover {
                background-color: #64C9EE;
            }

            #reset_btn {
                background-color: #E6E6E6;
                border: none;
                border-radius: 4px;
                color: #000000;
                font-size: 16px;
                font-weight: 500;
            }

            #reset_btn:hover {
                background-color: #8b949e;
            }

            #input_field {
                background-color: #FFFFFF;
                border: 1px solid #D4D4D4;
                border-radius: 4px;
                padding: 10;
                color: #000000;
                font-size: 14px;
                font-weight: normal;
            }

            #input_field:focus {
                border-color: #AAAAAA;
            }

            #setting_btn {
                background-color: #161b22;
                color: #FFFFFF;
                border: 2px solid #30363d;
                border-radius: 4px;
                font-size: 16px;
                font-weight: 500;
            }

            #setting_btn:hover {
                background-color: #21262d;
                border-color: #58a6ff;
            }

            #toggle_btn {
                background-color: #238636;
                border: none;
                border-radius: 4px;
                color: #FFFFFF;
                font-size: 16px;
                font-weight: 500;
            }

            #toggle_btn:checked {
                background-color: #238636;
                border-color: #2ea043;
            }

            #toggle_btn:!checked {
                background-color: #6e7681;
                border-color: #8b949e;
            }

            #toggle_btn:hover {
                opacity: 0.8;
            }
            """
        )
