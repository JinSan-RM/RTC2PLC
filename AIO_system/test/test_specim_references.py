"""Offline regression tests of AIO's GigE Dark / White workflow."""
import json
import os
import sys
from copy import deepcopy
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
import pytest
from PySide6 import QtCore

from test_specim_diagnostics import qt, tab, device, wait_for
from test_specim_connection import monitoring
from src.module.specim_gige import reference_service as refs
from src.module.specim_gige.base import CameraInfo, CameraSettings, LineFrame
from src.ui.page.settings import reference_dialog as ui, camera_tab


@pytest.fixture(autouse=True)
def local_root(tmp_path, monkeypatch):
    monkeypatch.setattr(refs, "ROOT", tmp_path / "references")


@pytest.fixture
def cfg(tab):
    return tab._connection_draft()


def source(cfg, level, truncated=False):
    settings = CameraSettings(**cfg["camera"])
    settings.mirror_line = cfg["breeze_compat"]["mirror_line"]
    is10 = cfg["camera_model"] == "fx10plus"
    info = CameraInfo("gige_raw", "FX10+" if is10 else "FX17E", cfg["lumo"]["serial_number"], "GigE Vision")
    status = {
        "mac_address": cfg["lumo"]["mac_address"], "gain": 1.25, "binning_spectral": 2,
        "binning_spatial": 1, "exposure_time_us": settings.exposure_time_us,
        "acquisition_line_rate": settings.line_rate_hz, "width": settings.spatial_width,
        "bands": settings.band_count, "pixel_format": "Mono12Packed" if is10 else "Mono12",
    }

    def frames(max_frames, stop_event):
        for i in range(max_frames - int(truncated)):
            if stop_event.is_set():
                return
            plane = np.full((settings.band_count, settings.spatial_width), level + i, dtype=np.uint16)
            plane[:, 0] += 3
            yield LineFrame(i, i / 50, plane)
    return SimpleNamespace(settings=settings, camera_info=info, get_status=lambda: status, close=Mock(),
                           get_stream_lineage=lambda **kw: {}, frames_with_cancellation=frames)


def record(cfg, kind, level):
    camera = source(cfg, level)
    result = refs.capture(cfg, kind, 4, Event(), lambda _: None, lambda c: camera)
    camera.close.assert_called_once()
    return result


@pytest.fixture
def pair(cfg):
    return {kind + "_mean": str(record(cfg, kind, level) / "mean.npy")
            for kind, level in (("dark", 55), ("white", 3150))}


@pytest.mark.parametrize("model,shape", [("fx10plus", (100, 1024)), ("fx17e", (224, 640))])
def test_capture_writes_runtime_files_and_population_stats(cfg, model, shape):
    cfg["camera_model"] = model
    cfg["camera"].update(band_count=shape[0], spatial_width=shape[1])
    cfg["breeze_compat"]["mirror_line"] = True
    path = record(cfg, "dark", 40)
    mean, std = (np.load(path / name, allow_pickle=False) for name in ("mean.npy", "std.npy"))
    assert mean.shape == std.shape == shape
    assert mean[0, 0] == 41.5 and mean[0, -1] == 44.5
    np.testing.assert_allclose(std, np.std([0, 1, 2, 3]))
    manifest = json.loads((path / "manifest.json").read_text())
    assert manifest["frame_count"] == 4
    assert manifest["actual_settings"]["mirror_line"]
    assert manifest["stream_stats"]["acquisition_readback"]["gain"] == 1.25
    assert manifest["qc"]["decision"]["verdict"] == "pass"
    second = record(cfg, "dark", 49)
    assert second != path and refs.list_saved(cfg)[0].path == second


def test_pair_qc_and_threshold(cfg, pair):
    result = refs.review(cfg, pair)
    assert result.status == "pass" and result.usable
    assert result.p01 == 3095 and result.low_ratio == 0
    assert not refs.review(cfg, pair, 3200).usable
    assert refs.review(cfg, {**pair, "white_mean": pair["dark_mean"]}).status == "fail"
    assert not refs.review(cfg, {"white_mean": pair["white_mean"]}).usable
    assert refs.checked_means(cfg, {"dark_mean": "legacy.npy"}) is None


@pytest.mark.parametrize("section,key,value", [
    ("lumo", "mac_address", "02-00-00-00-00-55"), ("lumo", "serial_number", "OTHER"),
    ("camera", "band_count", 101), ("camera", "spatial_width", 512),
    ("camera", "integration_time_us", 4100), ("camera", "line_rate_hz", 45),
    ("gige", "gain", 2.5), ("gige", "binning_spectral", 1), ("gige", "binning_spatial", 2),
    ("breeze_compat", "mirror_line", True),
])
def test_incompatible_setting_rejects_pair(cfg, pair, section, key, value):
    cfg[section][key] = value
    with pytest.raises(ValueError):
        refs.checked_means(cfg, pair)


def test_readback_change_rejects_even_when_gain_kept(cfg, pair):
    with pytest.raises(ValueError, match="Gain"):
        refs.checked_means(cfg, pair, {"gain": 2.0})


@pytest.mark.parametrize("kind,level", [("dark", 3200), ("white", 100), ("white", 4090)])
def test_failure_is_stored_but_not_activated(cfg, pair, kind, level):
    pair[kind + "_mean"] = str(record(cfg, kind, level) / "mean.npy")
    result = refs.review(cfg, pair)
    assert result.status == "fail" and not result.usable


def test_corrupt_or_missing_file_cannot_be_activated(cfg, pair):
    path = Path(pair["dark_mean"])
    np.save(path, np.full((100, 1024), np.nan))
    assert not refs.review(cfg, pair).usable
    path.unlink()
    assert not refs.review(cfg, pair).usable
    assert len(refs.list_saved(cfg)) == 1


def test_cancellation_and_short_read_release_no_partial_results(cfg):
    stop = Event()
    cam = source(cfg, 40)
    assert refs.capture(cfg, "dark", 100, stop, lambda count: stop.set(), lambda _: cam) is None
    cam.close.assert_called_once()
    short = source(cfg, 40, truncated=True)
    with pytest.raises(RuntimeError):
        refs.capture(cfg, "dark", 5, Event(), lambda _: None, lambda _: short)
    short.close.assert_called_once()
    assert not refs.list_saved(cfg)


def test_dialog_capture_activate_reload_and_rollback(tab, cfg, qt, monkeypatch):
    cfg["inference"]["model_input_kind"] = "reflectance"
    dialog = ui.ReferenceDialog(tab, cfg, tab._store_references)
    dialog.lines.setValue(4)
    monkeypatch.setattr(dialog, "_confirm", lambda *args: True)
    monkeypatch.setattr(ui, "open_gige_camera", lambda config: source(config, 50 if dialog.capture_kind == "dark" else 3100))
    dialog.dark.click()
    wait_for(qt, lambda: not dialog.capture_kind)
    assert not dialog.activate.isEnabled()
    dialog.white.click()
    wait_for(qt, lambda: not dialog.capture_kind)
    assert dialog.activate.isEnabled()
    assert set(dialog.graph.curves) == {"dark", "white", "gap"}
    tab.app._save_config.assert_not_called()
    prev = deepcopy(tab.app.config)
    tab.app._save_config.return_value = False
    dialog.activate.click()
    assert tab.app.config == prev and not dialog.current
    tab.app._save_config.return_value = True
    dialog.activate.click()
    saved = tab._hyper_config()
    paths = refs.active(saved)["paths"]
    assert paths == saved["inference"]["reference_paths"] == tab._reference_input_values()
    record(cfg, "white", 100)
    dialog.latest.click()
    assert not dialog.activate.isEnabled()
    dialog.use_active.click()
    assert dialog._paths() == paths
    reloaded = camera_tab.CameraTab(tab.app)
    assert reloaded._reference_input_values() == paths
    dialog.reject()
    dialog.deleteLater()
    reloaded.deleteLater()


def test_raw_preserved_and_warning_requires_confirmation(cfg, tab, pair, monkeypatch):
    record(cfg, "white", 2400)
    dialog = ui.ReferenceDialog(tab, cfg, tab._store_references)
    assert dialog.review.status == "warn"
    monkeypatch.setattr(dialog, "_confirm", lambda *args: False)
    dialog.activate.click()
    dialog.dark.click()
    assert not dialog.capture_kind
    tab.app._save_config.assert_not_called()
    monkeypatch.setattr(dialog, "_confirm", lambda *args: True)
    dialog.activate.click()
    assert refs.active(tab._hyper_config())
    assert tab._hyper_config()["inference"] == cfg["inference"]
    dialog.deleteLater()


def test_entry_uses_existing_row_and_busy_guard(tab, qt):
    assert not tab.reference_btn.isHidden()
    assert not tab.dark_ref_btn.isEnabled()
    before = deepcopy(tab.app.config)
    seen = []

    def close():
        dialog = qt.activeModalWidget()
        if dialog:
            seen.append(type(dialog))
            dialog.reject()

    QtCore.QTimer.singleShot(15, close)
    tab.reference_btn.click()
    assert seen == [ui.ReferenceDialog] and tab.app.config == before
    tab.app.ui = SimpleNamespace(pages=SimpleNamespace(
        monitoring_page=SimpleNamespace(_is_lumo_worker_running=lambda: True)))
    tab.reference_btn.click()
    assert "정지" in tab.app.on_popup.call_args.args[-1]
    tab.hyper_mode.setCurrentIndex(0)
    assert tab.reference_btn.isHidden()


@pytest.mark.parametrize("model_source", ["model_file", "bundle"])
def test_monitor_uses_active_pair_and_rechecks_live_readback(cfg, pair, monitoring, tmp_path, model_source):
    from specim_model_fixtures import write_bundle, write_model

    bundle = model_source == "bundle"
    path = write_bundle(tmp_path, "absorbance") if bundle else write_model(tmp_path, "absorbance")
    cfg["inference"].update(enabled=True, model_input_kind="absorbance", reference_paths=pair,
                            model_path=str(path), model_bundle_path=str(tmp_path), model_source=model_source)
    worker = monitoring.LumoStreamWorker({"camera_connection_config": {"hyperspectral": cfg}})
    runtime = worker._build_inference_runtime([42, 25, 8], {"gain": 1.25})
    assert runtime.calibration_context.input_kind == "absorbance"
    assert runtime.calibration_context.dark_reference[0, 1] == 56.5
    assert runtime.calibration_context.white_reference[0, 1] == 3151.5
    assert runtime.params.calibration_context is runtime.calibration_context
    assert runtime.calibration_context.clip_max == (1.13 if bundle else 1.5)
    with pytest.raises(ValueError, match="Gain"):
        worker._build_inference_runtime([42, 25, 8], {"gain": 7})
