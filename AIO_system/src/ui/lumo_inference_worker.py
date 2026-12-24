"""Dedicated bounded worker for live Lumo inference."""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from typing import Any

import numpy as np
from PySide6.QtCore import QThread, Signal

from src.module.lumo_live_pipeline import LumoInferenceWindow, map_bbox_to_frame_location


class LumoInferenceProcessor:
    def __init__(self, *, model, params, calibration_context, monotonic=time.monotonic):
        from runtime.calibration import prepare_runtime_calibration

        self.model = model
        self.params = params
        self.calibration = prepare_runtime_calibration(calibration_context)
        self.monotonic = monotonic

    def process(self, window: LumoInferenceWindow) -> dict[str, object]:
        from runtime.objectizer import objectize_class_map
        from runtime.pixel_inference import infer_pixel_map_from_probabilities

        started = float(self.monotonic())
        inference_cube = self.calibration.apply(window.cube)
        params = self.params
        pixel_result = infer_pixel_map_from_probabilities(
            model=self.model,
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
            timestamps_s=np.asarray(window.timestamps_monotonic_s, dtype=np.float64),
        )
        objects = []
        objects_per_class: dict[str, int] = {}
        for item in object_result.objects:
            location = map_bbox_to_frame_location(window, item.bbox_xywh)
            class_name = str(item.class_name)
            objects_per_class[class_name] = objects_per_class.get(class_name, 0) + 1
            objects.append(
                {
                    "class": class_name,
                    "confidence": float(item.object_confidence),
                    "bbox": [int(value) for value in item.bbox_xywh],
                    "x0": location.x0,
                    "x1_exclusive": location.x1_exclusive,
                    "start_frame": location.start_frame,
                    "end_frame": location.end_frame,
                    "center_frame": location.center_frame,
                    "center_timestamp_monotonic_s": location.center_timestamp_monotonic_s,
                }
            )
        completed = float(self.monotonic())
        return {
            "session_id": window.session_id,
            "window_index": window.window_index,
            "frame_start": window.frame_numbers[0],
            "frame_end": window.frame_numbers[-1],
            "captured_at_monotonic_s": window.timestamps_monotonic_s[-1],
            "completed_at_monotonic_s": completed,
            "inference_latency_s": max(0.0, completed - started),
            "width": int(window.cube.shape[2]),
            "height": int(window.cube.shape[0]),
            "total_objects": len(objects),
            "objects_per_class": objects_per_class,
            "objects": objects,
        }


class LumoInferenceWorker(QThread):
    result_ready = Signal(object)
    health_ready = Signal(object)
    overrun_ready = Signal(object)
    error_ready = Signal(str)

    def __init__(self, *, processor: Any, queue_max_windows: int = 4):
        super().__init__()
        self.processor = processor
        self.capacity = max(1, int(queue_max_windows))
        self._queue: queue.Queue[LumoInferenceWindow] = queue.Queue(maxsize=self.capacity)
        self._stop_requested = threading.Event()
        self._accepting = threading.Event()
        self._accepting.set()
        self._drain = False
        self._overrun_sessions: set[str] = set()
        self._latencies: deque[float] = deque(maxlen=50)
        self._started_at = time.monotonic()
        self._completed = 0

    def submit(self, window: LumoInferenceWindow) -> bool:
        if not self._accepting.is_set() or window.session_id in self._overrun_sessions:
            return False
        try:
            self._queue.put_nowait(window)
            return True
        except queue.Full:
            self._overrun_sessions.add(window.session_id)
            self._accepting.clear()
            self.overrun_ready.emit(
                {
                    "session_id": window.session_id,
                    "capacity": self.capacity,
                    "queue_depth": self._queue.qsize(),
                    "oldest_age_s": 0.0,
                }
            )
            return False

    def stop_accepting(self) -> None:
        self._accepting.clear()

    def stop(self, *, drain: bool = False) -> None:
        self._drain = bool(drain)
        self.stop_accepting()
        self._stop_requested.set()
        if not drain:
            while True:
                try:
                    self._queue.get_nowait()
                    self._queue.task_done()
                except queue.Empty:
                    break

    def queue_depth(self) -> int:
        return self._queue.qsize()

    def run(self) -> None:
        while True:
            if self._stop_requested.is_set() and (not self._drain or self._queue.empty()):
                return
            try:
                window = self._queue.get(timeout=0.05)
            except queue.Empty:
                continue
            try:
                started = time.monotonic()
                result = self.processor.process(window)
                latency = time.monotonic() - started
                self._latencies.append(latency)
                self._completed += 1
                if (
                    (not self._stop_requested.is_set() or self._drain)
                    and window.session_id not in self._overrun_sessions
                ):
                    self.result_ready.emit(result)
                    elapsed = max(1e-9, time.monotonic() - self._started_at)
                    self.health_ready.emit(
                        {
                            "session_id": window.session_id,
                            "queue_depth": self._queue.qsize(),
                            "latest_latency_s": latency,
                            "p95_latency_s": float(np.percentile(self._latencies, 95)),
                            "inference_windows_per_s": self._completed / elapsed,
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                if not self._stop_requested.is_set():
                    self.error_ready.emit(str(exc))
            finally:
                self._queue.task_done()
