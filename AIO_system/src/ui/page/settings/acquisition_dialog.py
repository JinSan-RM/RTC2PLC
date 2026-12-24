"""AIO's optional GigE setup and test window, built on the runtime diagnostics."""
from __future__ import annotations

from collections import deque
from copy import deepcopy
from threading import Event

import numpy as np
from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

from src.module.specim_gige import diagnostics as diag
from src.module.specim_gige.qt_tasks import QtTaskRunner
from src.utils.lumo_camera_service import open_gige_camera
from .camera_widgets import button, label, panel, row, DIALOG_STYLE

Qt = C.Qt
ACCENT = "#116f95"
TEAL = "#078372"
FIELDS = {
    "integration_time_us": ("노출 시간 (µs)", 1, 1000000, 0),
    "line_rate_hz": ("라인 속도 (Hz)", 0.001, 100000, 3),
    "gain": ("Gain", -9999, 100000, 4),
    "binning_spectral": ("분광 비닝", 1, 4096, 0),
    "binning_spatial": ("공간 비닝", 1, 8192, 0),
    "band_count": ("밴드 수", 1, 4096, 0),
    "spatial_width": ("가로 폭 (px)", 1, 8192, 0),
}
QC_LABELS = {
    "high_clip_risk": "과노출 주의", "low_clip_risk": "저노출 주의",
    "low_contrast": "낮은 대비", "ok": "노출 양호",
}
class Preview(W.QWidget):
    selected = C.Signal(int, int)

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(104)
        self.setCursor(Qt.CrossCursor)
        self.image = G.QImage()
        self.position = 0
        self.pixel_y = None

    def mousePressEvent(self, event):
        if self.image.width():
            w, h = self.image.width(), self.image.height()
            x = min(w - 1, max(0, int(event.position().x() * w / self.width())))
            y = min(h - 1, max(0, int(event.position().y() * h / self.height())))
            self.selected.emit(x, y)

    def set_image(self, rgb):
        pixels = np.ascontiguousarray(rgb)
        h, w, _ = pixels.shape
        self.image = G.QImage(pixels.data, w, h, 3 * w, G.QImage.Format_RGB888).copy()
        self.update()

    def paintEvent(self, event):
        p = G.QPainter(self)
        p.fillRect(self.rect(), G.QColor("#172b3d"))
        if self.image.isNull():
            p.setPen(G.QColor("#d6e5ee"))
            p.drawText(self.rect(), Qt.AlignCenter, "테스트 촬영 또는 미리보기를 시작하세요.")
        else:
            p.drawImage(self.rect(), self.image)
            x = int((self.position + 0.5) * self.width() / self.image.width())
            for color, width in (("#173042", 3), ("#ffea80", 1)):
                p.setPen(G.QPen(G.QColor(color), width))
                p.drawLine(x, 0, x, self.height())
                if self.pixel_y is not None:
                    y = int((self.pixel_y + 0.5) * self.height() / self.image.height())
                    p.drawLine(x - 10, y, x + 10, y)
        p.end()


class Spectrum(W.QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(155)
        self.sample = None
        self.position = 0
        self.pixel_y = None
        self.envelope = True
        self.target = 0.85

    def paintEvent(self, event):
        p = G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing)
        area = C.QRectF(self.rect().adjusted(45, 12, -18, -24))
        p.setFont(G.QFont(self.font().family(), 9))
        for i in range(5):
            y = area.bottom() - area.height() * i / 4
            p.setPen(G.QColor("#e5ebef"))
            p.drawLine(C.QPointF(area.left(), y), C.QPointF(area.right(), y))
            p.setPen(G.QColor("#506676"))
            p.drawText(C.QRectF(0, y - 10, 37, 20), Qt.AlignRight | Qt.AlignVCenter, str(round(4095 * i / 4)))
        data = self.sample
        if data is None:
            p.drawText(area, Qt.AlignCenter, "수신한 라인의 밴드별 신호가 여기에 표시됩니다.")
            p.end()
            return
        n = len(data.mean)
        for i in range(6):
            x = area.left() + i * area.width() / 5
            p.drawText(C.QRectF(x - 18, area.bottom() + 3, 36, 20), Qt.AlignCenter, str(round((n - 1) * i / 5)))

        def points(curve):
            return [C.QPointF(area.left() + idx * area.width() / max(1, n - 1),
                              area.bottom() - float(value) * area.height() / 4095)
                    for idx, value in enumerate(curve)]

        if self.envelope:
            p.setPen(Qt.NoPen)
            p.setBrush(G.QColor("#e1eef6"))
            p.drawPolygon(G.QPolygonF(points(data.envelope[0]) + points(data.envelope[1])[::-1]))
            p.setBrush(Qt.NoBrush)
        p.setPen(G.QPen(G.QColor("#bf7714"), 1, Qt.DashLine))
        y = area.bottom() - self.target * area.height()
        p.drawLine(C.QPointF(area.left(), y), C.QPointF(area.right(), y))
        selected = (data.spectra[:, self.position] if self.pixel_y is None
                    else data.pixel_rows[self.pixel_y][:, self.position])
        for values, color in ((data.mean, TEAL), (selected, ACCENT)):
            p.setPen(G.QPen(G.QColor(color), 2))
            p.drawPolyline(G.QPolygonF(points(values)))
        p.end()


class AcquisitionDialog(W.QDialog):
    progress = C.Signal(str, object)

    def __init__(self, parent, config, commit):
        super().__init__(parent)
        self.config = deepcopy(config)
        self.commit = commit
        self.device_key = diag.profile_key(config)
        self.active = ""
        self.closing = False
        self.reapply = False
        self.stop_event = Event()
        self.current = None
        self.latest = deque(maxlen=1)
        self.pixel_y = None
        self.actual = {}
        self.mismatches = []
        self.session = QtTaskRunner(parent=self)
        self.session.succeeded.connect(self._succeeded)
        self.session.failed.connect(self._failed)
        self.session.finished.connect(self._finished)
        self.progress.connect(self._progress, Qt.QueuedConnection)
        self.setWindowTitle("GigE 카메라 설정 및 촬영 진단")
        self.setStyleSheet(DIALOG_STYLE)
        self.setMinimumSize(780, 510)
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        scroll = W.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(W.QFrame.NoFrame)
        scroll.setStyleSheet("QScrollArea {background: transparent;}")
        layout.addWidget(scroll)
        body = W.QWidget()
        body.setStyleSheet("QWidget#diag {background: white;}")
        body.setObjectName("diag")
        scroll.setWidget(body)
        root = W.QVBoxLayout(body)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(12)
        camera = config["lumo"]
        model = "FX10+" if config["camera_model"] == "fx10plus" else "FX17e"
        self.address = label(camera.get("ip_address") or "IP 자동 확인", "small")
        root.addLayout(row(label(f"Specim {model}   ·   GigE Vision", "heading"),
                           label(camera.get("serial_number") or camera["mac_address"], "small"),
                           None, label(camera.get("interface_name") or "자동", "small"), self.address))
        columns = W.QHBoxLayout()
        columns.setSpacing(12)
        root.addLayout(columns, 1)
        self._settings(panel(columns))
        self._diagnostics(panel(columns, 1))
        self.message = label("장비 값 불러오기는 설정을 변경하지 않습니다. 촬영을 시작하면 입력값을 적용합니다.")
        self.message.setWordWrap(True)
        self.message.setMinimumHeight(38)
        self.message.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        self.close_button = button("닫기", self.reject, "close")
        self.save = button("AIO 설정 저장", self._save, "save")
        footer = row(self.message, self.close_button, self.save)
        footer.setStretch(0, 1)
        self.close_button.setMinimumWidth(94)
        self.save.setMinimumWidth(155)
        root.addLayout(footer)
        self._set_values(diag.acquisition(config))
        self._busy(False)
        screen = self.screen().availableGeometry()
        self.resize(min(screen.width() - 32, 1190), min(screen.height() - 58, 785))

    def _settings(self, layout):
        self.read = button("장비 값 불러오기", lambda: self._start("read"))
        layout.addLayout(row(label("카메라 획득 설정", "heading"), None, self.read))
        grid = W.QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(7)
        grid.addWidget(label("항목", "small"), 0, 0)
        grid.addWidget(label("입력값", "small"), 0, 1)
        self.actual_title = label("장비 값", "small")
        grid.addWidget(self.actual_title, 0, 2, Qt.AlignRight)
        self.fields, self.actual_labels = {}, {}
        for i, (key, (name, low, high, precision)) in enumerate(FIELDS.items(), 1):
            field = W.QDoubleSpinBox() if precision else W.QSpinBox()
            if precision:
                field.setDecimals(precision)
            field.setRange(low, high)
            field.setKeyboardTracking(False)
            field.setMinimumWidth(124)
            field.setAlignment(Qt.AlignRight)
            if key == "gain":
                field.setSpecialValueText("장비 값 유지")
                field.setToolTip("변경하지 않으려면 아래의 Gain 유지에 체크하세요.")
            self.fields[key] = field
            grid.addWidget(label(name), i, 0)
            grid.addWidget(field, i, 1)
            self.actual_labels[key] = label("—")
            self.actual_labels[key].setMinimumWidth(76)
            self.actual_labels[key].setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            grid.addWidget(self.actual_labels[key], i, 2, Qt.AlignRight)
        self.rgb = W.QLineEdit()
        self.rgb.setPlaceholderText("R, G, B")
        grid.addWidget(label("RGB 밴드"), i + 1, 0)
        grid.addWidget(self.rgb, i + 1, 1, 1, 2)
        layout.addLayout(grid)
        self.keep_gain = W.QCheckBox("Gain 유지")
        self.keep_gain.toggled.connect(self._gain_changed)
        self.mirror = W.QCheckBox("좌우 반전")
        self.mirror.setChecked(bool(self.config.get("breeze_compat", {}).get("mirror_line")))
        self.defaults = button("모델 기본값", self._load_defaults, "close")
        self.defaults.setToolTip("선택한 모델의 기본값을 입력란에만 불러옵니다.")
        layout.addLayout(row(self.keep_gain, self.mirror, None, self.defaults))
        self.compare = label("장비 값은 조회 또는 촬영 후 표시됩니다.", "small")
        self.compare.setMinimumHeight(32)
        self.compare.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        self.compare.setWordWrap(True)
        layout.addWidget(self.compare)
        layout.addStretch()
        layout.addWidget(label("장비별 프로필", "heading"))
        self.presets = W.QComboBox()
        self.presets.setEditable(True)
        self.presets.setInsertPolicy(W.QComboBox.NoInsert)
        self.presets.lineEdit().setMaxLength(40)
        self.presets.setSizePolicy(W.QSizePolicy.Expanding, W.QSizePolicy.Fixed)
        self.presets.setMinimumWidth(165)
        self.profiles = deepcopy(self.config.get("acquisition_profiles", {}).get(self.device_key, {}))
        self.presets.addItems(list(self.profiles))
        self.presets.setEditText(self.config.get("active_profiles", {}).get(self.device_key, "기본"))
        self.restore = button("불러오기", self._load_profile)
        layout.addLayout(row(self.presets, self.restore))
        layout.addWidget(label("이름을 바꿔 저장하면 새 프로필이 만들어집니다.", "small"))
        for key in ("binning_spectral", "binning_spatial"):
            self.fields[key].valueChanged.connect(self._binning_changed)
        for field in self.fields.values():
            field.valueChanged.connect(self._compare)

    def _diagnostics(self, layout):
        self.limit = W.QSpinBox()
        self.limit.setRange(1, 256)
        self.limit.setValue(64)
        self.limit.setSuffix(" 라인")
        self.limit.setMinimumWidth(100)
        self.test = button("설정 적용 테스트", self._apply_test, "primary")
        self.live = button("실시간 미리보기", lambda: self._start("live"))
        self.stop = button("정지", self._stop, "save")
        layout.addLayout(row(label("촬영 진단", "heading"), None, self.limit, self.test, self.live, self.stop))
        self.preview = Preview()
        layout.addWidget(self.preview, 2)
        self.position = W.QSlider(Qt.Horizontal)
        width = self.config["camera"]["spatial_width"]
        self.position.setRange(0, width - 1)
        self.position.setValue(width // 2)
        self.x_label = label(f"X = {width // 2} px", "small")
        self.x_label.setMinimumWidth(82)
        self.preview.selected.connect(self._pick_pixel)
        self.preview.setToolTip("클릭한 픽셀의 스펙트럼을 봅니다. 슬라이더를 움직이면 선택한 X의 평균으로 돌아옵니다.")
        self.position.valueChanged.connect(self._pick_column)
        self.retry = W.QCheckBox("끊김 시 1회 재연결")
        self.retry.setToolTip("실시간 미리보기에서만 같은 장비에 다시 연결합니다.")
        self.save_raw = W.QCheckBox("테스트 원본 저장")
        self.save_raw.setToolTip("설정 적용 테스트를 완료하면 output/raw에 추론 테스트용 세션을 저장합니다.")
        self.saved_path = None
        layout.addLayout(row(self.x_label, self.position, self.save_raw, self.retry))
        self.plot = Spectrum()
        self.show_range = W.QCheckBox("P01–P99")
        self.show_range.setChecked(True)
        self.show_range.toggled.connect(self._plot)
        self.target = W.QSpinBox()
        self.target.setRange(10, 99)
        self.target.setValue(85)
        self.target.setSuffix("%")
        self.target.valueChanged.connect(self._plot)
        loc, avg = label("━━ X 평균"), label("━━ 전체 평균")
        self.selected_label = loc
        loc.setStyleSheet(f"color: {ACCENT};")
        avg.setStyleSheet(f"color: {TEAL};")
        layout.addLayout(row(label("스펙트럼 (DN)", "heading"), None, loc, avg, self.show_range,
                             label("목표", "small"), self.target))
        layout.addWidget(self.plot, 3)
        self.quality = label("노출 대기")
        self.signal_info = label("가로축은 밴드 번호입니다. 영상을 클릭해 X 위치를 선택하세요.", "small")
        layout.addLayout(row(self.quality, None, self.signal_info))
        metrics = W.QGridLayout()
        self.values = {}
        for i, name in enumerate(("최소 DN", "평균 DN", "최대 DN", "수신 FPS", "패킷 유실률", "수신 라인")):
            self.values[name] = label("—", "number")
            metrics.addWidget(label(name, "small"), 0, i)
            metrics.addWidget(self.values[name], 1, i)
            metrics.setColumnStretch(i, 1)
        layout.addLayout(metrics)
        self.counters = label("패킷 · 미완성 라인 · 라인 누락 · 앱 버퍼 누락", "small")
        self.counters.setToolTip("유실률은 트레일러로 총 데이터 패킷 수가 확인된 라인만 집계합니다.")
        layout.addWidget(self.counters)

    def _set_values(self, values):
        blockers = [C.QSignalBlocker(widget) for widget in self.fields.values()]
        for key, field in self.fields.items():
            if key in values:
                value = values[key]
                if value is None:
                    field.setValue(field.minimum())
                else:
                    field.setValue(round(value) if isinstance(field, W.QSpinBox) else value)
        if "gain" in values:
            self.keep_gain.setChecked(values["gain"] is None)
        if "rgb_bands" in values:
            self.rgb.setText(", ".join(map(str, values["rgb_bands"])))
        self.last_bins = {key: self.fields[key].value() for key in ("binning_spectral", "binning_spatial")}
        del blockers
        self._compare()

    def _gain_changed(self, keep):
        field = self.fields["gain"]
        if not keep and field.value() == field.minimum():
            field.setValue(self.actual.get("gain") or 0.0)
        field.setEnabled(not keep and self.active in ("", "live"))
        self._compare()

    def _binning_changed(self):
        for key, dimension in (("binning_spectral", "band_count"), ("binning_spatial", "spatial_width")):
            new, old = self.fields[key].value(), self.last_bins[key]
            if new == old:
                continue
            self.last_bins[key] = new
            size = self.fields[dimension].value()
            adjusted = max(1, round(size * old / new))
            self.fields[dimension].setValue(adjusted)
            if dimension == "band_count":
                self._rescale_rgb(size, self.fields[dimension].value())
            self._note("비닝에 맞춰 예상 해상도를 계산했습니다. 테스트 촬영으로 장비 값을 확인하세요.")

    def _rescale_rgb(self, old, new):
        try:
            bands = [int(i) for i in self.rgb.text().split(",")]
        except ValueError:
            return
        if old != new and old > 0 and len(bands) == 3:
            self.rgb.setText(", ".join(str(min(new - 1, max(0, round(v * new / old)))) for v in bands))

    def _values(self):
        result = {key: field.value() for key, field in self.fields.items()}
        if self.keep_gain.isChecked() or result["gain"] == self.fields["gain"].minimum():
            result["gain"] = None
        return result

    def _draft(self):
        values = self._values()
        try:
            values["rgb_bands"] = [int(x) for x in self.rgb.text().split(",")]
        except ValueError:
            raise ValueError("RGB 밴드 번호 세 개를 쉼표로 구분하세요.") from None
        cfg = diag.update_acquisition(self.config, values)
        cfg.setdefault("breeze_compat", {})["mirror_line"] = self.mirror.isChecked()
        diag.validate(cfg)
        return cfg

    def _load_defaults(self):
        values = diag.acquisition_defaults(self.config["camera_model"])
        self._set_values(values)
        self.mirror.setChecked(values["mirror_line"])
        self._note("모델 기본값을 불러왔습니다. 설정 적용 테스트 후 AIO 설정 저장을 누르세요.")

    def _load_profile(self):
        saved = self.profiles.get(self.presets.currentText().strip())
        if not saved:
            self._note("이 장비에 저장된 프로필을 선택하세요.", True)
            return
        self._set_values(saved)
        self.mirror.setChecked(bool(saved.get("mirror_line")))
        self._note("프로필을 입력란에 불러왔습니다. 테스트 촬영 또는 AIO 설정 저장을 선택하세요.")

    def _save(self):
        try:
            name = self.presets.currentText().strip()
            if not name:
                raise ValueError("저장할 프로필 이름을 입력하세요.")
            draft = self._draft()
            profiles = draft.setdefault("acquisition_profiles", {}).setdefault(self.device_key, {})
            profiles[name] = {**diag.acquisition(draft), "mirror_line": self.mirror.isChecked()}
            draft.setdefault("active_profiles", {})[self.device_key] = name
            self.commit(draft)
        except (ValueError, OSError) as exc:
            self._note(str(exc), True)
            return
        self.config = draft
        self.profiles = deepcopy(profiles)
        if self.presets.findText(name) < 0:
            self.presets.addItem(name)
        self.presets.setCurrentText(name)
        self.restore.setEnabled(True)
        self._note(f"‘{name}’ 프로필과 연결 설정을 AIO에 저장했습니다. 다음 연결부터 적용됩니다.")

    def _compare(self):
        if not self.actual:
            return
        self.mismatches = diag.differences(diag.update_acquisition(self.config, self._values()), self.actual)
        for key, widget in self.actual_labels.items():
            value = self.actual.get(key)
            widget.setText(f"{value:.7g}" if value is not None else "—")
            widget.setStyleSheet("color: #ac530e;" if key in self.mismatches else "color: #167765;")
        if self.mismatches:
            self.compare.setText("값이 다르거나 확인할 수 없는 항목 · " +
                                 ", ".join(FIELDS[k][0].split()[0] for k in self.mismatches))
        else:
            self.compare.setText("입력값과 장비에서 확인한 값이 일치합니다.")

    def _note(self, text, warning=False):
        self.message.setStyleSheet("color: #a24413;" if warning else "color: #4B4B4B;")
        self.message.setText(text)
        self.message.setToolTip(text)

    def _busy(self, busy):
        for widget in (self.read, self.defaults, self.test, self.live, self.limit, self.keep_gain, self.rgb, self.mirror,
                       self.save, self.presets, self.retry, self.save_raw, *self.fields.values()):
            widget.setEnabled(not busy)
        self.restore.setEnabled(not busy and bool(self.profiles))
        self.fields["gain"].setEnabled(not busy and not self.keep_gain.isChecked())
        self.stop.setEnabled(busy and self.active != "read")
        self.test.setText("변경 적용" if self.active == "live" else "설정 적용 테스트")
        if self.active == "live":
            for widget in (self.keep_gain, self.mirror, self.rgb, *self.fields.values()):
                widget.setEnabled(True)
            self.fields["gain"].setEnabled(not self.keep_gain.isChecked())

    def _apply_test(self):
        if self.active != "live":
            self._start("test")
            return
        try:
            self._draft()
        except ValueError as exc:
            self._note(str(exc), True)
            return
        self.reapply = True
        self._stop()
        self._note("연결을 정리한 뒤 변경한 값으로 다시 촬영합니다.")

    def _start(self, action):
        if self.active:
            return
        try:
            config = deepcopy(self.config) if action == "read" else self._draft()
        except ValueError as exc:
            self._note(str(exc), True)
            return
        self.active = action
        self._busy(True)
        self.stop_event = Event()
        stop = self.stop_event
        self.actual = {}
        self.current = self.plot.sample = None
        self.latest.clear()
        self._pick_column()
        self.plot.update()
        self.preview.image = G.QImage()
        self.preview.update()
        for item in (*self.actual_labels.values(), *self.values.values()):
            item.setText("—")
        self.quality.setText("노출 대기")
        self.signal_info.setText("")
        self.counters.setText("수신 대기")
        self.compare.setText("장비 응답 대기 중")
        self.live.setText("실시간 미리보기")
        self.actual_title.setText("장비 값" if action == "read" else "촬영 시 값")
        self._note("장비 설정을 읽고 있습니다." if action == "read" else "선택한 장비에 연결해 촬영을 시작합니다.")
        limit = self.limit.value() if action == "test" else None
        self.saved_path = None
        save_raw = action == "test" and self.save_raw.isChecked()
        retry = action == "live" and self.retry.isChecked()
        signal = self.progress.emit
        latest = self.latest

        def notify(name, data):
            # Keep only one raw snapshot when the GUI cannot keep up with acquisition.
            if name == "measurement":
                latest.append(data)
                signal(name, None)
            else:
                signal(name, data)


        def run(cancel):
            if action == "read":
                return diag.read_device_settings(config)
            try:
                return diag.capture(config, limit, stop, notify, open_gige_camera, save_raw=save_raw)
            except (OSError, RuntimeError) as exc:
                if not retry or stop.is_set() or not diag.is_disconnect(exc):
                    raise
                notify("retry", str(exc))
                if not stop.wait(1):
                    return diag.capture(config, limit, stop, notify, open_gige_camera)
                return 0

        self.session.submit(action, run)

    @C.Slot(str, object)
    def _progress(self, name, data):
        if not self.active or self.closing:
            return
        if name == "actual":
            self.actual, ip = data
            if ip:
                self.config["lumo"]["ip_address"] = ip
            self.address.setText(ip or "IP 미확인")
            # Keep the verified 224-band geometry when saving either FX17e variant.
            # Setting the factor via _set_values avoids scaling RGB and bands twice.
            confirmed = self.actual.get("binning_spectral")
            requested = self.fields["binning_spectral"].value()
            if (self.config["camera_model"] == "fx17e"
                    and self.fields["band_count"].value() == self.actual.get("band_count") == 224
                    and (requested, confirmed) in ((1, 2), (2, 1))):
                self._set_values({"binning_spectral": confirmed})
            else:
                self._compare()
            if self.active == "live" and not self.stop_event.is_set():
                self.test.setEnabled(True)
                self._note("미리보기 중 · 입력값을 바꾼 뒤 변경 적용을 누르면 같은 장비로 촬영을 다시 시작합니다.")
            else:
                self._note("촬영 중 · 영상은 밝기를 자동 조절하며 신호 분석에는 원시값을 사용합니다.")
        elif name == "saved":
            self.saved_path = data
        elif name == "retry":
            self.test.setEnabled(False)
            self._note("연결이 끊겨 같은 장비에 한 번 더 연결합니다.", True)
        elif name == "measurement":
            if not self.latest:
                return
            data = self.current = self.latest.pop()
            width = data.spectra.shape[1]
            if self.position.maximum() != width - 1:
                self.position.setRange(0, width - 1)
                self.position.setValue(width // 2)
            self.preview.set_image(data.image)
            self.plot.sample = data
            self._plot()
            signal = data.quality["intensity"]
            state = data.quality["exposure_status"]
            self.quality.setText(QC_LABELS[state])
            self.quality.setStyleSheet("color: #097763;" if state == "ok" else "color: #a24413;")
            rate = f"{data.fps:.1f}" if data.fps is not None else "—"
            loss = f"{100 * data.missing / data.expected:.3f}%" if data.expected else "—"
            for field, text in zip(self.values.values(), (
                f"{signal['min']:.0f}", f"{signal['mean']:.1f}", f"{signal['max']:.0f}", rate, loss, str(data.lines),
            )):
                field.setText(text)
            self.counters.setText(
                f"패킷 누락 {data.missing:,} / {data.expected:,}   ·   미완성 라인 {data.incomplete}   ·   "
                f"라인 누락 {data.gaps}   ·   앱 버퍼 누락 {data.discarded}"
            )

    def _pick_pixel(self, x, y):
        self.position.setValue(x)
        self.pixel_y = y
        self._plot()

    def _pick_column(self):
        self.pixel_y = None
        self._plot()

    def _plot(self):
        x = self.position.value()
        if self.current and self.pixel_y is not None:
            self.pixel_y = min(self.pixel_y, len(self.current.pixel_rows) - 1)
        self.plot.pixel_y = self.preview.pixel_y = self.pixel_y
        if self.pixel_y is not None:
            self.selected_label.setText("━━ 픽셀")
            self.x_label.setText(f"X {x}  Y {self.pixel_y}")
        else:
            self.selected_label.setText("━━ X 평균")
            self.x_label.setText(f"X = {x} px")
        self.preview.position = self.plot.position = x
        self.plot.target = self.target.value() / 100
        self.plot.envelope = self.show_range.isChecked()
        self.preview.update()
        self.plot.update()
        if self.current:
            data = self.current
            peak = data.quality["intensity"]["p99"] / 4095
            suggested = data.suggested_exposure(self.actual.get("integration_time_us"), self.plot.target)
            hint = f"{suggested:,.0f} µs" if suggested else "—"
            self.signal_info.setText(f"최근 {data.sampled}라인   ·   P99 {peak:.1%}   ·   예상 노출 {hint}")
            self.signal_info.setToolTip("목표 밝기와 원시 신호 P99로 계산한 참고값입니다. 자동으로 적용되지 않습니다.")

    @C.Slot(str, object)
    def _succeeded(self, action, result):
        if self.closing:
            return
        if action == "read":
            actual, ip = result
            self.config["lumo"]["ip_address"] = ip
            self.address.setText(ip)
            self.actual = actual
            old = self.fields["band_count"].value()
            self._set_values(actual)
            self._rescale_rgb(old, self.fields["band_count"].value())
            self._note("장비 값을 입력란에 불러왔습니다. ‘—’ 항목은 기존 입력값을 유지합니다.")
        else:
            if self.saved_path:
                self._note(f"{result}라인 저장 완료 · output/raw/{self.saved_path.name}")
                self.message.setToolTip(str(self.saved_path))
                return
            done = "정지" if self.stop_event.is_set() else "촬영 완료"
            self._note(f"{done} · {result}라인 수신. 다음 연결에도 이 설정을 사용하려면 AIO 설정 저장을 누르세요.")

    @C.Slot(str, object)
    def _failed(self, action, failure):
        self.reapply = False
        if not self.closing:
            self._note(f"장비 확인 필요 · {failure.message}", True)
            if diag.is_disconnect(failure.exception):
                self.live.setText("다시 연결 · 미리보기")
            if not self.actual:
                self.compare.setText("장비 값을 확인하지 못했습니다.")

    @C.Slot(str)
    def _finished(self, action):
        self.active = ""
        self._busy(False)
        if self.closing:
            super().reject()
        elif self.reapply:
            self.reapply = False
            self._start("live")

    def _stop(self):
        self.stop_event.set()
        self.stop.setEnabled(False)
        self.test.setEnabled(False)
        for field in (*self.fields.values(), self.rgb, self.keep_gain, self.mirror):
            field.setEnabled(False)
        self._note("수신을 정지하고 카메라 연결을 해제하고 있습니다.")

    def reject(self):
        if self.active:
            self.closing = True
            self._stop()
        else:
            super().reject()

    def closeEvent(self, event):
        if self.active:
            self.reject()
            event.ignore()
        else:
            super().closeEvent(event)
