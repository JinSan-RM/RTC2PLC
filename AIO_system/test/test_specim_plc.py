"""Offline geometry, scheduling and UI tests. Never create a PLC socket."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, call

import numpy as np
import pytest

from test_specim_connection import monitoring
from test_specim_diagnostics import qt, tab, device
from specim_model_fixtures import write_model
from src.function import comm_manager as comm
from src.function.spectral_plc import (
    Calibration, SpectralSession, calibration_for, describe, profile_key,
)
from src.ui.page.settings import plc_dialog as ui
from src.utils.config_util import build_default_camera_connection_config


def configuration(width=640, *, enabled=True, mirrored=False):
    cfg = build_default_camera_connection_config()["hyperspectral"]
    cfg.update(camera_model="fx10plus" if width == 1024 else "fx17e", connection_mode="spectral_runtime",
               camera_backend="gige")
    cfg["camera"]["spatial_width"] = width
    cfg["breeze_compat"]["mirror_line"] = mirrored
    cfg["lumo"].update(serial_number="demo", mac_address="02-00-00-00-00-59")
    if enabled:
        cal = Calibration(plc_timing_enabled=True, valve_lead_time_s=.05)
        cfg["inference"]["plc_profiles"][profile_key(cfg)] = cal.to_dict()
    return cfg


def item(x=120, *, w=30, y=5, h=6, start=41, captured=100.0, material="PP"):
    return dict(bbox=[x, y, w, h], start_frame=start+y, center_frame=start+y+h//2,
                end_frame=start+y+h-1, center_timestamp_monotonic_s=captured,
                **{"class": material})


def payload(session, objects, start=41):
    return dict(width=session.width, height=32, frame_start=start, frame_end=start+31,
                session_id=session.id, objects=objects)


@pytest.fixture
def rig(monkeypatch):
    clock = SimpleNamespace(now=100.4)
    plc = SimpleNamespace(connected=True, pending_tasks={}, write_bit_packet=Mock(return_value=True),
                          schedule_bit_off=Mock(), process_bit_off=Mock())
    monkeypatch.setattr(comm, "XGTTester", Mock(return_value=plc))
    monkeypatch.setattr(comm, "time", SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now))
    monkeypatch.setattr(comm, "log", Mock())
    cfg = configuration()
    app = SimpleNamespace(config={"camera_connection_config": {"hyperspectral": cfg}},
                          monitoring_enabled=True, on_obj_detected=Mock())
    manager = comm.CommManager(app)
    manager._last_plc_health_s = 100.0

    def begin():
        session = SpectralSession(cfg)
        session.bind(cfg["camera"]["spatial_width"], cfg["lumo"], SimpleNamespace(dropped_frames=0))
        manager.begin_spectral_session(session)
        return session
    return SimpleNamespace(clock=clock, plc=plc, manager=manager, session=begin(), cfg=cfg, begin=begin)


@pytest.mark.parametrize("width,split,low,high,minimum", [
    (640, 405, 420, 428, 15), (1024, 648, 672, 685, 24), (320, 202, 210, 214, 8),
])
def test_lane_edges_exclusion_and_minimum_width(width, split, low, high, minimum):
    c = Calibration().scaled(width)
    assert (c.split_x, c.guide_min_x, c.guide_max_x, c.min_width_px) == (split, low, high, minimum)
    assert c.lane(split-1) == "large" and c.lane(split) == "small"
    assert c.lane(low) is c.lane(high) is None
    assert c.lane(low-1) == c.lane(high+1) == "small"
    with pytest.raises(ValueError, match="최소"):
        describe(item(w=minimum-1), width, 32, False, c)
    assert describe(item(w=minimum), width, 32, False, c).lane == "large"


@pytest.mark.parametrize("width", [640, 1024])
@pytest.mark.parametrize("box_width", [31, 32])
def test_mirror_preserves_physical_lane(width, box_width):
    c = Calibration().scaled(width)
    a = describe(item(18, w=box_width), width, 32, False, c)
    b = describe(item(width-18-box_width, w=box_width), width, 32, True, c)
    assert a == b and a.material_address == 0x88 and a.size_address == 0x80


def test_default_profile_dry_run_and_isolation(rig):
    r = rig
    r.cfg["lumo"]["mac_address"] = "02-00-00-00-00-11"
    session = r.begin()
    assert not session.enabled and not session.fault
    r.manager.process_lumo_inference_payload(payload(session, [item(), item(500)]))
    r.clock.now = 101.0
    r.manager.on_small_material_cross_matched()
    r.manager._process_spectral_due()
    r.plc.write_bit_packet.assert_not_called()
    assert r.manager.app.on_obj_detected.call_count == 2


@pytest.mark.parametrize("change", [
    {"calibrated_transport_time_s": 0}, {"max_result_age_s": -1},
    {"valve_lead_time_s": float("nan")}, {"max_result_age_s": 1.01},
    {"guide_min_x": 452}, {"plc_timing_enabled": "true"}, {"small_match_window_s": 2},
])
def test_invalid_settings_never_arm(change):
    config = configuration()
    config["inference"]["plc_profiles"][profile_key(config)].update(change)
    s = SpectralSession(config)
    s.bind(640, config["lumo"], None)
    assert not s.enabled and s.fault


def test_reference_device_and_width_are_rechecked():
    cfg = configuration()
    for width, status in [(640, {}), (640, dict(serial_number="wrong")), (1024, cfg["lumo"])]:
        s = SpectralSession(cfg)
        s.bind(width, status, None)
        assert s.fault and not s.enabled


def test_large_subtracts_age_and_valve_lead_exactly_once(rig):
    r = rig
    s = r.session
    r.manager.process_lumo_inference_payload(payload(s, [item()]))
    info, material = r.manager.app.on_obj_detected.call_args.args
    assert material == "PP" and info["start_frame"] == 46 and info["end_frame"] == 51
    r.clock.now = 100.949
    r.manager._process_spectral_due()
    r.plc.write_bit_packet.assert_not_called()
    r.clock.now = 100.95
    r.manager._process_spectral_due()
    r.manager._process_spectral_due()
    assert r.plc.write_bit_packet.call_args_list == [
        call(address=0x88, onoff=1), call(address=0x80, onoff=1),
    ]
    assert r.plc.schedule_bit_off.call_args_list == [
        call(address=0x88, delay=.01), call(address=0x80, delay=.01),
    ]


def test_small_lane_requires_rgb_and_matches_nearest_instead_of_fifo(rig):
    r = rig
    r.manager.process_lumo_inference_payload(payload(r.session, [
        item(500, captured=99.85), item(545, y=22, material="PS", captured=100.15),
    ]))
    r.manager.on_small_material_cross_matched()  # Both outside the crossing window.
    r.clock.now = 101.14
    r.manager._process_spectral_due()
    r.plc.write_bit_packet.assert_not_called()
    r.manager.on_small_material_cross_matched()
    r.manager._process_spectral_due()
    assert r.plc.write_bit_packet.call_args_list == [
        call(address=0x8E, onoff=1), call(address=0x81, onoff=1),
    ]
    r.clock.now = 101.6
    r.manager.on_small_material_cross_matched()
    r.manager._process_spectral_due()
    assert r.plc.write_bit_packet.call_count == 2


def test_stale_bad_unmapped_and_guide_do_not_send(rig):
    r = rig
    objects = [item(captured=99.48), item(captured=99.0), item(405), item(16, w=11),
               item(3, material="UNKNOWN"), item(-1), item(639), item(h=0),
               item(captured=float("nan")), {}, None, item(start=3)]
    r.manager.process_lumo_inference_payload(payload(r.session, objects))
    r.clock.now = 100.95
    r.manager._process_spectral_due()
    r.plc.write_bit_packet.assert_not_called()


@pytest.mark.parametrize("fault", [
    "stop", "switch", "no_monitor", "disconnect", "gap", "clock", "overrun",
    "late", "occupied", "stream_error", "finished", "ring_drop", "wrong_mode", "expired_health",
])
def test_invalidation_before_deadline_cancels_pending_edge(rig, fault):
    r = rig
    s = r.session
    p = payload(s, [item()])
    r.manager.process_lumo_inference_payload(p)
    r.clock.now = 100.95
    if fault == "stop":
        r.manager.stop_hypercam()
    elif fault == "switch":
        r.begin()
        r.manager.process_lumo_inference_payload(p)
    elif fault == "no_monitor":
        r.manager.app.monitoring_enabled = False
    elif fault == "disconnect":
        r.plc.connected = False
    elif fault == "overrun":
        s.stats.dropped_frames = 1
    elif fault == "finished":
        s.stats.finished = True
    elif fault == "ring_drop":
        s.stats.ring_buffer_dropped_frames = 1
    elif fault == "stream_error":
        s.stats.error = "connection lost"
    elif fault in ("gap", "clock"):
        s.observe(90, 100.7, 100.9)
        s.observe(92 if fault == "gap" else 91, 100.8 if fault == "gap" else 100.5, 100.9)
    elif fault == "late":
        r.clock.now = 101.1
    elif fault == "wrong_mode":
        r.cfg["connection_mode"] = "breeze"
    elif fault == "expired_health":
        r.manager._last_plc_health_s = 90.0
    elif fault == "occupied":
        r.plc.pending_tasks[0x80] = 101.1
    r.manager._process_spectral_due()
    r.plc.write_bit_packet.assert_not_called()


def test_failed_material_does_not_trigger_lane_and_disarms(rig):
    r = rig
    r.manager.process_lumo_inference_payload(payload(r.session, [item()]))
    r.plc.write_bit_packet.return_value = False
    r.clock.now = 100.95
    r.manager._process_spectral_due()
    r.plc.write_bit_packet.assert_called_once_with(address=0x88, onoff=1)
    r.plc.schedule_bit_off.assert_called_once_with(address=0x88, delay=.01)
    assert not r.session.enabled


def test_duplicate_window_and_overlap_but_not_next_distinct_object(rig):
    r = rig
    s = r.session
    for start, y in [(41, 5), (41, 5), (44, 2), (73, 5)]:
        r.manager.process_lumo_inference_payload(
            payload(s, [item(start=start, y=y, captured=100 if start < 73 else 100.2)], start=start))
    assert r.manager.app.on_obj_detected.call_count == 2
    assert s.due(100.95)[1].start == 46
    assert s.due(101.16)[1].start == 78
    assert s.due(102) is None


def test_breeze_fifo_is_unchanged(rig):
    r = rig
    r.manager.end_spectral_session()
    r.cfg["connection_mode"] = "breeze"
    obj = comm.ObjectInfo(obj_id=84, classification="PP", size="small")
    r.manager._send_signal = Mock()
    r.manager._queue_small_event(obj, 100, 3)
    r.manager.on_small_material_cross_matched()
    r.manager._send_signal.assert_called_once_with(obj)


def test_dialog_saves_only_selected_camera_and_preserves_unsaved_inputs(tab, qt, monkeypatch):
    draft = tab._connection_draft()
    key = profile_key(draft)
    old = deepcopy(tab._hyper_config())
    tab.lumo_line_rate.setText("75")
    dlg = ui.PlcDialog(tab, draft, lambda values: tab._store_plc(key, values))
    assert dlg.fields["split"].value() == 648
    dlg.pixel.setValue(680)
    assert "분사 없음" in dlg.result_label.text()
    dlg.pixel.setValue(810)
    assert "P08C" in dlg.result_label.text()
    dlg.pixel.setValue(140)
    dlg.fields["lead"].setValue(50)
    assert "550 ms" in dlg.result_label.text()
    dlg.fields["split"].setValue(611)
    dlg.enable.setChecked(True)
    monkeypatch.setattr(ui.W.QMessageBox, "question", lambda *a: ui.W.QMessageBox.No)
    dlg.save.click()
    assert tab._hyper_config() == old
    dlg.enable.setChecked(False)
    dlg.save.click()
    new = tab._hyper_config()
    assert new["camera"] == old["camera"]
    assert new["inference"]["plc_profiles"][key]["split_x"] == 611
    assert not calibration_for(new).plc_timing_enabled
    dlg.deleteLater()


def test_failed_save_rolls_back(tab):
    old = deepcopy(tab._hyper_config())
    tab.app._save_config.return_value = False
    with pytest.raises(ValueError):
        tab._store_plc(profile_key(old), Calibration())
    assert tab._hyper_config() == old


@pytest.mark.parametrize("rate", [50, 100])
def test_live_inference_keeps_native_numbers_and_center_clock(rate, monitoring, tmp_path):
    cfg = configuration()
    cfg["inference"].update(model_path=str(write_model(tmp_path, bands=224)),
                            window_size=8, stride=4, min_area=1, threshold=0, object_confidence_threshold=0)
    worker = monitoring.LumoStreamWorker({"camera_connection_config": {"hyperspectral": cfg}},
                                         enable_inference=True)
    runtime = worker._build_inference_runtime(cfg["camera"]["rgb_bands"])
    results = []
    worker.inference_ready.connect(results.append)
    plane = np.full((224, 640), 1234, np.uint16)
    for i in range(12):
        worker._process_live_inference_frame(runtime, plane, 900.0 + i/rate, i+1, frame_number=301+i)
    assert [p["frame_start"] for p in results] == [301, 305]
    assert [p["frame_end"] for p in results] == [308, 312]
    for p in results:
        assert p["objects"]
        for obj in p["objects"]:
            y, h = obj["bbox"][1], obj["bbox"][3]
            assert obj["start_frame"] == p["frame_start"] + y
            assert obj["end_frame"] == obj["start_frame"] + h - 1
            assert obj["center_timestamp_monotonic_s"] == pytest.approx(900 + (obj["center_frame"]-301)/rate)


def test_off_failure_retains_pending_disarms_and_retries(rig, monkeypatch):
    from src.function import XGT_run as xgt
    plc = xgt.XGTTester()
    monkeypatch.setattr(xgt, "time", SimpleNamespace(perf_counter=lambda: rig.clock.now))
    plc.connected = True
    plc.write_bit_packet = Mock(side_effect=[OSError("offline"), True])
    rig.manager.xgt_tester = plc
    plc.schedule_bit_off(0x88, delay=0)
    rig.manager._process_plc_bit_off()
    assert not rig.session.enabled
    assert 0x88 in plc.pending_tasks
    rig.clock.now += .5
    rig.manager._process_plc_bit_off()
    assert not plc.pending_tasks
    assert plc.write_bit_packet.call_args_list == [call(0x88, 0), call(0x88, 0)]


def test_shutdown_clears_pending_off_without_replaying_on(rig):
    from src.function import XGT_run as xgt
    plc = xgt.XGTTester()
    plc.write_bit_packet = Mock(return_value=True)
    rig.manager.xgt_tester = plc
    plc.schedule_bit_off(0x80, delay=1)
    rig.manager.threads.main_stop_event.set()
    rig.manager.run()
    assert not plc.pending_tasks
    plc.write_bit_packet.assert_called_once_with(0x80, 0)


def test_stop_after_material_write_skips_second_bit(rig):
    def stop(**kwargs):
        rig.session.stop()
        return True
    rig.manager.process_lumo_inference_payload(payload(rig.session, [item()]))
    rig.plc.write_bit_packet.side_effect = stop
    rig.clock.now = 100.95
    rig.manager._process_spectral_due()
    rig.plc.write_bit_packet.assert_called_once_with(address=0x88, onoff=1)
    rig.plc.schedule_bit_off.assert_called_once_with(address=0x88, delay=.01)


def test_actual_mirror_mismatch_disarms():
    c = configuration(mirrored=False)
    session = SpectralSession(c)
    session.bind(640, dict(c["lumo"], mirror_line=True), SimpleNamespace())
    assert not session.enabled and session.fault


def test_repeated_windows_of_one_long_object_only_trigger_once(rig):
    for start in (41, 57, 73, 89):
        obj = item(start=start, y=0, h=32, captured=100+(start-41)*.005)
        rig.manager.process_lumo_inference_payload(payload(rig.session, [obj], start=start))
    assert rig.session.due(102) is not None
    assert rig.session.due(102) is None


def test_model_window_to_plc_uses_center_time(rig, monitoring, tmp_path):
    """Run the actual model, objectizer and Qt signal against a fake PLC."""
    cfg = rig.cfg
    cfg["inference"].update(model_path=str(write_model(tmp_path, bands=224)),
                            window_size=8, stride=4, min_area=1, threshold=0, object_confidence_threshold=0)
    worker = monitoring.LumoStreamWorker(rig.manager.app.config, enable_inference=True)
    runtime = worker._build_inference_runtime(cfg["camera"]["rgb_bands"])
    session = worker.plc_session
    session.bind(640, cfg["lumo"], SimpleNamespace(finished=False))
    rig.manager.begin_spectral_session(session)
    worker.inference_ready.connect(rig.manager.process_lumo_inference_payload)
    frame = np.full((224, 640), 0.30, np.float32)
    frame[224//3:448//3, :] = 0.75
    for i in range(12):
        session.observe(600+i, 100+i/50, rig.clock.now)
        worker._process_live_inference_frame(runtime, frame, 100+i/50, i+1, frame_number=600+i)
    rig.manager.app.on_obj_detected.assert_called_once()
    obj, material = rig.manager.app.on_obj_detected.call_args.args
    assert material == "PP" and obj["start_frame"] == 600 and obj["end_frame"] == 607
    # Center is line 604 at 100.080 s. 1 s transport minus 50 ms lead.
    rig.clock.now = 101.029
    rig.manager._process_spectral_due()
    rig.plc.write_bit_packet.assert_not_called()
    rig.clock.now = 101.031
    rig.manager._process_spectral_due()
    assert rig.plc.write_bit_packet.call_args_list == [
        call(address=0x88, onoff=1), call(address=0x80, onoff=1),
    ]
