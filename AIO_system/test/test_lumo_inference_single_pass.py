import json
import pickle
import sys
import tempfile
import types
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np


PROJECT_ROOT = Path(__file__).resolve().parents[1]
FULL_KIT_ROOT = PROJECT_ROOT / "src/module/spectral_runtime_full_kit"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(FULL_KIT_ROOT) not in sys.path:
    sys.path.insert(0, str(FULL_KIT_ROOT))

from runtime.calibration import (
    RuntimeCalibrationContext,
    apply_runtime_calibration,
    prepare_runtime_calibration,
)
from runtime_module import InferenceRuntimeParams
from src.ui.page.monitoring_page import (
    CameraView,
    HyperSpectralData,
    LiveInferenceRuntime,
    LumoStreamWorker,
    MonitoringPage,
)
from test_classical_model_loading import build_payload


class _ProbabilityOnlyModel:
    class_names = ["material", "background"]

    def __init__(self):
        self.probability_calls = 0

    def predict(self, _X):
        raise AssertionError("live inference must not run a duplicate predict pass")

    def predict_proba(self, X):
        self.probability_calls += 1
        probabilities = np.empty((len(X), 2), dtype=np.float32)
        probabilities[:, 0] = 0.9
        probabilities[:, 1] = 0.1
        return probabilities


class LumoInferenceSinglePassTests(unittest.TestCase):
    def test_lumo_result_displays_enriched_objects_independently_of_plc(self):
        displayed = []
        page = SimpleNamespace(
            on_object_detected=lambda info, classification: displayed.append(
                (info, classification)
            )
        )
        payload = {
            "objects": [
                {
                    "class": "PP",
                    "bbox": [10, 5, 20, 7],
                    "x0": 10,
                    "x1_exclusive": 30,
                    "start_frame": 105,
                    "end_frame": 111,
                }
            ]
        }

        MonitoringPage._display_lumo_inference_payload(page, payload)

        self.assertEqual(len(displayed), 1)
        self.assertEqual(displayed[0][1], "PP")
        self.assertEqual(
            displayed[0][0],
            {"x0": 10, "x1": 30, "y0": 5, "y1": 12, "start_frame": 105, "end_frame": 111},
        )

    def test_lumo_result_reaches_display_and_plc_once(self):
        displayed = []
        plc_payloads = []

        class Page:
            _lumo_shutting_down = False

            def __init__(self):
                self.hyper_camera = SimpleNamespace(
                    is_running=True,
                    process_hyperspectral_inference=lambda _payload: None,
                )
                self.app = SimpleNamespace(
                    managers=SimpleNamespace(
                        comm_manager=SimpleNamespace(
                            process_lumo_inference_payload=plc_payloads.append
                        )
                    )
                )

            def _log_lumo_plc_ui_skip(self, *_args, **_kwargs):
                return None

            def on_object_detected(self, info, classification):
                displayed.append((info, classification))

            def _display_lumo_inference_payload(self, payload):
                return MonitoringPage._display_lumo_inference_payload(self, payload)

        payload = {
            "frame_start": 100,
            "objects": [
                {
                    "class": "PS",
                    "bbox": [20, 2, 16, 5],
                    "start_frame": 102,
                    "end_frame": 106,
                }
            ],
        }

        MonitoringPage.on_lumo_inference_frame(Page(), payload)

        self.assertEqual(len(displayed), 1)
        self.assertEqual(len(plc_payloads), 1)
        self.assertTrue(plc_payloads[0]["_ui_consumed"])

    def test_async_result_handler_relays_payload_to_monitoring_page(self):
        worker = LumoStreamWorker({}, enable_inference=True)
        relayed = []
        worker.inference_ready.connect(relayed.append)
        payload = {"window_index": 3, "total_objects": 1, "objects": []}

        worker._on_async_inference_result(payload)

        self.assertEqual(relayed, [payload])

    def test_prepared_reflectance_matches_shared_calibration(self):
        raw = np.arange(3 * 2 * 4, dtype=np.uint16).reshape(3, 2, 4) + 10
        dark = np.full((2, 4), 5, dtype=np.float32)
        white = np.full((2, 4), 30, dtype=np.float32)
        context = RuntimeCalibrationContext(
            input_kind="reflectance",
            dark_reference=dark,
            white_reference=white,
        )

        expected = apply_runtime_calibration(raw, context).cube
        actual = prepare_runtime_calibration(context).apply(raw)

        np.testing.assert_allclose(actual, expected, rtol=1e-6, atol=1e-6)
        self.assertEqual(actual.dtype, np.float32)
        self.assertTrue(actual.flags.c_contiguous)

    def test_inference_display_renders_detection_overlays(self):
        class FakeRect:
            def __init__(self, x, y, width, height):
                self.geometry = (x, y, width, height)
                self.pen = None

            def setPen(self, pen):
                self.pen = pen

        class FakeScene:
            def __init__(self):
                self.added = []

            def addItem(self, item):
                self.added.append(item)

            def removeItem(self, _item):
                return None

        scene = FakeScene()
        view = SimpleNamespace(
            hyperspectral_display_mode="inference",
            hyper_widget=SimpleNamespace(scene=scene),
            img_data=HyperSpectralData(
                max_lines=480,
                line_buffer=deque(maxlen=480),
                current_line=131,
                overlay_items=[],
                overlay_info=deque(
                    [
                        {
                            "start_frame": 100,
                            "end_frame": 131,
                            "x0": 10,
                            "x1": 30,
                            "classification": "PP",
                        }
                    ]
                ),
                inference_buffer=deque(maxlen=480),
            ),
        )

        with patch(
            "src.ui.page.monitoring_page.QGraphicsRectItem",
            FakeRect,
        ):
            CameraView.update_hyperspectral_overlay(view)

        self.assertEqual(len(scene.added), 1)
        self.assertEqual(scene.added[0].geometry, (10, 449, 20, 32))
        self.assertEqual(view.img_data.overlay_items, scene.added)

    def test_inference_result_does_not_replace_the_smooth_preview_image(self):
        class InferenceView:
            def __init__(self):
                self.hyperspectral_display_mode = "inference"
                self.img_data = HyperSpectralData(
                    max_lines=4,
                    line_buffer=deque(maxlen=4),
                    overlay_items=[],
                    overlay_info=deque(),
                    inference_buffer=deque(maxlen=4),
                )
                self.inference_image_updates = 0

            def update_hyperspectral_inference_image(self):
                self.inference_image_updates += 1

        view = InferenceView()
        CameraView.process_hyperspectral_inference(
            view,
            {
                "width": 2,
                "height": 2,
                "data_body": bytes(range(12)),
                "objects": [],
            },
        )

        self.assertEqual(len(view.img_data.inference_buffer), 0)
        self.assertEqual(view.inference_image_updates, 0)

    def test_inference_display_accepts_live_preview_batches(self):
        class PreviewView:
            def __init__(self):
                self.hyperspectral_display_mode = "inference"
                self.img_data = HyperSpectralData(
                    max_lines=4,
                    line_buffer=deque(maxlen=4),
                    overlay_items=[],
                    overlay_info=deque(),
                    inference_buffer=deque(maxlen=4),
                )
                self.image_updates = 0
                self.overlay_updates = 0

            def _append_hyperspectral_line(self, info):
                return CameraView._append_hyperspectral_line(self, info)

            def update_hyperspectral_image(self):
                self.image_updates += 1

            def update_hyperspectral_overlay(self):
                self.overlay_updates += 1

            def _record_hyperspectral_display_update(self):
                return None

            def _refresh_hyperspectral_fps_label(self):
                return None

        view = PreviewView()

        CameraView.process_hyperspectral_line_batch(
            view,
            {
                "source_fps": 100.0,
                "lines": [
                    {
                        "frame_number": 7,
                        "width": 4,
                        "data_body": bytes(range(12)),
                    }
                ],
            },
        )

        self.assertEqual(len(view.img_data.line_buffer), 1)
        self.assertEqual(view.img_data.current_line, 7)
        self.assertEqual(view.image_updates, 1)
        self.assertEqual(view.overlay_updates, 1)

    def test_inference_stream_still_emits_smooth_preview_batches(self):
        class FakeCamera:
            def __init__(self):
                self.config = SimpleNamespace(
                    ip_address=None,
                    interface_name=None,
                    mac_address=None,
                    device_index=0,
                    skip_scan=False,
                )
                self.source = SimpleNamespace(
                    settings=SimpleNamespace(rgb_bands=(0, 1, 2))
                )

            @classmethod
            def from_config_payload(cls, _payload):
                return cls()

            def connect(self):
                return {}

            def disconnect(self):
                return None

        class FakeStreamWorker:
            def __init__(self, _source, queue_maxsize):
                self.frames = [
                    SimpleNamespace(
                        data=np.zeros((3, 4), dtype=np.uint16),
                        index=index,
                        timestamp_monotonic_s=float(index),
                    )
                    for index in (1, 2)
                ]
                self.stats = SimpleNamespace(
                    finished=False,
                    error=None,
                    dropped_frames=0,
                    to_dict=lambda: {
                        "produced_frames": 2,
                        "dropped_frames": 0,
                        "finished": True,
                        "error": None,
                    },
                )

            def start(self, max_frames=None):
                return None

            def pop_frame(self, timeout_s):
                if self.frames:
                    return self.frames.pop(0)
                self.stats.finished = True
                return None

            def wait(self, timeout_s):
                return True

            def stop(self, timeout_s):
                self.stats.finished = True

        kit_module = types.ModuleType("specim_lumo_camera_kit")
        kit_module.SpecimLumoCameraModule = FakeCamera
        stream_module = types.ModuleType("specim_lumo_camera_kit.stream_worker")
        stream_module.StreamWorker = FakeStreamWorker
        worker = LumoStreamWorker({}, frames=2, enable_inference=True)
        batches = []
        errors = []
        worker.line_batch_ready.connect(batches.append)
        worker.error_ready.connect(errors.append)

        with patch.dict(
            sys.modules,
            {
                "specim_lumo_camera_kit": kit_module,
                "specim_lumo_camera_kit.stream_worker": stream_module,
            },
        ), patch(
            "src.ui.page.monitoring_page.lumo_camera_payload",
            return_value={"lumo": {"ip_address": "169.254.1.2"}},
        ), patch(
            "src.ui.page.monitoring_page.ensure_lumo_module_path"
        ), patch(
            "src.ui.page.monitoring_page.find_lumo_network",
            return_value=(None, []),
        ), patch(
            "src.ui.page.monitoring_page.list_lumo_devices",
            return_value=[],
        ), patch(
            "src.ui.page.monitoring_page.find_lumo_device_index",
            return_value=None,
        ), patch(
            "src.ui.page.monitoring_page.lumo_line_to_rgb_bytes",
            return_value=bytes(4 * 3),
        ), patch.object(
            worker,
            "_build_inference_runtime",
            return_value=None,
        ):
            worker.run()

        self.assertEqual(errors, [])
        self.assertEqual(len(batches), 1)
        self.assertEqual(
            [line["frame_number"] for line in batches[0]["lines"]],
            [1, 2],
        )

    def test_live_bundle_rejects_manifest_model_input_kind_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp)
            model_path = bundle / "model.pkl"
            with model_path.open("wb") as handle:
                pickle.dump(build_payload(input_kind="reflectance"), handle)

            empty_hash = "0" * 64
            file_ref = {"path": "unused", "sha256": empty_hash, "bytes": 0}
            manifest = {
                "schema_version": "spectral-runtime.model-bundle.v1",
                "created_at_utc": "2026-08-19T00:00:00+00:00",
                "bundle_id": "mismatched-input-kind",
                "model": {"path": "model.pkl", "sha256": empty_hash, "bytes": 0},
                "calibration": {
                    side: {
                        "kind": side,
                        "path": side,
                        "sha256": empty_hash,
                        "manifest": dict(file_ref),
                        "mean": dict(file_ref),
                        "std": dict(file_ref),
                    }
                    for side in ("dark", "white")
                },
                "runtime_params": {},
                "training_metadata": {"model_input_kind": "raw"},
                "source": {},
            }
            (bundle / "model_bundle.json").write_text(
                json.dumps(manifest),
                encoding="utf-8",
            )
            config = {
                "camera_connection_config": {
                    "hyperspectral": {
                        "inference": {
                            "enabled": True,
                            "model_source": "bundle",
                            "model_bundle_path": str(bundle),
                        }
                    }
                }
            }

            with self.assertRaisesRegex(
                ValueError,
                "bundle model input kind mismatch.*manifest=raw.*model=reflectance",
            ):
                LumoStreamWorker(config, enable_inference=True)._build_inference_runtime(
                    (0, 1, 2)
                )

    def test_live_runtime_uses_input_kind_declared_by_direct_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model_path = root / "reflectance-model.pkl"
            with model_path.open("wb") as handle:
                pickle.dump(build_payload(input_kind="reflectance"), handle)

            dark_path = root / "dark.npy"
            white_path = root / "white.npy"
            np.save(dark_path, np.zeros((2, 3), dtype=np.float32))
            np.save(white_path, np.ones((2, 3), dtype=np.float32))
            config = {
                "camera_connection_config": {
                    "hyperspectral": {
                        "inference": {
                            "enabled": True,
                            "model_source": "model_file",
                            "model_path": str(model_path),
                            "model_input_kind": "raw",
                            "reference_paths": {
                                "dark_mean": str(dark_path),
                                "white_mean": str(white_path),
                            },
                        }
                    }
                }
            }

            runtime = LumoStreamWorker(config, enable_inference=True)._build_inference_runtime(
                (0, 1, 2)
            )

            self.assertEqual(runtime.model.training_input_kind, "reflectance")
            self.assertEqual(runtime.calibration_context.input_kind, "reflectance")
            np.testing.assert_array_equal(
                runtime.calibration_context.dark_reference,
                np.zeros((2, 3), dtype=np.float32),
            )
            np.testing.assert_array_equal(
                runtime.calibration_context.white_reference,
                np.ones((2, 3), dtype=np.float32),
            )

    def test_live_payload_uses_one_probability_pass(self):
        model = _ProbabilityOnlyModel()
        params = InferenceRuntimeParams(
            threshold=0.5,
            min_area=1,
            object_confidence_threshold=0.0,
            calibration_context=RuntimeCalibrationContext(input_kind="raw"),
        )
        runtime = LiveInferenceRuntime(
            model=model,
            params=params,
            calibration_context=params.calibration_context,
            rgb_bands=(32, 96, 160),
            line_buffer=[],
            timestamp_buffer=[],
        )
        worker = LumoStreamWorker({}, enable_inference=True)
        lines = [np.zeros((224, 4), dtype=np.uint16) for _ in range(2)]

        payload = worker._build_live_inference_payload(
            runtime=runtime,
            line_chunk=lines,
            timestamp_chunk=[1.0, 1.01],
            frame_start=0,
        )

        self.assertEqual(model.probability_calls, 1)
        self.assertEqual(payload["width"], 4)
        self.assertEqual(payload["height"], 2)
        self.assertEqual(payload["pixel_summary"]["class_names"], model.class_names)


if __name__ == "__main__":
    unittest.main()
