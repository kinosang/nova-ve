# SPDX-License-Identifier: Apache-2.0

import asyncio
import re
import struct
from dataclasses import dataclass

PREFIX = struct.Struct("!I")
MAX_FRAME_BODY_SIZE = 8192
MIN_DOT11_FRAME_SIZE = 10
ETHERNET_METADATA_ENVELOPE_SIZE = 4

_ENVELOPE = struct.Struct("<4sHH6sBbQI6H")
_METADATA = struct.Struct("<2sH")
_METADATA_KIND = b"\x02\x01"
_MAGIC = b"VWIF"
_NATIVE = 2
_MANAGED = 32769
_MIN_PAYLOAD = _ENVELOPE.size + MIN_DOT11_FRAME_SIZE
_MAX_PAYLOAD = _ENVELOPE.size + MAX_FRAME_BODY_SIZE
_BAND_CODES = {"2.4ghz": 1, "5ghz": 2, "6ghz": 0}


@dataclass(frozen=True, slots=True)
class RadioFrame:
    frame: bytes
    frequency: int
    tx_mac: bytes = b"\x00" * 6
    rssi: int = -30
    rate: int = 11
    tsf: int = 0
    flags: int = 0
    channel_flags: int = 0
    bond_frequency: int = 0
    center_freq1: int = 0
    center_freq2: int = 0
    metadata: bytes = b""


class FramePayloadError(ValueError):
    pass


def frequency_band(frequency: int) -> str | None:
    if 2400 <= frequency <= 2500:
        return "2.4ghz"
    if 5000 <= frequency <= 5900:
        return "5ghz"
    if 5925 <= frequency <= 7125:
        return "6ghz"
    return None


def _validate_channel(frequency: int, channel_flags: int, *additional: int) -> None:
    band = frequency_band(frequency)
    if band is None or any(other and frequency_band(other) != band for other in additional):
        raise ValueError("invalid channel frequency band")
    band_bits = channel_flags & 3
    if band_bits and band_bits != _BAND_CODES[band]:
        raise ValueError("channel flags do not match the frequency band")


def _validate_metadata(metadata: bytes) -> None:
    if not metadata:
        return
    if len(metadata) <= ETHERNET_METADATA_ENVELOPE_SIZE:
        raise ValueError("invalid metadata length")
    kind, length = _METADATA.unpack_from(metadata)
    if kind != _METADATA_KIND:
        raise ValueError("invalid metadata kind")
    if length != len(metadata) - ETHERNET_METADATA_ENVELOPE_SIZE:
        raise ValueError("invalid metadata length")


def pack_ethernet_metadata(tag: bytes, header: bytes) -> bytes:
    length = len(tag) + len(header)
    if not tag or length > 0xFFFF:
        raise ValueError("invalid metadata tag or length")
    return b"".join((_METADATA.pack(_METADATA_KIND, length), tag, header))


def ethernet_metadata_payload(metadata: bytes) -> bytes | None:
    _validate_metadata(metadata)
    return metadata[ETHERNET_METADATA_ENVELOPE_SIZE:] if metadata else None


def encode_frame(frame: RadioFrame, *, native: bool = False) -> bytes:
    metadata = b"" if native else frame.metadata
    length = len(frame.frame)
    body_size = length + len(metadata)
    if body_size > MAX_FRAME_BODY_SIZE:
        raise ValueError("frame body size exceeds the maximum")
    if length < MIN_DOT11_FRAME_SIZE:
        raise ValueError("802.11 frame length is too short")
    if len(frame.tx_mac) != 6:
        raise ValueError("sender length must be six bytes")
    if not native:
        _validate_metadata(metadata)
        _validate_channel(
            frame.frequency, frame.channel_flags, frame.bond_frequency,
            frame.center_freq1, frame.center_freq2,
        )
    try:
        envelope = _ENVELOPE.pack(
            _MAGIC, _NATIVE if native else _MANAGED, length, frame.tx_mac,
            frame.rate, frame.rssi, frame.tsf, frame.flags, frame.frequency,
            frame.channel_flags, frame.bond_frequency, frame.center_freq1,
            frame.center_freq2, len(metadata),
        )
    except struct.error:
        raise ValueError("invalid envelope field value") from None
    return b"".join((PREFIX.pack(_ENVELOPE.size + body_size), envelope, frame.frame, metadata))


def decode_frame(payload: bytes, *, native: bool = False) -> RadioFrame:
    if not _MIN_PAYLOAD <= len(payload) <= _MAX_PAYLOAD:
        raise ValueError("invalid frame payload length")
    (
        magic, version, length, sender, rate, rssi, tsf, flags, frequency,
        channel_flags, bond_frequency, center_freq1, center_freq2, extent,
    ) = _ENVELOPE.unpack_from(payload)
    if magic != _MAGIC:
        raise ValueError("invalid frame magic")
    if version != (_NATIVE if native else _MANAGED):
        raise ValueError("invalid frame version")
    if native and extent:
        raise ValueError("reserved native extent length must be zero")
    frame_end = _ENVELOPE.size + length
    if length < MIN_DOT11_FRAME_SIZE or frame_end + extent != len(payload):
        raise ValueError("invalid declared frame or metadata length")
    metadata = payload[frame_end:]
    if not native:
        _validate_metadata(metadata)
        _validate_channel(frequency, channel_flags, bond_frequency, center_freq1, center_freq2)
    return RadioFrame(
        frame=payload[_ENVELOPE.size:frame_end], frequency=frequency,
        tx_mac=sender, rssi=rssi, rate=rate, tsf=tsf, flags=flags,
        channel_flags=channel_flags, bond_frequency=bond_frequency,
        center_freq1=center_freq1, center_freq2=center_freq2, metadata=metadata,
    )


async def read_frame(reader: asyncio.StreamReader, *, native: bool = False) -> RadioFrame:
    (length,) = PREFIX.unpack(await reader.readexactly(PREFIX.size))
    if length > _MAX_PAYLOAD or (not native and length < _MIN_PAYLOAD):
        raise ValueError("invalid frame prefix length")
    payload = await reader.readexactly(length)
    try:
        return decode_frame(payload, native=native)
    except ValueError as exc:
        raise FramePayloadError(str(exc)) from exc


async def read_native_hello(reader: asyncio.StreamReader, endpoint: str) -> None:
    (length,) = PREFIX.unpack(await reader.readexactly(PREFIX.size))
    if not 6 <= length <= 36:
        raise ValueError("invalid native hello length")
    hello = await reader.readexactly(length)
    if hello[:4] != b"VWIR":
        raise ValueError("invalid native hello magic")
    if hello[-1] != 0:
        raise ValueError("invalid native hello terminator")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,31}", endpoint) or hello[4:-1] != endpoint.encode("ascii"):
        raise ValueError("invalid native hello endpoint")
