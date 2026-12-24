"""
Camera connection settings tab.
"""
import copy
from dataclasses import replace
from src.ui.equipment_dialog import ModeSetting
from src.utils.equipment_mode import PLC, is_integrated
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal, QSignalBlocker
from PySide6.QtGui import QDoubleValidator, QIntValidator
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QLabel, QPushButton, QLineEdit, QFrame, QScrollArea,
    QComboBox, QFileDialog, QSizePolicy, QSpacerItem,
)

from src.AI.cam.basler_manager import get_camera_count
from src.utils.config_util import (
    DEFAULT_SPECTRAL_MODEL_BUNDLE_PATH,
    DEFAULT_SPECTRAL_MODEL_PATH,
    ToggleButton,
    build_default_camera_connection_config,
)
from src.utils.lumo_camera_service import (
    find_lumo_device_index,
    find_lumo_network,
    is_low_quality_lumo_device,
    list_lumo_devices,
    sanitize_lumo_interface_name,
)
from src.utils.logger import log
from src.module.specim_gige.direct_backend import build_gige_provider, direct_camera_backend
from src.module.specim_gige.gige_discovery import list_gige_interfaces, specim_fx_camera_model
from src.module.specim_gige.fx_camera_discovery_dialog import pick_specim_fx_camera
from src.module.specim_gige.qt_tasks import QtTaskRunner
from src.module.specim_gige import diagnostics as diag, inference as spectral, raw_sessions
from src.ui.page.settings.acquisition_dialog import AcquisitionDialog
from src.module.specim_gige import reference_service as refs
from src.ui.page.settings.reference_dialog import ReferenceDialog
from src.ui.page.settings.inference_result import InferenceResultDialog
from src.ui.page.settings.plc_dialog import PlcDialog
from src.function.spectral_plc import profile_key as plc_profile_key


def _merge_missing(dst, defaults):
    changed = False
    for key, value in defaults.items():
        if key not in dst:
            dst[key] = value
            changed = True
        elif isinstance(dst[key], dict) and isinstance(value, dict):
            changed = _merge_missing(dst[key], value) or changed
    return changed


class SpectralInferenceTestWorker(QThread):
    """Run a short replay inference test without blocking the settings UI."""

    result_ready = Signal(object)
    error_ready = Signal(str)

    def __init__(self, *, selected, session_dir, config, max_frames=256):
        super().__init__()
        self.selected = selected
        self.session_dir = Path(session_dir)
        self.config = copy.deepcopy(config)
        self.max_frames = int(max_frames)

    def run(self):
        try:
            shape, status = raw_sessions.replay_source(self.session_dir, self.config)
            selected = self.selected
            module = selected.module
            params = spectral.prepare(selected, self.config, shape, status).with_updates(
                max_frames=max(1, self.max_frames), dashboard=False, ack_api=False, stream_endpoint=None,
            )
            if selected.profile:
                from src.module.specim_gige.object_inference import replay
                self.result_ready.emit(replay(selected, self.config, self.session_dir, status))
                return
            module.output_root = spectral.REPORTS / selected.kind
            result = module.run_replay(
                session_dir=self.session_dir, params=params, prepared_model=selected.model,
                output_label_prefix=f"ui-{selected.kind}",
                preflight={
                    "source_band_count": shape[0], "source_spatial_width": shape[1],
                    "training_input_band_count": selected.bands, "selected_band_count": selected.selected,
                    "input_kind": selected.kind, "feature_config": selected.features,
                    "class_names": list(selected.classes),
                },
            )
            self.result_ready.emit(
                {
                    "ok": bool(result.ok),
                    "return_code": int(result.return_code),
                    "input_kind": selected.kind,
                    "model_path": str(module.model_path),
                    "description": selected.description,
                    "tested_frames": min(self.max_frames, status["frame_count"]),
                    "source_frames": status["frame_count"],
                    "session_dir": str(self.session_dir.resolve()),
                    "summary_path": str(result.summary_path),
                    "events_path": str(result.events_path),
                    "screen_outputs": result.screen_outputs(),
                    "window_count": int(result.runtime_summary.get("window_count", 0)),
                    "total_objects": int(result.runtime_summary.get("total_objects", 0)),
                    "objects_per_class": dict(result.runtime_summary.get("objects_per_class", {})),
                    "calibration": result.summary_payload.get("calibration", {}),
                }
            )
        except Exception as exc:  # noqa: BLE001
            self.error_ready.emit(str(exc))


class CameraTab(QWidget):
    """Camera connection controls."""

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.inference_test_worker = None
        self._ensure_config()
        self.init_ui()

    def _ensure_config(self):
        defaults = build_default_camera_connection_config()
        config = self.app.config.setdefault("camera_connection_config", {})
        if not isinstance(config, dict):
            config = {}
            self.app.config["camera_connection_config"] = config
        hyper = config.get("hyperspectral")
        if isinstance(hyper, dict) and direct_camera_backend(hyper) == "gige":
            values = diag.acquisition_defaults(hyper.get("camera_model"))
            defaults["hyperspectral"]["camera"] = {k: values[k] for k in diag.CAMERA_KEYS}
            defaults["hyperspectral"]["camera_backend"] = "gige"
        _merge_missing(config, defaults)
        return config

    def _rgb_config(self):
        config = self._ensure_config()
        rgb_cameras = config.setdefault("rgb_cameras", {})
        if not isinstance(rgb_cameras, dict):
            rgb_cameras = {}
            config["rgb_cameras"] = rgb_cameras
        defaults = build_default_camera_connection_config()["rgb_cameras"]["0"]
        key = str(self.rgb_selector.currentData()) if hasattr(self, "rgb_selector") else "0"
        if key == "1":
            defaults["camera_index"] = 1
        camera_config = rgb_cameras.setdefault(key, {})
        if not isinstance(camera_config, dict):
            camera_config = {}
            rgb_cameras[key] = camera_config
        _merge_missing(camera_config, defaults)
        return camera_config

    def _hyper_config(self):
        config = self._ensure_config()
        defaults = build_default_camera_connection_config()["hyperspectral"]
        hyper_config = config.setdefault("hyperspectral", {})
        if not isinstance(hyper_config, dict):
            hyper_config = {}
            config["hyperspectral"] = hyper_config
        _merge_missing(hyper_config, defaults)
        return hyper_config

    def _hyper_section(self, section_name):
        hyper_config = self._hyper_config()
        defaults = build_default_camera_connection_config()["hyperspectral"].get(section_name, {})
        section = hyper_config.setdefault(section_name, {})
        if not isinstance(section, dict):
            section = {}
            hyper_config[section_name] = section
        if isinstance(defaults, dict):
            _merge_missing(section, defaults)
        return section

    def init_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setSpacing(0)
        main_layout.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)

        scroll_content = QWidget()
        scroll_content.setObjectName("scroll_content")
        scroll_content.setMaximumWidth(1610)

        scroll_layout = QVBoxLayout(scroll_content)
        scroll_layout.setAlignment(Qt.AlignTop)
        scroll_layout.setSpacing(0)
        scroll_layout.setContentsMargins(0, 0, 0, 0)
        scroll_layout.addSpacing(25)

        self.mode_setting = ModeSetting(getattr(self.app, "equipment_mode", PLC))
        scroll_layout.addWidget(self.mode_setting)
        scroll_layout.addSpacing(22)
        self._create_rgb_section(scroll_layout)
        scroll_layout.addSpacing(30)
        self._create_hyperspectral_section(scroll_layout)
        scroll_layout.addSpacing(30)

        scroll.setWidget(scroll_content)
        main_layout.addWidget(scroll)
        self.apply_styles()

    def _create_section(self, parent_layout, title, status_name):
        layout = QVBoxLayout()
        layout.setSpacing(0)

        header_layout = QHBoxLayout()
        header_layout.setAlignment(Qt.AlignLeft)

        title_label = QLabel(title)
        title_label.setObjectName("title_label")
        header_layout.addWidget(title_label)
        header_layout.addSpacing(15)

        status_label = QLabel("대기")
        status_label.setObjectName(status_name)
        status_label.setStyleSheet(
            """
            color: #616161;
            font-size: 14px;
            font-weight: normal;
            """
        )
        header_layout.addWidget(status_label)
        header_layout.addStretch()

        layout.addLayout(header_layout)
        layout.addSpacing(15)

        contents_box = QFrame()
        contents_box.setObjectName("contents_box")

        contents_layout = QVBoxLayout(contents_box)
        contents_layout.setSpacing(25)
        contents_layout.setContentsMargins(30, 30, 30, 30)

        layout.addWidget(contents_box)
        parent_layout.addLayout(layout)
        return contents_layout, status_label

    def _create_rgb_section(self, parent_layout):
        rgb_config = self._rgb_config()
        contents_layout, self.rgb_status = self._create_section(
            parent_layout,
            "RGB 카메라 연결",
            "rgb_camera_status",
        )

        input_layout = self._settings_grid()

        if is_integrated(self.app):
            self.rgb_selector = QComboBox()
            self.rgb_selector.setObjectName("input_field")
            self.rgb_selector.addItem("RGB 카메라 1", 0)
            self.rgb_selector.addItem("RGB 카메라 2", 1)
            self.rgb_selector.setFixedSize(210, 40)
            input_layout.addWidget(self.rgb_selector, 0, 2)
            self.rgb_selector.currentIndexChanged.connect(self._load_rgb_channel)
        self.rgb_enabled = self._add_toggle(input_layout, 0, "사용 여부", bool(rgb_config.get("enabled", True)))
        self.rgb_index = self._add_int_input(
            input_layout,
            1,
            "장치 인덱스",
            rgb_config.get("camera_index", 0),
            0,
            16,
        )
        self.rgb_ip = self._add_text_input(
            input_layout,
            2,
            "Basler IP",
            rgb_config.get("camera_ip", ""),
            "IP 미지정 시 인덱스로 연결",
        )
        self.rgb_fallback = self._add_toggle(
            input_layout,
            3,
            "웹캠 대체",
            bool(rgb_config.get("fallback_webcam", True)),
        )

        contents_layout.addLayout(input_layout)
        contents_layout.addLayout(
            self._button_layout(
                test_text="카메라 검색",
                test_func=self.on_test_rgb,
                apply_func=self.on_apply_rgb,
            )
        )

    def _load_rgb_channel(self):
        cfg = self._rgb_config()
        self.rgb_enabled.setChecked(cfg["enabled"])
        self.rgb_index.setText(str(cfg["camera_index"]))
        self.rgb_ip.setText(cfg.get("camera_ip", ""))
        self.rgb_fallback.setChecked(cfg["fallback_webcam"])
        self.rgb_status.setText("설정 확인")

    def _create_hyperspectral_section(self, parent_layout):
        hyper_config = self._hyper_config()
        camera_config = self._hyper_section("camera")
        lumo_config = self._hyper_section("lumo")
        breeze_compat = self._hyper_section("breeze_compat")
        inference_config = self._hyper_section("inference")
        contents_layout, self.hyper_status = self._create_section(
            parent_layout,
            "초분광 카메라 연결 (Spectral Runtime)",
            "hyperspectral_camera_status",
        )

        input_layout = self._settings_grid()

        self.hyper_enabled = self._add_toggle(input_layout, 0, "사용 여부", bool(hyper_config.get("enabled", True)))
        self.hyper_mode = self._add_combo(
            input_layout,
            1,
            "연결 방식",
            [
                ("Breeze Runtime", "breeze"),
                ("Spectral Runtime · 직접 연결", "spectral_runtime"),
            ],
            hyper_config.get("connection_mode", "breeze"),
        )
        if is_integrated(self.app):
            self.hyper_mode.removeItem(self.hyper_mode.findData("breeze"))
            self.hyper_mode.setEnabled(False)
        self.camera_model = self._add_combo(
            input_layout, 2, "카메라 모델", [("FX17e", "fx17e"), ("FX10+", "fx10plus")],
            hyper_config.get("camera_model", "fx17e"),
        )
        self.camera_backend = self._add_combo(
            input_layout, 3, "통신 방식", [("GigE Vision · SDK 없이 연결", "gige"), ("Lumo SDK", "sdk")],
            direct_camera_backend(hyper_config),
        )
        self.lumo_interface = self._add_combo(
            input_layout, 4, "네트워크 인터페이스", [("자동 · 연결된 유선 인터페이스 전체", "")], "",
        )
        self._set_interface(sanitize_lumo_interface_name(lumo_config.get("interface_name")) or "")
        self.refresh_interfaces_btn = QPushButton("목록 새로고침")
        self.refresh_interfaces_btn.setFixedSize(144, 40)
        self.refresh_interfaces_btn.setObjectName("test_btn")
        self.refresh_interfaces_btn.clicked.connect(self._refresh_interfaces)
        input_layout.addWidget(self.refresh_interfaces_btn, 4, 2, Qt.AlignLeft)
        self.device_search_btn = QPushButton("Specim FX 장비 검색 · 선택")
        self.device_search_btn.setObjectName("test_btn")
        self.device_search_btn.setFixedHeight(46)
        self.device_search_btn.setMaximumWidth(600)
        self.device_search_btn.clicked.connect(self._pick_device)
        input_layout.addWidget(self.device_search_btn, 5, 1)
        self.connection_note = QLabel()
        self.connection_note.setWordWrap(True)
        self.connection_note.setTextFormat(Qt.PlainText)
        self.connection_note.setMaximumWidth(600)
        self.connection_note.setObjectName("name_label")
        input_layout.addWidget(self.connection_note, 6, 1)
        self.lumo_mac = self._add_text_input(
            input_layout, 7, "MAC 주소", lumo_config.get("mac_address", ""), "검색한 장비의 MAC 주소",
        )
        self.lumo_mac.setReadOnly(True)
        self.lumo_ip = self._add_text_input(
            input_layout, 8, "카메라 IP", lumo_config.get("ip_address", ""), "장비 선택 시 자동 입력",
        )
        self.lumo_serial = self._add_text_input(
            input_layout, 9, "시리얼 번호", lumo_config.get("serial_number", ""), "장비 선택 시 자동 입력",
        )
        self.lumo_timeout = self._add_int_input(
            input_layout, 10, "수신 제한 시간", lumo_config.get("grab_timeout_ms", 5000), 1, 60000, unit="ms",
        )
        self.lumo_auto_network = self._add_toggle(
            input_layout, 11, "SDK 자동 네트워크 탐색", bool(lumo_config.get("auto_from_local_network", False)),
        )
        self.lumo_device_index = self._add_int_input(
            input_layout, 12, "SDK 장비 인덱스", lumo_config.get("device_index", 0), 0, 32,
        )
        self.lumo_skip_scan = self._add_toggle(
            input_layout, 13, "SDK 검색 생략", bool(lumo_config.get("skip_scan", False)),
        )
        self._sdk_controls = [
            input_layout.itemAtPosition(row, col).widget() for row in (11, 12, 13) for col in (0, 1)
        ]
        self.apply_connection_btn = QPushButton("연결 설정 적용")
        self.apply_connection_btn.setObjectName("apply_btn")
        self.apply_connection_btn.setFixedHeight(46)
        self.apply_connection_btn.setMaximumWidth(600)
        self.apply_connection_btn.clicked.connect(self._apply_connection)
        input_layout.addWidget(self.apply_connection_btn, 14, 1)

        camera_title = QLabel("카메라 획득 설정")
        camera_title.setObjectName("title_label")

        acquisition_layout = self._settings_grid()
        self.lumo_band_count = self._add_int_input(
            acquisition_layout,
            0,
            "Band Count",
            camera_config.get("band_count", 224),
            1,
            4096,
        )
        self.lumo_spatial_width = self._add_int_input(
            acquisition_layout,
            1,
            "Spatial Width",
            camera_config.get("spatial_width", 640),
            1,
            8192,
        )
        self.lumo_integration_time = self._add_int_input(
            acquisition_layout,
            2,
            "Integration Time",
            camera_config.get("integration_time_us", 4000),
            1,
            1000000,
            unit="us",
        )
        self.lumo_line_rate = self._add_float_input(
            acquisition_layout,
            3,
            "Line Rate",
            camera_config.get("line_rate_hz", 100.0),
            0.0,
            100000.0,
            3,
            unit="Hz",
        )
        self.lumo_rgb_bands = self._add_text_input(
            acquisition_layout,
            4,
            "RGB Bands",
            ",".join(str(v) for v in camera_config.get("rgb_bands", [32, 96, 160])),
            "예: 32,96,160",
        )
        self.lumo_mirror_line = self._add_toggle(
            acquisition_layout,
            5,
            "Mirror Line",
            bool(breeze_compat.get("mirror_line", False)),
        )

        model_title = QLabel("초분광 추론 모델")
        model_title.setObjectName("title_label")

        model_layout = self._settings_grid(model=True)
        self.model_inference_enabled = self._add_toggle(
            model_layout,
            0,
            "모델 추론",
            bool(inference_config.get("enabled", True)),
        )
        self.plc_button = QPushButton("좌표 · 타이밍 모의 계산" if is_integrated(self.app) else "PLC 좌표 · 분사 보정")
        self.plc_button.setObjectName("test_btn")
        self.plc_button.setFixedSize(200, 40)
        self.plc_button.clicked.connect(self._open_plc)
        model_layout.addWidget(self.plc_button, 0, 2)
        initial_model_path = (
            (inference_config.get("model_bundle_path") if inference_config.get("model_source") == "bundle" else "")
            or inference_config.get("model_path")
            or DEFAULT_SPECTRAL_MODEL_PATH
        )
        self.model_bundle_path = self._add_text_input(
            model_layout,
            1,
            "Model Path",
            initial_model_path,
            "모델 파일(.pkl) 또는 model_bundle.json",
        )
        browse_btn = QPushButton("경로 선택")
        browse_btn.setObjectName("test_btn")
        browse_btn.setFixedSize(160, 40)
        browse_btn.clicked.connect(self.on_browse_model_bundle)
        model_layout.addWidget(browse_btn, 1, 2)

        self.model_use_bundle_params = self._add_toggle(
            model_layout,
            2,
            "Bundle Params",
            bool(inference_config.get("use_bundle_runtime_params", True)),
        )
        self.object_settings_btn = QPushButton("객체 판정 보정")
        self.object_settings_btn.setObjectName("test_btn")
        self.object_settings_btn.setFixedSize(200, 40)
        self.object_settings_btn.clicked.connect(self._open_object_dialog)
        self.object_settings_btn.setToolTip("RAW 객체 모델의 프로필과 모델별 판정 기준을 확인합니다.")
        model_layout.addWidget(self.object_settings_btn, 2, 2)
        self.object_mode_note = QLabel("")
        self.object_mode_note.setObjectName("name_label")
        model_layout.addWidget(self.object_mode_note, 3, 2)
        self._object_path = initial_model_path if inference_config.get("object_model_id") else ""
        self._object_profile = None
        self.model_input_kind = self._add_combo(
            model_layout,
            3,
            "Model Input Kind",
            [
                ("raw", "raw"),
                ("reflectance", "reflectance"),
                ("absorbance", "absorbance"),
            ],
            inference_config.get("model_input_kind", "raw"),
        )
        self.model_input_kind.currentIndexChanged.connect(self.on_model_input_kind_changed)
        self.model_bundle_path.textChanged.connect(lambda *_args: self._sync_reference_controls())

        self.model_reference_mode = self._add_text_input(
            model_layout,
            4,
            "Reference 사용",
            "사용" if bool(inference_config.get("reference_required", False)) else "미사용",
            "모델 종류에 따라 자동",
        )
        self.model_reference_mode.setReadOnly(True)
        self.reference_btn = QPushButton("Reference 관리")
        self.reference_btn.setObjectName("test_btn")
        self.reference_btn.setFixedSize(160, 40)
        self.reference_btn.clicked.connect(self._open_references)
        model_layout.addWidget(self.reference_btn, 4, 2)

        reference_paths = inference_config.get("reference_paths", {})
        if not isinstance(reference_paths, dict):
            reference_paths = {}
        self._embedded_paths = {}
        if inference_config.get("model_source") == "bundle" and inference_config.get("model_bundle_path"):
            directory = Path(inference_config["model_bundle_path"]).resolve()
            if reference_paths and all(Path(v).resolve().is_relative_to(directory) for v in reference_paths.values() if v):
                self._embedded_paths = dict(reference_paths)
        self.dark_reference_path = self._add_text_input(
            model_layout,
            5,
            "Dark Reference Path",
            reference_paths.get("dark_mean", ""),
            "dark reference 폴더 또는 mean.npy",
        )
        self.dark_ref_btn = QPushButton("경로 선택")
        self.dark_ref_btn.setObjectName("test_btn")
        self.dark_ref_btn.setFixedSize(160, 40)
        self.dark_ref_btn.clicked.connect(
            lambda: self.on_browse_reference_path(self.dark_reference_path, "Dark reference 선택")
        )
        model_layout.addWidget(self.dark_ref_btn, 5, 2)

        self.white_reference_path = self._add_text_input(
            model_layout,
            6,
            "White Reference Path",
            reference_paths.get("white_mean", ""),
            "white reference 폴더 또는 mean.npy",
        )
        self.white_ref_btn = QPushButton("경로 선택")
        self.white_ref_btn.setObjectName("test_btn")
        self.white_ref_btn.setFixedSize(160, 40)
        self.white_ref_btn.clicked.connect(
            lambda: self.on_browse_reference_path(self.white_reference_path, "White reference 선택")
        )
        model_layout.addWidget(self.white_ref_btn, 6, 2)

        confidence_value = inference_config.get(
            "object_confidence_threshold",
            inference_config.get("threshold", 0.5),
        )
        self.model_confidence_threshold = self._add_float_input(
            model_layout,
            7,
            "Confidence Threshold",
            confidence_value,
            0.0,
            1.0,
            3,
        )
        self.model_min_bbox_width = self._add_int_input(
            model_layout,
            8,
            "Min Box Width",
            inference_config.get("min_bbox_width", 1),
            1,
            8192,
            unit="px",
        )
        self.model_min_bbox_height = self._add_int_input(
            model_layout,
            9,
            "Min Box Height",
            inference_config.get("min_bbox_height", 1),
            1,
            8192,
            unit="px",
        )

        model_check_btn = QPushButton("모델 확인")
        model_check_btn.setObjectName("test_btn")
        model_check_btn.setFixedSize(375, 50)
        model_check_btn.clicked.connect(self.on_test_model_bundle)
        model_layout.addWidget(model_check_btn, 10, 1)

        self.inference_test_btn = QPushButton("추론 테스트")
        self.inference_test_btn.setObjectName("test_btn")
        self.inference_test_btn.setFixedHeight(50)
        self.inference_test_btn.setMaximumWidth(375)
        self.inference_test_btn.clicked.connect(self.on_test_model_inference)
        model_layout.addWidget(self.inference_test_btn, 10, 2)
        self.model_bundle_path.setToolTip("신뢰하는 모델만 선택하세요. 모델 확인 시 학습 입력과 전처리를 불러옵니다.")
        self.model_use_bundle_params.setToolTip("켜면 모델 번들의 임계값과 객체 검출 설정을 적용합니다.")
        self.model_use_bundle_params.toggled.connect(self._sync_reference_controls)
        self.inference_test_btn.setToolTip("픽셀 모델은 처음 256라인, RAW 객체 모델은 원본 세션 전체를 분석합니다. PLC에 결과를 전송하지 않습니다.")
        self._sync_reference_controls()

        contents_layout.addLayout(input_layout)
        # Keep the existing acquisition fields and the monitoring page in place.
        acquisition_title = QHBoxLayout()
        acquisition_title.addWidget(camera_title)
        acquisition_title.addSpacing(18)
        self.diagnostics_button = QPushButton("장비 설정 · 촬영 진단")
        self.diagnostics_button.setObjectName("test_btn")
        self.diagnostics_button.setFixedSize(200, 36)
        self.diagnostics_button.clicked.connect(self._open_diagnostics)
        acquisition_title.addWidget(self.diagnostics_button)
        acquisition_title.addStretch()
        contents_layout.addLayout(acquisition_title)
        contents_layout.addLayout(acquisition_layout)
        contents_layout.addWidget(model_title)
        contents_layout.addLayout(model_layout)
        footer = self._button_layout(
            test_text="SDK 장비 확인", test_func=self.on_test_hyperspectral,
            apply_func=self.on_apply_hyperspectral,
        )
        self.mac_search_btn = footer.itemAt(0).widget()
        footer.itemAt(1).widget().setText("연결 및 추론 설정 적용")
        contents_layout.addLayout(footer)
        self._discovery_tasks = QtTaskRunner(parent=self)
        self._discovery_tasks.succeeded.connect(self._interfaces_loaded)
        self._discovery_tasks.failed.connect(self._interfaces_failed)
        self._discovery_tasks.finished.connect(self._interfaces_finished)
        self._gige_options = copy.deepcopy(hyper_config.get("gige") or {})
        self._profile_drafts = {}
        self._using_gige_exposure_default = False
        self._active_model = self.camera_model.currentData()
        self.camera_model.currentIndexChanged.connect(self._model_changed)
        self.camera_backend.currentIndexChanged.connect(self._backend_changed)
        self.hyper_mode.currentIndexChanged.connect(self._connection_mode_changed)
        self._connection_mode_changed()

    def _set_interface(self, name):
        index = self.lumo_interface.findData(name)
        if index < 0:
            self.lumo_interface.addItem(name, name)
            index = self.lumo_interface.count() - 1
        self.lumo_interface.setCurrentIndex(index)

    def _refresh_interfaces(self):
        if self._discovery_tasks.is_active("interfaces"):
            return
        self.refresh_interfaces_btn.setEnabled(False)
        self._discovery_tasks.submit("interfaces", lambda cancel: list_gige_interfaces())

    def _interfaces_loaded(self, task_id, adapters):
        if task_id != "interfaces":
            return
        selected = self.lumo_interface.currentData()
        with QSignalBlocker(self.lumo_interface):
            self.lumo_interface.clear()
            self.lumo_interface.addItem("자동 · 연결된 유선 인터페이스 전체", "")
            for adapter in adapters:
                self.lumo_interface.addItem(f"{adapter.name}  ({', '.join(adapter.ipv4_addresses)})", adapter.name)
            if selected and self.lumo_interface.findData(selected) < 0:
                self.lumo_interface.addItem(f"{selected} (연결 안 됨)", selected)
            self._set_interface(selected or "")

    def _interfaces_failed(self, task_id, failure):
        if task_id == "interfaces":
            self.connection_note.setText(f"인터페이스 확인 실패 · {failure.message}")

    def _interfaces_finished(self, task_id):
        if task_id == "interfaces":
            self.refresh_interfaces_btn.setEnabled(self.hyper_mode.currentData() == "spectral_runtime")

    def _connection_mode_changed(self):
        self._update_connection_controls()
        if self.hyper_mode.currentData() == "spectral_runtime":
            self._refresh_interfaces()

    def _update_connection_controls(self):
        direct = self.hyper_mode.currentData() == "spectral_runtime"
        fx10 = self.camera_model.currentData() == "fx10plus"
        # The native AIO kit only ships the FX17e setup path.
        sdk_item = self.camera_backend.model().item(self.camera_backend.findData("sdk"))
        sdk_item.setEnabled(not fx10)
        if fx10 and self.camera_backend.currentData() != "gige":
            self.camera_backend.setCurrentIndex(self.camera_backend.findData("gige"))
        sdk = self.camera_backend.currentData() == "sdk"
        for widget in (self.camera_model, self.camera_backend, self.lumo_interface, self.device_search_btn,
                       self.lumo_mac, self.lumo_ip, self.lumo_serial, self.lumo_timeout):
            widget.setEnabled(direct)
        self.refresh_interfaces_btn.setEnabled(direct and not self._discovery_tasks.is_active("interfaces"))
        for widget in self._sdk_controls:
            widget.setVisible(direct and sdk)
            widget.setEnabled(direct and sdk)
        self.mac_search_btn.setVisible(direct and sdk)
        self.diagnostics_button.setVisible(direct and not sdk)
        self.reference_btn.setVisible(direct and not sdk)
        self.plc_button.setVisible(direct)
        self._refresh_active_pair()
        if not direct:
            self.connection_note.setText("장비를 직접 검색하려면 연결 방식에서 Spectral Runtime을 선택하세요.")
        elif fx10:
            self.connection_note.setText("FX10+는 GigE로 연결합니다. 장비를 선택한 뒤 연결 설정을 적용하세요.")
        else:
            self.connection_note.setText("유선 인터페이스에서 장비를 검색하고 선택한 뒤 연결 설정을 적용하세요.")

    def _backend_changed(self):
        # Preserve an untouched SDK default across a GigE round trip.
        field = self.lumo_integration_time
        gige = self.camera_backend.currentData() == "gige"
        if not self._gige_options and not field.isModified():
            sdk_us = build_default_camera_connection_config()["hyperspectral"]["camera"]["integration_time_us"]
            gige_us = diag.acquisition_defaults(self.camera_model.currentData())["integration_time_us"]
            if gige and field.text() == str(sdk_us):
                field.setText(str(gige_us))
                self._using_gige_exposure_default = True
            elif not gige and self._using_gige_exposure_default and field.text() == str(gige_us):
                field.setText(str(sdk_us))
        if not gige:
            self._using_gige_exposure_default = False
        self._update_connection_controls()

    def _model_changed(self):
        model = self.camera_model.currentData()
        fields = (self.lumo_mac, self.lumo_ip, self.lumo_serial, self.lumo_band_count, self.lumo_spatial_width,
                  self.lumo_integration_time, self.lumo_line_rate, self.lumo_rgb_bands)
        self._profile_drafts[self._active_model] = (
            self.camera_backend.currentData(), [f.text() for f in fields], self._gige_options,
            self.lumo_mirror_line.isChecked(),
        )
        self._active_model = model
        if model in self._profile_drafts:
            backend, values, self._gige_options, mirror = self._profile_drafts[model]
            self.lumo_mirror_line.setChecked(mirror)
            for field, value in zip(fields, values):
                field.setText(value)
        else:
            backend = "gige"
            for field in (self.lumo_mac, self.lumo_ip, self.lumo_serial):
                field.clear()
            self._gige_options = {}
            self._show_acquisition(diag.acquisition_defaults(model))
        with QSignalBlocker(self.camera_backend):
            self.camera_backend.setCurrentIndex(self.camera_backend.findData(backend))
        self._update_connection_controls()

    def _pick_device(self):
        device = pick_specim_fx_camera(
            self, preferred_interface=self.lumo_interface.currentData() or "", task_runner=self._discovery_tasks,
        )
        if device is None:
            return
        model = specim_fx_camera_model(device)
        if model is None:
            return
        using_gige = self.camera_backend.currentData() == "gige"
        self.camera_model.setCurrentIndex(self.camera_model.findData(model))
        if using_gige:
            self.camera_backend.setCurrentIndex(self.camera_backend.findData("gige"))
        changed_device = self.lumo_mac.text() != device.mac_address
        if changed_device:
            self._gige_options = {}
        self._set_interface(device.interface_name)
        self.lumo_mac.setText(device.mac_address)
        self.lumo_ip.setText(device.ip_address)
        self.lumo_serial.setText(device.serial_number)
        self.lumo_device_index.setText("0")
        if self.camera_backend.currentData() == "gige":
            device_key = diag.profile_key({"camera_model": model, "lumo": {
                "mac_address": device.mac_address, "serial_number": device.serial_number,
            }})
            cfg = self._hyper_config()
            name = cfg.get("active_profiles", {}).get(device_key)
            profile = cfg.get("acquisition_profiles", {}).get(device_key, {}).get(name)
            # Re-selecting the same device also recovers old, unsaved SDK/GigE defaults.
            values = diag.acquisition_defaults(model)
            if profile:
                values.update(profile)
            self._show_acquisition(values)
        self._refresh_active_pair(force=changed_device)
        self.hyper_status.setText("선택됨 · 적용 전")
        if device.same_subnet:
            self.connection_note.setText(f"{device.model} · {device.ip_address} 선택됨. 연결 설정을 적용하세요.")
        else:
            self.connection_note.setText(f"다른 서브넷입니다. PC {device.local_ip}와 장비 {device.ip_address}의 IPv4 대역을 확인하세요.")

    def _show_acquisition(self, values):
        self.lumo_band_count.setText(str(values["band_count"]))
        self.lumo_spatial_width.setText(str(values["spatial_width"]))
        self.lumo_integration_time.setText(str(values["integration_time_us"]))
        self.lumo_line_rate.setText(str(values["line_rate_hz"]))
        self.lumo_rgb_bands.setText(",".join(map(str, values["rgb_bands"])))
        self.lumo_mirror_line.setChecked(bool(values["mirror_line"]))
        self._gige_options.update({key: values[key] for key in diag.GIGE_KEYS})

    def _refresh_active_pair(self, force=False):
        if self.hyper_mode.currentData() != "spectral_runtime" or self.camera_backend.currentData() != "gige":
            return
        selection = {"camera_model": self.camera_model.currentData(), "lumo": {
            "mac_address": self.lumo_mac.text(), "serial_number": self.lumo_serial.text(),
        }, "reference_pairs": self._hyper_config().get("reference_pairs", {})}
        paths = refs.active(selection).get("paths")
        previous = self._reference_input_values()
        if paths and (force or not previous or refs.managed(previous)):
            self._set_reference_inputs(paths)
        elif not paths and refs.managed(previous):
            self.dark_reference_path.clear()
            self.white_reference_path.clear()

    def _store_references(self, config, result):
        draft = copy.deepcopy(config)
        key = diag.profile_key(draft)
        draft.setdefault("reference_pairs", {})[key] = {
            "paths": dict(result.paths), "minimum": result.minimum,
        }
        inference = draft["inference"]
        if inference.get("model_input_kind") in ("reflectance", "absorbance"):
            inference["reference_paths"] = dict(result.paths)
        self._save_hyper_config(draft)
        self._set_reference_inputs(result.paths)

    def _store_plc(self, key, values):
        # Only persist this device's calibration. Other edits remain drafts.
        draft = copy.deepcopy(self._hyper_config())
        inference = draft["inference"]
        if not isinstance(inference.get("plc_profiles"), dict):
            inference["plc_profiles"] = {}
        if is_integrated(self.app):
            values = replace(values, plc_timing_enabled=False)
        inference["plc_profiles"][key] = values.to_dict()
        self._save_hyper_config(draft)
        state = "출력 사용" if values.plc_timing_enabled else "모의 계산"
        self.hyper_status.setText(f"PLC 보정 저장 · {state}")

    def _open_plc(self):
        if self.hyper_mode.currentData() != "spectral_runtime":
            return
        pages = getattr(getattr(self.app, "ui", None), "pages", None)
        monitor = getattr(pages, "monitoring_page", None)
        if monitor is not None and monitor._is_lumo_worker_running():
            self.app.on_popup("warning", "PLC 보정", "초분광 스트리밍을 먼저 정지하세요.")
            return
        try:
            draft = self._connection_draft()
            key = plc_profile_key(draft)
            dialog = PlcDialog(self, draft, lambda values: self._store_plc(key, values))
        except ValueError as exc:
            self.app.on_popup("warning", "PLC 보정", str(exc))
            return
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _open_references(self):
        self._open_camera_dialog(ReferenceDialog, self._store_references)

    def _store_diagnostics(self, config):
        self._save_hyper_config(config)
        self._show_acquisition({**diag.acquisition(config), "mirror_line": config["breeze_compat"]["mirror_line"]})
        self.lumo_ip.setText(config["lumo"].get("ip_address", ""))

    def _open_diagnostics(self):
        self._open_camera_dialog(AcquisitionDialog, self._store_diagnostics)

    def _open_camera_dialog(self, dialog_type, commit):
        if self.hyper_mode.currentData() != "spectral_runtime" or self.camera_backend.currentData() != "gige":
            return
        pages = getattr(getattr(self.app, "ui", None), "pages", None)
        monitor = getattr(pages, "monitoring_page", None)
        if monitor is not None and monitor._is_lumo_worker_running():
            self.app.on_popup("warning", "카메라 설정", "모니터링의 초분광 스트리밍을 먼저 정지하세요.")
            return
        try:
            config = self._connection_draft()
            diag.profile_key(config)
            dialog = dialog_type(self, config, commit)
        except ValueError as exc:
            self.app.on_popup("warning", "카메라 설정", str(exc))
            return
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _add_toggle(self, parent_layout, row, label, checked):
        name_label = QLabel(label)
        name_label.setObjectName("name_label")
        parent_layout.addWidget(name_label, row, 0)

        toggle = ToggleButton(None, 126, 48, "사용", "미사용")
        toggle.setChecked(bool(checked))
        parent_layout.addWidget(toggle, row, 1)
        return toggle

    def _add_text_input(self, parent_layout, row, label, value, placeholder, unit=""):
        name_label = QLabel(label)
        name_label.setObjectName("name_label")
        parent_layout.addWidget(name_label, row, 0)

        text_input = QLineEdit(str(value or ""))
        text_input.setPlaceholderText(placeholder)
        text_input.setObjectName("input_field")
        text_input.setFixedHeight(40)
        text_input.setMaximumWidth(600)
        parent_layout.addWidget(text_input, row, 1)
        if unit:
            unit_label = QLabel(unit)
            unit_label.setObjectName("unit_label")
            parent_layout.addWidget(unit_label, row, 2)
        return text_input

    def _add_int_input(self, parent_layout, row, label, value, min_val, max_val, unit=""):
        input_field = self._add_text_input(parent_layout, row, label, value, f"{min_val} ~ {max_val}", unit)
        input_field.setValidator(QIntValidator(int(min_val), int(max_val), parent_layout))
        return input_field

    def _add_float_input(self, parent_layout, row, label, value, min_val, max_val, decimals, unit=""):
        input_field = self._add_text_input(parent_layout, row, label, value, f"{min_val} ~ {max_val}", unit)
        validator = QDoubleValidator(float(min_val), float(max_val), int(decimals), parent_layout)
        validator.setNotation(QDoubleValidator.Notation.StandardNotation)
        input_field.setValidator(validator)
        return input_field

    def _add_combo(self, parent_layout, row, label, options, current_value):
        name_label = QLabel(label)
        name_label.setObjectName("name_label")
        parent_layout.addWidget(name_label, row, 0)

        combo = QComboBox()
        combo.setObjectName("input_field")
        combo.setFixedHeight(40)
        combo.setMaximumWidth(600)
        for text, value in options:
            combo.addItem(text, value)
        current = str(current_value or "")
        for index in range(combo.count()):
            if str(combo.itemData(index)) == current:
                combo.setCurrentIndex(index)
                break
        parent_layout.addWidget(combo, row, 1)
        return combo

    @staticmethod
    def _settings_grid(model=False):
        layout = QGridLayout()
        layout.setSpacing(10)
        # Keep the original column widths when space permits, and shrink before scrolling.
        layout.addItem(QSpacerItem(600, 0, QSizePolicy.Preferred, QSizePolicy.Fixed), 0, 1)
        if model:
            layout.addItem(QSpacerItem(375, 0, QSizePolicy.Preferred, QSizePolicy.Fixed), 0, 2)
        layout.setColumnStretch(3 if model else 2, 1)
        return layout

    def _button_layout(self, test_text, test_func, apply_func):
        layout = QHBoxLayout()
        layout.setSpacing(20)

        test_btn = QPushButton(test_text)
        test_btn.setObjectName("test_btn")
        test_btn.setFixedHeight(60)
        test_btn.setMaximumWidth(498)
        test_btn.clicked.connect(test_func)
        layout.addWidget(test_btn, 1)

        apply_btn = QPushButton("적용")
        apply_btn.setObjectName("apply_btn")
        apply_btn.setFixedHeight(60)
        apply_btn.setMaximumWidth(498)
        apply_btn.clicked.connect(apply_func)
        layout.addWidget(apply_btn, 1)
        layout.addStretch()
        return layout

    def _save_app_config(self):
        if hasattr(self.app, "_save_config"):
            return self.app._save_config()

    def on_apply_rgb(self):
        try:
            config = self._rgb_config()
            config["enabled"] = bool(self.rgb_enabled.isChecked())
            config["camera_index"] = self._read_int_input(self.rgb_index, "RGB Device Index", 0, minimum=0)
            config["camera_ip"] = self.rgb_ip.text().strip()
            config["fallback_webcam"] = bool(self.rgb_fallback.isChecked())
            self._save_app_config()
            self.rgb_status.setText("적용됨")
            log("[INFO] RGB camera connection settings saved")
            self.app.on_popup("info", "카메라 설정", "RGB 카메라 연결 설정이 적용되었습니다.")
        except ValueError:
            self.rgb_status.setText("입력 오류")
            self.app.on_popup("warning", "카메라 설정", "RGB 카메라 입력값을 확인해주세요.")

    def _connection_draft(self):
        config = copy.deepcopy(self._hyper_config())
        config["enabled"] = self.hyper_enabled.isChecked()
        config["connection_mode"] = self.hyper_mode.currentData()
        config["camera_model"] = self.camera_model.currentData()
        config["camera_backend"] = self.camera_backend.currentData()
        if self._gige_options or "gige" in config:
            config["gige"] = copy.deepcopy(self._gige_options)
        config["lumo"].update(
            provider_mode="gige_raw" if config["camera_backend"] == "gige" else "native",
            auto_from_local_network=self.lumo_auto_network.isChecked(),
            interface_name=self.lumo_interface.currentData() or "",
            mac_address=self.lumo_mac.text().strip(),
            ip_address=self.lumo_ip.text().strip(),
            serial_number=self.lumo_serial.text().strip(),
            device_index=self._read_int_input(self.lumo_device_index, "Device Index", 0, minimum=0),
            grab_timeout_ms=self._read_int_input(self.lumo_timeout, "Grab Timeout", 5000, minimum=1),
            skip_scan=self.lumo_skip_scan.isChecked(),
        )
        camera = config["camera"]
        defaults = diag.acquisition_defaults(config["camera_model"])
        camera.update(
            band_count=self._read_int_input(self.lumo_band_count, "Band Count", defaults["band_count"], minimum=1),
            spatial_width=self._read_int_input(self.lumo_spatial_width, "Spatial Width", defaults["spatial_width"], minimum=1),
            integration_time_us=self._read_int_input(
                self.lumo_integration_time, "Integration Time", defaults["integration_time_us"], minimum=1),
            line_rate_hz=self._read_float_input(self.lumo_line_rate, "Line Rate", defaults["line_rate_hz"], minimum=0.0),
            rgb_bands=self._parse_rgb_bands(self.lumo_rgb_bands.text()),
        )
        config["breeze_compat"]["mirror_line"] = self.lumo_mirror_line.isChecked()
        if config["connection_mode"] == "spectral_runtime":
            if any(b < 0 or b >= camera["band_count"] for b in camera["rgb_bands"]):
                raise ValueError("RGB 밴드 번호가 카메라 밴드 범위를 벗어났습니다.")
            if not 0 < camera["line_rate_hz"] <= 100000:
                raise ValueError("Line Rate 값을 확인하세요.")
            if config["camera_backend"] == "gige":
                build_gige_provider(None, config)
        return config

    def _save_hyper_config(self, draft):
        config = self._hyper_config()
        previous = config.copy()
        config.update(draft)
        if self._save_app_config() is False:
            config.clear()
            config.update(previous)
            raise ValueError("설정 파일을 저장하지 못했습니다. 파일 쓰기 권한을 확인하세요.")
        self.hyper_status.setText("적용됨")
        if draft["connection_mode"] == "spectral_runtime":
            self.connection_note.setText("연결 설정을 저장했습니다. 다음 연결부터 적용됩니다.")
            saved = refs.active(draft) if draft["camera_backend"] == "gige" else {}
            if saved.get("paths"):
                status = refs.review(draft, saved["paths"], saved.get("minimum", refs.DEFAULT_REFERENCE_PAIR_MIN_DN))
                if not status.usable:
                    self.hyper_status.setText("Reference 확인 필요")
                    self.connection_note.setText("설정을 저장했습니다. Reference 관리에서 기준을 다시 확인하세요.")

    def _apply_connection(self):
        try:
            self._save_hyper_config(self._connection_draft())
        except ValueError as exc:
            self.hyper_status.setText("입력 오류")
            self.app.on_popup("warning", "카메라 설정", str(exc))
            return
        self.app.on_popup("info", "카메라 설정", "연결 설정을 저장했습니다. 다음 연결부터 적용됩니다.")

    def on_apply_hyperspectral(self):
        try:
            config = self._connection_draft()
            inference_config = config["inference"]
            inference_enabled = bool(self.model_inference_enabled.isChecked())
            inference_config["enabled"] = inference_enabled
            model_value = self.model_bundle_path.text().strip()
            if inference_enabled:
                selected = self._inference_draft(config)
                spectral.prepare(selected, config, spectral.camera_shape(config))
                model_value = str(selected.path)
            else:
                inference_config["model_path"] = ""
                inference_config["model_bundle_path"] = ""
                inference_config["model_input_kind"] = self._selected_model_input_kind()
                inference_config["reference_required"] = self._selected_model_input_kind() in {"reflectance", "absorbance"}
                inference_config["reference_paths"] = (
                    self._reference_input_values() if inference_config["reference_required"] else {}
                )
                inference_config["object_model_id"] = ""
                inference_config["model_source"] = "disabled"
                inference_config["use_bundle_runtime_params"] = False
            self.model_bundle_path.setText(model_value)
            self._sync_reference_controls()

            if not inference_enabled and refs.managed(inference_config.get("reference_paths")):
                refs.checked_means(config, inference_config["reference_paths"])
            self._save_hyper_config(config)
            log("[INFO] hyperspectral camera connection settings saved")
            self.app.on_popup("info", "카메라 설정", "초분광 카메라 연결 설정이 적용되었습니다.")
        except ValueError as e:
            self.hyper_status.setText("입력 오류")
            self.app.on_popup("warning", "카메라 설정", f"초분광 카메라 입력값을 확인해주세요.\n{e}")

    def on_test_rgb(self):
        try:
            count = get_camera_count()
            index = self._read_int_input(self.rgb_index, "RGB Device Index", 0, minimum=0)
            if count > index:
                message = f"카메라 {count}대 확인, 인덱스 {index} 사용 가능"
                self.rgb_status.setText("확인됨")
                self.app.on_popup("info", "카메라 검색", message)
            else:
                message = f"카메라 {count}대 확인, 인덱스 {index} 사용 불가"
                self.rgb_status.setText("확인 필요")
                self.app.on_popup("warning", "카메라 검색", message)
            log(f"[INFO] RGB camera search: {message}")
        except Exception as e:
            self.rgb_status.setText("검색 실패")
            log(f"[ERROR] RGB camera search failed: {e}")
            self.app.on_popup("warning", "카메라 검색", f"카메라 검색 실패: {e}")

    def on_test_hyperspectral(self):
        try:
            self._parse_rgb_bands(self.lumo_rgb_bands.text())
            self._read_int_input(self.lumo_device_index, "Device Index", 0, minimum=0)
            self._read_int_input(self.lumo_timeout, "Grab Timeout", 5000, minimum=1)
        except ValueError as e:
            self.hyper_status.setText("입력 오류")
            self.app.on_popup("warning", "Lumo 장치 확인", str(e))
            return

        mac_address = self.lumo_mac.text().strip()
        interface_name = self.lumo_interface.currentData() or None
        network = None
        network_candidates = []
        devices = []
        errors = []

        try:
            network, network_candidates = self._find_lumo_network(mac_address, interface_name)
        except Exception as e:
            errors.append(f"네트워크 검색 실패: {e}")
            log(f"[WARNING] Lumo network search failed: {e}")

        try:
            devices = self._list_lumo_devices()
        except Exception as e:
            errors.append(f"Native 장치 검색 실패: {e}")
            log(f"[WARNING] Lumo device check failed: {e}")

        if network:
            self.lumo_ip.setText(str(network.get("ip_address", "")))
            self._set_interface(sanitize_lumo_interface_name(network.get("interface_alias")) or "")
            self.lumo_mac.setText(network.get("mac_address") or mac_address)
            self.lumo_auto_network.setChecked(True)

        device_index = self._find_lumo_device_index(
            devices,
            mac_address=mac_address,
            ip_address=str(network.get("ip_address", "")) if network else self.lumo_ip.text().strip(),
        )
        if device_index is not None:
            self.lumo_device_index.setText(str(device_index))

        if network or devices:
            self.hyper_status.setText("확인됨")
            message = self._build_lumo_search_message(network, devices, device_index, errors, network_candidates)
            self.app.on_popup("info", "Lumo MAC 검색", message)
        else:
            self.hyper_status.setText("확인 필요")
            message = "확인된 Lumo 장치가 없습니다."
            if errors:
                message += "\n" + "\n".join(errors)
            self.app.on_popup("warning", "Lumo MAC 검색", message)
        log(f"[INFO] Lumo network: {network}, candidates: {network_candidates}, devices: {devices}")

    def on_browse_model_bundle(self):
        current = self.model_bundle_path.text().strip() or DEFAULT_SPECTRAL_MODEL_PATH
        current_path = self._resolve_path(current)
        if current_path.is_file():
            current_path = current_path.parent
        start_dir = str(current_path if current_path.exists() else Path(DEFAULT_SPECTRAL_MODEL_PATH).parent)
        selected, _filter = QFileDialog.getOpenFileName(
            self, "신뢰하는 초분광 모델 또는 번들 선택", start_dir,
            "초분광 모델 (*.pkl model_bundle.json);;모델 파일 (*.pkl);;모델 번들 (model_bundle.json)",
        )
        if selected:
            self.model_bundle_path.setText(selected)
            try:
                self._read_selection()
            except ValueError as exc:
                self.hyper_status.setText("모델 확인 실패")
                self.app.on_popup("warning", "초분광 모델", str(exc))

    def on_browse_reference_path(self, input_field, title):
        current = input_field.text().strip()
        if current:
            current_path = self._resolve_path(current)
            if current_path.is_file():
                current_path = current_path.parent
        else:
            bundle_path = self._resolve_path(self.model_bundle_path.text().strip() or DEFAULT_SPECTRAL_MODEL_BUNDLE_PATH)
            current_path = bundle_path if bundle_path.exists() else Path(DEFAULT_SPECTRAL_MODEL_BUNDLE_PATH)

        selected = QFileDialog.getExistingDirectory(
            self,
            title,
            str(current_path if current_path.exists() else Path(DEFAULT_SPECTRAL_MODEL_BUNDLE_PATH)),
        )
        if selected:
            input_field.setText(selected)

    def on_model_input_kind_changed(self, *_args):
        self._sync_reference_controls()

    def _read_selection(self):
        model = spectral.open_model(self.model_bundle_path.text().strip(), self._selected_model_input_kind())
        applied = self._hyper_config()["inference"]
        if (not model.profile and applied.get("object_model_id")
                and Path(applied["model_path"]) == Path(model.module.model_path)):
            raise ValueError("저장된 객체 모델의 .replay.json을 찾을 수 없습니다.")
        self._object_path = str(model.path) if model.profile else ""
        self._object_profile = model.profile
        self.model_input_kind.setCurrentIndex(self.model_input_kind.findData(model.kind))
        self.model_bundle_path.setText(str(model.path))
        self.model_input_kind.setToolTip(model.description)
        # Never carry a previous bundle's implicit calibration into another model.
        # Explicitly selected files, including the active GigE pair, take precedence.
        if not self._reference_input_values() or self._reference_input_values() == self._embedded_paths:
            self.dark_reference_path.clear()
            self.white_reference_path.clear()
            context = model.module.default_params().calibration_context
            self._embedded_paths = dict(context.reference_paths) if context and model.kind != "raw" else {}
            self._set_reference_inputs(self._embedded_paths)
        self._sync_reference_controls()
        return model

    def _inference_draft(self, config, *, replay=False):
        selected = self._read_selection()
        if not replay:
            selected.validate_shape(spectral.camera_shape(config))
        paths = spectral.reference_paths(selected, self._reference_input_values())
        self._set_reference_inputs(paths)
        inference = config["inference"]
        inference.update(selected.settings(paths, self.model_use_bundle_params.isChecked()))
        if selected.profile:
            spectral.profiles.read_tuning(selected, config)
        elif not inference["use_bundle_runtime_params"]:
            threshold = self._read_float_input(
                self.model_confidence_threshold, "Confidence Threshold", 0.5, minimum=0.0,
            )
            if not 0.0 <= threshold <= 1.0:
                raise ValueError("Confidence Threshold 값은 0.0 ~ 1.0 사이여야 합니다.")
            inference.update(
                threshold=threshold, object_confidence_threshold=threshold,
                min_bbox_width=self._read_int_input(self.model_min_bbox_width, "Min Box Width", 1, minimum=1),
                min_bbox_height=self._read_int_input(self.model_min_bbox_height, "Min Box Height", 1, minimum=1),
            )
        return selected

    def _object_dialog(self):
        from .object_dialog import ObjectDialog

        selected = self._read_selection()
        if not selected.profile:
            raise ValueError("모델 옆에 같은 이름의 .replay.json이 필요합니다.")
        return ObjectDialog(self, selected)

    def _open_object_dialog(self):
        try:
            dialog = self._object_dialog()
        except ValueError as exc:
            self.app.on_popup("warning", "객체 판정 보정", str(exc))
            return
        dialog.exec()
        dialog.deleteLater()

    def _store_object_tuning(self, selected, record):
        # Never associate an open editor with a replacement model at the same path.
        if spectral.profiles.model_id(selected.module.model_path) != selected.artifact_id:
            raise ValueError("모델 파일이 변경되었습니다. 모델을 다시 선택한 후 보정을 저장하세요.")
        # Only commit the current model's policy, never unapplied connection or model edits.
        config = self._hyper_config()
        previous = config["inference"]
        settings = dict(previous.get("object_tuning", {}))
        if record is None:
            settings.pop(selected.artifact_id, None)
        else:
            settings[selected.artifact_id] = record
        updated = dict(previous, object_tuning=settings)
        spectral.profiles.read_tuning(selected, dict(config, inference=updated))
        config["inference"] = updated
        try:
            if self._save_app_config() is False:
                raise ValueError("모델 보정 설정을 저장하지 못했습니다.")
        except Exception:
            config["inference"] = previous
            raise
        self.hyper_status.setText("판정 보정 저장됨")
        self.connection_note.setText("판정 보정은 다음 추론 테스트 또는 스트리밍부터 적용됩니다.")

    def on_test_model_bundle(self):
        try:
            config = self._connection_draft()
            selected = self._inference_draft(config)
            shape = spectral.camera_shape(config)
            params = spectral.prepare(selected, config, shape)
        except ValueError as exc:
            self.hyper_status.setText("모델 확인 실패")
            self.app.on_popup("warning", "초분광 모델", str(exc))
            return
        self.hyper_status.setText("모델 확인됨")
        message = (
            f"{selected.module.model_path.name}\n{selected.description}\n"
            f"카메라 설정  {shape[0]}밴드 × {shape[1]}px\n"
        )
        if selected.profile:
            _, enabled, origin = spectral.profiles.read_tuning(selected, config)
            message += (f"최소 면적  {selected.profile.min_area} px  ·  "
                        f"판정 보정  {origin if enabled else '꺼짐'}")
        else:
            message += (
                f"임계값  픽셀 {params.threshold:g}  ·  객체 {params.object_confidence_threshold:g}\n"
                f"최소 박스  {params.min_bbox_width} × {params.min_bbox_height}px"
            )
        self.app.on_popup("info", "초분광 모델", message)
        log(f"[INFO] spectral model verified: {message}")

    def on_test_model_inference(self):
        worker = self.inference_test_worker
        if worker is not None and worker.isRunning():
            self.app.on_popup("warning", "초분광 추론 테스트", "이미 추론 테스트가 실행 중입니다.")
            return

        try:
            config = self._connection_draft()
            model = self._inference_draft(config, replay=True)
        except ValueError as e:
            self.hyper_status.setText("모델 확인 실패")
            self.app.on_popup("warning", "초분광 추론 테스트", str(e))
            return

        selected = QFileDialog.getExistingDirectory(
            self,
            "추론 테스트 raw 세션 선택",
            str(self._default_replay_session_root()),
        )
        if not selected:
            return

        try:
            session_dir = self._validate_replay_session_path(selected)
        except ValueError as e:
            self.hyper_status.setText("세션 확인 실패")
            self.app.on_popup("warning", "초분광 추론 테스트", str(e))
            return

        self.inference_test_btn.setEnabled(False)
        self.hyper_status.setText("추론 테스트 중")
        worker = SpectralInferenceTestWorker(
            selected=model,
            session_dir=session_dir,
            config=config,
            max_frames=256,
        )
        self.inference_test_worker = worker
        worker.result_ready.connect(self.on_inference_test_result)
        worker.error_ready.connect(self.on_inference_test_error)
        worker.finished.connect(self.on_inference_test_finished)
        worker.start()

    def on_inference_test_result(self, result):
        ok = bool(result.get("ok", False))
        status_text = "추론 테스트 완료" if ok else "추론 테스트 실패"
        self.hyper_status.setText(status_text)

        objects_per_class = result.get("objects_per_class", {})
        class_text = ", ".join(f"{name}: {count}" for name, count in objects_per_class.items()) or "없음"
        message = (
            f"Input: {result.get('input_kind')}\n"
            f"Windows: {result.get('window_count')}\n"
            f"Objects: {result.get('total_objects')}\n"
            f"Classes: {class_text}\n"
            f"Summary: {result.get('summary_path')}\n"
            f"Events: {result.get('events_path')}"
        )
        if ok:
            InferenceResultDialog(self, result).exec()
            log(f"[INFO] spectral inference test passed: {result}")
        else:
            self.app.on_popup("warning", "초분광 추론 테스트", message)
            log(f"[WARNING] spectral inference test failed: {result}")

    def on_inference_test_error(self, message):
        self.hyper_status.setText("추론 테스트 실패")
        self.app.on_popup("warning", "초분광 추론 테스트", message)
        log(f"[ERROR] spectral inference test failed: {message}")

    def on_inference_test_finished(self):
        self.inference_test_worker = None
        self.inference_test_btn.setEnabled(True)
        self._sync_reference_controls()

    def _parse_rgb_bands(self, text):
        try:
            values = [int(item.strip()) for item in str(text).split(",") if item.strip()]
        except ValueError as exc:
            raise ValueError("RGB Bands는 예: 32,96,160 형식으로 입력해주세요.") from exc
        if len(values) != 3:
            raise ValueError("RGB Bands는 3개 값을 입력해야 합니다.")
        return values

    def _read_int_input(self, input_field, label, default, *, minimum=None):
        text = input_field.text().strip()
        if not text:
            value = int(default)
            input_field.setText(str(value))
            return value
        try:
            value = int(text)
        except ValueError as exc:
            raise ValueError(f"{label} 값은 정수로 입력해주세요.") from exc
        if minimum is not None and value < minimum:
            raise ValueError(f"{label} 값은 {minimum} 이상이어야 합니다.")
        return value

    def _read_float_input(self, input_field, label, default, *, minimum=None):
        text = input_field.text().strip()
        if not text:
            value = float(default)
            input_field.setText(str(value))
            return value
        try:
            value = float(text)
        except ValueError as exc:
            raise ValueError(f"{label} 값은 숫자로 입력해주세요.") from exc
        if minimum is not None and value < minimum:
            raise ValueError(f"{label} 값은 {minimum} 이상이어야 합니다.")
        return value

    def _validate_replay_session_path(self, value):
        session_dir = self._resolve_path(value)
        if not session_dir.exists() or not session_dir.is_dir():
            raise ValueError(f"세션 폴더를 찾을 수 없습니다.\n{session_dir}")
        required_files = ("manifest.json",)
        missing = [name for name in required_files if not (session_dir / name).exists()]
        if missing:
            raise ValueError(
                "추론 테스트 세션에는 manifest.json, lines.npy, timestamps.npy가 필요합니다.\n"
                f"누락: {', '.join(missing)}\n{session_dir}"
            )
        return session_dir

    def _default_replay_session_root(self):
        candidates = [
            raw_sessions.ROOT,
            Path(__file__).resolve().parents[6] / "spectral-runtime" / "data" / "projects" / "default" / "raw",
            Path(DEFAULT_SPECTRAL_MODEL_PATH).parent,
            Path.cwd(),
        ]
        for candidate in candidates:
            if candidate.exists():
                return candidate.resolve()
        return Path.cwd().resolve()

    def _selected_model_input_kind(self):
        value = self.model_input_kind.currentData()
        return self._normalize_model_input_kind(value)

    def _normalize_model_input_kind(self, value):
        kind = str(value or "raw").strip().lower()
        if kind not in {"raw", "reflectance", "absorbance"}:
            return "raw"
        return kind

    def _sync_reference_controls(self):
        reference_required = self._selected_model_input_kind() in {"reflectance", "absorbance"}
        self.model_reference_mode.setText("사용" if reference_required else "미사용")
        bundle = self._is_bundle_path_selected()
        value = self.model_bundle_path.text().strip()
        path = Path(value).expanduser()
        objects = bool(value) and (value == self._object_path or (
            path.suffix.lower() == ".pkl" and spectral.profiles.replay_profile_path(path).is_file()
        ))
        self.object_settings_btn.setEnabled(objects)
        mode = "RAW 객체" if objects else ""
        if objects and value == self._object_path and self._object_profile:
            mode += " · 실시간 및 재생" if self._object_profile.live_enabled else " · 재생 전용"
        self.object_mode_note.setText(mode)
        self.model_input_kind.setEnabled(not objects)
        self.model_use_bundle_params.setEnabled(bundle and not objects)
        for field in (self.model_confidence_threshold, self.model_min_bbox_width, self.model_min_bbox_height):
            field.setEnabled(not objects and not (bundle and self.model_use_bundle_params.isChecked()))
        for widget in (
            self.dark_reference_path,
            self.white_reference_path,
            self.dark_ref_btn,
            self.white_ref_btn,
        ):
            widget.setEnabled(reference_required)

    def _is_bundle_path_selected(self):
        value = self.model_bundle_path.text().strip()
        if not value:
            return False
        path = self._resolve_path(value)
        return path.is_dir() or path.name == "model_bundle.json"

    def _set_reference_inputs(self, reference_paths):
        if not isinstance(reference_paths, dict):
            reference_paths = {}
        if reference_paths.get("dark_mean"):
            self.dark_reference_path.setText(str(reference_paths["dark_mean"]))
        if reference_paths.get("white_mean"):
            self.white_reference_path.setText(str(reference_paths["white_mean"]))

    def _reference_input_values(self):
        paths = {}
        dark_path = self.dark_reference_path.text().strip()
        white_path = self.white_reference_path.text().strip()
        if dark_path:
            paths["dark_mean"] = dark_path
        if white_path:
            paths["white_mean"] = white_path
        return paths

    @staticmethod
    def _resolve_path(value):
        path = Path(str(value)).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        return path.resolve()

    def _list_lumo_devices(self):
        return list_lumo_devices(self._hyper_section("lumo"))

    def _find_lumo_network(self, mac_address="", interface_name=None):
        return find_lumo_network(interface_name=interface_name, mac_address=mac_address,
                                 lumo_config=self._hyper_section("lumo"))

    def _find_lumo_device_index(self, devices, *, mac_address="", ip_address=""):
        return find_lumo_device_index(devices, mac_address=mac_address, ip_address=ip_address)

    def _build_lumo_search_message(self, network, devices, device_index, errors, network_candidates=None):
        lines = []
        if network:
            lines.append(f"IP: {network.get('ip_address')}")
            lines.append(f"이더넷: {network.get('interface_alias')}")
            lines.append(f"MAC: {network.get('mac_address')}")
        elif network_candidates:
            lines.append(f"네트워크 후보: {len(network_candidates)}개")
            for candidate in network_candidates[:3]:
                lines.append(
                    f"- {candidate.get('ip_address')} / {candidate.get('link_layer_address')} / "
                    f"{candidate.get('interface_alias')}"
                )
        if device_index is not None:
            lines.append(f"Device Index: {device_index}")
        lines.append(f"Native 장치: {len(devices) if isinstance(devices, list) else 0}대")
        if errors:
            lines.extend(errors)
        return "\n".join(lines)

    @staticmethod
    def _is_low_quality_lumo_device(device):
        return is_low_quality_lumo_device(device)

    def apply_styles(self):
        self.setStyleSheet(
            """
            QScrollArea {
                border: none;
                background-color: transparent;
            }

            QScrollBar:vertical {
                border: none;
                background: #F3F4F6;
                width: 5px;
                margin: 0px;
            }

            QScrollBar::handle:vertical {
                background: #E2E2E2;
                min-height: 20px;
                border-radius: 5px;
            }

            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }

            #scroll_content {
                background-color: transparent;
            }

            #contents_box {
                background-color: #FAFAFA;
                border: 1px solid #E2E2E2;
                border-radius: 7px;
            }

            #title_label {
                color: #000000;
                font-size: 16px;
                font-weight: medium;
            }

            #name_label {
                color: #4B4B4B;
                font-size: 14px;
                font-weight: normal;
            }

            #input_field, #FXCameraDiscoveryInterface {
                background-color: #FFFFFF;
                border: 1px solid #D4D4D4;
                border-radius: 4px;
                padding: 10;
                color: #000000;
                font-size: 14px;
                font-weight: normal;
            }

            #input_field:focus {
                border-color: #AAAAAA;
            }

            QComboBox#input_field {
                padding: 1px 10px;
            }
            #input_field:disabled {
                color: #777777; background-color: #F3F4F6;
            }
            QPushButton#test_btn:disabled, QPushButton#apply_btn:disabled {
                background-color: #E2E2E2; color: #777777;
            }

            #apply_btn {
                background-color: #353535;
                color: #FFFFFF;
                border: none;
                border-radius: 4px;
                font-size: 16px;
                font-weight: medium;
            }

            #apply_btn:hover {
                background-color: #8b949e;
            }

            #test_btn {
                background-color: #54B9DE;
                color: #FFFFFF;
                border: none;
                border-radius: 4px;
                font-size: 16px;
                font-weight: medium;
            }

            #test_btn:hover {
                background-color: #58A6FF;
            }
            """
        )
