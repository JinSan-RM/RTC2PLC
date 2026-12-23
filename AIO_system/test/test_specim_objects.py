"""Offline parity checks for RAW object profiles, both live and replay."""

import hashlib
import json
import pickle
from dataclasses import asdict
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import test_specim_connection as connection
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVC
from specim_model_fixtures import write_model
from test_specim_inference import worker_replay

from src.module.specim_gige import inference as ai
from src.module.specim_gige import raw_sessions
from src.module.specim_gige.base import CameraInfo, CameraSettings
from src.utils.config_util import build_default_camera_connection_config

# Reuse the headless AIO fixtures without making hardware connections.
monitoring = connection.monitoring
qt = connection.qt
tab = connection.tab


def model_files(root):
    ai.ensure_runtime()
    from models.preprocess import FeatureConfig, SpectrumPreprocessor

    model_dir = root / "models"
    model_dir.mkdir()
    path = model_dir / "sort.pkl"
    rng = np.random.default_rng(10)
    centers = np.array([[500, 800], [700, 400], [300, 400]])
    x = np.vstack([c + rng.normal(0, 30, (10, 2)) for c in centers]).astype("f")
    y = np.repeat(np.arange(3), 10)
    features = FeatureConfig(use_savgol=False, use_snv=False, top_k_bands=None)
    pre = SpectrumPreprocessor(config=features).fit(x, y)
    estimator = make_pipeline(StandardScaler(), SVC(kernel="linear")).fit(pre.transform(x), y)
    path.write_bytes(
        pickle.dumps(
            {
                "version": "classical-pipeline.v1",
                "model_name": "linear_svm",
                "feature_config": asdict(features),
                "training_input_kind": "raw",
                "training_input_band_count": 2,
                "class_names": ["PS", "PP", "HDPE"],
                "preprocessor": pre.to_dict(),
                "estimator": estimator,
            }
        )
    )
    profile = {
        "schema_version": "foreground-replay.v1",
        "display_name": "Object SVM",
        "foreground_threshold": 0.15,
        "min_area": 25,
        "spectrum_method": "mean",
        "live_enabled": True,
    }
    path.with_suffix(".replay.json").write_text(json.dumps(profile))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    settings = {
        "schema_version": "spectral-runtime.object-decision-settings.v1",
        "model_artifact_sha256": digest,
        "enabled": True,
        "policy": {
            "source_class": "HDPE",
            "target_class": "PP",
            "guard_class": "PS",
            "max_margin": 1.4,
            "min_guard_margin": 0.0,
            "class_weights": {"PP": 1.4},
            "class_thresholds": {},
        },
    }
    tuning = root / ".runtime-decision-tuning" / (digest + ".json")
    tuning.parent.mkdir()
    tuning.write_text(json.dumps(settings))
    return path, tuning


@pytest.fixture
def job(tmp_path, monkeypatch):
    path, tuning = model_files(tmp_path)
    monkeypatch.setattr(ai, "REPORTS", tmp_path / "reports")
    monkeypatch.setattr(raw_sessions, "ROOT", tmp_path / "raw")
    cfg = build_default_camera_connection_config()["hyperspectral"]
    cfg.update(connection_mode="spectral_runtime", camera_backend="gige")
    cfg["camera"].update(spatial_width=64, band_count=2, rgb_bands=[0, 1, 0])
    selected = ai.open_model(path)
    cfg["inference"].update(selected.settings({}, False))
    cube = np.full((96, 2, 64), 100, dtype=np.uint16)
    cube[48:74, :, 10:36] = np.array([470, 400])[:, None]
    return SimpleNamespace(path=path, cfg=cfg, tuning=tuning, cube=cube, selected=selected)


def stream(job, monitoring, *, gap=False, finish=False):
    worker = monitoring.LumoStreamWorker(
        {"camera_connection_config": {"hyperspectral": job.cfg}}, enable_inference=True
    )
    rt = worker._build_inference_runtime((0, 1, 0))
    results = []
    worker.inference_ready.connect(results.append)
    for i, line in enumerate(job.cube):
        number = 700 + i + (5 if gap and i >= 64 else 0)
        worker._process_live_inference_frame(rt, line, number / 50, i + 1, frame_number=number)
    if finish:
        worker._finish_object_stream(rt)
    return results


def boxes(rows):
    return [obj for row in rows for obj in row["objects"]]


def test_live_object_classified_once_with_original_center_and_margin(job, monitoring, qt):
    rows = stream(job, monitoring)
    found = boxes(rows)
    assert len(found) == 1
    obj = found[0]
    assert (obj["start_frame"], obj["end_frame"], obj["center_frame"]) == (748, 773, 761)
    assert obj["center_timestamp_monotonic_s"] == 761 / 50
    assert obj["bbox"][0::2] == [10, 26]
    assert obj["classification"]["baseline_class"] == "HDPE"
    assert obj["class"] == "PP" and obj["classification"]["decision_reason"] == "guarded_flip"
    assert sum(row["height"] - row.get("replace_rows", 0) for row in rows) == len(job.cube)
    assert all(row["height"] * row["width"] * 3 == len(row["data_body"]) for row in rows)
    assert boxes(stream(job, monitoring, gap=True))[0]["start_frame"] >= 769


def test_replay_whole_session_and_reject_keep_box(job, monitoring, tmp_path, qt):
    stored = json.loads(job.tuning.read_text())
    stored["policy"]["class_thresholds"] = {"PP": 1}
    job.tuning.write_text(json.dumps(stored))
    job.cube = np.pad(job.cube, ((240, 0), (0, 0), (0, 0)), constant_values=100)
    ix = np.arange(len(job.cube))
    src = SimpleNamespace(
        settings=CameraSettings(band_count=2, spatial_width=64, rgb_bands=(0, 1, 0)),
        get_status=lambda: {"bands": 2, "width": 64},
        camera_info=CameraInfo("gige_raw", "FX10+", "demo", "GigE Vision"),
    )
    root = raw_sessions.save_session(job.cfg, src, job.cube, ix / 50, ix + 700, {}, Event())
    result, errors = worker_replay(ai.open_model(job.path), job.cfg, root)
    assert not errors, errors
    report = result[0]
    assert report["tested_frames"] == len(job.cube)
    assert report["objects_per_class"] == {"Unknown": 1}
    assert report["corrected_objects"] == report["rejected_objects"] == 1
    assert report["total_objects"] == 1
    event = json.loads(Path(report["events_path"]).read_text(encoding="utf-8"))
    obj = event["objects"][0]
    assert obj["bbox_window"] == [10, 288, 26, 26] and obj["frame_range_window"] == [288, 313]
    assert obj["bbox"] == [10, 988, 26, 26] and obj["frame_range"] == [988, 1013]
    assert obj["classification"]["status"] == "low_confidence"
    assert all(Path(value).is_file() for value in report["screen_outputs"].values())
    assert boxes(stream(job, monitoring))[0]["class"] == "Unknown"


def test_profile_limits_and_no_silent_fallback(job, monitoring, qt):
    profile = job.path.with_suffix(".replay.json")
    data = json.loads(profile.read_text())
    data["live_enabled"] = False
    profile.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        stream(job, monitoring)
    assert ai.open_model(job.path).profile.live_enabled is False
    profile.write_text("{")
    with pytest.raises(ValueError):
        ai.open_model(job.path)
    profile.unlink()
    with pytest.raises(ValueError):
        ai.configured_model(job.cfg)
    assert ai.open_model(job.path).profile is None


def test_eof_gap_and_long_stage(job, monitoring, qt):
    job.cube = job.cube[:69]
    assert not boxes(stream(job, monitoring))
    assert len(boxes(stream(job, monitoring, finish=True))) == 1
    job.cube = np.concatenate(
        [job.cube, np.repeat(job.cube[-1:], 260, axis=0), np.full((12, 2, 64), 100, dtype=np.uint16)]
    )
    assert not boxes(stream(job, monitoring, finish=True))


def test_tuning_dialog_overrides_only_this_model(tab, job, monitoring, qt):
    old = job.tuning.read_bytes()
    tab.model_bundle_path.setText(str(job.path))
    tab._read_selection()
    assert tab.object_settings_btn.isEnabled()
    assert "실시간" in tab.object_mode_note.text()
    assert not tab.model_input_kind.isEnabled()
    assert not tab.model_confidence_threshold.isEnabled()
    dialog = tab._object_dialog()
    assert dialog.enabled.isChecked()
    assert dialog.weights["PP"].value() == 1.4
    dialog.enabled.setChecked(False)
    dialog.save.click()
    job.cfg["inference"]["object_tuning"] = tab._hyper_config()["inference"]["object_tuning"]
    assert boxes(stream(job, monitoring))[0]["class"] == "HDPE"
    assert job.tuning.read_bytes() == old
    tab.model_bundle_path.setText("other.pkl")
    assert not tab.object_settings_btn.isEnabled()
    assert not tab.object_mode_note.text()
    assert tab.model_input_kind.isEnabled()
    assert tab.model_confidence_threshold.isEnabled()
    dialog.deleteLater()


def test_object_profile_rejects_nonraw_or_wrong_shape(tmp_path):
    path = write_model(tmp_path, "reflectance", bands=16)
    path.with_suffix(".replay.json").write_text(
        json.dumps(
            {
                "schema_version": "foreground-replay.v1",
                "display_name": "invalid",
                "foreground_threshold": 0.15,
                "spectrum_method": "mean",
                "min_area": 1,
            }
        )
    )
    with pytest.raises(ValueError, match="RAW"):
        ai.open_model(path)


def test_stale_frames_and_unknown_never_reach_plc(job, monitoring, qt):
    results = stream(job, monitoring)
    packet = next(part for part in results if part["objects"])
    view = Mock(is_running=True)
    processor = Mock()
    page = SimpleNamespace(
        _lumo_shutting_down=False,
        hyper_camera=view,
        _increment_count=Mock(),
        lumo_scan_worker=SimpleNamespace(
            _stop_requested=False, plc_session=SimpleNamespace(id=packet["session_id"])
        ),
        app=SimpleNamespace(managers=SimpleNamespace(comm_manager=processor)),
    )

    def receive(info):
        monitoring.MonitoringPage.on_lumo_inference_frame(page, info)

    receive(dict(packet, session_id="previous"))
    view.process_hyperspectral_inference.assert_not_called()
    receive(results[0])
    unknown = {"class": "Unknown", "classification": {"status": "low_confidence"}}
    receive(dict(packet, objects=[unknown]))
    processor.process_lumo_inference_payload.assert_not_called()
    page._increment_count.assert_called_once_with("Others")
    receive(packet)
    assert page._increment_count.call_count == 2
    processor.process_lumo_inference_payload.assert_called_once_with(packet)


def test_tuning_reset_isolated_and_failed_save_rolls_back(tab, job, qt):
    tab.model_bundle_path.setText(str(job.path))
    cfg = tab._hyper_config()
    cfg["inference"]["object_tuning"] = {"unrelated": {"enabled": False}}
    previous_path = cfg["inference"]["model_path"]
    tab.app._save_config = Mock(return_value=False)
    dlg = tab._object_dialog()
    dlg.enabled.setChecked(False)
    dlg.save.click()
    assert cfg["inference"]["object_tuning"] == {"unrelated": {"enabled": False}}
    tab.app._save_config.return_value = True
    dlg.save.click()
    assert ai.profiles.read_tuning(job.selected, cfg)[1:] == (False, "AIO")
    second = tab._object_dialog()
    second.reset.click()
    assert ai.profiles.read_tuning(job.selected, cfg)[1:] == (True, "Runtime")
    assert cfg["inference"]["object_tuning"] == {"unrelated": {"enabled": False}}
    assert cfg["inference"]["model_path"] == previous_path


def test_guard_prevents_flip_and_bad_model_key_is_rejected(job, monitoring, qt):
    saved = json.loads(job.tuning.read_text())
    saved["policy"]["min_guard_margin"] = 1000
    job.tuning.write_text(json.dumps(saved))
    obj = boxes(stream(job, monitoring))[0]
    assert obj["class"] == obj["classification"]["baseline_class"] == "HDPE"
    saved["model_artifact_sha256"] = "wrong"
    job.tuning.write_text(json.dumps(saved))
    with pytest.raises(ValueError, match="식별값"):
        stream(job, monitoring)


def test_missing_profile_prevents_accidental_pixel_reapply(tab, job, qt):
    tab.model_bundle_path.setText(str(job.path))
    tab._hyper_config()["inference"].update(job.selected.settings({}, False))
    job.path.with_suffix(".replay.json").unlink()
    with pytest.raises(ValueError, match="replay.json"):
        tab._inference_draft(tab._connection_draft(), replay=True)


def test_changed_file_cannot_save_stale_tuning(tab, job, qt):
    tab.model_bundle_path.setText(str(job.path))
    dialog = tab._object_dialog()
    job.path.write_bytes(job.path.read_bytes() + b"changed")
    tab.app._save_config = Mock(return_value=True)
    dialog.save.click()
    tab.app._save_config.assert_not_called()
    assert not tab._hyper_config()["inference"].get("object_tuning")


def test_mid_intensity_requires_100_bands_and_12_bit_input(job):
    profile = job.path.with_suffix(".replay.json")
    settings = json.loads(profile.read_text())
    settings["spectrum_method"] = "mid-intensity"
    profile.write_text(json.dumps(settings))
    with pytest.raises(ValueError, match="100"):
        ai.open_model(job.path)
    selection = SimpleNamespace(profile=SimpleNamespace(spectrum_method="mid-intensity"), bands=100)
    ai.profiles.validate_input(selection, {"pixel_format": "Mono12Packed"})
    with pytest.raises(ValueError, match="12-bit"):
        ai.profiles.validate_input(selection, {"pixel_format": "Mono8"})
