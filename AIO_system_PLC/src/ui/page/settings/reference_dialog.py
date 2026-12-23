"""Dark/White capture, review and selection within CameraTab."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from threading import Event

import numpy as np
from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

from src.module.specim_gige import reference_service as refs
from src.module.specim_gige.qt_tasks import QtTaskRunner
from src.utils.lumo_camera_service import open_gige_camera
from .camera_widgets import DIALOG_STYLE, button, label, panel, row

Qt = C.Qt
STATUS = {"pass": "적합", "warn": "주의", "fail": "사용 불가", "empty": "선택 대기", "unknown": "미확인"}
COLORS = {"dark": "#353535", "white": "#197EAC", "gap": "#218365"}


class ReferenceGraph(W.QWidget):
    def __init__(self):
        super().__init__()
        self.curves = {}
        self.setMinimumHeight(170)

    def set_means(self, planes):
        self.curves = {kind: plane.mean(axis=1) for kind, plane in planes.items()}
        if len(self.curves) == 2:
            self.curves["gap"] = self.curves["white"] - self.curves["dark"]
        self.update()

    def paintEvent(self, event):
        p = G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing)
        rect = C.QRectF(self.rect().adjusted(48, 12, -23, -27))
        p.fillRect(rect, G.QColor("white"))
        p.setPen(G.QColor("#555555"))
        if not self.curves:
            p.drawText(rect, Qt.AlignCenter, "기준을 촬영하거나 저장된 항목을 선택하세요.")
            p.end()
            return
        floor = -4095 if any(np.min(curve) < 0 for curve in self.curves.values()) else 0
        span = 4095 - floor
        for i in range(5):
            y = rect.bottom() - i * rect.height() / 4
            p.setPen(G.QColor("#E2E2E2"))
            p.drawLine(C.QPointF(rect.left(), y), C.QPointF(rect.right(), y))
            p.setPen(G.QColor("#555555"))
            p.drawText(C.QRectF(0, y - 10, 42, 20), Qt.AlignRight | Qt.AlignVCenter, str(round(floor + span*i/4)))
        n = len(next(iter(self.curves.values())))
        for i in range(7):
            x = rect.left() + i * rect.width() / 6
            p.drawText(C.QRectF(x-22, rect.bottom()+3, 44, 21), Qt.AlignCenter, str(round((n-1)*i/6)))
        for key, curve in self.curves.items():
            pen = G.QPen(G.QColor(COLORS[key]), 2)
            if key == "gap":
                pen.setStyle(Qt.DashLine)
            p.setPen(pen)
            p.drawPolyline(G.QPolygonF([
                C.QPointF(rect.left() + i * rect.width() / max(1, n-1),
                          rect.bottom() - (float(value)-floor) * rect.height() / span)
                for i, value in enumerate(curve)
            ]))
        p.end()


class ReferenceDialog(W.QDialog):
    progress = C.Signal(int)

    def __init__(self, parent, config, commit):
        super().__init__(parent)
        self.config = deepcopy(config)
        self.commit = commit
        self.current = deepcopy(refs.active(config))
        self.review = None
        self.capture_kind = ""
        self.closing = False
        self.stop = Event()
        self.tasks = QtTaskRunner(parent=self)
        self.tasks.succeeded.connect(self._captured)
        self.tasks.failed.connect(self._failed)
        self.tasks.finished.connect(self._finished)
        self.progress.connect(self._progress, Qt.QueuedConnection)
        self.setWindowTitle("Dark / White Reference 촬영 및 관리")
        self.setStyleSheet(DIALOG_STYLE)
        self.setMinimumSize(760, 490)
        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = W.QScrollArea()
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll)
        body = W.QWidget()
        body.setObjectName("scroll_content")
        scroll.setWidget(body)
        layout = W.QVBoxLayout(body)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        model = "FX10+" if config["camera_model"] == "fx10plus" else "FX17e"
        device = config["lumo"]
        cam = config["camera"]
        identity = device.get("serial_number") or device.get("mac_address")
        layout.addLayout(row(label("Reference 촬영", "heading"), None,
                             label(f"Specim {model}   ·   {identity}   ·   {cam['band_count']} 밴드 × "
                                   f"{cam['spatial_width']} px   ·   {cam['integration_time_us']} µs   ·   "
                                   f"{cam['line_rate_hz']:g} Hz")))
        capture = panel(layout)
        self.lines = W.QSpinBox()
        self.lines.setRange(1, 10000)
        self.lines.setValue(200)
        self.lines.setMinimumWidth(110)
        self.minimum = W.QDoubleSpinBox()
        self.minimum.setRange(0, 4095)
        self.minimum.setDecimals(1)
        self.minimum.setValue(self.current.get("minimum", refs.DEFAULT_REFERENCE_PAIR_MIN_DN))
        self.minimum.setMinimumWidth(100)
        self.minimum.setToolTip("White와 Dark 간 최소 신호 차이입니다. runtime의 기본 기준도 함께 검사합니다.")
        self.dark = button("Dark 촬영", lambda: self._start("dark"))
        self.white = button("White 촬영", lambda: self._start("white"))
        self.cancel = button("촬영 중지", self._cancel, "save")
        capture.addLayout(row(label("촬영 라인 수"), self.lines, None, label("최소 신호 차이 (DN)"),
                              self.minimum, None, self.dark, self.white, self.cancel))
        self.notice = label("Dark는 렌즈를 완전히 가리고, White는 실제 조명 아래에 흰색 기준판을 놓고 촬영하세요.")
        self.notice.setWordWrap(True)
        self.notice.setMinimumHeight(24)
        capture.addWidget(self.notice)

        self.latest = button("최신 불러오기", self._latest)
        self.use_active = button("적용값 불러오기", self._restore)
        self.folder = button("저장 폴더", self._open_folder, "close")
        layout.addLayout(row(label("저장된 Reference", "heading"), None, self.folder, self.latest, self.use_active))
        history = panel(layout, 1)
        grid = W.QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)
        self.selectors = {}
        self.summaries = {}
        for i, kind in enumerate(refs.KINDS):
            grid.addWidget(label(kind.title() + " Reference"), i, 0)
            combo = self.selectors[kind] = W.QComboBox()
            combo.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Fixed)
            combo.setMinimumWidth(370)
            combo.setMinimumHeight(38)
            combo.currentIndexChanged.connect(self._review)
            grid.addWidget(combo, i, 1)
            self.summaries[kind] = label("미선택")
            self.summaries[kind].setMinimumWidth(162)
            grid.addWidget(self.summaries[kind], i, 2)
        history.addLayout(grid)
        legend = []
        for key, name in (("dark", "━  Dark"), ("white", "━  White"), ("gap", "--  White - Dark")):
            item = label(name)
            item.setStyleSheet("color: " + COLORS[key])
            legend.append(item)
        history.addLayout(row(label("밴드별 평균 신호 (DN)", "heading"), None, *legend))
        self.graph = ReferenceGraph()
        history.addWidget(self.graph, 1)
        self.verdict = label("선택 대기", "heading")
        self.stats = label("")
        history.addLayout(row(self.verdict, None, self.stats))
        self.details = label("")
        self.details.setWordWrap(True)
        self.details.setMinimumHeight(35)
        self.details.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        history.addWidget(self.details)

        self.close_btn = button("닫기", self.reject, "close")
        self.activate = button("선택한 기준 적용", self._apply, "save")
        self.help = label("적용하면 현재 카메라 설정과 두 기준 경로를 저장합니다. Raw 입력에는 보정을 적용하지 않습니다.")
        self.help.setWordWrap(True)
        self.help.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        footer = row(self.help, self.close_btn, self.activate)
        footer.setStretch(0, 1)
        layout.addLayout(footer)
        self.minimum.valueChanged.connect(self._review)
        self._reload(self.current.get("paths", {}))
        self._busy(False)
        screen = self.screen().availableGeometry()
        self.resize(min(1070, screen.width()-40), min(780, screen.height()-66))

    def _paths(self):
        return {key + "_mean": combo.currentData() for key, combo in self.selectors.items() if combo.currentData()}

    def _reload(self, preferred, latest=False):
        self.candidates = {}
        try:
            entries = refs.list_saved(self.config)
        except OSError as error:
            entries = []
            self.notice.setText(f"목록을 읽을 수 없습니다. {error}")
        for kind, combo in self.selectors.items():
            key = kind + "_mean"
            with C.QSignalBlocker(combo):
                combo.clear()
                combo.addItem("저장된 항목 선택", "")
                for item in entries:
                    if item.kind != kind:
                        continue
                    path = str(item.path / "mean.npy")
                    self.candidates[path] = item
                    try:
                        date = datetime.fromisoformat(item.created_at).astimezone().strftime("%Y-%m-%d %H:%M:%S")
                    except ValueError:
                        date = item.path.name
                    exposure = f"{item.exposure_us:g}" if item.exposure_us is not None else "—"
                    marker = "  [적용 중]" if path == self.current.get("paths", {}).get(key) else ""
                    combo.addItem(f"{date}   ·   {item.frame_count}라인   ·   {exposure} µs   ·   Gain {item.gain}{marker}", path)
                    combo.setItemData(combo.count()-1, path, Qt.ToolTipRole)
                wanted = preferred.get(key, "")
                index = combo.findData(wanted)
                if latest or (not wanted and combo.count() > 1):
                    index = 1
                combo.setCurrentIndex(max(0, min(combo.count()-1, index)))
        self._review()

    def _review(self):
        paths = self._paths()
        for key, widget in self.summaries.items():
            item = self.candidates.get(paths.get(key + "_mean"))
            summary = STATUS[item.verdict] if item else "미선택"
            if item and item.score is not None:
                summary += f"   ·   {item.score}점"
            widget.setText(summary)
            widget.setToolTip("\n".join(item.issues) if item else "")
        self.review = result = refs.review(self.config, paths, self.minimum.value())
        self.graph.set_means(result.means)
        self.verdict.setText("품질 검사   ·   " + STATUS[result.status])
        self.verdict.setStyleSheet("color: " + {"fail": "#BB3636", "warn": "#9A5B0C", "pass": "#16765C"}.get(result.status, "#4B4B4B"))
        self.stats.setText(f"신호 차이 P01  {result.p01:.1f} DN     |     기준 미달  {result.low_ratio:.2%}"
                           if result.p01 is not None else "")
        self.details.setText(result.message)
        self.details.setToolTip(result.message)
        self.graph.setToolTip("가로축은 밴드 번호, 세로축은 위치별 신호를 평균한 DN 값입니다.")
        self.activate.setEnabled(result.usable and not self.capture_kind)

    def _latest(self):
        self._reload({}, latest=True)

    def _restore(self):
        self.minimum.setValue(self.current.get("minimum", refs.DEFAULT_REFERENCE_PAIR_MIN_DN))
        self._reload(self.current["paths"])

    def _open_folder(self):
        directory = refs.reference_root(self.config)
        if not directory.is_dir() or not G.QDesktopServices.openUrl(C.QUrl.fromLocalFile(str(directory))):
            self.notice.setText("저장된 촬영 폴더가 없습니다. 촬영을 완료하면 폴더가 생성됩니다.")

    def _busy(self, busy):
        for field in (self.lines, self.minimum, self.dark, self.white, self.latest, self.folder, *self.selectors.values()):
            field.setEnabled(not busy)
        self.activate.setEnabled(not busy and self.review is not None and self.review.usable)
        self.cancel.setEnabled(busy)
        self.use_active.setEnabled(not busy and bool(self.current.get("paths")))

    def _confirm(self, title, text):
        answer = W.QMessageBox.question(self, title, text, W.QMessageBox.Ok | W.QMessageBox.Cancel,
                                        W.QMessageBox.Cancel)
        return answer == W.QMessageBox.Ok

    def _start(self, kind):
        if self.capture_kind:
            return
        instructions = ("렌즈를 완전히 가려 빛이 들어오지 않도록 하세요." if kind == "dark" else
                        "렌즈 덮개를 제거하고 실제 조명 아래 흰색 기준판으로 촬영 영역을 채우세요.")
        count = self.lines.value()
        if not self._confirm(kind.title() + " Reference", f"{instructions}\n현재 장비 설정으로 {count}라인을 촬영합니다."):
            return
        self.capture_kind = kind
        self.stop = stop = Event()
        self._busy(True)
        self.notice.setText(f"{kind.title()} 촬영 준비 중")
        cfg, progress = deepcopy(self.config), self.progress.emit
        self.tasks.submit(kind, lambda _: refs.capture(cfg, kind, count, stop, progress, open_gige_camera))

    @C.Slot(int)
    def _progress(self, count):
        if self.capture_kind and not self.stop.is_set():
            self.notice.setText(f"{self.capture_kind.title()} 촬영 중   ·   {count} / {self.lines.value()} 라인")

    @C.Slot(str, object)
    def _captured(self, kind, directory):
        if directory is None:
            self.notice.setText("촬영을 중지했습니다. 기존 기준은 유지됩니다.")
            return
        self.notice.setText(f"{kind.title()} 촬영 완료 · 품질 검사 결과를 확인하고 사용할 두 기준을 적용하세요.")
        self._reload({**self._paths(), kind + "_mean": str(directory / "mean.npy")})

    @C.Slot(str, object)
    def _failed(self, kind, error):
        self.notice.setText(f"{kind.title()} 촬영 실패 · {error.message}")

    @C.Slot(str)
    def _finished(self, kind):
        self.capture_kind = ""
        self._busy(False)
        if self.closing:
            super().reject()

    def _apply(self):
        self._review()
        result = self.review
        if not result.usable:
            return
        if result.status == "warn" and not self._confirm("Reference 품질 주의", result.message + "\n이 조합을 적용할까요?"):
            return
        try:
            self.commit(self.config, result)
        except (OSError, ValueError) as error:
            self.notice.setText(str(error))
            return
        self.current = {"paths": result.paths, "minimum": result.minimum}
        self._restore()
        kind = self.config["inference"].get("model_input_kind", "raw")
        if kind in ("reflectance", "absorbance"):
            self.notice.setText("선택한 기준을 저장했습니다. 다음 추론부터 적용됩니다.")
        else:
            self.notice.setText("두 기준을 저장했습니다. 보정을 사용하려면 Model Input Kind를 변경한 뒤 추론 설정을 적용하세요.")
        self.use_active.setEnabled(True)

    def _cancel(self):
        self.stop.set()
        self.cancel.setEnabled(False)
        self.notice.setText("수신을 정지하고 연결을 해제하고 있습니다.")

    def reject(self):
        if self.capture_kind:
            self.closing = True
            self._cancel()
        else:
            super().reject()

    def closeEvent(self, event):
        if self.capture_kind:
            self.reject()
            event.ignore()
        else:
            super().closeEvent(event)
