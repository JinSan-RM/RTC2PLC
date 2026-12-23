from __future__ import annotations

import queue
import threading
import time
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from typing import Mapping

from .base import FrameSource, LineFrame


@dataclass(slots=True)
class StreamStats:
    produced_frames: int = 0
    dropped_frames: int = 0
    finished: bool = False
    error: str | None = None
    source_frames: int = 0
    app_queue_dropped_frames: int = 0
    device_gap_dropped_frames: int = 0
    native_dropped_frames: int = 0
    ring_buffer_dropped_frames: int = 0
    ring_buffer_lag_frames: int = 0
    ring_buffer_lag_max_frames: int = 0
    filter_rejected_frames: int = 0
    filter_shape_mismatch_frames: int = 0
    filter_dark_frames: int = 0
    filter_max_consecutive_rejected_frames: int = 0
    discarded_initial_frames: int = 0
    captured_frames: int = 0
    frame_index_resets: int = 0
    source_frame_index_start: int | None = None
    source_frame_index_end: int | None = None
    queue_frame_index_start: int | None = None
    queue_frame_index_end: int | None = None
    captured_frame_index_start: int | None = None
    captured_frame_index_end: int | None = None
    device_gap_ranges: list[dict[str, object]] = field(default_factory=list)
    app_queue_drop_ranges: list[dict[str, object]] = field(default_factory=list)
    filter_reject_ranges: list[dict[str, object]] = field(default_factory=list)
    acquisition_readback: dict[str, object] | None = None
    gvsp_incomplete_frames: int | None = None
    gvsp_missing_packets: int | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = asdict(self)
        for key in ("acquisition_readback", "gvsp_incomplete_frames", "gvsp_missing_packets"):
            if payload[key] is None:
                payload.pop(key)
        # ``dropped_frames`` historically meant only the app queue overflow
        # count. Keep that contract while publishing an unambiguous name.
        legacy_queue_drops = int(self.dropped_frames)
        app_queue_drops = int(self.app_queue_dropped_frames)
        if app_queue_drops == 0 and legacy_queue_drops != 0:
            app_queue_drops = legacy_queue_drops
        payload["dropped_frames"] = app_queue_drops
        payload["app_queue_dropped_frames"] = app_queue_drops
        enqueued_range = {
            "first": self.queue_frame_index_start,
            "last": self.queue_frame_index_end,
        }
        payload["frame_index_ranges"] = {
            "source": {
                "first": self.source_frame_index_start,
                "last": self.source_frame_index_end,
            },
            "enqueued": dict(enqueued_range),
            # Backward-compatible alias. This is an accepted/enqueued range,
            # never a queue-loss range; exact loss is app_queue_drop_ranges.
            "app_queue": dict(enqueued_range),
            "captured": {
                "first": self.captured_frame_index_start,
                "last": self.captured_frame_index_end,
            },
        }
        return payload

    def record_app_queue_drop(self, frame_index: int) -> None:
        self.dropped_frames += 1
        self.app_queue_dropped_frames += 1
        _append_coalesced_index_range(
            self.app_queue_drop_ranges,
            frame_index=int(frame_index),
            reason="application_queue_full",
        )

    def record_filter_reject(self, frame_index: int, *, reason: str) -> None:
        normalized_reason = str(reason).strip() or "filter_reject"
        _append_coalesced_index_range(
            self.filter_reject_ranges,
            frame_index=int(frame_index),
            reason=normalized_reason,
        )


class StreamWorker:
    def __init__(
        self,
        source: FrameSource,
        queue_maxsize: int = 64,
        *,
        close_source_on_stop: bool = True,
    ) -> None:
        self._source = source
        self._queue: queue.Queue[LineFrame] = queue.Queue(maxsize=queue_maxsize)
        self._stats = StreamStats()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._stream_stop_error: Exception | None = None
        frames_with_cancellation = getattr(source, "frames_with_cancellation", None)
        self._frames_with_cancellation = (
            frames_with_cancellation if callable(frames_with_cancellation) else None
        )
        self._close_source_on_stop = bool(close_source_on_stop)
        self._last_source_frame_index: int | None = None
        self._source_lineage_start: dict[str, object] = {}

    @property
    def stats(self) -> StreamStats:
        return self._stats

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, max_frames: int | None = None) -> None:
        if self._thread is not None:
            raise RuntimeError("StreamWorker.start() can only be called once.")

        self._thread = threading.Thread(
            target=self._run,
            kwargs={"max_frames": max_frames},
            name="stream-worker",
            daemon=True,
        )
        self._thread.start()

    def iter_frames(self, timeout_s: float = 0.5, max_idle_seconds: float | None = None):
        frame_deadline = time.monotonic() + max_idle_seconds if max_idle_seconds else None

        while True:
            try:
                item = self._queue.get(timeout=timeout_s)
            except queue.Empty:
                if self._stats.finished:
                    break
                if frame_deadline is not None and time.monotonic() > frame_deadline:
                    raise TimeoutError("No frames have arrived within the configured idle timeout.")
                continue

            if frame_deadline is not None:
                frame_deadline = time.monotonic() + max_idle_seconds
            yield item

    def pop_frame(self, timeout_s: float = 0.5) -> LineFrame | None:
        try:
            return self._queue.get(timeout=timeout_s)
        except queue.Empty:
            return None

    def wait(self, timeout_s: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)

    def stop(self, timeout_s: float | None = None, *, close_source: bool | None = None) -> None:
        self._stop_event.set()
        should_close_source = self._close_source_on_stop if close_source is None else bool(close_source)
        stop_error: Exception | None = None
        stop_request = None
        if self._frames_with_cancellation is None:
            stop_request = (
                self._source.request_stop if should_close_source
                else getattr(self._source, "request_stream_stop", None)
            )
        if callable(stop_request):
            try:
                stop_request()
            except Exception as exc:  # The worker must still be joined before close.
                stop_error = exc
        self.wait(timeout_s)
        if self.is_alive:
            detail = f"; stop request error: {stop_error}" if stop_error else ""
            raise TimeoutError(
                "Acquisition worker did not exit before the stop timeout; "
                f"source ownership was retained{detail}"
            )
        if self._stream_stop_error is not None:
            if stop_error is None:
                stop_error = self._stream_stop_error
            else:
                stop_error = ExceptionGroup(
                    "Source and stream stop failed", [stop_error, self._stream_stop_error]
                )
        if should_close_source:
            try:
                self._source.close()
            except Exception as close_error:
                if stop_error is not None:
                    raise RuntimeError(
                        f"Source stop failed ({stop_error}) and close failed ({close_error})"
                    ) from close_error
                raise
        if stop_error is not None:
            raise stop_error

    def _run(self, max_frames: int | None) -> None:
        try:
            if self._stop_event.is_set():
                return
            self._source_lineage_start = self._read_source_lineage(refresh=True)
            if self._stop_event.is_set():
                return
            mirror_already_applied = getattr(self._source, "mirror_already_applied", False)
            with ExitStack() as frame_cleanup:
                if self._frames_with_cancellation is None:
                    frames = self._source.frames(max_frames=max_frames)
                else:
                    frames = self._frames_with_cancellation(
                        max_frames=max_frames, stop_event=self._stop_event
                    )
                close_frames = getattr(frames, "close", None)
                if callable(close_frames):
                    frame_cleanup.callback(close_frames)
                for frame in frames:
                    if self._stop_event.is_set():
                        break

                    self._register_source_frame(frame.index)

                    if not mirror_already_applied and getattr(
                        self._source.settings, "mirror_line", False
                    ):
                        frame = LineFrame(
                            index=frame.index,
                            timestamp_monotonic_s=frame.timestamp_monotonic_s,
                            data=frame.data[:, ::-1].copy(),
                        )

                    try:
                        self._queue.put(frame, timeout=0.1)
                    except queue.Full:
                        self._stats.record_app_queue_drop(frame.index)
                        continue

                    self._stats.produced_frames += 1
                    if self._stats.queue_frame_index_start is None:
                        self._stats.queue_frame_index_start = int(frame.index)
                    self._stats.queue_frame_index_end = int(frame.index)
        except Exception as exc:
            self._stats.error = f"{exc.__class__.__name__}: {exc}"
            if self._stop_event.is_set():
                self._stream_stop_error = exc
        finally:
            self._apply_source_lineage(
                start=self._source_lineage_start,
                # Do not add a new native status call while unwinding an
                # explicit stop; the stop path must remain bounded.
                end=self._read_source_lineage(refresh=not self._stop_event.is_set()),
            )
            self._stats.finished = True

    def _register_source_frame(self, frame_index: int) -> None:
        index = int(frame_index)
        self._stats.source_frames += 1
        if self._stats.source_frame_index_start is None:
            self._stats.source_frame_index_start = index
        previous = self._last_source_frame_index
        if previous is not None:
            if index > previous + 1:
                missing_start = previous + 1
                missing_end = index - 1
                self._stats.device_gap_dropped_frames += missing_end - missing_start + 1
                _append_coalesced_range(
                    self._stats.device_gap_ranges,
                    start_index=missing_start,
                    end_index=missing_end,
                    reason="source_index_gap",
                )
            elif index <= previous:
                # A counter reset/wrap or duplicate is lineage information, but
                # it is not safe to guess a loss count from it.
                self._stats.frame_index_resets += 1
        self._last_source_frame_index = index
        self._stats.source_frame_index_end = index

    def _read_source_lineage(self, *, refresh: bool) -> dict[str, object]:
        getter = getattr(self._source, "get_stream_lineage", None)
        if not callable(getter):
            return {}
        try:
            payload = getter(refresh=refresh)
        except TypeError as exc:
            if "refresh" not in str(exc):
                return {}
            try:
                payload = getter()
            except Exception:  # Source telemetry must not fail acquisition.
                return {}
        except Exception:  # Source telemetry must not fail acquisition.
            return {}
        if not isinstance(payload, Mapping):
            return {}
        return dict(payload)

    def _apply_source_lineage(
        self,
        *,
        start: Mapping[str, object],
        end: Mapping[str, object],
    ) -> None:
        if "gvsp_incomplete_frames" in end:
            self._stats.gvsp_incomplete_frames = _counter_delta(
                start, end, "gvsp_incomplete_frames",
            )
        if "gvsp_missing_packets" in end:
            self._stats.gvsp_missing_packets = _counter_delta(start, end, "gvsp_missing_packets")
        native_delta = _counter_delta(start, end, "native_dropped_frames")
        ring_delta = _counter_delta(start, end, "ring_buffer_dropped_frames")
        device_gap_delta = _counter_delta(start, end, "device_gap_dropped_frames")
        self._stats.native_dropped_frames = max(
            self._stats.native_dropped_frames,
            native_delta,
        )
        self._stats.ring_buffer_dropped_frames = max(
            self._stats.ring_buffer_dropped_frames,
            ring_delta,
        )
        # The worker independently infers gaps from every observed LineFrame
        # index. A native cumulative delta is corroborating evidence, not an
        # additional count, so use max rather than summing the two.
        self._stats.device_gap_dropped_frames = max(
            self._stats.device_gap_dropped_frames,
            device_gap_delta,
        )
        self._stats.ring_buffer_lag_frames = max(
            0,
            _lineage_int(end.get("ring_buffer_lag_frames"), default=0),
        )
        self._stats.ring_buffer_lag_max_frames = max(
            self._stats.ring_buffer_lag_max_frames,
            _lineage_int(start.get("ring_buffer_lag_max_frames"), default=0),
            _lineage_int(end.get("ring_buffer_lag_max_frames"), default=0),
            self._stats.ring_buffer_lag_frames,
        )


def _counter_delta(
    start: Mapping[str, object],
    end: Mapping[str, object],
    key: str,
) -> int:
    end_value = _lineage_int(end.get(key), default=0)
    start_value = _lineage_int(start.get(key), default=0)
    if end_value >= start_value:
        return end_value - start_value
    # The SDK counter reset during the session. The current value is the only
    # defensible lower bound after reset.
    return max(0, end_value)


def _lineage_int(value: object, *, default: int) -> int:
    try:
        if value is None or isinstance(value, bool):
            return int(default)
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return int(default)


def _append_coalesced_index_range(
    ranges: list[dict[str, object]],
    *,
    frame_index: int,
    reason: str,
) -> None:
    index = int(frame_index)
    _append_coalesced_range(
        ranges,
        start_index=index,
        end_index=index,
        reason=reason,
    )


def _append_coalesced_range(
    ranges: list[dict[str, object]],
    *,
    start_index: int,
    end_index: int,
    reason: str,
) -> None:
    start = int(start_index)
    end = int(end_index)
    if ranges:
        previous = ranges[-1]
        previous_end = _lineage_int(previous.get("end_index"), default=start - 2)
        if previous.get("reason") == reason and start == previous_end + 1:
            previous["end_index"] = end
            previous["count"] = end - _lineage_int(
                previous.get("start_index"),
                default=start,
            ) + 1
            return
    ranges.append(
        {
            "start_index": start,
            "end_index": end,
            "count": end - start + 1,
            "reason": reason,
        }
    )
