"""Specim camera acquisition using GigE Vision control and stream channels."""

from __future__ import annotations

import ipaddress
import math
import re
import socket
import sys
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field, replace
from typing import Iterator, Literal

from .base import CameraInfo, CameraProvider, CameraSettings, FrameSource, LineFrame
from .gige_control import (
    REG_CONTROL,
    REG_STREAM_IP,
    REG_STREAM_PACKET_SIZE,
    REG_STREAM_PORT,
    GenicamFeatures,
    GvcpClient,
    load_features,
)
from .gige_discovery import GigEDevice, discover_gige_devices, specim_fx_camera_model
from .gvsp import MONO12, MONO12_PACKED, GvspAssembler
from .profiles import CAMERA_MODELS, acquisition_defaults, normalize_camera_model
from .local_network import AUTO_VALUE_TOKENS, normalize_mac_address

_STREAM_FORMATS = {"fx10plus": (MONO12_PACKED,), "fx17e": (MONO12, MONO12_PACKED)}
_BIG_ENDIAN_PIXELS = 0x20000000  # GevSCPSBigEndian, SFNC 2.7 §27.4.66.
_CONTROL_PRIVILEGE = 2
_STREAM_PACKET_SIZE = 1500
_RECEIVE_BUFFER_BYTES = 64 * 1024 * 1024
_FALLBACK_RECEIVE_BUFFER_BYTES = 4 * 1024 * 1024
_FX10_MIN_PACKET_DELAY_US = 50
_FX10E_TICK_FREQUENCY_HZ = 100_000_000
_FX10_GEOMETRY = ("Width", "Height", "OffsetX", "OffsetY", "BinningHorizontal", "BinningVertical")
_HEARTBEAT_INTERVAL_S = 1.0
_RECEIVE_POLL_S = 0.05

_VERTICAL_BINNING = ("BinningVertical", "BinningVerticalSensor", "BinningSpectral")
_HORIZONTAL_BINNING = ("BinningHorizontal", "BinningHorizontalSensor", "BinningSpatial")
_EXPOSURE = ("ExposureTime", "ExposureTimeAbs")
_FRAME_RATE = ("AcquisitionFrameRate", "AcquisitionFrameRateAbs")
_LINE_RATE = ("AcquisitionLineRate", "AcquisitionLineRateAbs")
_GAIN = ("Gain", "GainRaw", "AnalogGain")
_SHUTTER_OPEN = "MotorShutter_PulseRev"
_SHUTTER_PULSE_MS = 200
_SHUTTER_SETTLE_S = 0.5


def _optional_text(value: str | None) -> str | None:
    value = (value or "").strip()
    return value if value and value.casefold() not in AUTO_VALUE_TOKENS else None


class GigECameraProvider(CameraProvider):
    """Open a selected Specim camera model on wired Ethernet."""

    def __init__(
        self,
        *,
        camera_model: str,
        ip_address: str | None = None,
        interface_name: str | None = None,
        mac_address: str | None = None,
        serial_number: str | None = None,
        timeout_ms: int = 5000,
        binning_spectral: int | None = None,
        binning_spatial: int = 1,
        gain: float | None = None,
    ) -> None:
        self._camera_model = normalize_camera_model(camera_model)
        self._model_name = CAMERA_MODELS[self._camera_model]
        ip_address = _optional_text(ip_address)
        self._ip = str(ipaddress.IPv4Address(ip_address)) if ip_address else None
        self._interface = _optional_text(interface_name)
        self._serial = _optional_text(serial_number)
        mac_address = _optional_text(mac_address)
        self._mac = normalize_mac_address(mac_address) if mac_address else None
        if mac_address and not re.fullmatch(r"(?:[0-9A-F]{2}-){5}[0-9A-F]{2}", self._mac or ""):
            raise ValueError(f"Invalid {self._model_name} MAC address: {mac_address!r}.")
        if binning_spectral is None:
            binning_spectral = acquisition_defaults(self._camera_model)["binning_spectral"]
        if timeout_ms <= 0 or binning_spectral <= 0 or binning_spatial <= 0:
            raise ValueError(f"{self._model_name} timeout and binning factors must be positive.")
        if gain is not None and not math.isfinite(gain):
            raise ValueError(f"{self._model_name} gain must be finite.")
        self._timeout_s = timeout_ms / 1000
        self._binning = (binning_spectral, binning_spatial)
        self._gain = gain

    def open(self, settings: CameraSettings | None = None) -> FrameSource:
        if settings is None:
            defaults = acquisition_defaults(self._camera_model)
            settings = CameraSettings(
                band_count=defaults["band_count"], spatial_width=defaults["spatial_width"],
                integration_time_us=defaults["integration_time_us"], line_rate_hz=defaults["line_rate_hz"],
                rgb_bands=tuple(defaults["rgb_bands"]),
            )
        device = self.find_device()
        client = GvcpClient(
            device.ip_address,
            device.local_ip,
            timeout_s=min(self._timeout_s, 0.5),
        )
        source = _GigEFrameSource(client, device, self._camera_model, settings, self._timeout_s)
        try:
            source.configure(self._binning, self._gain)
            # Confirm that the transport and camera agree before reporting connected.
            with closing(source.frames(max_frames=1)) as frames:
                if next(frames, None) is None:
                    raise RuntimeError(
                        f"{self._model_name} stopped before providing a complete GVSP frame."
                    )
        except BaseException as error:
            try:
                source.close()
            except Exception as cleanup_error:
                error.add_note(
                    f"{self._model_name} cleanup failed. {_cleanup_details(cleanup_error)}"
                )
            raise
        return source

    def find_device(self) -> GigEDevice:
        def matches(device: GigEDevice) -> bool:
            return (
                specim_fx_camera_model(device) == self._camera_model
                and (not self._mac or normalize_mac_address(device.mac_address) == self._mac)
                and (not self._serial or device.serial_number.casefold() == self._serial.casefold())
                and (
                    bool(self._mac or self._serial) or not self._ip or device.ip_address == self._ip
                )
            )

        interface = self._interface
        discovered = discover_gige_devices(interface_name=interface)
        devices = [device for device in discovered if matches(device)]
        if not devices:
            raise RuntimeError(
                f"No matching {self._model_name} answered GigE discovery on wired Ethernet."
            )
        if len(devices) != 1:
            raise RuntimeError(
                f"Multiple {self._model_name} discovery matches ({len(devices)}). "
                "Specify the camera MAC or serial and NIC."
            )
        device = devices[0]
        if device.ip_address == device.local_ip or not device.same_subnet:
            raise RuntimeError(
                f"{self._model_name} {device.ip_address}/{device.subnet_mask} is unreachable from "
                f"{device.interface_name} ({device.local_ip}). "
                "Check the camera and NIC IPv4 settings."
            )
        return device


class GigEFX10CameraProvider(GigECameraProvider):
    """Keep the existing FX10+ constructor available to direct-camera callers."""

    def __init__(
        self,
        *,
        ip_address: str | None = None,
        interface_name: str | None = None,
        mac_address: str | None = None,
        serial_number: str | None = None,
        timeout_ms: int = 5000,
        binning_spectral: int | None = None,
        binning_spatial: int = 1,
        gain: float | None = None,
    ) -> None:
        super().__init__(
            camera_model="fx10plus",
            ip_address=ip_address,
            interface_name=interface_name,
            mac_address=mac_address,
            serial_number=serial_number,
            timeout_ms=timeout_ms,
            binning_spectral=binning_spectral,
            binning_spatial=binning_spatial,
            gain=gain,
        )


@dataclass(slots=True)
class _Stream:
    socket: socket.socket
    assembler: GvspAssembler
    pixel_byte_order: Literal["little", "big"]
    stop: threading.Event = field(default_factory=threading.Event)
    start_attempted: bool = False
    port_attempted: bool = False


class _GigEFrameSource(FrameSource):
    def __init__(
        self,
        client: GvcpClient,
        device: GigEDevice,
        camera_model: str,
        requested: CameraSettings,
        timeout_s: float,
    ) -> None:
        self._client = client
        self._device = device
        self._camera_model = camera_model
        self._model_name = CAMERA_MODELS[camera_model]
        self._settings = requested
        self._info = CameraInfo(
            provider="gige_raw",
            model=self._model_name,
            serial_number=device.serial_number,
            transport="GigE Vision",
        )
        self._timeout_s = timeout_s
        self._lock = threading.RLock()
        self._closed = threading.Event()
        self._claimed = False
        self._features: GenicamFeatures | None = None
        self._stream: _Stream | None = None
        self._next_index = 0
        self._counters = {
            "device_gap_dropped_frames": 0,
            "gvsp_incomplete_frames": 0,
            "gvsp_missing_packets": 0,
            "gvsp_expected_packets": 0,
        }
        self._readback: dict[str, object] = {}
        self._original_geometry: dict[str, int] | None = None
        self._temporary_features: dict[str, int | float | bool] = {}
        self._control_error: Exception | None = None
        self._heartbeat: threading.Thread | None = None

    @property
    def settings(self) -> CameraSettings:
        return self._settings

    @property
    def camera_info(self) -> CameraInfo:
        return self._info

    def configure(self, binning: tuple[int, int], gain: float | None) -> None:
        if self._client.read_register(REG_CONTROL) != 0:
            raise RuntimeError(f"{self._model_name} is already controlled by another connection.")
        if self._camera_model != "fx10plus":
            self._claimed = True
        self._client.write_register(REG_CONTROL, _CONTROL_PRIVILEGE)
        # An unacknowledged FX10+ claim does not establish ownership of the device.
        self._claimed = True
        if not self._client.read_register(REG_CONTROL) & _CONTROL_PRIVILEGE:
            raise RuntimeError(f"{self._model_name} did not grant control privilege.")

        features = load_features(self._client)
        self._features = features
        for name in ("AcquisitionStart", "AcquisitionStop", "Height", "Width"):
            if name not in features:
                raise RuntimeError(
                    f"{self._model_name} does not expose the GenICam feature {name}."
                )

        requested = self._settings
        requested_shape = (requested.band_count, requested.spatial_width)
        if min(requested_shape) <= 0:
            raise ValueError("Requested image dimensions must be positive.")
        continuous = features.selection_value("AcquisitionMode", "Continuous")
        if continuous is not None:
            self._set_temporary_feature(features, "AcquisitionMode", continuous)
        if self._camera_model == "fx10plus":
            self._configure_fx10_geometry(features, requested_shape, binning)
            self._configure_fx10_freerun(features)
        # A changed binning can leave the ROI dimensions unchanged.
        _, current_vertical = _set_readback(features, _VERTICAL_BINNING)
        _, current_horizontal = _set_readback(features, _HORIZONTAL_BINNING)
        height = int(features.read("Height"))
        vertical = binning[0]
        # Old FX17e profiles may pair 224 bands with 2x on a 224-row sensor.
        # Resolve the standard preset from readback, preserving custom band counts.
        if self._camera_model == "fx17e" and requested_shape[0] == 224 and vertical in (1, 2):
            if (height, current_vertical) in ((224, 1), (112, 2)):
                vertical = 1
            elif (height, current_vertical) in ((448, 1), (224, 2)):
                vertical = 2
        if height != requested_shape[0] or (current_vertical is not None and current_vertical != vertical):
            _set_readback(features, _VERTICAL_BINNING, vertical)
        if int(features.read("Width")) != requested_shape[1] or (
            current_horizontal is not None and current_horizontal != binning[1]
        ):
            _set_readback(features, _HORIZONTAL_BINNING, binning[1])
        shape = (int(features.read("Height")), int(features.read("Width")))
        if shape != requested_shape:
            raise RuntimeError(
                f"{self._model_name} hardware geometry is {shape}, requested {requested_shape}. "
                "The requested binning is unavailable or did not produce the expected dimensions."
            )

        exposure, rate = self._configure_timing(features, requested)
        gain_feature, actual_gain = _set_readback(features, _GAIN, gain)
        if gain is not None and (
            actual_gain is None or not math.isclose(gain, actual_gain, abs_tol=1e-6)
        ):
            raise RuntimeError(
                f"{self._model_name} gain {gain} could not be confirmed. "
                f"Readback was {actual_gain}."
            )
        _, spectral_binning = _set_readback(features, _VERTICAL_BINNING)
        _, spatial_binning = _set_readback(features, _HORIZONTAL_BINNING)
        if self._camera_model == "fx10plus" and features.can_write(_SHUTTER_OPEN):
            features.write(_SHUTTER_OPEN, _SHUTTER_PULSE_MS)
            time.sleep(_SHUTTER_SETTLE_S)

        capture_readback = {}
        for key, name in (
            ("offset_x", "OffsetX"),
            ("offset_y", "OffsetY"),
            ("digital_gain_code", "DigitalGain"),
            ("fine_gain_multiplier", "FineGain"),
        ):
            if features.can_read(name) and (value := _read_number(features, name)) is not None:
                capture_readback[key] = value

        self._settings = replace(
            requested,
            band_count=shape[0],
            spatial_width=shape[1],
            integration_time_us=round(exposure),
            line_rate_hz=rate,
            rgb_bands=tuple(min(max(0, band), shape[0] - 1) for band in requested.rgb_bands),
        )
        self._readback = {
            "provider_mode": "gige_raw",
            "camera_model": self._camera_model,
            "model": self._info.model,
            "device_model": self._device.model,
            "serial_number": self._device.serial_number,
            "mac_address": self._device.mac_address,
            "ip_address": self._device.ip_address,
            "interface_name": self._device.interface_name,
            "bands": shape[0],
            "width": shape[1],
            "exposure_time_us": exposure,
            "acquisition_line_rate": rate,
            "gain": actual_gain,
            "gain_feature": gain_feature,
            "binning_spectral": spectral_binning,
            "binning_spatial": spatial_binning,
            "pixel_format": None,
            **capture_readback,
        }
        if self._camera_model == "fx10plus":
            self._configure_fx10_pacing(features)
        self._heartbeat = threading.Thread(
            target=self._keep_alive, name=f"{self._camera_model}-gige-heartbeat", daemon=True
        )
        self._heartbeat.start()

    def _configure_fx10_geometry(
        self,
        features: GenicamFeatures,
        shape: tuple[int, int],
        binning: tuple[int, int],
    ) -> None:
        if features.can_read("MROI_Enable") and features.read("MROI_Enable"):
            raise RuntimeError("FX10+ calibrated capture requires MROI to be disabled.")
        if not all(features.can_read(name) and features.can_write(name) for name in _FX10_GEOMETRY):
            return
        previous = {name: int(features.read(name)) for name in _FX10_GEOMETRY}
        target = {
            **previous,
            "Height": shape[0],
            "Width": shape[1],
            "BinningVertical": binning[0],
            "BinningHorizontal": binning[1],
        }
        if previous != target:
            self._original_geometry = previous
            _write_fx10_geometry(features, target)

    def _configure_fx10_freerun(self, features: GenicamFeatures) -> None:
        trigger_off = features.selection_value("FrameStart_TriggerMode", "Off")
        if trigger_off is not None:
            self._set_temporary_feature(features, "FrameStart_TriggerMode", trigger_off)
        timed = features.selection_value("ExposureMode", "Timed")
        if (
            timed is not None
            and features.can_read("ExposureMode")
            and features.read("ExposureMode") == timed
        ):
            self._set_temporary_feature(features, "EnAcquisitionFrameRate", 1)

    def _configure_timing(
        self,
        features: GenicamFeatures,
        requested: CameraSettings,
    ) -> tuple[float, float]:
        fx10 = self._camera_model == "fx10plus"
        rate_features = _FRAME_RATE if fx10 else _LINE_RATE + _FRAME_RATE
        _, previous_exposure = _set_readback(features, _EXPOSURE) if fx10 else (None, None)
        if previous_exposure is not None and requested.integration_time_us >= previous_exposure:
            rate_name, rate = _set_readback(features, rate_features, requested.line_rate_hz)
            exposure_name, exposure = _set_readback(
                features, _EXPOSURE, requested.integration_time_us
            )
        else:
            exposure_name, exposure = _set_readback(
                features, _EXPOSURE, requested.integration_time_us
            )
            rate_name, rate = _set_readback(features, rate_features, requested.line_rate_hz)
        if fx10:
            exposure = _read_number(features, exposure_name) if exposure_name else None
            rate = _read_number(features, rate_name) if rate_name else None
        if exposure is None or round(exposure) <= 0 or rate is None or rate <= 0:
            raise RuntimeError(
                f"{self._model_name} camera exposure or acquisition frame rate "
                "readback is unavailable."
            )
        if fx10 and round(exposure) != requested.integration_time_us:
            raise RuntimeError(
                f"FX10+ requested {requested.integration_time_us} µs exposure, "
                f"but readback was {exposure:g} µs. Check the line rate and camera settings."
            )
        return exposure, rate

    def _configure_fx10_pacing(self, features: GenicamFeatures) -> None:
        if not features.can_read("GevSCPD") or not features.can_write("GevSCPD"):
            return
        _, frequency = _set_readback(
            features,
            ("GevTimestampTickFrequency", "TimestampTickFrequency"),
        )
        # The verified FX10e describes its native stream delay in 10 ns ticks.
        device_model = re.sub(r"[\s_-]+", "", self._device.model.casefold()).removeprefix("specim")
        if not frequency and device_model in {"fx10e", "fx10e+", "fx10eplus"}:
            frequency = _FX10E_TICK_FREQUENCY_HZ
        if frequency is None or frequency <= 0:
            return
        ticks_per_us = frequency / 1_000_000
        minimum_ticks = math.ceil(_FX10_MIN_PACKET_DELAY_US * ticks_per_us)
        original_ticks = int(features.read("GevSCPD"))
        if original_ticks < minimum_ticks:
            # Keep pacing for the owned connection so each preview/capture does not rewrite it.
            self._temporary_features["GevSCPD"] = original_ticks
            features.write("GevSCPD", minimum_ticks)
        actual_ticks = int(features.read("GevSCPD"))
        if actual_ticks < minimum_ticks:
            raise RuntimeError(
                "FX10+ packet delay readback did not reach the requested 50 µs minimum."
            )
        self._readback.update(
            stream_packet_delay_ticks=actual_ticks,
            stream_packet_delay_us=actual_ticks / ticks_per_us,
        )

    def _set_temporary_feature(
        self,
        features: GenicamFeatures,
        name: str,
        value: int,
    ) -> None:
        if features.can_read(name) and features.can_write(name):
            previous = features.read(name)
            if previous != value:
                self._temporary_features.setdefault(name, previous)
                features.write(name, value)

    def frames(self, max_frames: int | None = None) -> Iterator[LineFrame]:
        return self._frames(max_frames, None)

    def frames_with_cancellation(
        self,
        *,
        max_frames: int | None,
        stop_event: threading.Event,
    ) -> Iterator[LineFrame]:
        """Read frames until this reader's cancellation event is set."""
        return self._frames(max_frames, stop_event)

    def _frames(
        self,
        max_frames: int | None,
        stop_event: threading.Event | None,
    ) -> Iterator[LineFrame]:
        if max_frames is not None and max_frames <= 0:
            return
        stream = self._start_stream(stop_event=stop_event)
        if stream is None:
            return

        def stopped() -> bool:
            return stream.stop.is_set() or (stop_event is not None and stop_event.is_set())

        try:
            captured = 0
            deadline = time.monotonic() + self._timeout_s
            while not stopped() and (max_frames is None or captured < max_frames):
                if self._control_error is not None:
                    raise ConnectionError(
                        f"Lost {self._model_name} GigE control."
                    ) from self._control_error
                if time.monotonic() >= deadline:
                    with self._lock:
                        stream.assembler.discard_incomplete()
                    raise TimeoutError(
                        f"{self._model_name} did not send a complete GVSP frame before the timeout."
                    )
                try:
                    packet, sender = stream.socket.recvfrom(65536)
                except (socket.timeout, ConnectionResetError):
                    continue
                except OSError:
                    if stopped():
                        break
                    raise
                if stopped():
                    break
                if sender[0] != self._device.ip_address:
                    continue
                with self._lock:
                    frame = stream.assembler.push(packet)
                    if frame is not None:
                        self._record_stream_format(stream)
                if frame is None:
                    continue
                captured += 1
                yield frame
                deadline = time.monotonic() + self._timeout_s
        finally:
            primary_error = sys.exception()
            try:
                self._end_stream(stream)
            except Exception as cleanup_error:
                if primary_error is None or isinstance(primary_error, GeneratorExit):
                    raise
                primary_error.add_note(
                    f"{self._model_name} stream cleanup failed. {_cleanup_details(cleanup_error)}"
                )

    def _record_stream_format(self, stream: _Stream) -> None:
        code = stream.assembler.pixel_format
        previous = self._readback.get("pixel_format_code")
        if previous is not None and code != previous:
            raise RuntimeError(f"{self._model_name} changed GVSP pixel format after connection.")
        self._readback["pixel_format"] = stream.assembler.pixel_format_name
        self._readback["pixel_format_code"] = code
        if code == MONO12:
            self._readback["pixel_byte_order"] = stream.pixel_byte_order

    def request_stop(self) -> None:
        self.request_stream_stop()

    def request_stream_stop(self) -> None:
        """Interrupt the current reader without releasing the camera connection."""
        with self._lock:
            if self._stream is not None:
                self._stream.stop.set()

    def get_stream_lineage(self, *, refresh: bool = False) -> dict[str, int]:
        del refresh
        with self._lock:
            counters = dict(self._counters)
            if self._stream is not None:
                _add_stream_counters(counters, self._stream.assembler)
            return counters

    def get_status(self) -> dict[str, object]:
        with self._lock:
            return {
                **self._readback,
                **self.get_stream_lineage(),
                "connected": not self._closed.is_set() and self._control_error is None,
                "streaming": self._stream is not None and not self._stream.stop.is_set(),
                "last_error": str(self._control_error) if self._control_error else None,
            }

    def close(self) -> None:
        cleanup_errors: list[Exception] = []
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
            if self._stream is not None:
                try:
                    self._end_stream(self._stream)
                except Exception as error:
                    cleanup_errors.append(error)
            if self._claimed:
                features = self._features
                if features is not None:
                    if self._original_geometry is not None:
                        try:
                            _write_fx10_geometry(features, self._original_geometry)
                        except Exception as error:
                            cleanup_errors.append(_operation_error("Restore FX10+ geometry", error))
                    for name, value in reversed(self._temporary_features.items()):
                        try:
                            features.write(name, value)
                        except Exception as error:
                            cleanup_errors.append(_operation_error(f"Restore {name}", error))
                try:
                    self._release_control()
                except Exception as error:
                    cleanup_errors.append(_operation_error("Release GigE control", error))
            try:
                self._client.close()
            except Exception as error:
                cleanup_errors.append(_operation_error("Close GVCP socket", error))
        if self._heartbeat is not None and self._heartbeat.is_alive():
            self._heartbeat.join()
        if cleanup_errors:
            raise ExceptionGroup(f"{self._model_name} connection cleanup failed", cleanup_errors)

    def _release_control(self) -> None:
        if self._camera_model != "fx10plus":
            self._client.write_register(REG_CONTROL, 0)
            return

        # Readback can confirm a release whose ACK was lost. Never repeat the write
        # because another connection may have acquired control in the meantime.
        missing_ack = None
        try:
            self._client.write_register(REG_CONTROL, 0)
        except TimeoutError as error:
            missing_ack = error
        ack_detail = ""
        if missing_ack is not None:
            ack_detail = f"The control release ACK was missing ({missing_ack}). "
        try:
            privilege = self._client.read_register(REG_CONTROL)
        except Exception as error:
            raise RuntimeError(
                f"{ack_detail}Could not read back GigE control privilege ({error})."
            ) from error
        if privilege != 0:
            raise RuntimeError(
                f"{ack_detail}Camera reports control privilege 0x{privilege:08X} after release. "
                "Another connection may own it."
            ) from missing_ack

    def _keep_alive(self) -> None:
        while not self._closed.wait(_HEARTBEAT_INTERVAL_S):
            with self._lock:
                if self._closed.is_set():
                    return
                try:
                    if not self._client.read_register(REG_CONTROL) & _CONTROL_PRIVILEGE:
                        raise ConnectionError(f"{self._model_name} control privilege was revoked.")
                except Exception as error:
                    self._control_error = error
                    return

    def _start_stream(self, *, stop_event: threading.Event | None = None) -> _Stream | None:
        with self._lock:
            if stop_event is not None and stop_event.is_set():
                return None
            if self._closed.is_set() or self._features is None:
                raise RuntimeError(f"{self._model_name} source is closed or unconfigured.")
            if self._stream is not None:
                raise RuntimeError(f"{self._model_name} already has an active stream reader.")
            if self._control_error is not None:
                raise ConnectionError(
                    f"Lost {self._model_name} GigE control."
                ) from self._control_error

            packet_size = _STREAM_PACKET_SIZE
            if self._camera_model == "fx17e":
                packet_size |= (
                    self._client.read_register(REG_STREAM_PACKET_SIZE) & _BIG_ENDIAN_PIXELS
                )
            self._client.write_register(REG_STREAM_PACKET_SIZE, packet_size)
            pixel_byte_order: Literal["little", "big"] = "little"
            if (
                self._camera_model == "fx17e"
                and self._client.read_register(REG_STREAM_PACKET_SIZE) & _BIG_ENDIAN_PIXELS
            ):
                pixel_byte_order = "big"
            assembler = GvspAssembler(
                band_count=self._settings.band_count,
                spatial_width=self._settings.spatial_width,
                first_index=self._next_index,
                accepted_pixel_formats=_STREAM_FORMATS[self._camera_model],
                pixel_byte_order=pixel_byte_order,
            )
            stream = _Stream(_new_stream_socket(self._device.local_ip), assembler, pixel_byte_order)
            self._stream = stream
            try:
                self._readback["receive_buffer_bytes"] = stream.socket.getsockopt(
                    socket.SOL_SOCKET, socket.SO_RCVBUF
                )
                self._client.write_register(
                    REG_STREAM_IP, int(ipaddress.IPv4Address(self._device.local_ip))
                )
                stream.port_attempted = True
                self._client.write_register(REG_STREAM_PORT, stream.socket.getsockname()[1])
                if stop_event is None or not stop_event.is_set():
                    stream.start_attempted = True
                    self._features.execute("AcquisitionStart")
                    return stream
            except BaseException as error:
                try:
                    self._end_stream(stream)
                except Exception as cleanup_error:
                    error.add_note(
                        f"{self._model_name} stream cleanup failed. "
                        f"{_cleanup_details(cleanup_error)}"
                    )
                raise
            self._end_stream(stream)
            return None

    def _end_stream(self, stream: _Stream) -> None:
        with self._lock:
            if self._stream is not stream:
                return
            stream.stop.set()
            self._next_index = stream.assembler.next_index
            _add_stream_counters(self._counters, stream.assembler)
            self._stream = None
            cleanup_errors: list[Exception] = []
            if stream.start_attempted and self._features is not None:
                try:
                    self._features.execute("AcquisitionStop")
                except Exception as error:
                    cleanup_errors.append(_operation_error("AcquisitionStop", error))
                else:
                    if self._camera_model == "fx10plus":
                        # Stop acknowledges before the final frame and its packets finish.
                        frame_interval = 1.0 / self._settings.line_rate_hz
                        exposure_interval = self._settings.integration_time_us / 1_000_000
                        settle = frame_interval + max(frame_interval, exposure_interval)
                        time.sleep(min(self._timeout_s, settle))
            if stream.port_attempted:
                try:
                    self._client.write_register(REG_STREAM_PORT, 0)
                except Exception as error:
                    cleanup_errors.append(_operation_error("Clear GVSP stream port", error))
            try:
                stream.socket.close()
            except Exception as error:
                cleanup_errors.append(_operation_error("Close GVSP socket", error))
            if cleanup_errors:
                self._control_error = cleanup_errors[0]
                raise ExceptionGroup(f"{self._model_name} stream cleanup failed", cleanup_errors)


def _operation_error(operation: str, cause: Exception) -> RuntimeError:
    detail = str(cause) or type(cause).__name__
    error = RuntimeError(f"{operation} failed ({detail}).")
    error.__cause__ = cause
    return error


def _cleanup_details(error: BaseException) -> str:
    if isinstance(error, BaseExceptionGroup):
        return "\n".join(_cleanup_details(child) for child in error.exceptions)
    return str(error) or type(error).__name__


def _new_stream_socket(local_ip: str) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, _RECEIVE_BUFFER_BYTES)
        except OSError:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, _FALLBACK_RECEIVE_BUFFER_BYTES)
        sock.bind((local_ip, 0))
        sock.settimeout(_RECEIVE_POLL_S)
    except BaseException:
        sock.close()
        raise
    return sock


def _write_fx10_geometry(features: GenicamFeatures, target: dict[str, int]) -> None:
    def write_changed(name: str, value: int) -> None:
        if features.read(name) != value:
            features.write(name, value)

    if all(features.read(name) == value for name, value in target.items()):
        return
    # Shrink before changing binning, then reapply the calibrated sensor origin.
    for name in ("OffsetX", "OffsetY"):
        write_changed(name, 0)
    for name in ("Width", "Height"):
        if features.read(name) > target[name]:
            features.write(name, target[name])
    for name in ("BinningHorizontal", "BinningVertical"):
        write_changed(name, target[name])
    for name in ("Width", "Height", "OffsetX", "OffsetY"):
        write_changed(name, target[name])

    for name, expected in target.items():
        actual = features.read(name)
        if actual != expected:
            raise RuntimeError(f"FX10+ {name} readback was {actual}, expected {expected}.")


def _set_readback(
    features: GenicamFeatures,
    aliases: tuple[str, ...],
    requested: float | None = None,
) -> tuple[str | None, float | None]:
    if requested is not None:
        name = next((alias for alias in aliases if features.can_write(alias)), None)
        if name is not None:
            features.write(name, requested)
            value = _read_number(features, name)
            return name, value
    for name in aliases:
        if name in features and (value := _read_number(features, name)) is not None:
            return name, value
    return None, None


def _read_number(features: GenicamFeatures, name: str) -> float | None:
    try:
        value = float(features.read(name))
    except (KeyError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _add_stream_counters(counters: dict[str, int], assembler: GvspAssembler) -> None:
    counters["device_gap_dropped_frames"] += assembler.device_gap_frames
    counters["gvsp_incomplete_frames"] += assembler.incomplete_frames
    counters["gvsp_missing_packets"] += assembler.missing_packets
    counters["gvsp_expected_packets"] += assembler.expected_packets
