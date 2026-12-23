"""Read-only picker for Specim FX cameras discovered on wired Ethernet."""

from __future__ import annotations

from dataclasses import dataclass
from threading import Event
from uuid import uuid4

from PySide6 import QtCore, QtWidgets

from . import gige_discovery
from .gige_discovery import GigEDevice
from .local_network import LocalNetworkAdapter
from .qt_tasks import QtTaskRunner, TaskFailure


@dataclass(slots=True)
class _DiscoveryResult:
    interfaces: list[LocalNetworkAdapter]
    interface_name: str | None
    devices: list[GigEDevice]
    interface_unavailable: bool = False


def _discover(
    preferred_interface: str | None, cancel: Event,
) -> _DiscoveryResult:
    interfaces = gige_discovery.list_gige_interfaces()
    interface_name = next(
        (
            adapter.name for adapter in interfaces
            if adapter.name.casefold() == (preferred_interface or "").casefold()
        ),
        None,
    )
    if preferred_interface and interface_name is None:
        return _DiscoveryResult(interfaces, preferred_interface, [], interface_unavailable=True)
    devices = (
        gige_discovery.discover_specim_fx_cameras(interface_name=interface_name)
        if interfaces and not cancel.is_set()
        else []
    )
    return _DiscoveryResult(interfaces, interface_name, devices)


class _SpecimFxCameraDialog(QtWidgets.QDialog):
    def __init__(
        self, parent: QtWidgets.QWidget, *, preferred_interface: str, task_runner: QtTaskRunner,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("FXCameraDiscoveryDialog")
        self.setWindowTitle("Specim FX 장비 검색")
        self.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        self.resize(970, 405)
        self.setStyleSheet("""
            QDialog {background: #FAFAFA;}
            QLabel, QTableWidget, QComboBox {font-size: 14px; color: #4B4B4B;}
            QTableWidget, QComboBox {background: white; border: 1px solid #D4D4D4; border-radius: 4px;}
            QTableWidget {alternate-background-color: #FAFAFA; selection-background-color: #D8EFF9; selection-color: #000; gridline-color: #E2E2E2;}
            QHeaderView::section {background: #F3F4F6; color: #353535; border: none; padding: 9px;}
            QPushButton, QComboBox {min-height: 38px; padding: 0px 16px;}
            QPushButton#FXCameraDiscoveryScan:enabled {background: #54B9DE; color: white; font-size: 16px; border: none; border-radius: 4px;}
            QPushButton#FXCameraDiscoveryUseCamera:enabled {background: #353535; color: white; font-size: 16px; border: none; border-radius: 4px;}
            QPushButton:disabled {background: #E2E2E2; color: #777777; border: none; border-radius: 4px;}
            QPushButton#FXCameraDiscoveryCancel {background: white; border: 1px solid #D4D4D4; border-radius: 4px;}
        """)
        self._task_runner = task_runner
        self._task_id: str | None = None
        self._devices: list[GigEDevice] = []
        self.selected_device: GigEDevice | None = None

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(20, 20, 20, 16)
        root.setSpacing(12)
        scope_row = QtWidgets.QHBoxLayout()
        scope_label = QtWidgets.QLabel("네트워크 인터페이스", self)
        self._interfaces = QtWidgets.QComboBox(self)
        self._interfaces.setObjectName("FXCameraDiscoveryInterface")
        self._interfaces.addItem("자동 · 연결된 유선 인터페이스 전체", None)
        scope_label.setBuddy(self._interfaces)
        self._scan_button = QtWidgets.QPushButton("다시 검색", self)
        self._scan_button.setObjectName("FXCameraDiscoveryScan")
        self._scan_button.setAutoDefault(False)
        scope_row.addWidget(scope_label)
        scope_row.addWidget(self._interfaces, 1)
        scope_row.addWidget(self._scan_button)
        root.addLayout(scope_row)

        columns = ("카메라 모델", "현재 IP", "MAC 주소", "시리얼 번호", "인터페이스", "상태")
        self._table = QtWidgets.QTableWidget(0, len(columns), self)
        self._table.setObjectName("FXCameraDiscoveryTable")
        self._table.setHorizontalHeaderLabels(columns)
        self._table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self._table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setAlternatingRowColors(True)
        self._table.verticalHeader().setDefaultSectionSize(36)
        self._table.doubleClicked.connect(self._use_camera)
        self._table.verticalHeader().hide()
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(True)
        root.addWidget(self._table, 1)

        self._status = QtWidgets.QLabel(self)
        self._status.setObjectName("FXCameraDiscoveryStatus")
        self._status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self._status.setWordWrap(True)
        root.addWidget(self._status)

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Cancel, parent=self,
        )
        cancel_button = buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        cancel_button.setObjectName("FXCameraDiscoveryCancel")
        cancel_button.setAutoDefault(False)
        cancel_button.setText("취소")
        self._use_button = buttons.addButton(
            "이 장비 선택", QtWidgets.QDialogButtonBox.ButtonRole.AcceptRole,
        )
        self._use_button.setObjectName("FXCameraDiscoveryUseCamera")
        self._use_button.setAutoDefault(False)
        root.addWidget(buttons)
        buttons.accepted.connect(self._use_camera)
        buttons.rejected.connect(self.reject)
        self._table.itemSelectionChanged.connect(self._update_selection)
        self._interfaces.currentIndexChanged.connect(self._rescan)
        self._scan_button.clicked.connect(self._rescan)

        self._task_runner.succeeded.connect(self._scan_succeeded)
        self._task_runner.failed.connect(self._scan_failed)
        self._task_runner.finished.connect(self._scan_finished)
        self._start_scan(preferred_interface.strip() or None)

    def _rescan(self) -> None:
        self._start_scan(self._interfaces.currentData())

    def _start_scan(self, interface_name: str | None) -> None:
        if self._task_id is not None:
            return
        task_id = f"fx-camera-discovery-{uuid4().hex}"
        self._task_id = task_id
        self._devices.clear()
        self._table.setRowCount(0)
        self._interfaces.setEnabled(False)
        self._scan_button.setEnabled(False)
        self._use_button.setEnabled(False)
        self._status.setText("연결된 유선 네트워크에서 Specim FX 카메라를 찾고 있습니다…")
        try:
            self._task_runner.submit(
                task_id,
                lambda cancel: _discover(interface_name, cancel),
            )
        except Exception as exc:
            self._status.setText(f"검색 실패 · {exc}")
            self._scan_finished(task_id)

    @QtCore.Slot(str, object)
    def _scan_succeeded(self, task_id: str, result: _DiscoveryResult) -> None:
        if task_id != self._task_id:
            return

        blocker = QtCore.QSignalBlocker(self._interfaces)
        self._interfaces.clear()
        self._interfaces.addItem("자동 · 연결된 유선 인터페이스 전체", None)
        for adapter in result.interfaces:
            addresses = ", ".join(adapter.ipv4_addresses)
            self._interfaces.addItem(f"{adapter.name} ({addresses})", adapter.name)
        if result.interface_unavailable:
            self._interfaces.addItem(
                f"{result.interface_name} (연결 안 됨)", result.interface_name,
            )
        self._interfaces.setCurrentIndex(max(0, self._interfaces.findData(result.interface_name)))
        del blocker

        self._devices = result.devices
        self._table.setRowCount(len(self._devices))
        for row, device in enumerate(self._devices):
            model = gige_discovery.specim_fx_camera_model(device)
            subnet_status = "같은 서브넷" if device.same_subnet else "다른 서브넷"
            if model is None:
                subnet_status += " · 검색 전용"
            values = (
                device.model,
                device.ip_address, device.mac_address, device.serial_number,
                device.interface_name, subnet_status,
            )
            for column, value in enumerate(values):
                item = QtWidgets.QTableWidgetItem(value)
                if model is None:
                    item.setFlags(item.flags() & ~QtCore.Qt.ItemFlag.ItemIsSelectable)
                self._table.setItem(row, column, item)
        self._table.clearSelection()

        if result.interface_unavailable:
            self._status.setText(
                f"{result.interface_name}에 연결할 수 없습니다. "
                "자동 또는 연결된 인터페이스를 선택하세요."
            )
        elif not result.interfaces:
            self._status.setText("IPv4 주소가 있는 유선 네트워크가 없습니다. 케이블과 IP 설정을 확인하세요.")
        elif not self._devices:
            self._status.setText("Specim FX 장비를 찾지 못했습니다. 카메라 전원과 인터페이스를 확인하세요.")
        else:
            self._status.setText(f"{len(self._devices)}대 발견 · 연결할 장비를 선택하세요.")

    @QtCore.Slot(str, object)
    def _scan_failed(self, task_id: str, failure: TaskFailure) -> None:
        if task_id == self._task_id:
            status = (
                "검색을 취소했습니다." if failure.cancelled
                else f"검색 실패 · {failure.message}"
            )
            self._status.setText(status)

    @QtCore.Slot(str)
    def _scan_finished(self, task_id: str) -> None:
        if task_id == self._task_id:
            self._task_id = None
            self._interfaces.setEnabled(True)
            self._scan_button.setEnabled(True)
            self._update_selection()

    def _selection(self) -> GigEDevice | None:
        selected = self._table.selectionModel().selectedRows()
        if not selected or selected[0].row() >= len(self._devices):
            return None
        device = self._devices[selected[0].row()]
        return device if gige_discovery.specim_fx_camera_model(device) is not None else None

    def _update_selection(self) -> None:
        self._use_button.setEnabled(self._task_id is None and self._selection() is not None)

    def _use_camera(self) -> None:
        device = self._selection()
        if self._task_id is None and device is not None:
            self.selected_device = device
            self.accept()

    def done(self, result: int) -> None:
        if self._task_id is not None:
            task_id, self._task_id = self._task_id, None
            self._task_runner.cancel(task_id)
        super().done(result)


def pick_specim_fx_camera(
    parent: QtWidgets.QWidget, *, preferred_interface: str, task_runner: QtTaskRunner,
) -> GigEDevice | None:
    """Return the device explicitly chosen in the modal picker."""
    dialog = _SpecimFxCameraDialog(
        parent, preferred_interface=preferred_interface, task_runner=task_runner,
    )
    try:
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            return dialog.selected_device
        return None
    finally:
        dialog.deleteLater()
