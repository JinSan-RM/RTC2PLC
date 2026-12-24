import sys
import threading
import time
import unittest
from pathlib import Path

import numpy as np
from PySide6.QtCore import QCoreApplication

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.module.lumo_live_pipeline import LumoInferenceWindow
from src.ui.lumo_inference_worker import LumoInferenceWorker
from src.ui.page.monitoring_page import LumoWindowAssembler


def _window(index):
    start = index * 2 + 1
    return LumoInferenceWindow.from_lines(
        session_id="session-1",
        window_index=index,
        lines=[np.zeros((2, 3), dtype=np.uint16) for _ in range(2)],
        frame_numbers=[start, start + 1],
        timestamps_monotonic_s=[float(start), float(start + 1)],
        rgb_bands=(0, 1, 2),
    )


class _BlockingProcessor:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def process(self, window):
        self.entered.set()
        self.release.wait(2.0)
        return {"session_id": window.session_id, "window_index": window.window_index}


class LumoInferenceWorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def _events_until(self, predicate, timeout=2.0):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertTrue(predicate())

    def test_bounded_queue_rejects_overrun_without_blocking_submitter(self):
        processor = _BlockingProcessor()
        worker = LumoInferenceWorker(processor=processor, queue_max_windows=1)
        overruns = []
        results = []
        worker.overrun_ready.connect(overruns.append)
        worker.result_ready.connect(results.append)
        worker.start()
        try:
            self.assertTrue(worker.submit(_window(0)))
            self.assertTrue(processor.entered.wait(1.0))
            self.assertTrue(worker.submit(_window(1)))
            started = time.monotonic()
            self.assertFalse(worker.submit(_window(2)))
            self.assertLess(time.monotonic() - started, 0.05)
            self._events_until(lambda: len(overruns) == 1)
            self.assertEqual(overruns[0]["session_id"], "session-1")
            self.assertEqual(overruns[0]["capacity"], 1)
            processor.release.set()
            time.sleep(0.05)
            self.app.processEvents()
            self.assertEqual(results, [])
        finally:
            processor.release.set()
            worker.stop(drain=False)
            worker.wait(2000)

    def test_drain_delivers_the_last_window_before_shutdown(self):
        processor = _BlockingProcessor()
        worker = LumoInferenceWorker(processor=processor, queue_max_windows=2)
        results = []
        worker.result_ready.connect(results.append)
        worker.start()
        try:
            self.assertTrue(worker.submit(_window(0)))
            self.assertTrue(processor.entered.wait(2))
            self.assertTrue(worker.submit(_window(1)))
            worker.stop(drain=True)
            self.assertFalse(worker.submit(_window(2)))
            processor.release.set()
            self.assertTrue(worker.wait(2000))
            self._events_until(lambda: len(results) == 2)
            self.assertEqual([item["window_index"] for item in results], [0, 1])
        finally:
            processor.release.set()
            worker.stop()
            worker.wait(2000)

    def test_processes_accepted_windows_in_fifo_order(self):
        class Processor:
            def process(self, window):
                return {"session_id": window.session_id, "window_index": window.window_index}

        worker = LumoInferenceWorker(processor=Processor(), queue_max_windows=3)
        results = []
        worker.result_ready.connect(results.append)
        worker.start()
        try:
            for index in range(3):
                self.assertTrue(worker.submit(_window(index)))
            self._events_until(lambda: len(results) == 3)
            self.assertEqual([item["window_index"] for item in results], [0, 1, 2])
        finally:
            worker.stop(drain=False)
            worker.wait(2000)

    def test_window_assembly_submits_without_running_inference(self):
        submitted = []
        assembler = LumoWindowAssembler(
            session_id="session-1",
            window_size=32,
            stride=32,
            rgb_bands=(0, 1, 2),
            submit=submitted.append,
        )

        for index in range(96):
            assembler.append(
                np.zeros((2, 3), dtype=np.uint16),
                frame_number=index + 1,
                timestamp_monotonic_s=1.0 + index * 0.01,
            )

        self.assertEqual([window.window_index for window in submitted], [0, 1, 2])
        self.assertEqual(submitted[0].frame_numbers, tuple(range(1, 33)))
        self.assertEqual(submitted[2].frame_numbers, tuple(range(65, 97)))


if __name__ == "__main__":
    unittest.main()
