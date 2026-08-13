from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

SELECTED_MODEL = Path(
    r"C:\Users\withwe\srccode\RTC2PLC\AIO_system\src\AI\model"
) / "20260625T084252Z-extra-trees-raw-model.pkl"
SCREENSHOT_PATH = PROJECT_ROOT / "log" / "fx17e-extra-trees-live.png"
CAMERA_SCREENSHOT_PATH = PROJECT_ROOT / "log" / "fx17e-extra-trees-camera.png"
EVIDENCE_PATH = PROJECT_ROOT / "log" / "fx17e-extra-trees-live.json"


class DemoCommManager:
    """Record the UI inference boundary without starting PLC communication."""

    def __init__(self, _app: Any) -> None:
        self.inference_payloads: list[dict[str, object]] = []

    def start(self) -> None:
        return None

    def process_lumo_inference_payload(self, payload: object) -> None:
        data = dict(payload) if isinstance(payload, dict) else {}
        self.inference_payloads.append(
            {
                "frame_start": data.get("frame_start"),
                "frame_end": data.get("frame_end"),
                "total_objects": data.get("total_objects"),
                "objects_per_class": data.get("objects_per_class"),
            }
        )

    def quit(self) -> None:
        return None

    def join(self, timeout: float | None = None) -> None:
        del timeout

    def is_alive(self) -> bool:
        return False


def _serializable_scan_result(payload: object) -> dict[str, object]:
    if not isinstance(payload, dict):
        return {}
    return {
        "frame_count": payload.get("frame_count"),
        "status": payload.get("status"),
        "stopped": payload.get("stopped"),
        "network": payload.get("network"),
        "device_index": payload.get("device_index"),
        "timeout_frames": payload.get("timeout_frames"),
        "stream_stats": payload.get("stream_stats"),
    }


def main() -> int:
    if not SELECTED_MODEL.is_file():
        print(f"Selected model does not exist: {SELECTED_MODEL}", file=sys.stderr)
        return 2

    SCREENSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
    SCREENSHOT_PATH.unlink(missing_ok=True)
    CAMERA_SCREENSHOT_PATH.unlink(missing_ok=True)
    EVIDENCE_PATH.unlink(missing_ok=True)

    import app as app_module
    from PySide6.QtCore import QTimer

    app_module.CommManager = DemoCommManager
    runtime = app_module.App()
    page = runtime.camera_manager
    comm_manager = runtime.managers.comm_manager

    hyperspectral = runtime.config["camera_connection_config"]["hyperspectral"]
    hyperspectral["connection_mode"] = "breeze"
    hyperspectral["camera"].update(
        {
            "band_count": 224,
            "spatial_width": 640,
            "integration_time_us": 5000,
            "line_rate_hz": 100.0,
            "rgb_bands": [32, 96, 160],
        }
    )
    hyperspectral["lumo"].update(
        {
            "sdk_root": r"C:\Program Files (x86)\Specim\SDKs\SpecSensor\2020_519",
            "sdk_version": "2020-519",
            "auto_from_local_network": False,
            "interface_name": "이더넷",
            "mac_address": "70-F8-E7-B0-11-1B",
            "ip_address": "169.254.97.250",
            "device_index": 2,
            "grab_timeout_ms": 5000,
            "initialize_timeout_s": 60.0,
            "skip_scan": False,
            "provider_mode": "native",
        }
    )
    hyperspectral["inference"].update(
        {
            "enabled": True,
            "model_bundle_path": "",
            "model_source": "model_file",
            "model_path": str(SELECTED_MODEL),
            "model_input_kind": "raw",
            "reference_required": False,
            "reference_paths": {},
            "use_bundle_runtime_params": False,
        }
    )
    runtime._save_config()

    state: dict[str, Any] = {
        "inference_payloads": [],
        "display_payload": {},
        "inference_status_messages": [],
        "scan_result": {},
        "errors": [],
        "popups": [],
        "screenshot_saved": False,
        "camera_screenshot_saved": False,
        "capture_requested": False,
        "timed_out": False,
        "worker_finished": False,
    }

    def record_popup(popup_type: str, title: str, message: str) -> None:
        state["popups"].append(
            {"type": str(popup_type), "title": str(title), "message": str(message)}
        )

    runtime.on_popup = record_popup

    def build_evidence() -> dict[str, object]:
        inference_payloads = state["inference_payloads"]
        display_payload = state["display_payload"]
        if not display_payload and inference_payloads:
            display_payload = inference_payloads[0]
        pixel_summary = (
            display_payload.get("pixel_summary", {}) if isinstance(display_payload, dict) else {}
        )
        if not isinstance(pixel_summary, dict):
            pixel_summary = {}
        stream_result = state["scan_result"]
        model_ready_messages = [
            message
            for message in state["inference_status_messages"]
            if SELECTED_MODEL.name in message
        ]
        return {
            "selected_model": str(SELECTED_MODEL),
            "selected_model_filename": SELECTED_MODEL.name,
            "sdk_root": hyperspectral["lumo"]["sdk_root"],
            "sdk_version": hyperspectral["lumo"]["sdk_version"],
            "exposure_time_us": hyperspectral["camera"]["integration_time_us"],
            "line_rate_hz": hyperspectral["camera"]["line_rate_hz"],
            "model_input_kind": hyperspectral["inference"]["model_input_kind"],
            "inference_payload_count": len(inference_payloads),
            "plc_intercept_count": len(comm_manager.inference_payloads),
            "model_ready_messages": model_ready_messages,
            "inference_status_messages": list(state["inference_status_messages"]),
            "lumo_status_text": page.lumo_status_label.text(),
            "inference_status_text": page.hyper_camera.inference_status_label.text(),
            "class_names": pixel_summary.get("class_names", []),
            "captured_total_objects": (
                display_payload.get("total_objects") if isinstance(display_payload, dict) else None
            ),
            "captured_objects_per_class": (
                display_payload.get("objects_per_class") if isinstance(display_payload, dict) else None
            ),
            "captured_frame_start": (
                display_payload.get("frame_start") if isinstance(display_payload, dict) else None
            ),
            "captured_frame_end": (
                display_payload.get("frame_end") if isinstance(display_payload, dict) else None
            ),
            "captured_width": (
                display_payload.get("width") if isinstance(display_payload, dict) else None
            ),
            "captured_height": (
                display_payload.get("height") if isinstance(display_payload, dict) else None
            ),
            "scan_result": stream_result,
            "screenshot_path": str(SCREENSHOT_PATH),
            "screenshot_saved": bool(state["screenshot_saved"]),
            "camera_screenshot_path": str(CAMERA_SCREENSHOT_PATH),
            "camera_screenshot_saved": bool(state["camera_screenshot_saved"]),
            "worker_finished": bool(state["worker_finished"]),
            "timed_out": bool(state["timed_out"]),
            "errors": list(state["errors"]),
            "popups": list(state["popups"]),
            "plc_boundary": "DemoCommManager only; no external PLC communication started",
        }

    def acceptance_ok(evidence: dict[str, object]) -> bool:
        scan_result = evidence.get("scan_result", {})
        if not isinstance(scan_result, dict):
            scan_result = {}
        stream_stats = scan_result.get("stream_stats", {})
        if not isinstance(stream_stats, dict):
            stream_stats = {}
        classes = set(str(item) for item in evidence.get("class_names", []))
        return all(
            (
                evidence.get("selected_model_filename") == SELECTED_MODEL.name,
                evidence.get("exposure_time_us") == 5000,
                int(evidence.get("inference_payload_count", 0)) >= 1,
                int(evidence.get("plc_intercept_count", 0)) >= 1,
                bool(evidence.get("model_ready_messages")),
                classes == {"HDPE", "PP", "PS", "background"},
                bool(evidence.get("screenshot_saved")),
                bool(evidence.get("camera_screenshot_saved")),
                bool(evidence.get("worker_finished")),
                not bool(evidence.get("timed_out")),
                not bool(evidence.get("errors")),
                int(scan_result.get("timeout_frames") or 0) == 0,
                int(stream_stats.get("dropped_frames") or 0) == 0,
            )
        )

    def finish_event_loop() -> None:
        evidence = build_evidence()
        EVIDENCE_PATH.write_text(
            json.dumps(evidence, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
        state["accepted"] = acceptance_ok(evidence)
        runtime.qt_app.exit(0 if state["accepted"] else 1)

    def on_worker_finished() -> None:
        state["worker_finished"] = True
        QTimer.singleShot(250, finish_event_loop)

    def on_scan_finished(payload: object) -> None:
        state["scan_result"] = _serializable_scan_result(payload)

    def on_worker_error(message: str) -> None:
        state["errors"].append(str(message))

    def capture_and_stop() -> None:
        runtime.qt_app.processEvents()
        pixmap = runtime.ui.grab()
        state["screenshot_saved"] = bool(
            not pixmap.isNull() and pixmap.save(str(SCREENSHOT_PATH), "PNG")
        )
        camera_pixmap = page.hyper_camera.grab()
        state["camera_screenshot_saved"] = bool(
            not camera_pixmap.isNull()
            and camera_pixmap.save(str(CAMERA_SCREENSHOT_PATH), "PNG")
        )
        page.on_lumo_stop_scan()

    def on_inference(payload: object) -> None:
        if isinstance(payload, dict):
            state["inference_payloads"].append(dict(payload))
        if state["capture_requested"]:
            return
        if not isinstance(payload, dict) or int(payload.get("total_objects") or 0) <= 0:
            return
        state["display_payload"] = dict(payload)
        state["capture_requested"] = True
        QTimer.singleShot(100, capture_and_stop)

    def start_inference() -> None:
        if not page.lumo_inference_btn.isEnabled():
            state["errors"].append("추론 스트리밍 button is disabled")
            finish_event_loop()
            return

        page.lumo_inference_btn.click()
        worker = page.lumo_scan_worker
        if worker is None:
            state["errors"].append("Lumo inference worker was not created")
            finish_event_loop()
            return

        state["worker"] = worker
        worker.inference_ready.connect(on_inference)
        worker.inference_status_ready.connect(
            lambda message: state["inference_status_messages"].append(str(message))
        )
        worker.scan_finished.connect(on_scan_finished)
        worker.error_ready.connect(on_worker_error)
        worker.finished.connect(on_worker_finished)

    def on_timeout() -> None:
        if state["worker_finished"]:
            return
        state["timed_out"] = True
        state["errors"].append("45-second demonstration timeout")
        page.on_lumo_stop_scan()
        QTimer.singleShot(7000, finish_event_loop)

    runtime.ui.children_widget.main_tab.setCurrentIndex(1)
    runtime.ui.showMaximized()
    runtime.ui.raise_()
    runtime.ui.activateWindow()
    QTimer.singleShot(1000, start_inference)
    QTimer.singleShot(45000, on_timeout)

    exit_code = runtime.qt_app.exec()
    try:
        page.shutdown()
        runtime.quit()
    finally:
        runtime.ui.hide()

    print(EVIDENCE_PATH.read_text(encoding="utf-8"))
    return int(exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
