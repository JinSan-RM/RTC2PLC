"""Per-camera calibration and offline PLC timing preview."""
from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

from src.function.spectral_plc import Calibration, calibration_for
from src.utils.config_util import (
    CONVEYOR_SPEED, SCAN_LINE_TO_AIRSOL, PLASTIC_SIZE_MAPPING,
    PLASTIC_VALUE_MAPPING_LARGE, PLASTIC_VALUE_MAPPING_SMALL,
)
from .camera_widgets import button, label, panel, row, DIALOG_STYLE

Qt = C.Qt


class LanePreview(W.QWidget):
    selected = C.Signal(int)

    def __init__(self, width, mirrored):
        super().__init__()
        self.sensor_width = width
        self.mirrored = mirrored
        self.cal = None
        self.x = 0
        self.setMinimumHeight(68)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("화면에서 물체 중심 위치를 클릭하세요. 좌우 반전 설정을 반영합니다.")

    def mousePressEvent(self, event):
        x = int(event.position().x() * self.sensor_width / self.width())
        self.selected.emit(max(0, min(x, self.sensor_width - 1)))

    def paintEvent(self, event):
        if self.cal is None:
            return
        p = G.QPainter(self)
        scale = self.width() / self.sensor_width

        def section(start, stop, fill, title=""):
            left = self.sensor_width - stop if self.mirrored else start
            rect = C.QRectF(left * scale, 16, max(1, (stop - start) * scale), 36)
            p.fillRect(rect, G.QColor(fill))
            p.setPen(G.QColor("#353535"))
            p.drawText(rect, Qt.AlignCenter, title)

        section(0, self.cal.split_x, "#d7eef7", "대형")
        section(self.cal.split_x, self.sensor_width, "#e7e9eb", "소형")
        section(self.cal.guide_min_x, self.cal.guide_max_x + 1, "#ecb75f")
        p.setPen(G.QPen(G.QColor("#116f95"), 2))
        x = int((self.x + .5) * scale)
        p.drawLine(x, 9, x, 56)
        p.setPen(G.QColor("#4b4b4b"))
        p.drawText(0, 66, "0")
        p.drawText(self.width() - 50, 52, 50, 16, Qt.AlignRight, str(self.sensor_width - 1))


class PlcDialog(W.QDialog):
    def __init__(self, parent, config, commit):
        super().__init__(parent)
        self.commit = commit
        self.setWindowTitle("PLC 좌표 및 분사 타이밍 보정")
        self.setStyleSheet(DIALOG_STYLE)
        width = int(config["camera"]["spatial_width"])
        self.mirror = bool(config["breeze_compat"]["mirror_line"])
        self.sensor_width = width
        if width < 2:
            raise ValueError("센서 너비를 확인하세요.")
        notice = ""
        try:
            cal = calibration_for(config).scaled(width)
        except (ValueError, TypeError, AttributeError):
            cal = Calibration().scaled(width)
            notice = "기존 보정값을 읽지 못해 모의 설정을 표시합니다."
        self.resize(920, 682)
        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(12)
        dev = config["lumo"]
        identity = dev.get("serial_number") or dev.get("mac_address") or ""
        name = "FX10+" if config["camera_model"] == "fx10plus" else "FX17e"
        backend = "GigE Vision" if config["camera_backend"] == "gige" else "Lumo SDK"
        outer.addLayout(row(label(f"Specim {name}   ·   {backend}", "heading"), label(identity),
                            None, label(f"{width} px   ·   좌우 반전 {'사용' if self.mirror else '미사용'}")))
        columns = W.QHBoxLayout()
        columns.setSpacing(12)
        outer.addLayout(columns)
        left, right = panel(columns, 1), panel(columns, 1)
        left.addWidget(label("분류 좌표  ·  반전 전 센서 기준", "heading"))
        self.fields = {}

        def field(layout, key, title, value, limit, unit="ms", minimum=0):
            n = W.QSpinBox()
            n.setRange(minimum, limit)
            n.setValue(round(value))
            n.setSuffix(" " + unit)
            n.setFixedWidth(140)
            self.fields[key] = n
            layout.addLayout(row(label(title), None, n))
            return n

        field(left, "split", "소형 시작 X", cal.split_x, width - 1, "px", 1)
        field(left, "lower", "제외 구간 시작 X", cal.guide_min_x, width - 1, "px")
        field(left, "upper", "제외 구간 끝 X", cal.guide_max_x, width - 1, "px")
        field(left, "min_width", "최소 물체 폭", cal.min_width_px, width, "px", 1)
        left.addWidget(label("이동 시간 계산", "heading"))
        self.distance = W.QDoubleSpinBox()
        self.speed = W.QDoubleSpinBox()
        for widget, initial, suffix in ((self.distance, SCAN_LINE_TO_AIRSOL, " cm"),
                                         (self.speed, CONVEYOR_SPEED, " cm/s")):
            widget.setRange(0.01, 9999)
            widget.setValue(initial)
            widget.setSuffix(suffix)
        left.addLayout(row(label("거리"), self.distance, label("속도"), self.speed))
        left.addWidget(button("거리와 속도로 대형 이동 시간 계산", self._calculate))
        right.addWidget(label("분사 타이밍  ·  중심 라인 수신 기준", "heading"))
        field(right, "travel", "대형 이동 시간", cal.calibrated_transport_time_s * 1000, 60000, minimum=1)
        field(right, "lead", "대형 밸브 선행 시간", cal.valve_lead_time_s * 1000, 59999)
        field(right, "max_age", "추론 결과 유효 시간", cal.max_result_age_s * 1000, 59999, minimum=1)
        field(right, "cross", "소형 RGB 통과 시간", cal.small_cross_time_s * 1000, 60000, minimum=1)
        field(right, "tolerance", "통과 허용 오차 ±", cal.small_match_window_s * 1000, 59999, minimum=1)
        note = label("대형은 이동 시간에서 경과 시간과 밸브 선행 시간을 뺍니다. 소형은 예상 시각에 RGB 통과 신호가 있어야 출력합니다.")
        note.setWordWrap(True)
        right.addWidget(note)
        right.addStretch()
        preview = panel(outer)
        self.material = W.QComboBox()
        self.material.addItems(sorted(PLASTIC_VALUE_MAPPING_LARGE))
        self.material.setCurrentText("PP")
        self.pixel = W.QSpinBox()
        self.pixel.setRange(0, width - 1)
        self.pixel.setValue(width // 3)
        self.pixel.setSuffix(" px")
        self.age = W.QSpinBox()
        self.age.setRange(0, 60000)
        self.age.setValue(400)
        self.age.setSuffix(" ms")
        preview.addLayout(row(label("모의 계산", "heading"), label("주황색은 제외 구간"), None,
                              self.material, label("화면 X"), self.pixel, label("경과"), self.age))
        self.bar = LanePreview(width, self.mirror)
        self.bar.selected.connect(self.pixel.setValue)
        preview.addWidget(self.bar)
        self.result_label = label("")
        self.result_label.setWordWrap(True)
        preview.addWidget(self.result_label)
        self.enable = W.QCheckBox("추론 스트리밍에서 실제 PLC 출력 사용")
        from src.utils.equipment_mode import is_integrated
        preview = is_integrated(getattr(parent, "app", None))
        self.enable.setEnabled(not preview)
        self.enable.setChecked(not preview and cal.plc_timing_enabled)
        if preview:
            self.setWindowTitle("좌표 및 분사 타이밍 모의 계산")
            self.enable.setText("일체형 · 모의 계산")
            notice = "초분광 보정값은 좌표와 시각 계산에만 사용됩니다. 기존 EtherCAT 출력 설정은 유지됩니다."
        self.save = button("보정값 저장", self._save, "save")
        outer.addLayout(row(self.enable, None, button("닫기", self.reject, "close"), self.save))
        self.notice = label(notice or "이 창에서는 PLC 신호를 보내지 않습니다. 장비별 보정값은 다음 추론 스트리밍부터 적용됩니다.")
        self.notice.setWordWrap(True)
        outer.addWidget(self.notice)
        for field_widget in (*self.fields.values(), self.pixel, self.age):
            field_widget.valueChanged.connect(self._refresh)
        self.material.currentIndexChanged.connect(self._refresh)
        self._refresh()

    def _calculate(self):
        ms = round(self.distance.value() / self.speed.value() * 1000)
        if not 1 <= ms <= self.fields["travel"].maximum():
            self.notice.setText("계산 결과가 범위를 벗어났습니다. 거리와 속도를 확인하세요.")
            return
        self.fields["travel"].setValue(ms)
        self.notice.setText("계산된 대형 이동 시간을 입력했습니다. 현장 실측값과 결과 유효 시간을 확인하세요.")

    def _values(self):
        v = {k: w.value() for k, w in self.fields.items()}
        return Calibration(
            coordinate_width=self.sensor_width, split_x=v["split"], guide_min_x=v["lower"],
            guide_max_x=v["upper"], min_width_px=v["min_width"],
            calibrated_transport_time_s=v["travel"] / 1000, valve_lead_time_s=v["lead"] / 1000,
            max_result_age_s=v["max_age"] / 1000, small_cross_time_s=v["cross"] / 1000,
            small_match_window_s=v["tolerance"] / 1000, plc_timing_enabled=self.enable.isChecked(),
        )

    def _refresh(self):
        try:
            cal = self._values()
        except ValueError as exc:
            self.bar.cal = None
            self.bar.update()
            self.result_label.setText(str(exc))
            self.save.setEnabled(False)
            return
        self.save.setEnabled(True)
        self.bar.cal, self.bar.x = cal, self.pixel.value()
        self.bar.update()
        x = self.sensor_width - 1 - self.bar.x if self.mirror else self.bar.x
        lane = cal.lane(x)
        if lane is None:
            self.result_label.setText(f"센서 X {x}   ·   제외 구간   ·   분사 없음")
            return
        large = lane == "large"
        mapping = PLASTIC_VALUE_MAPPING_LARGE if large else PLASTIC_VALUE_MAPPING_SMALL
        name = self.material.currentText()
        age = self.age.value() / 1000
        remaining = cal.arrival(lane, 0) - age
        action = "분사 신호까지" if large else "예상 RGB 통과까지"
        outcome = f"{action} {remaining*1000:.0f} ms"
        if remaining <= 0 or age > cal.max_result_age_s:
            outcome = "기한 초과 · 분사 없음"
        self.result_label.setText(f"센서 X {x}   ·   {'대형' if large else '소형'} {name}   ·   "
                            f"P{mapping[name]:03X} / P{PLASTIC_SIZE_MAPPING[lane]:03X}   ·   {outcome}")

    def _save(self):
        try:
            values = self._values()
            if values.plc_timing_enabled:
                answer = W.QMessageBox.question(
                    self, "PLC 출력 사용",
                    "다음 추론 스트리밍에서 실제 분사 신호가 출력됩니다.\n"
                    "실측 시간, 분류 경계와 장비별 PLC 주소를 확인했습니까?",
                    W.QMessageBox.Yes | W.QMessageBox.No, W.QMessageBox.No,
                )
                if answer != W.QMessageBox.Yes:
                    return
            self.commit(values)
        except ValueError as exc:
            self.notice.setText(str(exc))
            return
        self.accept()
