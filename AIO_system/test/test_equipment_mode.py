"""Offline checks for both AIO equipment modes. Never create a device connection."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_specim_connection import qt, monitoring, tab
from test_specim_objects import job, boxes
from test_specim_monitor_ui import window


def test_startup_mode_and_config_isolation(tmp_path):
    from src.utils.equipment_mode import config_path, preferred_mode, save_preference
    base = tmp_path / "config.json"
    base.write_text('{"saved": true}')
    assert config_path("integrated", base) == base
    assert config_path("plc", base) == tmp_path / "config_plc.json"
    preference = tmp_path / "equipment_mode.json"
    assert preferred_mode(preference) == "integrated"
    save_preference("plc", preference)
    assert preferred_mode(preference) == "plc"
    assert base.read_text() == '{"saved": true}'
    with pytest.raises(ValueError):
        save_preference("both", preference)
    assert preferred_mode(preference) == "plc"


@pytest.mark.parametrize("mode", ["integrated", "plc"])
def test_mutually_exclusive_control_and_close(mode, monkeypatch):
    from src.function import equipment
    bus, drive, memory, plc = Mock(), Mock(), Mock(), Mock()
    direct_factory = Mock(return_value=(memory, bus, drive))
    plc_factory = Mock(return_value=plc)
    monkeypatch.setattr(equipment, "direct_devices", direct_factory)
    monkeypatch.setattr(equipment, "plc_device", plc_factory)
    managers = equipment.ControlManagers(mode)
    app = SimpleNamespace()
    managers.connect(app)
    if mode == "integrated":
        plc_factory.assert_not_called()
        assert managers.comm_manager is None
        bus.connect.assert_called_once()
        drive.connect.assert_called_once()
        assert app.shm_data is memory.data
    else:
        direct_factory.assert_not_called()
        assert managers.ethercat_manager is managers.modbus_manager is None
        assert not hasattr(app, "shm_data")
        plc.start.assert_called_once()
    with pytest.raises(RuntimeError):
        managers.connect(app)
    managers.close(app)
    managers.close(app)
    if mode == "integrated":
        bus.disconnect.assert_called_once()
        drive.disconnect.assert_called_once()
        memory.close.assert_called_once()
        assert not hasattr(app, "shm_data")
    else:
        plc.quit.assert_called_once()
        plc.join.assert_called_once()


def test_direct_error_never_falls_back_to_plc(monkeypatch):
    from src.function import equipment
    memory, bus, drive = Mock(), Mock(), Mock()
    drive.connect.side_effect = RuntimeError("drive failed")
    monkeypatch.setattr(equipment, "direct_devices", lambda app: (memory, bus, drive))
    plc_factory = Mock()
    monkeypatch.setattr(equipment, "plc_device", plc_factory)
    with pytest.raises(RuntimeError, match="drive failed"):
        equipment.ControlManagers("integrated").connect(SimpleNamespace())
    plc_factory.assert_not_called()
    drive.disconnect.assert_called_once()
    bus.disconnect.assert_called_once()
    memory.close.assert_called_once()
    with pytest.raises(ValueError):
        equipment.ControlManagers("invalid")


def test_controller_choice_does_not_switch_running_drivers(qt, tmp_path):
    from src.ui.equipment_dialog import EquipmentDialog, ModeSetting
    from src.utils.equipment_mode import preferred_mode
    file = tmp_path / "choice.json"
    dialog = EquipmentDialog("plc")
    assert dialog.choice.currentData() == "plc"
    dialog.reject()
    assert not dialog.result()
    widget = ModeSetting("integrated", file)
    widget.choice.setCurrentIndex(widget.choice.findData("plc"))
    widget.apply_button.click()
    assert preferred_mode(file) == "plc"
    assert widget.active_mode == "integrated"
    assert "다음" in widget.notice.text()
    widget.deleteLater()
    dialog.deleteLater()


@pytest.mark.parametrize("mode", ["integrated", "plc"])
def test_shared_object_stream_and_controller_gate(mode, job, monitoring, qt):
    cfg = {"camera_connection_config": {"hyperspectral": job.cfg}, "equipment_mode": mode}
    worker = monitoring.LumoStreamWorker(cfg, enable_inference=True)
    runtime = worker._build_inference_runtime((0, 1, 0))
    packets = []
    worker.inference_ready.connect(packets.append)
    for i, line in enumerate(job.cube):
        worker._process_live_inference_frame(runtime, line, (700+i)/50, i+1, frame_number=700+i)
    assert [o["class"] for o in boxes(packets)] == ["PP"]
    assert boxes(packets)[0]["classification"]["baseline_class"] == "HDPE"
    processor = Mock()
    page = SimpleNamespace(
        app=SimpleNamespace(equipment_mode=mode, managers=SimpleNamespace(comm_manager=processor)),
        _lumo_shutting_down=False, hyper_camera=Mock(is_running=True), lumo_scan_worker=worker,
        _increment_count=Mock(),
    )
    for payload in packets:
        monitoring.MonitoringPage.on_lumo_inference_frame(page, payload)
    page._increment_count.assert_called_once_with("PP")
    assert processor.process_lumo_inference_payload.call_count == int(mode == "plc")
    if mode == "integrated":
        assert not worker.plc_session.enabled and "일체형" in worker.plc_session.label


def test_integrated_never_arms_saved_plc_output(tab, qt):
    from src.function.spectral_plc import Calibration, SpectralSession, profile_key
    from src.ui.page.settings.plc_dialog import PlcDialog
    tab.app.equipment_mode = "integrated"
    cfg = tab._hyper_config()
    cfg.update(camera_backend="gige", camera_model="fx17e", connection_mode="spectral_runtime")
    cfg["inference"]["plc_profiles"] = {profile_key(cfg): Calibration(plc_timing_enabled=True).to_dict()}
    session = SpectralSession(cfg, preview_only=True)
    session.bind(640, {}, None)
    assert not session.calibration.plc_timing_enabled
    dialog = PlcDialog(tab, cfg, Mock())
    assert not dialog.enable.isEnabled() and not dialog.enable.isChecked()
    dialog.reject()


def test_active_mode_not_affected_by_next_mode(window, qt, tmp_path):
    cam = window.pages.settings_page.camera_tab
    assert cam.mode_setting.active_mode == "plc"
    cam.mode_setting.path = tmp_path / "preferred.json"
    cam.mode_setting.choice.setCurrentIndex(0)
    cam.mode_setting.apply_button.click()
    assert cam.mode_setting.active_mode == "plc"
    assert len(window.pages.monitoring_page.rgb_cameras) == 1


@pytest.mark.parametrize("mode", ["integrated", "plc"])
def test_disabled_hyperspectral_does_not_start_stream(mode, window, qt, monkeypatch, monitoring):
    page = window.pages.monitoring_page
    page.app.equipment_mode = mode
    page.app.config["camera_connection_config"]["hyperspectral"].update(
        enabled=False, connection_mode="spectral_runtime", camera_backend="gige",
    )
    worker = Mock()
    monkeypatch.setattr(monitoring, "LumoStreamWorker", worker)
    page.on_lumo_inference_connect()
    worker.assert_not_called()
    assert not page.hyper_camera.is_running
    assert not page._lumo_inference_monitoring_override


def test_direct_camera_start_request_is_queued_for_gui_thread(window, qt, monkeypatch):
    from threading import Thread, current_thread
    calls = []
    page = window.pages.monitoring_page
    monkeypatch.setattr(page, "on_start_all", lambda: calls.append(current_thread()))
    sender = Thread(target=lambda: window.signals.automation_camera.emit(True))
    sender.start()
    sender.join()
    assert not calls
    qt.processEvents()
    assert calls == [current_thread()]


def test_camera_only_keeps_settings_accessible_and_controls_disabled(window, qt):
    window.app.equipment_mode = "integrated"
    window.app.camera_only = True
    window.restrict_to_cameras()
    tabs = window.children_widget.main_tab
    assert not tabs.isTabEnabled(0)
    assert tabs.currentIndex() == 1
    tabs.setCurrentIndex(2)
    settings = window.pages.settings_page
    assert settings.pages.currentWidget() is settings.camera_tab
    assert all(not settings.btn_group.button(i).isEnabled() for i in range(4))
    assert settings.btn_group.button(4).isEnabled()
    assert "카메라 전용" in window.windowTitle()
