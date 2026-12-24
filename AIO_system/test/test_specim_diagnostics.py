"""Offline coverage of AIO's GigE settings and diagnostic session."""
import os
import sys
import time
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
import pytest
from PySide6 import QtWidgets

from src.module.specim_gige import diagnostics as d, gige_provider
from src.module.specim_gige.base import CameraSettings, LineFrame
from src.module.specim_gige.gige_discovery import GigEDevice
from src.ui.page.settings import acquisition_dialog as ui, camera_tab
from src.utils.lumo_camera_service import lumo_camera_payload


@pytest.fixture(scope="module")
def qt():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def device():
    return GigEDevice("192.0.2.15", "255.255.255.0", "02-00-00-00-00-15", "Specim",
                      "FX10+", "T15", "Ethernet 4", "192.0.2.4")


@pytest.fixture
def tab(qt, device, monkeypatch):
    app = SimpleNamespace(config={}, on_popup=Mock(), _save_config=Mock())
    monkeypatch.setattr(camera_tab.CameraTab, "_refresh_interfaces", lambda self: None)
    monkeypatch.setattr(camera_tab, "pick_specim_fx_camera", Mock(return_value=device))
    widget = camera_tab.CameraTab(app)
    widget.hyper_mode.setCurrentIndex(1)
    widget.device_search_btn.click()
    yield widget
    widget.deleteLater()
    qt.processEvents()


@pytest.fixture
def panel(tab, qt):
    dialog = ui.AcquisitionDialog(tab, tab._connection_draft(), tab._store_diagnostics)
    yield dialog
    dialog.reject()
    wait_for(qt, lambda: not dialog.active)
    dialog.deleteLater()


def wait_for(app, condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.005)
    app.processEvents()
    assert condition()


@pytest.mark.parametrize("model,binning,bands,width,hz,rgb", [
    ("fx17e", 1, 224, 640, 100, [32, 96, 160]),
    ("fx10plus", 2, 100, 1024, 50, [42, 25, 8]),
])
def test_model_defaults_in_picker_diagnostics_and_provider(tab, device, monkeypatch,
                                                          model, binning, bands, width, hz, rgb):
    expected = dict(integration_time_us=4000, line_rate_hz=hz, gain=None,
                    binning_spectral=binning, binning_spatial=1, band_count=bands,
                    spatial_width=width, rgb_bands=rgb)
    tab.camera_model.setCurrentIndex(tab.camera_model.findData(model))
    tab.camera_backend.setCurrentIndex(tab.camera_backend.findData("gige"))
    assert d.acquisition(tab._connection_draft()) == expected
    selected = replace(device, model="FX17e" if model == "fx17e" else "FX10+",
                       mac_address="02-00-00-00-00-17", serial_number="T17")
    monkeypatch.setattr(camera_tab, "pick_specim_fx_camera", Mock(return_value=selected))
    tab.device_search_btn.click()
    cfg = tab._connection_draft()
    assert d.acquisition(cfg) == expected
    assert d.build_gige_provider(None, cfg)._binning == (binning, 1)
    # Older connection settings can omit GigE options altogether.
    cfg.pop("gige", None)
    assert d.acquisition(cfg) == expected
    assert d.build_gige_provider(None, cfg)._binning == (binning, 1)
    assert gige_provider.GigECameraProvider(camera_model=model)._binning == (binning, 1)
    dialog = ui.AcquisitionDialog(tab, cfg, Mock())
    assert d.acquisition(dialog._draft()) == expected
    dialog.deleteLater()
    tab.app._save_config.assert_not_called()


def test_fx17e_defaults_recover_legacy_profile_without_writing_to_camera_or_config(tab, monkeypatch):
    tab.camera_model.setCurrentIndex(tab.camera_model.findData("fx17e"))
    tab.camera_backend.setCurrentIndex(tab.camera_backend.findData("gige"))
    cfg = d.update_acquisition(tab._connection_draft(), dict(
        integration_time_us=5000, binning_spectral=2, gain=4, binning_spatial=1))
    key = d.profile_key(cfg)
    cfg["acquisition_profiles"] = {key: {"라인 A": {**d.acquisition(cfg), "mirror_line": True}}}
    cfg["active_profiles"] = {key: "라인 A"}
    before = deepcopy(cfg)
    forbidden = Mock(side_effect=AssertionError("unexpected hardware access"))
    monkeypatch.setattr(gige_provider, "GvcpClient", forbidden)
    monkeypatch.setattr(d, "GvcpClient", forbidden)
    commit = Mock()
    dialog = ui.AcquisitionDialog(tab, cfg, commit)
    dialog.restore.click()
    assert dialog.fields["binning_spectral"].value() == 2
    dialog.defaults.click()
    draft = dialog._draft()
    assert draft["camera"] == dict(band_count=224, spatial_width=640, integration_time_us=4000,
                                   line_rate_hz=100, rgb_bands=[32, 96, 160])
    assert draft["gige"] == dict(binning_spectral=1, binning_spatial=1, gain=None)
    assert not draft["breeze_compat"]["mirror_line"]
    assert draft["lumo"] == cfg["lumo"]
    assert cfg == before
    commit.assert_not_called()
    forbidden.assert_not_called()
    dialog.fields["binning_spectral"].setValue(2)
    assert dialog._draft()["camera"]["band_count"] == 112
    assert dialog._draft()["camera"]["rgb_bands"] == [16, 48, 80]
    dialog.restore.click()
    assert dialog.fields["integration_time_us"].value() == 5000
    assert dialog.mirror.isChecked()
    dialog.deleteLater()


@pytest.mark.parametrize("profile", [{}, {"binning_spectral": 2}], ids=["model-default", "legacy-2x"])
@pytest.mark.parametrize("native,current,expected,writes", [
    (224, 1, 1, []), (224, 2, 1, [1]), (448, 2, 2, []), (448, 1, 2, [2]),
])
def test_fx17e_default_capture_geometry(device, monkeypatch, profile, native, current, expected, writes):
    changes = []

    class Features(dict):
        can_read = can_write = dict.__contains__
        read = dict.__getitem__

        def selection_value(self, *args):
            return None

        def write(self, name, value):
            self[name] = value
            if name == "BinningVertical":
                changes.append(value)
                self["Height"] = native // value

    features = Features(AcquisitionStart=1, AcquisitionStop=1, Width=640, Height=native // current,
                        BinningVertical=current, BinningHorizontal=1, ExposureTime=5000, AcquisitionLineRate=100)
    monkeypatch.setattr(gige_provider, "load_features", lambda _: features)
    monkeypatch.setattr(gige_provider._GigEFrameSource, "_keep_alive", lambda self: None)
    client = Mock()
    client.read_register.side_effect = [0, 2]
    provider = d.build_gige_provider(None, {"camera_model": "fx17e", "gige": profile})
    source = gige_provider._GigEFrameSource(client, replace(device, model="FX17e"),
                                            "fx17e", CameraSettings(), .5)
    try:
        source.configure(provider._binning, None)
        assert changes == writes
        status = source.get_status()
        assert (status["bands"], status["width"], status["binning_spectral"]) == (224, 640, expected)
    finally:
        source.close()


def test_gige_switch_leaves_sdk_and_model_drafts_intact(tab):
    tab.camera_model.setCurrentIndex(tab.camera_model.findData("fx17e"))
    tab.camera_backend.setCurrentIndex(tab.camera_backend.findData("sdk"))
    assert tab.lumo_integration_time.text() == "5000"
    tab.camera_backend.setCurrentIndex(tab.camera_backend.findData("gige"))
    assert tab.lumo_integration_time.text() == "4000"
    tab.camera_backend.setCurrentIndex(tab.camera_backend.findData("sdk"))
    assert tab.lumo_integration_time.text() == "5000"
    tab.lumo_integration_time.setText("4610")
    tab.camera_backend.setCurrentIndex(tab.camera_backend.findData("gige"))
    tab.camera_model.setCurrentIndex(tab.camera_model.findData("fx10plus"))
    assert tab.lumo_integration_time.text() == "4000"
    tab.camera_model.setCurrentIndex(tab.camera_model.findData("fx17e"))
    assert tab.lumo_integration_time.text() == "4610"


@pytest.mark.parametrize("requested,confirmed", [(1, 2), (2, 1)])
def test_fx17e_confirmed_224_can_be_saved_without_resizing(tab, requested, confirmed):
    tab.camera_model.setCurrentIndex(tab.camera_model.findData("fx17e"))
    tab.camera_backend.setCurrentIndex(tab.camera_backend.findData("gige"))
    commit = Mock()
    config = d.update_acquisition(tab._connection_draft(), {"binning_spectral": requested})
    dialog = ui.AcquisitionDialog(tab, config, commit)
    dialog.active = "test"
    dialog._busy(True)
    assert not dialog.defaults.isEnabled()
    actual = {**d.acquisition(dialog._draft()), "binning_spectral": confirmed}
    dialog._progress("actual", (actual, "192.0.2.17"))
    dialog._finished("test")
    commit.assert_not_called()
    dialog.save.click()
    saved = commit.call_args.args[0]
    assert saved["gige"]["binning_spectral"] == confirmed
    assert config["gige"]["binning_spectral"] == requested
    assert saved["camera"]["band_count"] == 224
    assert saved["camera"]["rgb_bands"] == [32, 96, 160]
    dialog.deleteLater()


def test_button_scope_and_busy_guard(tab):
    assert not tab.diagnostics_button.isHidden()
    tab.app.ui = SimpleNamespace(pages=SimpleNamespace(
        monitoring_page=SimpleNamespace(_is_lumo_worker_running=lambda: True)))
    tab.diagnostics_button.click()
    assert "정지" in tab.app.on_popup.call_args.args[-1]
    tab.camera_model.setCurrentIndex(tab.camera_model.findData("fx17e"))
    tab.camera_backend.setCurrentIndex(tab.camera_backend.findData("sdk"))
    assert tab.diagnostics_button.isHidden()
    tab.hyper_mode.setCurrentIndex(0)
    assert tab.diagnostics_button.isHidden()


@pytest.mark.parametrize("model,expected", [("fx10plus", 51.25), ("fx17e", 100)])
def test_read_is_passive_and_uses_model_aliases(model, expected, tab, device, monkeypatch):
    config = tab._connection_draft()
    config["camera_model"] = model
    if model == "fx17e":
        device = replace(device, model="FX17e")
    discovery = Mock(return_value=[device])
    monkeypatch.setattr(gige_provider, "discover_gige_devices", discovery)
    client = Mock()
    monkeypatch.setattr(d, "GvcpClient", Mock(return_value=client))
    values = {"AcquisitionFrameRateAbs": 51.25, "AcquisitionLineRate": 100,
              "BinningSpectral": 2, "ExposureTimeAbs": 1700, "GainRaw": 0, "Height": 100}
    features = SimpleNamespace(can_read=values.__contains__, read=values.__getitem__)
    monkeypatch.setattr(d, "load_features", lambda _: features)
    actual, ip = d.read_device_settings(config)
    assert actual == {"line_rate_hz": expected, "binning_spectral": 2,
                      "integration_time_us": 1700, "gain": 0, "band_count": 100}
    assert ip == device.ip_address
    discovery.assert_called_once_with(interface_name=device.interface_name)
    client.write_register.assert_not_called()
    client.close.assert_called_once()


def test_read_does_not_write_before_save_and_profiles_survive_reload(panel, tab, qt, monkeypatch):
    before = deepcopy(tab.app.config)
    values = {"band_count": 50, "integration_time_us": 2700, "line_rate_hz": 55.1,
              "gain": 1.5, "binning_spectral": 4}
    monkeypatch.setattr(d, "read_device_settings", lambda cfg: (values, "192.0.2.77"))
    panel.read.click()
    wait_for(qt, lambda: not panel.active)
    assert tab.app.config == before
    assert panel.fields["integration_time_us"].value() == 2700
    assert panel._draft()["camera"]["rgb_bands"] == [21, 12, 4]
    assert panel.fields["spatial_width"].value() == 1024
    panel.presets.setEditText("라인 A")
    panel.save.click()
    tab.app._save_config.assert_called_once()
    payload = lumo_camera_payload(tab.app.config)
    assert payload["gige"]["gain"] == 1.5
    assert payload["gige"]["binning_spectral"] == 4
    assert payload["lumo"]["ip_address"] == "192.0.2.77"
    assert payload["camera"]["integration_time_us"] == 2700
    assert before["camera_connection_config"]["hyperspectral"]["inference"] == tab._hyper_config()["inference"]
    reloaded = camera_tab.CameraTab(tab.app)
    config = reloaded._connection_draft()
    reopened = ui.AcquisitionDialog(reloaded, config, Mock())
    assert reopened.presets.currentText() == "라인 A"
    reopened.fields["binning_spectral"].setValue(2)
    assert reopened.fields["band_count"].value() == 100
    reopened.restore.click()
    assert reopened.fields["band_count"].value() == 50
    assert reopened.fields["gain"].value() == 1.5
    other = deepcopy(config)
    other["lumo"]["mac_address"] = "02-00-00-00-00-99"
    assert d.profile_key(other) != d.profile_key(config)
    reopened.deleteLater()
    reloaded.deleteLater()


@pytest.mark.parametrize("value,expected", [(4095, "high_clip_risk"), (10, "low_clip_risk"), (2048, "low_contrast")])
def test_12bit_qc_and_position_spectrum(value, expected):
    cube = np.full((4, 12, 32), value, dtype=np.uint16)
    cube[:, 5, 2] = value - 1
    m = d.measure(cube, np.zeros((4, 32, 3)), [0, .01, .02, .03],
                  {"pixel_format": "Mono12Packed", "gvsp_missing_packets": 2, "gvsp_expected_packets": 102}, 4, 3)
    assert m.quality["sensor_range"]["max"] == 4095
    assert m.quality["exposure_status"] == expected
    assert m.spectra[5, 2] == value - 1
    assert m.fps == pytest.approx(100)
    assert m.suggested_exposure(4000, .85) == pytest.approx(4000 * .85 * 4095 / value)
    assert m.missing == 2 and m.expected == 102 and m.discarded == 3


def fake_source(config):
    settings = CameraSettings(**config["camera"])

    def frames(max_frames, stop_event):
        i = 0
        while max_frames is None or i < max_frames:
            if stop_event.wait(.008):
                return
            yield LineFrame(i, i * .02, np.full((100, 1024), 1000 + i % 60, dtype=np.uint16))
            i += 1

    return SimpleNamespace(
        settings=settings, close=Mock(), frames_with_cancellation=frames,
        get_stream_lineage=lambda **kwargs: {"gvsp_missing_packets": 1, "gvsp_expected_packets": 10},
        get_status=lambda: {"bands": 100, "width": 1024, "exposure_time_us": settings.integration_time_us,
                            "acquisition_line_rate": 48, "gain": 1.5, "binning_spectral": 2,
                            "binning_spatial": 1, "pixel_format": "Mono12",
                            "gvsp_missing_packets": 3, "gvsp_expected_packets": 210},
    )


def test_test_capture_verifies_and_releases(panel, qt, monkeypatch):
    source = fake_source(panel.config)
    monkeypatch.setattr(ui, "open_gige_camera", lambda _: source)
    panel.limit.setValue(3)
    panel.test.click()
    wait_for(qt, lambda: not panel.active)
    assert panel.current.lines == 3 and panel.current.fps == pytest.approx(50)
    assert panel.mismatches == ["line_rate_hz"]
    assert panel.values["패킷 유실률"].text() == "1.000%"
    panel.preview.selected.emit(121, 1)
    assert panel.plot.pixel_y == 1 and panel.plot.position == 121
    assert panel.plot.sample.pixel_rows[1][0, 121] == 1001
    panel.position.setValue(726)
    assert panel.plot.pixel_y is None
    assert panel.plot.position == 726 and panel.preview.position == 726
    source.close.assert_called_once()


def test_live_retry_change_settings_and_close(panel, qt, monkeypatch):
    attempts = []
    sources = []

    def open_camera(config):
        attempts.append(deepcopy(config))
        if len(attempts) == 1:
            raise TimeoutError("timeout")
        if sources:
            sources[-1].close.assert_called_once()
        sources.append(fake_source(config))
        return sources[-1]

    monkeypatch.setattr(ui, "open_gige_camera", open_camera)
    panel.retry.setChecked(True)
    panel.live.click()
    wait_for(qt, lambda: panel.current is not None)
    assert len(attempts) == 2
    assert not panel.save.isEnabled()
    panel.fields["integration_time_us"].setValue(2700)
    panel.test.click()
    wait_for(qt, lambda: len(sources) == 2 and panel.actual.get("integration_time_us") == 2700)
    assert attempts[0]["lumo"] == attempts[-1]["lumo"]
    panel.reject()
    wait_for(qt, lambda: not panel.active)
    for source in sources:
        source.close.assert_called_once()


def test_invalid_rgb_or_missing_device_no_connection(panel, tab, monkeypatch):
    forbidden = Mock(side_effect=AssertionError)
    monkeypatch.setattr(ui, "open_gige_camera", forbidden)
    panel.rgb.setText("0,1,999")
    panel.test.click()
    panel.save.click()
    assert not panel.active and "RGB" in panel.message.text()
    forbidden.assert_not_called()
    tab.app._save_config.assert_not_called()
    with pytest.raises(ValueError):
        d.profile_key({"lumo": {}})


def test_save_failed_and_cancel_leave_config_unchanged(panel, tab):
    old = deepcopy(tab.app.config)
    tab.app._save_config.return_value = False
    panel.fields["line_rate_hz"].setValue(77)
    panel.save.click()
    assert "저장하지 못했습니다" in panel.message.text()
    assert not panel.profiles and tab.app.config == old
    assert float(tab.lumo_line_rate.text()) == 50


def test_same_model_other_serial_does_not_inherit_acquisition_profile(panel, tab, device, monkeypatch):
    panel.fields["integration_time_us"].setValue(2750)
    panel.fields["binning_spectral"].setValue(4)
    panel.mirror.setChecked(True)
    panel.save.click()
    other = replace(device, mac_address="02-00-00-00-00-16", serial_number="T16")
    picker = Mock(side_effect=[other, device])
    monkeypatch.setattr(camera_tab, "pick_specim_fx_camera", picker)
    tab.device_search_btn.click()
    assert tab.lumo_integration_time.text() == "4000"
    assert not tab.lumo_mirror_line.isChecked()
    assert tab._connection_draft()["gige"]["binning_spectral"] == 2
    tab.device_search_btn.click()
    assert tab.lumo_integration_time.text() == "2750"
    assert tab.lumo_mirror_line.isChecked()
    assert tab._connection_draft()["gige"]["binning_spectral"] == 4


def test_modal_cancel_never_opens_a_camera(qt, tab, monkeypatch):
    from PySide6.QtCore import QTimer
    forbidden = Mock(side_effect=AssertionError)
    monkeypatch.setattr(ui, "open_gige_camera", forbidden)
    before = deepcopy(tab.app.config)
    entered = []

    def close_panel():
        dialog = qt.activeModalWidget()
        if dialog:
            entered.append(type(dialog))
            dialog.reject()

    QTimer.singleShot(10, close_panel)
    tab.diagnostics_button.click()
    assert entered == [ui.AcquisitionDialog]
    forbidden.assert_not_called()
    tab.app._save_config.assert_not_called()
    assert before == tab.app.config
