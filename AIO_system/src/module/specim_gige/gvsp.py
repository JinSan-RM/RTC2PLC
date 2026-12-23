"""Decode standard-ID GVSP image streams from Specim cameras."""

from __future__ import annotations

import struct
import time
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Literal

import numpy as np

from .base import LineFrame

MONO12 = 0x01100005
MONO12_PACKED = 0x010C0006
_PIXEL_FORMAT_NAMES = {MONO12: "Mono12", MONO12_PACKED: "Mono12Packed"}
_FRAME_ID_MODULUS = 0xFFFF  # Classic GVSP block IDs run from 1 through 65535.
_IMAGE_PAYLOAD = 1


@dataclass(slots=True)
class _Block:
    number: int
    index: int
    pieces: dict[int, bytes] = field(default_factory=dict)
    byte_count: int = 0
    packet_count: int | None = None
    corrupt: bool = False


class GvspAssembler:
    """Collect one bounded in-flight image; publish only complete frames."""

    def __init__(
        self,
        *,
        band_count: int,
        spatial_width: int,
        first_index: int = 0,
        accepted_pixel_formats: Collection[int] = (MONO12_PACKED,),
        pixel_byte_order: Literal["little", "big"] = "little",
    ) -> None:
        self._accepted_pixel_formats = tuple(dict.fromkeys(accepted_pixel_formats))
        if not self._accepted_pixel_formats or any(
            code not in _PIXEL_FORMAT_NAMES for code in self._accepted_pixel_formats
        ):
            raise ValueError("GVSP accepted formats must be Mono12 or Mono12Packed.")
        if pixel_byte_order not in ("little", "big"):
            raise ValueError("GVSP pixel byte order must be 'little' or 'big'.")
        if band_count <= 0 or spatial_width <= 0:
            raise ValueError("GVSP requires positive image geometry.")
        if self._accepted_pixel_formats == (MONO12_PACKED,) and spatial_width % 2:
            raise ValueError("Mono12Packed requires an even image width.")
        self._shape = (band_count, spatial_width)
        self._mono12_dtype = np.dtype("<u2" if pixel_byte_order == "little" else ">u2")
        self._pixel_format: int | None = None
        self._size = 0
        self.next_index = first_index
        self.incomplete_frames = 0
        self.missing_packets = 0
        # Only count image payloads for which the trailer establishes a denominator.
        self.expected_packets = 0
        self.device_gap_frames = 0
        self._last_number: int | None = None
        self._block: _Block | None = None

    @property
    def pixel_format(self) -> int | None:
        """Pixel format announced by the first valid image leader."""
        return self._pixel_format

    @property
    def pixel_format_name(self) -> str | None:
        return _PIXEL_FORMAT_NAMES[self._pixel_format] if self._pixel_format is not None else None

    def push(self, packet: bytes, *, timestamp: float | None = None) -> LineFrame | None:
        if len(packet) < 8:
            return None

        status, number, kind = struct.unpack_from("!HHB", packet)
        if status or number == 0:
            return None
        sequence = int.from_bytes(packet[5:8], "big")
        body = packet[8:]
        if kind == 1:
            if sequence == 0:
                self._begin(number, body)
            return None

        block = self._block
        if block is None or block.number != number:
            return None
        if kind == 2:
            self._receive_trailer(block, sequence, body)
        elif kind == 3:
            self._receive_piece(block, sequence, body)
        else:
            return None

        return self._finish(block, timestamp)

    def discard_incomplete(self) -> None:
        block = self._block
        if block is None:
            return
        self.incomplete_frames += 1
        self.device_gap_frames += 1
        if block.packet_count is not None:
            received = sum(sequence <= block.packet_count for sequence in block.pieces)
            self.expected_packets += block.packet_count
            self.missing_packets += block.packet_count - received
        self._block = None

    def _begin(self, number: int, body: bytes) -> None:
        if len(body) < 36:
            return
        distance = 1
        if self._last_number is not None:
            distance = (number - self._last_number) % _FRAME_ID_MODULUS
            if distance == 0 or distance > _FRAME_ID_MODULUS // 2:
                return

        payload = struct.unpack_from("!H", body, 2)[0]
        pixel_format, width, height = struct.unpack_from("!III", body, 12)
        padding_x, padding_y = struct.unpack_from("!HH", body, 32)
        if payload != _IMAGE_PAYLOAD:
            raise RuntimeError(f"Expected a GVSP image payload, received 0x{payload:04x}.")
        if pixel_format not in self._accepted_pixel_formats:
            accepted = ", ".join(_PIXEL_FORMAT_NAMES[code] for code in self._accepted_pixel_formats)
            raise RuntimeError(
                f"Expected GVSP pixel format {accepted}, received 0x{pixel_format:08x}."
            )
        if self._pixel_format is not None and pixel_format != self._pixel_format:
            raise RuntimeError(
                f"GVSP pixel format changed from {self.pixel_format_name} "
                f"to {_PIXEL_FORMAT_NAMES[pixel_format]}."
            )
        if (height, width) != self._shape:
            raise RuntimeError(
                f"GVSP geometry {(height, width)} differs from readback {self._shape}."
            )
        if padding_x or padding_y:
            raise RuntimeError(f"GVSP image padding is unsupported: {(padding_x, padding_y)}.")
        if pixel_format == MONO12_PACKED and width % 2:
            raise RuntimeError("Mono12Packed GVSP requires an even image width.")

        self.discard_incomplete()
        self._pixel_format = pixel_format
        self._size = height * width * 2 if pixel_format == MONO12 else height * width * 3 // 2
        self.device_gap_frames += distance - 1
        index = self.next_index + distance - 1
        self._block = _Block(number, index)
        self._last_number = number
        self.next_index = index + 1

    def _receive_piece(self, block: _Block, sequence: int, body: bytes) -> None:
        if block.corrupt:
            return
        old = block.pieces.get(sequence)
        if old is not None:
            block.corrupt = old != body
        elif (
            not body
            or not 1 <= sequence <= (block.packet_count or self._size)
            or block.byte_count + len(body) > self._size
        ):
            block.corrupt = True
        else:
            block.pieces[sequence] = body
            block.byte_count += len(body)

    def _receive_trailer(self, block: _Block, sequence: int, body: bytes) -> None:
        if not 2 <= sequence <= self._size + 1 or len(body) < 8:
            block.corrupt = True
            return
        payload, height = struct.unpack_from("!HI", body, 2)
        count = sequence - 1
        if (
            payload != _IMAGE_PAYLOAD
            or height != self._shape[0]
            or (block.packet_count is not None and count != block.packet_count)
            or max(block.pieces, default=0) > count
        ):
            block.corrupt = True
            return
        block.packet_count = count

    def _finish(self, block: _Block, timestamp: float | None) -> LineFrame | None:
        if block.corrupt:
            self.discard_incomplete()
            return None
        if block.packet_count is None or len(block.pieces) != block.packet_count:
            return None
        if block.byte_count != self._size:
            self.discard_incomplete()
            return None

        self.expected_packets += block.packet_count
        payload = b"".join(block.pieces[sequence] for sequence in range(1, block.packet_count + 1))
        if self._pixel_format == MONO12:
            # PFNC Mono12 uses the low 12 bits of each 16-bit word (PFNC 2.2, Fig. 6-3).
            samples = np.frombuffer(payload, dtype=self._mono12_dtype)
            if samples.max() > 0x0FFF:
                self.discard_incomplete()
                raise RuntimeError("Mono12 GVSP has nonzero padding bits; check pixel byte order.")
            pixels = samples.astype(np.uint16).reshape(self._shape)
        else:
            packed = np.frombuffer(payload, dtype=np.uint8).reshape(-1, 3).astype(np.uint16)
            pixels = np.empty(self._shape, dtype=np.uint16)
            flat = pixels.ravel()
            flat[0::2] = (packed[:, 0] << 4) | (packed[:, 1] & 0x0F)
            flat[1::2] = (packed[:, 2] << 4) | (packed[:, 1] >> 4)
        self._block = None
        return LineFrame(block.index, time.monotonic() if timestamp is None else timestamp, pixels)
