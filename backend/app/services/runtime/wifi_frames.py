# SPDX-License-Identifier: Apache-2.0
"""Profile-driven Ethernet framing for 802.11 frames."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

from app.services.runtime.wifi_wire import (
    ETHERNET_METADATA_ENVELOPE_SIZE,
    MAX_FRAME_BODY_SIZE,
    MIN_DOT11_FRAME_SIZE,
    PREFIX,
    RadioFrame,
    ethernet_metadata_payload,
    frequency_band,
    pack_ethernet_metadata,
)

MAX_STREAM_FRAME_SIZE = 65536

_FIVE_GHZ_CHANNELS = frozenset(
    {
        32, 36, 40, 44, 48, 52, 56, 60, 64, 68,
        96, 100, 104, 108, 112, 116, 120, 124, 128, 132, 136, 140, 144,
        149, 153, 157, 161, 165, 169, 173, 177,
    }
)


def channel_to_frequency(channel: int) -> int | None:
    if isinstance(channel, bool) or not isinstance(channel, int):
        return None
    if 1 <= channel <= 13:
        return 2407 + 5 * channel
    if channel == 14:
        return 2484
    if channel in _FIVE_GHZ_CHANNELS:
        return 5000 + 5 * channel
    return None


def frequency_to_channel(frequency: int) -> int | None:
    if isinstance(frequency, bool) or not isinstance(frequency, int):
        return None
    if frequency == 2484:
        return 14
    if 2412 <= frequency <= 2472 and (frequency - 2407) % 5 == 0:
        return (frequency - 2407) // 5
    if 5160 <= frequency <= 5885 and (frequency - 5000) % 5 == 0:
        channel = (frequency - 5000) // 5
        if channel in _FIVE_GHZ_CHANNELS:
            return channel
    return None


def extract_beacon_frequency(frame: bytes) -> int | None:
    """Return channel frequency (MHz) from DS/HT IEs in a Beacon or Probe Response."""
    if len(frame) < 2 or frame[0] not in (0x80, 0x50) or frame[1] & 0xC0:
        return None
    if len(frame) < 36:
        raise ValueError("Truncated beacon fixed fields")

    declared = None
    pos = 36
    while pos + 2 <= len(frame):
        tag = frame[pos]
        ie_len = frame[pos + 1]
        if pos + 2 + ie_len > len(frame):
            raise ValueError("Truncated beacon information element")
        frequency = None
        if tag == 3:
            if ie_len != 1:
                raise ValueError("Invalid DS Parameter Set IE length in beacon")
            frequency = channel_to_frequency(frame[pos + 2])
            if frequency is None or frequency_band(frequency) != "2.4ghz":
                raise ValueError("Invalid DS Parameter Set channel in beacon")
        elif tag == 61:
            if ie_len != 22:
                raise ValueError("Invalid HT Operation IE length in beacon")
            frequency = channel_to_frequency(frame[pos + 2])
            if frequency is None:
                raise ValueError("Invalid HT Operation channel in beacon")
        if frequency is not None:
            if declared is not None and declared != frequency:
                raise ValueError("Contradictory beacon channel declarations")
            declared = frequency
        pos += 2 + ie_len

    if pos != len(frame):
        raise ValueError("Truncated beacon information element header")
    return declared


class EthernetFrameError(ValueError):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class EthernetCodec:
    def __init__(self, rules: dict[str, Any], endpoint_frequency: int | None) -> None:
        self.header_length = rules["header_length"]
        self._ethertype = rules["ethertype"].to_bytes(2, "big")
        frequency = rules["frequency"]
        self._source = frequency["source"]
        self._offset = frequency.get("offset", 0)
        self._width = frequency.get("size", 0)
        self._endian = frequency.get("endian", "little")
        self._endpoint_frequency = endpoint_frequency
        self._check_beacon = rules["check_beacon"]
        self._header = bytes.fromhex(rules["header_hex"]) if "header_hex" in rules else None
        self._tag = hashlib.sha256(json.dumps(rules, sort_keys=True).encode("ascii")).digest()
        if self._source == "endpoint" and (
            endpoint_frequency is None
            or frequency_band(endpoint_frequency) is None
            or (self._check_beacon and frequency_to_channel(endpoint_frequency) is None)
        ):
            raise ValueError("Ethernet codec requires valid endpoint channel frequency")

    def _header_frequency(self, header: bytes) -> int | None:
        if self._source == "endpoint":
            return self._endpoint_frequency
        value = int.from_bytes(header[self._offset:self._offset + self._width], self._endian)
        if self._source == "channel":
            return channel_to_frequency(value)
        return value if frequency_band(value) else None

    def _validate_beacon_channel(self, frame: bytes, frequency: int) -> None:
        if self._check_beacon:
            try:
                beacon = extract_beacon_frequency(frame)
            except ValueError as exc:
                raise EthernetFrameError("channel_mismatch", str(exc)) from exc
            if beacon is not None and beacon != frequency:
                raise EthernetFrameError("channel_mismatch", "802.11 beacon channel does not match frame channel")

    def decode(self, packet: bytes) -> RadioFrame:
        if len(packet) < self.header_length + MIN_DOT11_FRAME_SIZE:
            raise EthernetFrameError("invalid_frame", "Ethernet radio frame too short")
        if packet[12:14] != self._ethertype:
            raise EthernetFrameError("unsupported_ethertype", "Unexpected EtherType for radio endpoint")
        header = packet[:self.header_length]
        frequency = self._header_frequency(header)
        if frequency is None:
            raise EthernetFrameError("unmapped_channel", "Unmapped Ethernet radio channel")

        if len(packet) + ETHERNET_METADATA_ENVELOPE_SIZE + len(self._tag) > MAX_FRAME_BODY_SIZE:
            raise EthernetFrameError("oversized", "Ethernet radio frame and header exceed managed vwifi size")
        frame = packet[self.header_length:]
        self._validate_beacon_channel(frame, frequency)
        return RadioFrame(
            frame, frequency, frame[10:16] if len(frame) >= 16 else b"\0" * 6,
            metadata=pack_ethernet_metadata(self._tag, header),
        )

    def encode(self, radio: RadioFrame) -> bytes:
        if self._source == "endpoint" and radio.frequency != self._endpoint_frequency:
            raise EthernetFrameError("channel_mismatch", "Radio frequency does not match endpoint channel")
        self._validate_beacon_channel(radio.frame, radio.frequency)

        extension = ethernet_metadata_payload(radio.metadata)
        if extension is not None and extension.startswith(self._tag):
            header = extension[len(self._tag):]
            if (
                len(header) != self.header_length
                or header[12:14] != self._ethertype
                or self._header_frequency(header) != radio.frequency
            ):
                raise EthernetFrameError("invalid_frame", "Invalid preserved Ethernet radio header")
            return header + radio.frame

        source = radio.frame[10:16] if len(radio.frame) >= 16 else radio.tx_mac
        if self._header is not None:
            header = bytearray(self._header)
        else:
            header = bytearray(self.header_length)
            header[:6] = b"\xff" * 6
            header[6:12] = source
        header[12:14] = self._ethertype
        if self._source != "endpoint":
            value = frequency_to_channel(radio.frequency) if self._source == "channel" else radio.frequency
            if value is None or value >= 1 << (8 * self._width):
                raise EthernetFrameError("unmapped_frequency", f"Unmapped frequency: {radio.frequency}")
            header[self._offset:self._offset + self._width] = value.to_bytes(self._width, self._endian)
        return b"".join((header, radio.frame))


async def read_qemu_stream_frame(
    reader: asyncio.StreamReader,
    *,
    max_size: int = MAX_STREAM_FRAME_SIZE,
) -> bytes:
    """Read one big-endian u32 length-prefixed Ethernet frame from a QEMU stream socket."""
    size, = PREFIX.unpack(await reader.readexactly(PREFIX.size))
    if size == 0 or size > max_size:
        raise ValueError("Invalid QEMU stream frame length")
    return await reader.readexactly(size)


def encode_qemu_stream_frame(payload: bytes) -> bytes:
    """Encode one Ethernet frame with a big-endian u32 length prefix for QEMU stream netdev."""
    if not 0 < len(payload) <= MAX_STREAM_FRAME_SIZE:
        raise ValueError("Invalid QEMU stream frame length")
    return PREFIX.pack(len(payload)) + payload
