"""Common camera dialogs inherit the existing CameraTab object-name styles."""
from PySide6 import QtWidgets as W
from PySide6.QtCore import Qt

DIALOG_STYLE = """
QDialog {background: white;}
QCheckBox, QSpinBox, QDoubleSpinBox, QComboBox, QLineEdit {color: #4B4B4B; font-size: 14px;}
QSpinBox, QDoubleSpinBox {min-height: 31px; background: white;}
QComboBox, QLineEdit {background: white; border: 1px solid #D4D4D4; border-radius: 4px; min-height: 32px; padding: 0px 8px;}
QComboBox QLineEdit {border: none; min-height: 28px;}
QComboBox QAbstractItemView {background: white; color: #353535; selection-background-color: #54B9DE;}
QPushButton {min-height: 38px; padding: 0px 15px;}
QPushButton#close_btn {background: #FFFFFF; border: 1px solid #D4D4D4; color: #353535; font-size: 16px; border-radius: 4px;}
QPushButton#close_btn:hover {background: #F3F4F6;}
QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled, QLineEdit:disabled {color: #777; background: #F3F4F6;}
"""

def label(text, style=""):
    widget = W.QLabel(text)
    widget.setTextFormat(Qt.PlainText)
    widget.setObjectName("title_label" if style in ("heading", "number") else "name_label")
    return widget


def button(text, slot, style=""):
    widget = W.QPushButton(text)
    widget.setObjectName({"save": "apply_btn", "close": "close_btn"}.get(style, "test_btn"))
    widget.setAutoDefault(False)
    widget.clicked.connect(slot)
    return widget


def row(*items):
    layout = W.QHBoxLayout()
    layout.setSpacing(8)
    for item in items:
        if item is None:
            layout.addStretch()
        else:
            layout.addWidget(item)
    return layout


def panel(layout, stretch=0):
    frame = W.QFrame()
    frame.setObjectName("contents_box")
    inner = W.QVBoxLayout(frame)
    inner.setContentsMargins(16, 14, 16, 14)
    inner.setSpacing(9)
    layout.addWidget(frame, stretch)
    return inner
