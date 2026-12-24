"""Offline AIO window regression tests. No physical device or PLC connection."""
import importlib.util
import sys
import time
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from test_specim_connection import monitoring, qt
from PySide6.QtCore import QObject, Signal
from src.module.specim_gige.base import CameraSettings, LineFrame
from src.ui.page.settings import camera_tab
from src.utils.config_util import build_default_camera_connection_config
from src.utils.logger import Logger, log


class RGBSource(QObject):
    frame_ready = Signal(object)
    error_occurred = Signal(str)
    finished = Signal()
    current_fps = 25

    def __init__(self, **kwargs):
        super().__init__()

    def start(self):
        pass

    def stop(self):
        self.finished.emit()

    def wait(self, timeout):
        return True

    def isRunning(self):
        return False


@pytest.fixture
def window(qt, monitoring, monkeypatch):
    # Only the camera drivers, AI engine, network enumeration and app I/O are external.
    monkeypatch.setattr(monitoring, "BatchAIManager", Mock())
    monkeypatch.setattr(monitoring, "CameraThread", RGBSource)
    monkeypatch.setattr(camera_tab.CameraTab, "_refresh_interfaces", lambda self: None)
    monkeypatch.setitem(sys.modules, "src.ui.page.monitoring_page", monitoring)
    src = Path(camera_tab.__file__).parents[2] / "main_window.py"
    spec = importlib.util.spec_from_file_location("src.ui.offline_window", src)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    config = dict(
        camera_connection_config=build_default_camera_connection_config(),
        servo_config={f"servo_{i}": dict(position=[[0, 0]] * 6, jog_speed=0, inch_distance=0)
                      for i in range(2)},
        inverter_config={f"inverter_00{i}": [0, 1, 1] for i in range(1, 7)},
        airknife_config={f"airknife_{i}": dict(timing=0, duration=100) for i in range(1, 4)},
    )
    app = SimpleNamespace(config=config, on_popup=Mock(), use_air_sequence=False,
                          on_small_material_cross=Mock(), airknife_on=Mock(), blow_block=Mock(),
                          monitoring_enabled=False, is_reload=False, quit=Mock())
    monkeypatch.setattr(Logger, "_log_callback", None)
    monkeypatch.setattr(Logger, "_last_logs", {})
    win = app.ui = module.MainWindow(app)
    app.on_log = lambda message, level="info": win.signals.log_updated.emit(message, level)
    qt.processEvents()
    yield win
    win.pages.monitoring_page.shutdown()
    win.close()
    win.deleteLater()
    qt.processEvents()


def test_logs_from_worker_and_plc_reach_real_tab_once(window, qt):
    tab = window.pages.logs_page.log_tab
    def send():
        log("[PLC 모의] PP large X=398/1024")
        log("[INFO] 장비 <FX10+> & 연결")
    worker = Thread(target=send)
    worker.start()
    worker.join()
    qt.processEvents()
    text = tab.log_text.toPlainText()
    assert text.count("PP large X=398/1024") == 1
    assert "장비 <FX10+> & 연결" in text


def test_log_level_buttons_filter_history_and_new_messages(window, qt):
    tab = window.pages.logs_page.log_tab
    window.app.on_log("ready", "info")
    window.app.on_log("lost", "WARNING")
    window.app.on_log("broken", "ERROR")
    tab.level_warning.click()
    window.app.on_log("hidden", "info")
    window.app.on_log("late", "warning")
    qt.processEvents()
    text = tab.log_text.toPlainText()
    assert "lost" in text and "late" in text and "ready" not in text and "hidden" not in text
    tab.level_error.click()
    assert "broken" in tab.log_text.toPlainText() and "lost" not in tab.log_text.toPlainText()
    tab.level_all.click()
    assert tab.log_text.toPlainText().count("ready") == 1
    tab.clear_log()
    tab.level_info.click()
    assert not tab.log_text.toPlainText()


def test_plc_tags_route_to_their_log_levels(window, qt):
    tab = window.pages.logs_page.log_tab
    log("[PLC 오류] P088")
    log("[PLC 기한 초과] HDPE")
    log("[PLC 모의] PP")
    qt.processEvents()
    for button, wanted in [(tab.level_error, "P088"), (tab.level_warning, "HDPE"), (tab.level_info, "PP")]:
        button.click()
        text = tab.log_text.toPlainText()
        assert wanted in text and text.count("[PLC ") == 1


def test_idle_and_discovery_are_not_frame_reception(window):
    page = window.pages.monitoring_page
    page.on_lumo_status_ready(dict(connected=True, camera_backend="gige", device_index="FX10+",
                                   network={"ip_address": "192.0.2.19"}))
    assert "검색됨" in page.lumo_status_label.text()
    for view in (page.hyper_camera, *page.rgb_cameras):
        assert view.status.text() == "대기"
    page.on_lumo_status_error("offline")
    assert "실패" in page.lumo_status_label.text()
    assert page.hyper_camera.status.text() != "연결됨"


def test_rgb_connects_on_frame_and_rejects_old_frames_after_restart(window, qt):
    view = window.pages.monitoring_page.rgb_cameras[0]
    view.start_camera()
    assert view.status.text() == "수신 대기"
    old = view.camera_thread
    pixels = np.zeros((24, 32, 3), np.uint8)
    old.frame_ready.emit(pixels)
    qt.processEvents()
    assert view.status.text() == "연결됨"
    view.stop_camera()
    assert view.status.text() == "정지"
    view.start_camera()
    old.frame_ready.emit(pixels)
    old.error_occurred.emit("stale")
    qt.processEvents()
    assert view.status.text() == "수신 대기" and view.is_running
    view.camera_thread.frame_ready.emit(pixels)
    view.camera_thread.finished.emit()
    qt.processEvents()
    assert view.status.text() == "연결 끊김" and not view.is_running


def test_rgb_error_and_late_frame_dont_turn_green(window, qt):
    view = window.pages.monitoring_page.rgb_cameras[0]
    view.start_camera()
    source = view.camera_thread
    source.error_occurred.emit("open failed")
    source.frame_ready.emit(np.zeros((6, 8, 3), np.uint8))
    source.finished.emit()
    qt.processEvents()
    assert view.status.text() == "오류"
    assert not view.is_running


def test_breeze_waits_for_valid_line_and_recovers_after_stall(window, qt):
    page = window.pages.monitoring_page
    view = page.hyper_camera
    view.start_camera()
    page.on_hypercam_updated(dict(frame_number=1, width=640, data_body=b""))
    assert view.status.text() == "수신 대기"
    line = dict(frame_number=2, width=640, data_body=bytes(640))
    page.on_hypercam_updated(line)
    assert view.status.text() == "연결됨"
    view._frame_timeout.timeout.emit()
    assert view.status.text() == "수신 지연"
    page.on_hypercam_updated(line)
    assert view.status.text() == "연결됨"
    view.stop_camera()
    page.on_hypercam_updated(line)
    assert view.status.text() == "정지"


def test_inference_waits_for_valid_image_and_error_clears_connection(window):
    page = window.pages.monitoring_page
    view = page.hyper_camera
    view.set_hyperspectral_display_mode("inference")
    view.start_camera()
    view.process_hyperspectral_inference(dict(width=640, height=2, data_body=b""))
    assert view.status.text() == "수신 대기"
    view.process_hyperspectral_inference(dict(width=640, height=2, data_body=bytes(3840)))
    assert view.status.text() == "연결됨"
    page.on_lumo_scan_error("stream lost")
    assert not view.is_running and view.status.text() == "오류"
    assert "실패" in page.lumo_status_label.text()


def wait_until(qt, condition):
    limit = time.monotonic() + 6
    while time.monotonic() < limit:
        qt.processEvents()
        if condition():
            return
        time.sleep(.005)
    pytest.fail("Timed out waiting for camera state")


def test_stream_does_not_claim_connection_before_data_or_after_stop(window, monitoring, qt, monkeypatch):
    page = window.pages.monitoring_page
    view = page.hyper_camera
    cfg = window.app.config["camera_connection_config"]["hyperspectral"]
    cfg.update(camera_backend="gige", connection_mode="spectral_runtime", camera_model="fx17e")
    waiting, allow = Event(), Event()

    def frames(max_frames, stop_event):
        waiting.set()
        allow.wait(4)
        for i in range(20):
            if stop_event.is_set():
                return
            yield LineFrame(i, time.monotonic(), np.zeros((224, 640), np.uint16))
            time.sleep(.02)

    source = SimpleNamespace(settings=CameraSettings(**cfg["camera"]),
                             frames_with_cancellation=frames, get_stream_lineage=lambda **kw: {},
                             get_status=lambda: dict(model="FX17e", ip_address="192.0.2.1",
                                                     interface_name="test"), close=Mock(),
                             request_stream_stop=Mock(), request_stop=Mock())
    monkeypatch.setattr(monitoring, "open_gige_camera", lambda payload: source)
    page.on_lumo_connect()
    try:
        wait_until(qt, waiting.is_set)
        assert view.status.text() == "수신 대기"
        assert "스트리밍 중" not in page.lumo_status_label.text()
        allow.set()
        wait_until(qt, lambda: view.status.text() == "연결됨")
        assert "스트리밍 중" in page.lumo_status_label.text()
        page.on_lumo_status_error("late probe")
        assert "스트리밍 중" in page.lumo_status_label.text()
        view._frame_timeout.timeout.emit()
        assert "수신 지연" in page.lumo_status_label.text()
        wait_until(qt, lambda: view.status.text() == "연결됨")
        page.on_lumo_stop_scan()
        assert view.status.text() != "연결됨"
        wait_until(qt, lambda: page.lumo_scan_worker is None)
        assert view.status.text() == "정지"
        assert page.lumo_check_btn.isEnabled()
    finally:
        allow.set()
        if page._is_lumo_worker_running():
            page.on_lumo_stop_scan()


def test_filtered_history_drops_expired_rows(window, monkeypatch):
    from src.ui.page.logs_page import LogTab
    monkeypatch.setattr(LogTab, "HISTORY_LIMIT", 3)
    small = LogTab(window.app)
    small.level_warning.click()
    small.add_log("first", "warning")
    small.add_log("second", "warning")
    small.add_log("third")
    small.add_log("fourth")
    assert "first" not in small.log_text.toPlainText() and "second" in small.log_text.toPlainText()
    small.add_log("fifth")
    assert not small.log_text.toPlainText()
    small.level_all.click()
    assert "second" not in small.log_text.toPlainText()
    assert all(name in small.log_text.toPlainText() for name in ("third", "fourth", "fifth"))
    small.deleteLater()


def test_stream_log_keeps_full_diagnostics_on_console_only(window, qt, capsys):
    page = window.pages.monitoring_page
    page.on_lumo_scan_finished({"frame_count": 81, "timeout_frames": 2, "stopped": True,
                                "stream_stats": {"dropped_frames": 7, "device_gap_ranges": [(71, 73)]}})
    qt.processEvents()
    text = window.pages.logs_page.log_tab.log_text.toPlainText()
    assert "81" in text and "7" in text and "2" in text
    assert "device_gap_ranges" not in text and "monitoring_page.py:" not in text
    assert "device_gap_ranges" in capsys.readouterr().out


def test_disconnect_without_rgb_frame_marks_loss(window):
    view = window.pages.monitoring_page.rgb_cameras[0]
    view.start_camera()
    view.camera_thread.finished.emit()
    assert not view.is_running and view.status.text() == "연결 끊김"


def test_stream_status_updates_identity_without_separate_probe(window, monitoring, qt, monkeypatch):
    page = window.pages.monitoring_page
    cfg = window.app.config["camera_connection_config"]["hyperspectral"]
    cfg.update(camera_backend="gige", connection_mode="spectral_runtime", camera_model="fx17e")
    page.on_lumo_status_ready(dict(connected=True, camera_backend="gige", device_index="FX10+",
                                   network={"ip_address": "192.0.2.19"}))
    def frames(max_frames, stop_event):
        for i in range(50):
            if stop_event.is_set():
                break
            yield LineFrame(i, time.monotonic(), np.zeros((224, 640), np.uint16))
            time.sleep(.02)
    source = SimpleNamespace(settings=CameraSettings(**cfg["camera"]),
                             frames_with_cancellation=frames, get_stream_lineage=lambda **kw: {},
                             get_status=lambda: dict(model="FX17e", ip_address="192.0.2.99",
                                                     interface_name="test"), close=Mock(),
                             request_stream_stop=Mock(), request_stop=Mock())
    monkeypatch.setattr(monitoring, "open_gige_camera", lambda payload: source)
    page.on_lumo_connect()
    try:
        wait_until(qt, lambda: page.hyper_camera.status.text() == "연결됨")
        assert "192.0.2.99" in page.lumo_ip_label.text()
        assert "FX17e" in page.lumo_device_label.text()
    finally:
        page.on_lumo_stop_scan()
        wait_until(qt, lambda: page.lumo_scan_worker is None)
