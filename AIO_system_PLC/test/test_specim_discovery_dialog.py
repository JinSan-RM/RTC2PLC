from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from PySide6 import QtCore, QtTest, QtWidgets

from src.module.specim_gige import gige_discovery
from src.module.specim_gige.gige_discovery import GigEDevice
from src.module.specim_gige.local_network import LocalNetworkAdapter
from src.module.specim_gige.fx_camera_discovery_dialog import pick_specim_fx_camera
from src.module.specim_gige.qt_tasks import QtTaskRunner


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def runner(app):
    pool = QtCore.QThreadPool()
    pool.setMaxThreadCount(1)
    task_runner = QtTaskRunner(thread_pool=pool)
    yield task_runner
    task_runner.cancel_all()
    assert task_runner.wait_for_done(3000)
    app.processEvents()


def _adapter(name: str, ip: str) -> LocalNetworkAdapter:
    return LocalNetworkAdapter(name, None, (ip,), True, False, f"Ethernet adapter {name}")


def _device(model: str, ip: str, mac_tail: str, serial: str) -> GigEDevice:
    return GigEDevice(
        ip, "255.255.255.0", f"70-F8-E7-B0-1B-{mac_tail}", "Specim",
        model, serial, "Ethernet 4", "192.0.2.4",
    )


def _exercise_picker(app, runner, action, *, preferred_interface=""):
    parent = QtWidgets.QWidget()
    errors = []
    drive = QtCore.QTimer(parent)
    timeout = QtCore.QTimer(parent)
    timeout.setSingleShot(True)

    def tick():
        dialog = app.activeModalWidget()
        if dialog is None:
            return
        try:
            action(dialog)
        except Exception as exc:
            errors.append(exc)
            dialog.reject()

    def stop_on_timeout():
        errors.append(AssertionError("Camera discovery dialog did not complete"))
        dialog = app.activeModalWidget()
        if dialog is not None:
            dialog.reject()

    drive.timeout.connect(tick)
    timeout.timeout.connect(stop_on_timeout)
    drive.start(10)
    timeout.start(4000)
    try:
        result = pick_specim_fx_camera(
            parent, preferred_interface=preferred_interface, task_runner=runner,
        )
    finally:
        drive.stop()
        timeout.stop()
        parent.close()
        app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    if errors:
        raise errors[0]
    return result


def test_pick_requires_use_camera_and_includes_an_off_subnet_known_model(app, runner, monkeypatch):
    requested_scopes = []
    worker_threads = []
    devices = [
        _device("FX10e", "192.0.2.8", "E3", "FX10-001"),
        _device("FX17e", "198.51.100.8", "E4", "FX17-001"),
        _device("FX50", "192.0.2.9", "E5", "FX50-001"),
    ]
    monkeypatch.setattr(
        gige_discovery, "list_gige_interfaces",
        lambda: [_adapter("Ethernet 4", "192.0.2.4")], raising=False,
    )

    def discover(*, interface_name):
        requested_scopes.append(interface_name)
        worker_threads.append(threading.get_ident())
        return devices

    monkeypatch.setattr(gige_discovery, "discover_specim_fx_cameras", discover, raising=False)

    def select(dialog):
        table = dialog.findChild(QtWidgets.QTableWidget, "FXCameraDiscoveryTable")
        if not table.rowCount():
            return
        use = dialog.findChild(QtWidgets.QPushButton, "FXCameraDiscoveryUseCamera")
        assert not use.isEnabled()
        assert [table.item(row, 0).text() for row in range(3)] == ["FX10e", "FX17e", "FX50"]
        assert [table.item(1, column).text() for column in range(1, 6)] == [
            "198.51.100.8", "70-F8-E7-B0-1B-E4", "FX17-001", "Ethernet 4", "다른 서브넷",
        ]
        assert "검색 전용" in table.item(2, 5).text()
        selectable = QtCore.Qt.ItemFlag.ItemIsSelectable
        assert not (table.item(2, 0).flags() & selectable)
        table.selectRow(1)
        assert use.isEnabled()
        use.click()

    picked = _exercise_picker(app, runner, select, preferred_interface="ethernet 4")
    assert picked is devices[1]
    assert requested_scopes == ["Ethernet 4"]
    assert worker_threads != [threading.get_ident()]


def test_picker_rescans_the_selected_adapter_after_automatic_search(app, runner, monkeypatch):
    scans = []
    monkeypatch.setattr(
        gige_discovery, "list_gige_interfaces",
        lambda: [_adapter("Ethernet 4", "192.0.2.4")], raising=False,
    )

    def discover(*, interface_name):
        scans.append(interface_name)
        return []

    monkeypatch.setattr(gige_discovery, "discover_specim_fx_cameras", discover, raising=False)
    selected = False

    def rescan(dialog):
        nonlocal selected
        scopes = dialog.findChild(QtWidgets.QComboBox, "FXCameraDiscoveryInterface")
        status = dialog.findChild(QtWidgets.QLabel, "FXCameraDiscoveryStatus")
        if not scopes.isEnabled():
            return
        if not selected:
            assert scopes.currentData() is None
            assert "장비를 찾지 못했습니다" in status.text()
            selected = True
            scopes.setCurrentIndex(scopes.findData("Ethernet 4"))
        else:
            dialog.findChild(QtWidgets.QPushButton, "FXCameraDiscoveryCancel").click()

    assert _exercise_picker(app, runner, rescan, preferred_interface="") is None
    assert scans == [None, "Ethernet 4"]


def test_picker_does_not_fall_back_when_the_selected_adapter_disappears(app, runner, monkeypatch):
    adapter = _adapter("Ethernet 4", "192.0.2.4")
    other_adapter = _adapter("Ethernet 6", "198.51.100.4")
    adapters = [adapter, other_adapter]
    scans = []
    monkeypatch.setattr(gige_discovery, "list_gige_interfaces", lambda: list(adapters))

    def discover(*, interface_name):
        scans.append(interface_name)
        return []

    monkeypatch.setattr(gige_discovery, "discover_specim_fx_cameras", discover)
    step = 0

    def interact(dialog):
        nonlocal step
        scope = dialog.findChild(QtWidgets.QComboBox, "FXCameraDiscoveryInterface")
        if not scope.isEnabled():
            return
        if step == 0:
            assert scope.currentData() == "Ethernet 4"
            adapters.remove(adapter)
            step = 1
            dialog.findChild(QtWidgets.QPushButton, "FXCameraDiscoveryScan").click()
        elif step == 1:
            assert scans == ["Ethernet 4"]
            assert scope.currentData() == "Ethernet 4"
            status = dialog.findChild(QtWidgets.QLabel, "FXCameraDiscoveryStatus")
            assert 'Ethernet 4' in status.text() and '연결할 수 없습니다' in status.text()
            step = 2
            scope.setCurrentIndex(0)
        else:
            dialog.findChild(QtWidgets.QPushButton, "FXCameraDiscoveryCancel").click()

    assert _exercise_picker(app, runner, interact, preferred_interface="Ethernet 4") is None
    assert scans == ["Ethernet 4", None]


def test_cancel_during_discovery_discards_late_result(app, runner, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    successes = []
    failures = []
    runner.succeeded.connect(lambda *args: successes.append(args))
    runner.failed.connect(lambda _task_id, failure: failures.append(failure))
    monkeypatch.setattr(
        gige_discovery, "list_gige_interfaces",
        lambda: [_adapter("Ethernet 4", "192.0.2.4")], raising=False,
    )

    def discover(**_):
        started.set()
        assert release.wait(5)
        return [_device("FX10e", "192.0.2.8", "E3", "FX10-001")]

    monkeypatch.setattr(gige_discovery, "discover_specim_fx_cameras", discover, raising=False)

    def close(dialog):
        if started.is_set():
            assert len(runner.active_task_ids) == 1
            dialog.findChild(QtWidgets.QPushButton, "FXCameraDiscoveryCancel").click()

    try:
        assert _exercise_picker(app, runner, close) is None
        assert len(runner.active_task_ids) == 1
    finally:
        release.set()
    for _ in range(100):
        if not runner.active_task_ids:
            break
        QtTest.QTest.qWait(10)
    assert runner.active_task_ids == ()
    assert len(failures) == 1 and failures[0].cancelled
    assert not successes
