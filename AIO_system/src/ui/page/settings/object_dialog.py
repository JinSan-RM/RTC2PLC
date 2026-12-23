"""Per-model controls shared by offline replay and the next live stream."""

from PySide6 import QtWidgets as W

from src.module.specim_gige.decision_tuning import (
    DecisionTuning,
    supports_decision_tuning,
)
from src.module.specim_gige.object_profile import SETTINGS_SCHEMA, read_tuning

from .camera_widgets import DIALOG_STYLE, button, label, panel, row


def _number(value, *, signed=False, score=False):
    box = W.QDoubleSpinBox()
    box.setDecimals(3)
    box.setRange(-1000 if signed else 0, 1 if score else 1000)
    box.setSingleStep(0.05 if score else 0.1)
    box.setValue(value)
    return box


class ObjectDialog(W.QDialog):
    def __init__(self, parent, selected):
        super().__init__(parent)
        self.selected = selected
        profile = selected.profile
        policy, enabled, origin = read_tuning(selected, parent._hyper_config())
        self.setWindowTitle("객체 판정 보정")
        self.setStyleSheet(DIALOG_STYLE)
        self.resize(680, 610)
        root = W.QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(10)
        mode = "실시간 · 재생" if profile.live_enabled else "재생 전용"
        root.addLayout(row(label("RAW 객체 판정 보정", "heading"), None, label(mode)))
        description = label(profile.display_name)
        description.setWordWrap(True)
        description.setToolTip(str(selected.module.model_path))
        root.addWidget(description)
        method = "중간 밝기" if profile.spectrum_method == "mid-intensity" else "평균"
        root.addWidget(
            label(
                f"대표 스펙트럼 {method}    ·    검출 기준 {profile.foreground_threshold:g}"
                f"    ·    최소 면적 {profile.min_area} px"
            )
        )
        if profile.live_enabled:
            root.addWidget(label("실시간 추론을 시작할 때 첫 32라인은 벨트를 비워 두세요."))
        close = button("닫기", self.reject, "close")
        if not supports_decision_tuning(selected):
            root.addWidget(label("이 모델은 판정 보정을 지원하지 않습니다. 모델의 기본 판정을 사용합니다."))
            root.addStretch()
            root.addLayout(row(None, close))
            return

        names = selected.classes
        if policy is None:
            defaults = ("HDPE", "PP", "PS") if {"HDPE", "PP", "PS"} <= set(names) else names[:3]
            policy = DecisionTuning(defaults[0], defaults[1], 1.4, defaults[2], 3.0)
        self.enabled = W.QCheckBox("모델별 판정 보정 사용")
        self.enabled.setChecked(enabled)
        root.addLayout(row(self.enabled, None, label("설정 출처  " + (origin or "기본값"))))
        area = W.QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(W.QFrame.NoFrame)
        root.addWidget(area, 1)
        form = W.QWidget()
        area.setWidget(form)
        layout = W.QVBoxLayout(form)
        layout.setContentsMargins(0, 0, 0, 0)
        body = panel(layout)
        choices = W.QGridLayout()
        body.addLayout(choices)
        self.source, self.target, self.guard = (W.QComboBox() for _ in range(3))
        for col, (title, combo, current) in enumerate(
            (
                ("원래 판정", self.source, policy.source_class),
                ("변경할 판정", self.target, policy.target_class),
                ("보호 클래스", self.guard, policy.guard_class),
            )
        ):
            combo.addItems(names)
            combo.setCurrentText(current)
            choices.addWidget(label(title), 0, col)
            choices.addWidget(combo, 1, col)
            choices.setColumnStretch(col, 1)
        self.margin = _number(policy.max_margin)
        self.guard_margin = _number(policy.min_guard_margin)
        body.addLayout(
            row(label("최대 전환 마진"), self.margin, None, label("최소 보호 마진"), self.guard_margin)
        )
        help_text = label(
            "변경할 클래스의 가중치가 더 크고 두 마진 조건을 통과할 때만 판정을 바꿉니다."
            " 최소 점수 미만은 Unknown으로 처리합니다."
        )
        help_text.setWordWrap(True)
        body.addWidget(help_text)
        scores = W.QGridLayout()
        body.addLayout(scores)
        for col, title in enumerate(("클래스", "가중치", "최소 점수 사용", "최소 점수")):
            scores.addWidget(label(title), 0, col)
        self.weights, self.thresholds, self.limits = {}, {}, {}
        for index, name in enumerate(names, 1):
            weight = self.weights[name] = _number(policy.class_weights.get(name, 0), signed=True)
            score = self.thresholds[name] = _number(policy.class_thresholds.get(name, 0), score=True)
            check = self.limits[name] = W.QCheckBox()
            check.setChecked(name in policy.class_thresholds)
            score.setEnabled(check.isChecked())
            check.toggled.connect(score.setEnabled)
            for col, control in enumerate((label(name), weight, check, score)):
                scores.addWidget(control, index, col)
        layout.addStretch()
        form.setEnabled(enabled)
        self.enabled.toggled.connect(form.setEnabled)
        self.save = button("AIO에 저장", self._save, "save")
        self.reset = button("Runtime 설정 사용", lambda: self._commit(None))
        self.reset.setToolTip(
            "이 모델의 AIO 보정값을 지웁니다. Runtime에 저장된 값이 없으면 보정이 꺼집니다."
        )
        self.reset.setEnabled(origin == "AIO")
        root.addLayout(row(self.reset, None, close, self.save))

    def _save(self):
        try:
            policy = DecisionTuning(
                source_class=self.source.currentText(),
                target_class=self.target.currentText(),
                guard_class=self.guard.currentText(),
                max_margin=self.margin.value(),
                min_guard_margin=self.guard_margin.value(),
                class_weights={key: box.value() for key, box in self.weights.items() if box.value()},
                class_thresholds={
                    key: box.value() for key, box in self.thresholds.items() if self.limits[key].isChecked()
                },
            )
            policy.bind(self.selected)
        except ValueError as exc:
            self.parent().app.on_popup("warning", "객체 판정 보정", str(exc))
            return
        self._commit(
            {
                "schema_version": SETTINGS_SCHEMA,
                "model_artifact_sha256": self.selected.artifact_id,
                "enabled": self.enabled.isChecked(),
                "policy": policy.to_dict(),
            }
        )

    def _commit(self, record):
        try:
            self.parent()._store_object_tuning(self.selected, record)
        except (OSError, ValueError) as exc:
            self.parent().app.on_popup("warning", "객체 판정 보정", str(exc))
            return
        self.accept()
