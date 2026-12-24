"""Coordinate conversion and capture-time scheduling for AIO direct inference only.

All deadlines use the host monotonic clock. No I/O is performed in this module.
The existing XGT protocol selects a material and a lane, not a pixel address.
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, replace
import heapq
import math
from threading import Lock
import uuid

from src.module.specim_gige.local_network import normalize_mac_address
from src.utils.config_util import (
    CONVEYOR_SPEED, SCAN_LINE_TO_AIRSOL, GUIDELINE_X, GUIDELINE_MIN_X, GUIDELINE_MAX_X,
    PLASTIC_SIZE_MAPPING, PLASTIC_VALUE_MAPPING_LARGE, PLASTIC_VALUE_MAPPING_SMALL,
)


def profile_key(config):
    device = config.get("lumo") or {}
    identity = normalize_mac_address(device.get("mac_address")) or str(device.get("serial_number") or "").strip().casefold()
    if not identity:
        raise ValueError("PLC 보정값을 저장하려면 장비의 MAC 주소 또는 시리얼 번호가 필요합니다.")
    return f"{config['camera_model']}/{config['camera_backend']}/{identity}"


@dataclass(frozen=True)
class Calibration:
    # Reference axis is the unmirrored sensor. Scale once to the negotiated width.
    coordinate_width: int = 640
    split_x: int = GUIDELINE_X
    guide_min_x: int = GUIDELINE_MIN_X
    guide_max_x: int = GUIDELINE_MAX_X
    min_width_px: int = 15
    calibrated_transport_time_s: float = SCAN_LINE_TO_AIRSOL / CONVEYOR_SPEED
    valve_lead_time_s: float = 0.0
    max_result_age_s: float = 0.9
    small_cross_time_s: float = SCAN_LINE_TO_AIRSOL / CONVEYOR_SPEED
    small_match_window_s: float = 0.35
    plc_timing_enabled: bool = False

    def __post_init__(self):
        axis = (self.coordinate_width, self.split_x, self.guide_min_x, self.guide_max_x, self.min_width_px)
        if not all(type(x) is int for x in axis) or not (
            1 <= self.split_x < self.coordinate_width
            and 0 <= self.guide_min_x <= self.guide_max_x < self.coordinate_width
            and 1 <= self.min_width_px <= self.coordinate_width
        ):
            raise ValueError("분류 경계, 제외 구간과 최소 폭을 센서 너비 안에 지정하세요.")
        times = (self.calibrated_transport_time_s, self.valve_lead_time_s, self.max_result_age_s,
                 self.small_cross_time_s, self.small_match_window_s)
        if not all(type(t) in (float, int) and math.isfinite(t) for t in times):
            raise ValueError("시간은 유한한 숫자로 입력하세요.")
        if not 0 <= self.valve_lead_time_s < self.calibrated_transport_time_s:
            raise ValueError("밸브 선행 시간은 대형 이동 시간보다 짧아야 합니다.")
        if not 0 < self.max_result_age_s < self.calibrated_transport_time_s:
            raise ValueError("결과 유효 시간은 0보다 크고 대형 이동 시간보다 짧아야 합니다.")
        if not 0 < self.small_match_window_s < self.small_cross_time_s:
            raise ValueError("통과 허용 오차는 0보다 크고 소형 통과 시간보다 짧아야 합니다.")
        if type(self.plc_timing_enabled) is not bool:
            raise ValueError("PLC 출력 상태를 확인하세요.")

    def scaled(self, width):
        if width == self.coordinate_width:
            return self
        scale = width / self.coordinate_width
        return replace(self, coordinate_width=width,
                       split_x=round(self.split_x * scale),
                       guide_min_x=round(self.guide_min_x * scale),
                       guide_max_x=min(width - 1, round(self.guide_max_x * scale)),
                       min_width_px=max(1, round(self.min_width_px * scale)))

    def lane(self, sensor_x):
        if not 0 <= sensor_x < self.coordinate_width or self.guide_min_x <= sensor_x <= self.guide_max_x:
            return None
        return "large" if sensor_x < self.split_x else "small"

    def arrival(self, lane, captured):
        if lane == "small":
            return captured + self.small_cross_time_s
        return captured + self.calibrated_transport_time_s - self.valve_lead_time_s

    def to_dict(self):
        return asdict(self)


def calibration_for(config):
    profiles = config.get("inference", {}).get("plc_profiles") or {}
    if not profiles:
        return Calibration()
    saved = profiles.get(profile_key(config))
    if saved is None:
        return Calibration()
    if not isinstance(saved, dict) or set(saved) != set(Calibration.__dataclass_fields__):
        raise ValueError("저장된 PLC 보정값이 불완전합니다. 보정 창에서 다시 저장하세요.")
    return Calibration(**saved)


@dataclass(frozen=True)
class Pulse:
    material: str
    lane: str
    material_address: int
    size_address: int
    sensor_x: int
    start: int
    end: int
    captured: float
    target: float


def describe(obj, width, height, mirrored, calibration):
    """Map a window-local bbox to its unmirrored sensor lane and source lines."""
    x, y, w, h = obj["bbox"]
    if (not all(type(v) is int for v in (x, y, w, h)) or w <= 0 or h <= 0
            or x < 0 or y < 0 or x + w > width or y + h > height):
        raise ValueError("bbox 범위 오류")
    if w < calibration.min_width_px:
        raise ValueError("최소 폭 미만")
    # Mirror the half-open interval first, including for even-width objects.
    sensor_x = (width - x - w if mirrored else x) + w // 2
    lane = calibration.lane(sensor_x)
    if lane is None:
        raise ValueError("가이드 제외 구간")
    material = str(obj["class"]).strip().upper()
    table = PLASTIC_VALUE_MAPPING_LARGE if lane == "large" else PLASTIC_VALUE_MAPPING_SMALL
    if material not in table:
        raise ValueError("PLC 미등록 재질")
    start, center, end = obj["start_frame"], obj["center_frame"], obj["end_frame"]
    if (not all(type(i) is int and i >= 0 for i in (start, center, end))
            or center != start + h // 2 or end != start + h - 1):
        raise ValueError("객체 라인 번호 불일치")
    captured = obj["center_timestamp_monotonic_s"]
    if type(captured) not in (float, int) or not math.isfinite(captured) or captured <= 0:
        raise ValueError("수신 시각 오류")
    return Pulse(material, lane, table[material], PLASTIC_SIZE_MAPPING[lane], sensor_x,
                 start, end, captured, calibration.arrival(lane, captured))


class SpectralSession:
    """One live inference run. Faults latch until a new run starts."""

    def __init__(self, config, *, preview_only=False):
        self.preview_only = preview_only
        self.id = uuid.uuid4().hex
        self.lock = Lock()
        self.fault = ""
        self.stats = None
        self.mirrored = bool(config.get("breeze_compat", {}).get("mirror_line"))
        self._ready = []
        self._crossings = []
        self._seen = deque(maxlen=512)
        self._sequence = 0
        self._last_frame = self._last_time = None
        self._last_window = None
        self._device = dict(config.get("lumo") or {})
        self._requested_width = (config.get("camera") or {}).get("spatial_width")
        self.width = None
        try:
            self.calibration = calibration_for(config)
            if preview_only:
                self.calibration = replace(self.calibration, plc_timing_enabled=False)
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            self.calibration = Calibration()
            self.fault = str(exc)

    @property
    def enabled(self):
        return not self.preview_only and not self.fault and self.width is not None and self.calibration.plc_timing_enabled

    @property
    def label(self):
        if self.preview_only:
            return "일체형 · 좌표 모의" if not self.fault else f"일체형 · 모의 중단 · {self.fault}"
        if self.fault:
            return f"PLC 중단 · {self.fault}"
        return "PLC 사용" if self.enabled else "PLC 모의"

    def stop(self, reason="정지"):
        with self.lock:
            self.fault = self.fault or reason
            self._ready.clear()
            self._crossings.clear()

    def bind(self, width, status, stats):
        self.stats = stats
        try:
            self.calibration = self.calibration.scaled(width)
        except ValueError as exc:
            self.stop(str(exc))
            return
        if self.calibration.plc_timing_enabled:
            if self._requested_width != width:
                self.stop("설정과 실제 너비 불일치")
            if "mirror_line" in status and status["mirror_line"] != self.mirrored:
                self.stop("설정과 실제 반전 방향 불일치")
            want_mac = normalize_mac_address(self._device.get("mac_address"))
            got_mac = normalize_mac_address(status.get("mac_address"))
            want_sn = str(self._device.get("serial_number") or "").casefold()
            got_sn = str(status.get("serial_number") or "").casefold()
            if ((want_mac and got_mac and want_mac != got_mac) or (want_sn and got_sn and want_sn != got_sn)
                    or not ((want_mac and want_mac == got_mac) or (want_sn and want_sn == got_sn))):
                self.stop("연결 장비 식별 정보 불일치")
        self.width = width

    def check_stream(self):
        stats = self.stats
        if stats is not None and not self.fault:
            if getattr(stats, "error", None):
                self.stop("수신 오류")
            elif getattr(stats, "finished", False):
                self.stop("카메라 수신 종료")
            elif any(getattr(stats, key, 0) for key in (
                "dropped_frames", "app_queue_dropped_frames", "device_gap_dropped_frames",
                "frame_index_resets", "native_dropped_frames", "ring_buffer_dropped_frames",
                "gvsp_incomplete_frames",
            )):
                self.stop("라인 누락")
        return not self.fault

    def observe(self, number, timestamp, now):
        if not self.check_stream():
            return
        if (number < 0 or not math.isfinite(timestamp) or not 0 < timestamp <= now
                or (self._last_time is not None and timestamp <= self._last_time)):
            self.stop("수신 시각 오류")
        elif self._last_frame is not None and number != self._last_frame + 1:
            self.stop("라인 번호 불연속")
        self._last_frame, self._last_time = number, timestamp

    def accept_window(self, payload):
        if payload.get("session_id") != self.id or not self.check_stream():
            return False
        start, end = payload.get("frame_start"), payload.get("frame_end")
        height = payload.get("height")
        if (not all(type(n) is int for n in (start, end, height))
                or start < 0 or height < 1 or end - start + 1 != height
                or self.width is None or payload.get("width") != self.width):
            self.stop("입력 크기 또는 라인 번호 불일치")
            return False
        if self._last_window is not None and start <= self._last_window:
            return False
        self._last_window = start
        return True

    def offer(self, pulse, now):
        age = now - pulse.captured
        if age < 0 or not math.isfinite(age):
            self.stop("수신 시각 오류")
        with self.lock:
            if self.fault:
                return self.fault
            if age > self.calibration.max_result_age_s or now >= pulse.target:
                return "기한 초과"
            # Keep the latest fragment too, so a long object spanning several
            # windows cannot become a fresh hit when the first fragment ends.
            duplicate = any(
                pulse.material == other.material and pulse.lane == other.lane
                and abs(other.sensor_x - pulse.sensor_x) < self.calibration.min_width_px
                and other.start <= pulse.end
                and (pulse.start <= other.end or pulse.start == other.end + 1 == self._last_window)
                for other in self._seen
            )
            self._seen.append(pulse)
            if duplicate:
                return "중복"
            if not self.enabled:
                return "모의"
            self._expire_crossings(now)
            if len(self._ready) + len(self._crossings) >= 512:
                self.fault = "예약 한도 초과"
                self._ready.clear()
                self._crossings.clear()
                return self.fault
            if pulse.lane == "small":
                self._crossings.append(pulse)
                return "RGB 통과 대기"
            self._push(pulse, pulse.target)
            return "예약"

    def _push(self, pulse, when):
        self._sequence += 1
        heapq.heappush(self._ready, (when, self._sequence, pulse))

    def _expire_crossings(self, now):
        limit = now - self.calibration.small_match_window_s
        self._crossings = [p for p in self._crossings if p.target >= limit]

    def cross(self, now):
        with self.lock:
            if not self.enabled:
                return None
            self._expire_crossings(now)
            match = min(self._crossings, key=lambda p: abs(p.target - now), default=None)
            if match is None or abs(match.target - now) > self.calibration.small_match_window_s:
                return None
            self._crossings.remove(match)
            self._push(match, now)
            return match

    def due(self, now):
        with self.lock:
            if self.enabled and self._ready and self._ready[0][0] <= now:
                when, _, pulse = heapq.heappop(self._ready)
                return when, pulse
            return None
