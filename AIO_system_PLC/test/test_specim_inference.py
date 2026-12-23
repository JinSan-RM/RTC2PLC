"""Model contracts and end-to-end AIO tests, with no camera, socket or PLC."""
import json
import pickle
from copy import deepcopy
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import numpy as np
import pytest

from test_specim_connection import monitoring
from test_specim_diagnostics import panel, qt, tab, device, wait_for
from test_specim_references import cfg, pair, source
from specim_model_fixtures import write_bundle, write_model
from src.module.specim_gige import diagnostics, inference as ai, raw_sessions, reference_service as refs
from src.ui.page.settings import acquisition_dialog, camera_tab
from src.ui.page.settings.inference_result import InferenceResultDialog


@pytest.fixture(autouse=True)
def local_files(tmp_path, monkeypatch):
    monkeypatch.setattr(refs, "ROOT", tmp_path / "references")
    monkeypatch.setattr(raw_sessions, "ROOT", tmp_path / "raw")
    monkeypatch.setattr(ai, "REPORTS", tmp_path / "reports")


@pytest.mark.parametrize("kind", ["raw", "reflectance", "absorbance"])
def test_model_input_and_preprocessing_are_restored(kind, tab, pair, tmp_path):
    path = write_model(tmp_path, kind, first=5, last=92)
    tab.model_bundle_path.setText(str(path))
    tab._set_reference_inputs(pair)
    tab.model_input_kind.setCurrentIndex(1 if kind == "raw" else 0)
    tab.on_test_model_bundle()
    assert tab.app.on_popup.call_args.args[0] == "info", tab.app.on_popup.call_args
    assert "입력 100밴드" in tab.app.on_popup.call_args.args[2]
    assert tab.model_input_kind.currentData() == kind
    assert tab.dark_reference_path.isEnabled() == (kind != "raw")
    tab.on_apply_hyperspectral()
    cfg = tab._hyper_config()
    assert cfg["inference"]["model_input_kind"] == kind
    assert cfg["inference"]["reference_paths"] == ({} if kind == "raw" else pair)
    sel = ai.configured_model(cfg)
    assert sel.selected == 8 and sel.bands == 100
    assert sel.features["valid_band_last"] == 92
    assert sel.model.predict_proba(np.ones((2, 100))).shape == (2, 2)


@pytest.mark.parametrize("kind", ["raw", "reflectance", "absorbance"])
def test_auto_select_bundle_preserves_path_params_and_defaults(tab, tmp_path, kind, monkeypatch):
    manifest = write_bundle(tmp_path, kind)
    monkeypatch.setattr(camera_tab.QFileDialog, "getOpenFileName", lambda *a: (str(manifest), ""))
    tab.on_browse_model_bundle()
    assert tab.model_input_kind.currentData() == kind
    assert tab.model_use_bundle_params.isEnabled()
    tab.model_use_bundle_params.setChecked(True)
    assert not tab.model_confidence_threshold.isEnabled()
    tab.on_apply_hyperspectral()
    assert tab.app.on_popup.call_args.args[0] == "info", tab.app.on_popup.call_args
    config = tab._hyper_config()
    assert config["inference"]["model_source"] == "bundle"
    assert config["inference"]["model_bundle_path"] == str(tmp_path)
    selected = ai.configured_model(config)
    params = ai.prepare(selected, config, (100, 1024))
    assert (params.window_size, params.threshold, params.object_confidence_threshold) == (8, .2, .3)
    if kind != "raw":
        assert params.calibration_context.dark_reference[0, 1] == 50
    reopened = camera_tab.CameraTab(tab.app)
    assert reopened.model_bundle_path.text() == str(tmp_path)
    assert reopened.model_use_bundle_params.isChecked()
    reopened.deleteLater()


def test_raw_camera_mismatch_does_not_overwrite_applied_config(tab, tmp_path):
    before = deepcopy(tab.app.config)
    tab.model_bundle_path.setText(str(write_model(tmp_path, bands=224)))
    tab.on_apply_hyperspectral()
    assert "224" in tab.app.on_popup.call_args.args[2] and "100" in tab.app.on_popup.call_args.args[2]
    assert tab.app.config == before


def test_missing_and_wrong_shape_reference(tab, tmp_path):
    tab.model_bundle_path.setText(str(write_model(tmp_path, "reflectance")))
    tab.on_test_model_bundle()
    assert tab.model_input_kind.currentData() == "reflectance"
    assert "Dark" in tab.app.on_popup.call_args.args[2]
    for widget in [tab.dark_reference_path, tab.white_reference_path]:
        np.save(tmp_path / "x.npy", np.zeros((100, 640)))
        widget.setText(str(tmp_path / "x.npy"))
    tab.on_test_model_bundle()
    assert "1024" in tab.app.on_popup.call_args.args[2]


def test_legacy_inference_uses_full_band_count(tmp_path):
    path = write_model(tmp_path, "reflectance", bands=224)
    payload = pickle.loads(path.read_bytes())
    del payload["training_input_band_count"], payload["training_input_kind"]
    path.write_bytes(pickle.dumps(payload))
    model = ai.open_model(path, "absorbance")
    assert (model.bands, model.kind) == (224, "absorbance")
    payload["training_input_band_count"] = 100
    path.write_bytes(pickle.dumps(payload))
    with pytest.raises(ValueError, match="밴드"):
        ai.open_model(path)


def test_invalid_bundle_metadata_and_hash(tmp_path):
    manifest = write_bundle(tmp_path)
    data = json.loads(manifest.read_text())
    data["training_metadata"]["model_input_kind"] = "reflectance"
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="입력 방식"):
        ai.open_model(manifest)
    (tmp_path / data["model"]["path"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="sha256|size"):
        ai.open_model(manifest)


def capture_raw(cfg, count=8):
    cam = source(cfg, 1200)
    events = {}
    diagnostics.capture(cfg, count, Event(), events.__setitem__, lambda _: cam, save_raw=True)
    cam.close.assert_called_once()
    return events["saved"]


def test_original_lines_preserved_and_cancel_no_save(cfg):
    camera = source(cfg, 1200, truncated=True)
    with pytest.raises(RuntimeError):
        diagnostics.capture(cfg, 8, Event(), Mock(), lambda _: camera, save_raw=True)
    assert not raw_sessions.ROOT.exists()
    root = capture_raw(cfg)
    cube = np.load(root / "lines.npy")
    assert cube.dtype == np.uint16 and cube.shape == (8, 100, 1024)
    assert (cube[0, 0, 0], cube[-1, 0, -1]) == (1203, 1207)
    np.testing.assert_array_equal(np.load(root / "frame_indices.npy"), np.arange(8))
    from capture.replay import ReplayFrameSource
    replay = ReplayFrameSource(root)
    assert replay.settings.band_count == 100
    np.testing.assert_array_equal(next(replay.frames()).data, cube[0])
    np.save(root / "timestamps.npy", np.array([0.]))
    with pytest.raises(ValueError, match="timestamps"):
        raw_sessions.replay_source(root, cfg)


def test_test_capture_ui_default_is_opt_in(panel, monkeypatch, qt):
    monkeypatch.setattr(acquisition_dialog, "open_gige_camera", lambda cfg: source(cfg, 1000))
    assert not panel.save_raw.isChecked()
    panel.limit.setValue(6)
    panel.test.click()
    wait_for(qt, lambda: not panel.active)
    assert not raw_sessions.ROOT.exists()
    panel.save_raw.setChecked(True)
    panel.test.click()
    wait_for(qt, lambda: not panel.active)
    assert panel.saved_path and (panel.saved_path / "manifest.json").exists(), panel.message.text()


def worker_replay(selected, cfg, root):
    worker = camera_tab.SpectralInferenceTestWorker(selected=selected, config=cfg, session_dir=root)
    ok, errors = [], []
    worker.result_ready.connect(ok.append)
    worker.error_ready.connect(errors.append)
    worker.run()
    return ok, errors


def test_replay_rejects_wrong_sensor_and_device(cfg, pair, tmp_path):
    root = capture_raw(cfg)
    selected = ai.open_model(write_model(tmp_path, bands=224))
    cfg["inference"].update(selected.settings({}, False))
    results, errors = worker_replay(selected, cfg, root)
    assert not results and "224" in errors[0]
    selected = ai.open_model(write_model(tmp_path, "reflectance"))
    cfg["inference"].update(selected.settings(pair, False))
    path = root / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["camera_info"]["serial_number"] = "other"
    path.write_text(json.dumps(manifest))
    results, errors = worker_replay(selected, cfg, root)
    assert not results and "시리얼" in errors[0]
    assert not ai.REPORTS.exists()


@pytest.mark.parametrize("kind", ["raw", "reflectance", "absorbance"])
def test_replay_and_live_use_identical_model_and_filters(kind, tmp_path, cfg, monitoring, tab, qt):
    root = capture_raw(cfg)
    selected = ai.open_model(write_bundle(tmp_path, kind))
    cfg["inference"].update(selected.settings({}, True))
    results, errors = worker_replay(selected, cfg, root)
    assert not errors, errors
    result = results[0]
    assert result["ok"] and result["window_count"] == 1
    assert result["calibration"]["input_kind"] == kind
    summary = json.loads(Path(result["summary_path"]).read_text())
    assert not summary["stream_summary"]["enabled"]
    assert summary["preflight"]["training_input_band_count"] == 100
    assert summary["params"]["threshold"] == .2
    dialog = InferenceResultDialog(tab, result)
    dialog.show()
    qt.processEvents()
    assert dialog.view.count() == 4
    for i in range(4):
        dialog.view.setCurrentIndex(i)
        assert not dialog.image.pixmap().isNull()
    dialog.close()
    worker = monitoring.LumoStreamWorker({"camera_connection_config": {"hyperspectral": cfg}},
                                         enable_inference=True)
    runtime = worker._build_inference_runtime(cfg["camera"]["rgb_bands"])
    payloads = []
    worker.inference_ready.connect(payloads.append)
    for i, line in enumerate(np.load(root / "lines.npy")):
        worker._process_live_inference_frame(runtime, line, i / 50, i + 1)
    assert len(payloads) == 1
    assert payloads[0]["objects_per_class"] == result["objects_per_class"]
    assert len(payloads[0]["data_body"]) == 8 * 1024 * 3
    with pytest.raises(ValueError, match="입력 크기"):
        worker._process_live_inference_frame(runtime, np.zeros((100, 640)), 1, 9)


@pytest.mark.parametrize("mismatch", ["model", "readback"])
def test_bad_model_stops_before_stream_and_never_emits_objects(cfg, monitoring, monkeypatch, tmp_path, mismatch):
    cfg["inference"].update(model_path=str(write_model(tmp_path, bands=224 if mismatch == "model" else 100)))
    cam = source(cfg, 1200)
    cam.frames_with_cancellation = Mock()
    if mismatch == "readback":
        cam.get_status = lambda: {"bands": 224}
    open_device = Mock(return_value=cam)
    monkeypatch.setattr(monitoring, "open_gige_camera", open_device)
    worker = monitoring.LumoStreamWorker({"camera_connection_config": {"hyperspectral": cfg}},
                                         enable_inference=True)
    payloads, errors = [], []
    worker.inference_ready.connect(payloads.append)
    worker.error_ready.connect(errors.append)
    worker.run()
    assert not payloads and "224" in errors[0]
    cam.frames_with_cancellation.assert_not_called()
    if mismatch == "model":
        open_device.assert_not_called()
    else:
        cam.close.assert_called_once()


def test_switching_bundles_does_not_reuse_old_calibration(tmp_path, tab):
    first = write_bundle(tmp_path / "one", "reflectance")
    second = write_bundle(tmp_path / "two", "absorbance")
    for manifest in [first, second]:
        tab.model_bundle_path.setText(str(manifest))
        tab.on_test_model_bundle()
        assert tab.app.on_popup.call_args.args[0] == "info"
        assert Path(tab.dark_reference_path.text()).is_relative_to(manifest.parent)
        assert Path(tab.white_reference_path.text()).is_relative_to(manifest.parent)


def test_model_replaced_after_apply_and_live_readback_change(cfg, monitoring, tmp_path):
    path = write_model(tmp_path, "reflectance")
    cfg["inference"].update(model_path=str(path), model_input_kind="raw")
    worker = monitoring.LumoStreamWorker({"camera_connection_config": {"hyperspectral": cfg}})
    with pytest.raises(ValueError, match="reflectance"):
        worker._build_inference_runtime(cfg["camera"]["rgb_bands"])
    with pytest.raises(ValueError, match="밴드"):
        worker._build_inference_runtime(cfg["camera"]["rgb_bands"], {"bands": 224})


def test_manual_override_current_fields_are_used_without_apply(tmp_path, tab):
    tab.model_bundle_path.setText(str(write_bundle(tmp_path)))
    tab.model_use_bundle_params.setChecked(False)
    tab.model_confidence_threshold.setText("0.82")
    tab.model_min_bbox_width.setText("17")
    config = tab._connection_draft()
    selected = tab._inference_draft(config)
    params = ai.prepare(selected, config, (100, 1024))
    assert params.threshold == params.object_confidence_threshold == .82
    assert params.min_bbox_width == 17
    assert tab._hyper_config()["inference"]["threshold"] == .5


def test_classical_logistic_pipeline_loads_with_runtime_class_order(tmp_path):
    ai.ensure_runtime()
    from sklearn.linear_model import LogisticRegression
    from models.preprocess import FeatureConfig, SpectrumPreprocessor
    x = np.random.default_rng(50).random((40, 100), dtype=np.float32)
    y = np.arange(40) % 2
    pre = SpectrumPreprocessor(FeatureConfig(top_k_bands=7))
    transformed = pre.fit_transform(x, y)
    estimator = LogisticRegression().fit(transformed, y)
    path = tmp_path / "logistic.pkl"
    path.write_bytes(pickle.dumps(dict(
        version="classical-pipeline.v1", model_name="logistic_regression",
        feature_config=pre.config.to_dict(), preprocessor=pre.to_dict(),
        training_input_band_count=100, training_input_kind="raw",
        estimator=estimator, class_names=["PP", "PE"],
    )))
    selected = ai.open_model(path)
    assert selected.classes == ("PP", "PE") and selected.selected == 7
    np.testing.assert_allclose(selected.model.predict_proba(x), estimator.predict_proba(transformed), atol=1e-6)
