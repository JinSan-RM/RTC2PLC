"""Local replay preview in CameraTab's existing dialog style."""
from pathlib import Path

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

from .camera_widgets import DIALOG_STYLE, button, label, panel, row


class InferenceResultDialog(W.QDialog):
    def __init__(self, parent, result):
        super().__init__(parent)
        self.setWindowTitle("초분광 추론 테스트")
        self.setStyleSheet(DIALOG_STYLE)
        self.resize(880, 440)
        self.outputs = result["screen_outputs"]
        self.folder = Path(result["summary_path"]).parent
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(14)
        self.view = W.QComboBox()
        self.view.setMinimumWidth(175)
        objects = result.get("inference_mode") == "foreground_first"
        for key, name in (("line_object_overlay_png", "객체 오버레이"),
                          ("line_overlay_png", "객체 영역" if objects else "픽셀 오버레이"),
                          ("line_preview_png", "모델 입력 RGB"),
                          ("line_class_map_png", "클래스 맵")):
            if self.outputs.get(key):
                self.view.addItem(name, key)
        layout.addLayout(row(label("추론 테스트 결과", "heading"), None, self.view))
        body = panel(layout, 1)
        self.image = label("")
        self.image.setAlignment(C.Qt.AlignCenter)
        self.image.setMinimumSize(360, 130)
        self.image.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Ignored)
        body.addWidget(self.image, 1)
        counts = "   ·   ".join(f"{key} {count}개" for key, count in result["objects_per_class"].items())
        summary = label(f"{result.get('mode', result['input_kind'])}   ·   {result['tested_frames']}/{result['source_frames']}라인"
                        f"   ·   분석 구간 {result['window_count']}개"
                        f"   ·   객체 {result['total_objects']}개")
        summary.setToolTip(result["description"])
        body.addWidget(summary)
        if result.get("decision_tuning") and counts:
            counts += (f"    |    보정으로 변경 {result['corrected_objects']}개"
                       f"   ·   판정 보류 {result['rejected_objects']}개")
        classes = label(counts or "검출된 객체가 없습니다.")
        classes.setWordWrap(True)
        body.addWidget(classes)
        source = label(Path(result["model_path"]).name)
        source.setToolTip(result["model_path"])
        source.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        footer = row(source, button("결과 폴더", self._open_folder), button("닫기", self.accept, "save"))
        footer.setStretch(0, 1)
        layout.addLayout(footer)
        self.view.currentIndexChanged.connect(self._refresh)
        self.image.installEventFilter(self)
        self._refresh()

    def _open_folder(self):
        G.QDesktopServices.openUrl(C.QUrl.fromLocalFile(str(self.folder)))

    def eventFilter(self, widget, event):
        if widget is self.image and event.type() == C.QEvent.Resize:
            self._refresh()
        return super().eventFilter(widget, event)

    def _refresh(self):
        pixmap = G.QPixmap(self.outputs.get(self.view.currentData(), ""))
        if pixmap.isNull():
            self.image.setText("결과 폴더에서 이미지를 확인하세요.")
            return
        self.image.setPixmap(pixmap.scaled(self.image.size(), C.Qt.KeepAspectRatio, C.Qt.SmoothTransformation))
