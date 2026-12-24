"""Offline Specim selection tests. No real network or camera is needed."""
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from copy import deepcopy

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest
from PySide6.QtWidgets import QApplication

from src.ui.page.settings import camera_tab
from src.utils import lumo_camera_service as cameras


@pytest.fixture(scope="module")
def qt():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def tab(qt, monkeypatch):
    monkeypatch.setattr(camera_tab.CameraTab, "_refresh_interfaces", lambda self: None)
    app = SimpleNamespace(config={}, on_popup=Mock(), _save_config=Mock())
    widget = camera_tab.CameraTab(app)
    yield widget
    widget.deleteLater()
    qt.processEvents()


def sample_device(model="FX10+"):
    from src.module.specim_gige.gige_discovery import GigEDevice
    return GigEDevice("192.0.2.19", "255.255.255.0", "02-00-00-00-00-19", "Specim",
                      model, "SN19", "이더넷 4", "192.0.2.1")


def test_legacy_defaults_preserved(tab):
    assert tab.hyper_mode.currentData() == "breeze"
    assert tab.camera_model.currentData() == "fx17e"
    assert tab.camera_backend.currentData() == "sdk"
    assert tab.lumo_mac.text() == cameras.DEFAULT_LUMO_MAC_ADDRESS
    assert not tab.camera_model.isEnabled()


def test_selection_and_persistence_independent_of_inference(tab, monkeypatch):
    tab.hyper_mode.setCurrentIndex(tab.hyper_mode.findData("spectral_runtime"))
    tab.model_bundle_path.setText("missing-model.pkl")
    old = deepcopy(tab._hyper_config())
    picker = Mock(return_value=sample_device())
    monkeypatch.setattr(camera_tab, "pick_specim_fx_camera", picker)
    tab.device_search_btn.click()
    assert tab.camera_model.currentData() == "fx10plus"
    assert tab.camera_backend.currentData() == "gige"
    assert tab.lumo_interface.currentData() == "이더넷 4"
    assert tab.lumo_serial.text() == "SN19"
    assert tab.lumo_ip.text() == "192.0.2.19"
    assert tab.lumo_mac.text() == "02-00-00-00-00-19"
    assert tab.lumo_band_count.text() == "100"
    assert tab.lumo_spatial_width.text() == "1024"
    assert tab._hyper_config() == old
    tab.apply_connection_btn.click()
    tab.app._save_config.assert_called_once()
    new = tab._hyper_config()
    assert new["inference"] == old["inference"]
    assert new["breeze"] == old["breeze"]
    assert new["camera_backend"] == "gige"
    assert new["camera_model"] == "fx10plus"
    reloaded = camera_tab.CameraTab(tab.app)
    assert reloaded.lumo_mac.text() == sample_device().mac_address
    assert reloaded.lumo_interface.currentData() == sample_device().interface_name
    assert reloaded.camera_backend.currentData() == "gige"
    assert reloaded.camera_model.currentData() == "fx10plus"
    assert cameras.lumo_camera_payload(tab.app.config)["lumo"]["mac_address"] == sample_device().mac_address
    reloaded.deleteLater()


def test_cancel_preserves_identity_and_scope(tab, monkeypatch):
    tab.hyper_mode.setCurrentIndex(1)
    tab.lumo_interface.addItem("NIC", "NIC")
    tab.lumo_interface.setCurrentIndex(tab.lumo_interface.findData("NIC"))
    picker = Mock(return_value=None)
    monkeypatch.setattr(camera_tab, "pick_specim_fx_camera", picker)
    before = tab.lumo_mac.text(), tab.lumo_ip.text(), tab.camera_model.currentData()
    tab.device_search_btn.click()
    assert picker.call_args.kwargs["preferred_interface"] == "NIC"
    assert before == (tab.lumo_mac.text(), tab.lumo_ip.text(), tab.camera_model.currentData())
    tab.app._save_config.assert_not_called()


def test_change_model_clears_stale_target_and_restores_profile(tab):
    tab.hyper_mode.setCurrentIndex(1)
    tab.lumo_integration_time.setText("4578")
    tab.camera_model.setCurrentIndex(tab.camera_model.findData("fx10plus"))
    assert not tab.lumo_mac.text()
    assert tab.camera_backend.currentData() == "gige"
    assert not tab.lumo_device_index.isEnabled()
    tab.camera_model.setCurrentIndex(tab.camera_model.findData("fx17e"))
    assert tab.lumo_mac.text() == cameras.DEFAULT_LUMO_MAC_ADDRESS
    assert tab.lumo_integration_time.text() == "4578"


def test_invalid_apply_does_not_change_saved_config(tab):
    before = deepcopy(tab.app.config)
    tab.hyper_mode.setCurrentIndex(1)
    tab.lumo_rgb_bands.setText("1,2,1000")
    tab.apply_connection_btn.click()
    tab.app._save_config.assert_not_called()
    assert tab.app.config == before


def select_gige_device(tab, monkeypatch, model="FX10+"):
    device = sample_device(model)
    monkeypatch.setattr(camera_tab, "pick_specim_fx_camera", Mock(return_value=device))
    tab.hyper_mode.setCurrentIndex(tab.hyper_mode.findData("spectral_runtime"))
    tab.camera_backend.setCurrentIndex(tab.camera_backend.findData("gige"))
    tab.device_search_btn.click()
    tab.apply_connection_btn.click()
    assert tab.app._save_config.call_count == 1
    return device


def test_gige_status_discovers_by_saved_identity_without_control(tab, monkeypatch):
    from dataclasses import replace
    from src.module.specim_gige import gige_provider

    device = select_gige_device(tab, monkeypatch)
    other = replace(device, mac_address="02-00-00-00-00-20", serial_number="SN20")
    moved = replace(device, ip_address="192.0.2.22")
    discover = Mock(return_value=[other, moved])
    monkeypatch.setattr(gige_provider, "discover_gige_devices", discover)
    forbidden = Mock(side_effect=AssertionError("Unexpected control or SDK call"))
    monkeypatch.setattr(gige_provider, "GvcpClient", forbidden)
    monkeypatch.setattr(cameras, "ensure_lumo_module_path", forbidden)
    status = cameras.lumo_status_snapshot(tab.app.config)
    assert status["network"]["mac_address"] == device.mac_address
    assert status["network"]["ip_address"] == moved.ip_address
    assert status["camera_backend"] == "gige"
    discover.assert_called_once_with(interface_name=device.interface_name)
    discover.reset_mock()
    discover.return_value = [other]
    with pytest.raises(RuntimeError, match="No matching"):
        cameras.lumo_status_snapshot(tab.app.config)
    discover.assert_called_once_with(interface_name=device.interface_name)
    forbidden.assert_not_called()


@pytest.fixture
def monitoring(monkeypatch):
    # Load the camera worker in isolation, without importing the site's AI models.
    import importlib.util
    for module, name in (("src.AI.cam.camera_thread", "CameraThread"),
                         ("src.AI.AI_manager", "BatchAIManager")):
        monkeypatch.setitem(sys.modules, module, SimpleNamespace(**{name: object}))
    path = Path(camera_tab.__file__).parents[1] / "monitoring_page.py"
    spec = importlib.util.spec_from_file_location("monitoring_offline", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("model,width,bands", [("FX17e", 640, 224), ("FX10+", 1024, 100)])
def test_selected_device_feeds_monitoring(tab, monkeypatch, monitoring, model, width, bands):
    import numpy as np
    from src.module.specim_gige import gige_provider
    from src.module.specim_gige.base import LineFrame

    device = select_gige_device(tab, monkeypatch, model)
    monkeypatch.setattr(gige_provider, "discover_gige_devices", Mock(return_value=[device]))
    monkeypatch.setattr(monitoring, "ensure_lumo_module_path", Mock(side_effect=AssertionError))
    source = SimpleNamespace(
        get_status=lambda: {"model": model, "ip_address": device.ip_address,
                            "interface_name": device.interface_name},
        get_stream_lineage=lambda **kwargs: {},
        request_stop=Mock(), close=Mock(),
    )

    def frames(max_frames):
        assert max_frames == 2
        for i in range(max_frames):
            yield LineFrame(i, float(i), np.zeros((bands, width), dtype=np.uint16))

    def open_source(provider, settings):
        assert provider.find_device() == device
        assert settings.spatial_width == width
        assert settings.band_count == bands
        source.settings = settings
        source.frames = frames
        return source

    monkeypatch.setattr(gige_provider.GigECameraProvider, "open", open_source)
    worker = monitoring.LumoStreamWorker(tab.app.config, frames=2)
    errors, batches, finished = [], [], []
    worker.error_ready.connect(errors.append)
    worker.line_batch_ready.connect(batches.append)
    worker.scan_finished.connect(finished.append)
    worker.run()
    assert not errors
    assert finished[0]["frame_count"] == 2
    assert finished[0]["device_index"] == model
    assert finished[0]["network"]["interface_alias"] == device.interface_name
    lines = [line for batch in batches for line in batch["lines"]]
    assert len(lines) == 2
    assert all(line["width"] == width and len(line["data_body"]) == width * 3 for line in lines)
    source.close.assert_called_once()


def test_ipconfig_korean_interface_name_retained_in_utf8_mode(monkeypatch):
    from src.module.specim_gige import local_network
    text = "이더넷 어댑터 이더넷 4:\n   IPv4 주소 . . . . . : 192.0.2.1(기본 설정)\n"
    for encoding in ("utf-8", "cp949"):
        monkeypatch.setattr(local_network.subprocess, "check_output", Mock(return_value=text.encode(encoding)))
        adapters = local_network.list_local_network_adapters()
        assert len(adapters) == 1
        assert adapters[0].name == "이더넷 4"
        assert adapters[0].ipv4_addresses == ("192.0.2.1",)


def test_save_failure_preserves_previous_selection(tab):
    before = deepcopy(tab.app.config)
    tab.app._save_config.return_value = False
    tab.hyper_mode.setCurrentIndex(1)
    tab.camera_model.setCurrentIndex(tab.camera_model.findData("fx10plus"))
    tab.apply_connection_btn.click()
    assert tab.app.config == before
    assert tab.app.on_popup.call_args.args[0] == "warning"


def test_sdk_uses_only_requested_interface_and_selected_mac(monkeypatch):
    device = sample_device("FX17e")
    other = SimpleNamespace(name=device.interface_name + "0", media_connected=True,
                            ipv4_addresses=("198.51.100.1",))
    selected = SimpleNamespace(name=device.interface_name, media_connected=True,
                               ipv4_addresses=(device.local_ip,))
    remote = SimpleNamespace(interface_alias=device.interface_name, state="Reachable",
                             link_layer_address=device.mac_address, ip_address=device.ip_address,
                             to_dict=lambda: {})
    neighbors = Mock(return_value=[remote])
    monkeypatch.setitem(sys.modules, "specim_lumo_camera_kit", SimpleNamespace(list_lumo_remote_neighbors=neighbors))
    monkeypatch.setattr(cameras, "ensure_lumo_module_path", lambda: None)
    monkeypatch.setattr(cameras, "list_local_network_adapters", lambda **kw: [other, selected])
    network, _ = cameras.find_lumo_network(device.interface_name, mac_address=device.mac_address)
    assert network["mac_address"] == device.mac_address
    assert network["interface_alias"] == device.interface_name
    assert neighbors.call_args.kwargs["interface_name"] == device.interface_name
    assert cameras.find_lumo_network("Missing NIC", mac_address=device.mac_address) == (None, [])
    neighbors.assert_called_once()


def test_stop_during_gige_open_releases_device(tab, monkeypatch, monitoring):
    select_gige_device(tab, monkeypatch)
    worker = monitoring.LumoStreamWorker(tab.app.config)
    stopped, errors = [], []
    worker.scan_finished.connect(stopped.append)
    worker.error_ready.connect(errors.append)
    source = SimpleNamespace(get_status=lambda: {}, close=Mock())

    def stop_while_opening(payload):
        worker.stop()
        return source

    monkeypatch.setattr(monitoring, "open_gige_camera", stop_while_opening)
    worker.run()
    assert not errors
    assert stopped == [{"frame_count": 0, "stopped": True}]
    source.close.assert_called_once()
