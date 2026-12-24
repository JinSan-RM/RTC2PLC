"""Select the hardware before creating any device manager."""
from PySide6 import QtWidgets as W

from src.utils.equipment_mode import INTEGRATED, LABELS, PREFERENCE, preferred_mode, save_preference


def _combo(selected):
    combo = W.QComboBox()
    combo.setObjectName("input_field")
    combo.setFixedHeight(40)
    combo.addItem("일체형 · EtherCAT / Modbus", INTEGRATED)
    combo.addItem("분리형 · XGT PLC", "plc")
    combo.setCurrentIndex(combo.findData(selected))
    return combo


class EquipmentDialog(W.QDialog):
    def __init__(self, selected):
        super().__init__()
        self.setWindowTitle("위드위 장비 관리자")
        self.setMinimumWidth(470)
        self.setStyleSheet("""
            QDialog {background:white;}
            QLabel {color:#48515B; font:14px 'Malgun Gothic';}
            QLabel#title {color:#262B34; font-size:21px; font-weight:bold;}
            QComboBox {background:white; color:#252A33; font:16px 'Malgun Gothic';
                       border:1px solid #CCD3D9; border-radius:5px; padding:0 10px;}
            QComboBox QAbstractItemView {background:white; color:#252A33; selection-background-color:#54B9DE;}
            QPushButton {background:white; color:#343942; font:15px 'Malgun Gothic';
                         border:1px solid #CCD3D9; border-radius:5px; min-height:40px; padding:0 18px;}
            QPushButton#start {background:#1EB98E; border:0; color:white; font-weight:bold;}
            QPushButton#start:hover {background:#159974;}
        """)
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(26, 22, 26, 22)
        layout.setSpacing(14)
        title = W.QLabel("장비 유형 선택")
        title.setObjectName("title")
        layout.addWidget(title)
        layout.addWidget(W.QLabel("두 유형 모두 Specim GigE와 RAW 객체 추론을 지원합니다."))
        self.choice = _combo(selected)
        layout.addWidget(self.choice)
        self.detail = W.QLabel()
        self.choice.currentIndexChanged.connect(self._refresh)
        self._refresh()
        layout.addWidget(self.detail)
        footer = W.QHBoxLayout()
        cancel = W.QPushButton("취소")
        cancel.clicked.connect(self.reject)
        self.start = W.QPushButton("선택한 장비로 시작")
        self.start.setObjectName("start")
        self.start.clicked.connect(self.accept)
        footer.addStretch()
        footer.addWidget(cancel)
        footer.addWidget(self.start)
        layout.addSpacing(5)
        layout.addLayout(footer)
        cancel.setDefault(True)
        self.start.setAutoDefault(False)

    def _refresh(self):
        if self.choice.currentData() == INTEGRATED:
            self.detail.setText("RGB 2대 · EtherCAT 및 Modbus에 연결합니다.")
        else:
            self.detail.setText("RGB 1대 · XGT PLC에 연결합니다.")


class ModeSetting(W.QWidget):
    def __init__(self, active_mode, path=PREFERENCE):
        super().__init__()
        self.path = path
        self.active_mode = active_mode
        layout = W.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        title = W.QLabel("장비 유형   ·   현재 " + LABELS[active_mode])
        title.setObjectName("title_label")
        self.choice = _combo(preferred_mode(path) if path.is_file() else active_mode)
        self.choice.setMinimumWidth(260)
        self.apply_button = W.QPushButton("다음 실행에 적용")
        self.apply_button.setObjectName("test_btn")
        self.apply_button.setFixedSize(180, 40)
        self.apply_button.clicked.connect(self._apply)
        self.notice = W.QLabel("시작할 때 다시 선택할 수 있습니다.")
        self.notice.setObjectName("name_label")
        self.notice.setWordWrap(True)
        for control in (title, self.choice, self.apply_button, self.notice):
            layout.addWidget(control)
        layout.setStretch(3, 1)

    def _apply(self):
        mode = self.choice.currentData()
        try:
            save_preference(mode, self.path)
        except OSError as exc:
            self.notice.setText("저장 실패 · " + str(exc))
            return
        self.notice.setText(f"다음 실행 시 {LABELS[mode]}으로 표시됩니다.")
