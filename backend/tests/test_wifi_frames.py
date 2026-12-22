# SPDX-License-Identifier: Apache-2.0
"""Unit tests for native and managed vwifi framing and Ethernet encapsulation."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import struct

import pytest

from app.services.runtime.wifi_frames import (
    EthernetCodec,
    EthernetFrameError,
    encode_qemu_stream_frame,
    read_qemu_stream_frame,
)
from app.services.runtime.wifi_wire import RadioFrame, decode_frame, encode_frame, read_frame


_BEACON = bytes.fromhex("80000000 ffffffffffff 020000000001 020000000001 1000") + bytes(12)
_ETHERNET_HEADER = bytes.fromhex("ffffffffffff 020000000001 88b5")
_FIXED_RULES = {
    "kind": "ethernet", "format": "fixed-test", "ethertype": 0x88B5, "header_length": 14,
    "frequency": {"source": "endpoint"}, "check_beacon": True,
}


def test_wire_matches_upstream_offsets_and_managed_version() -> None:
    frame = _BEACON[:24]
    radio = RadioFrame(
        frame, 5180, tx_mac=bytes.fromhex("021122334455"), rssi=-63, rate=0x83,
        tsf=0x0123456789ABCDEF, flags=0x04030201, channel_flags=0x82,
        bond_frequency=5200, center_freq1=5210, center_freq2=5530,
    )
    native_header = bytes.fromhex(
        "56574946 0200 1800 021122334455 83 c1 efcdab89 67452301 "
        "01020304 3c14 8200 5014 5a14 9a15 0000"
    )
    managed_header = native_header[:4] + b"\x01\x80" + native_header[6:]
    for native, header in ((True, native_header), (False, managed_header)):
        assert encode_frame(radio, native=native) == b"\0\0\0\x40" + header + frame
        assert decode_frame(header + frame, native=native) == radio
        with pytest.raises(ValueError, match="version"):
            decode_frame(header + frame, native=not native)


@pytest.mark.parametrize(
    ("frequency", "flags", "bond", "center1", "center2"),
    [
        (2412, 0x02, 0, 0, 0),
        (5180, 0x01, 0, 0, 0),
        (2412, 0x03, 0, 0, 0),
        (5955, 0x02, 0, 0, 0),
        (2412, 0x01, 5180, 0, 0),
        (5180, 0x22, 0, 5955, 0),
        (5180, 0x82, 0, 5210, 2437),
    ],
)
def test_managed_wire_rejects_conflicting_channel_declarations(
    frequency: int, flags: int, bond: int, center1: int, center2: int,
) -> None:
    frame = RadioFrame(
        _BEACON, frequency, channel_flags=flags,
        bond_frequency=bond, center_freq1=center1, center_freq2=center2,
    )
    with pytest.raises(ValueError, match="channel"):
        encode_frame(frame)

    native = encode_frame(frame, native=True)[4:]
    managed = native[:4] + b"\x01\x80" + native[6:]
    with pytest.raises(ValueError, match="channel"):
        decode_frame(managed)


def test_managed_wire_accepts_qemu_band_only_and_unflagged_6ghz() -> None:
    for frame in (RadioFrame(_BEACON, 2412, channel_flags=1), RadioFrame(_BEACON, 5955)):
        assert decode_frame(encode_frame(frame)[4:]) == frame


def test_managed_wire_counts_ethernet_header_toward_shared_limit() -> None:
    codec = EthernetCodec(_FIXED_RULES, 2437)
    frame = b"\x08\x00" + bytes(8140)
    radio = codec.decode(_ETHERNET_HEADER + frame)
    wire = encode_frame(radio)
    assert wire[:4] == b"\0\0\x20\x28"
    assert wire[42:44] == b"\x32\0"
    assert wire[-14:] == _ETHERNET_HEADER
    assert codec.encode(decode_frame(wire[4:])) == _ETHERNET_HEADER + frame
    with pytest.raises(ValueError, match="size"):
        encode_frame(replace(radio, frame=frame + b"\0"))

    native_wire = encode_frame(replace(radio, frame=frame + bytes(50)), native=True)
    assert native_wire[:4] == b"\0\0\x20\x28"
    assert native_wire[42:44] == b"\0\0"
    assert decode_frame(native_wire[4:], native=True).metadata == b""


@pytest.mark.parametrize("metadata", [b"\x02", b"\xff\x01\0\0", b"\x02\x02\0\0", b"\x02\x01\x01\0"])
def test_wire_rejects_invalid_metadata_envelope(metadata: bytes) -> None:
    radio = RadioFrame(_BEACON, 2437)
    with pytest.raises(ValueError, match="metadata"):
        encode_frame(replace(radio, metadata=metadata))
    payload = encode_frame(radio)[4:]
    payload = payload[:38] + struct.pack("<H", len(metadata)) + payload[40:] + metadata
    with pytest.raises(ValueError, match="metadata"):
        decode_frame(payload)


def test_wire_rejects_wrong_magic_lengths_and_native_reserved_bytes() -> None:
    radio = RadioFrame(_BEACON, 2437)
    payload = encode_frame(radio)[4:]
    with pytest.raises(ValueError, match="magic"):
        decode_frame(b"\0" + payload[1:])
    for invalid in (payload[:39], payload[:-1], payload + b"\0"):
        with pytest.raises(ValueError, match="length"):
            decode_frame(invalid)
    native = encode_frame(radio, native=True)[4:]
    with pytest.raises(ValueError, match="reserved"):
        decode_frame(native[:38] + b"\x01\0" + native[40:], native=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("size", "native"), [(39, False), (8233, False), (8233, True)])
async def test_wire_checks_prefix_before_waiting_for_body(size: int, native: bool) -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(struct.pack("!I", size))
    with pytest.raises(ValueError, match="length"):
        await asyncio.wait_for(read_frame(reader, native=native), timeout=1)


@pytest.mark.asyncio
async def test_wire_reports_eof_inside_a_packet() -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(b"\0\0\0\x40" + bytes(63))
    reader.feed_eof()
    with pytest.raises(asyncio.IncompleteReadError):
        await read_frame(reader)


def test_ethernet_preserves_only_matching_header_rules() -> None:
    template = bytes.fromhex("00112233445566778899aabb88b500000000")
    rules = {
        "kind": "ethernet", "format": "custom-mhz", "ethertype": 0x88B5, "header_length": 18,
        "frequency": {"source": "mhz", "offset": 14, "size": 2, "endian": "big"},
        "check_beacon": False, "header_hex": template.hex(),
    }
    original = bytes.fromhex("aabbccddeeff00112233445588b516437788") + _BEACON
    codec = EthernetCodec(rules, None)
    decoded = codec.decode(original)
    assert (decoded.frame, decoded.frequency, decoded.tx_mac) == (
        _BEACON, 5699, bytes.fromhex("020000000001"),
    )
    assert codec.encode(decoded) == original
    incompatible = EthernetCodec({
        **rules, "frequency": {"source": "mhz", "offset": 16, "size": 2, "endian": "little"},
    }, None)
    assert incompatible.encode(decoded) == template[:16] + b"\x43\x16" + _BEACON
    with pytest.raises(EthernetFrameError, match="Invalid preserved Ethernet radio header"):
        codec.encode(replace(decoded, frequency=5745))


def test_ethernet_channel_field_translates_both_directions() -> None:
    codec = EthernetCodec({
        **_FIXED_RULES, "header_length": 15,
        "frequency": {"source": "channel", "offset": 14, "size": 1, "endian": "little"},
        "check_beacon": False,
    }, None)
    packet = _ETHERNET_HEADER + bytes([149]) + _BEACON
    assert codec.decode(packet).frequency == 5745
    assert codec.encode(RadioFrame(_BEACON, 5745)) == packet
    with pytest.raises(EthernetFrameError, match="Unmapped frequency"):
        codec.encode(RadioFrame(_BEACON, 5955))
    with pytest.raises(EthernetFrameError, match="Unmapped Ethernet radio channel"):
        codec.decode(_ETHERNET_HEADER + b"\0" + _BEACON)


def test_fixed_ethernet_codec_requires_a_mapped_channel() -> None:
    with pytest.raises(ValueError, match="channel"):
        EthernetCodec(_FIXED_RULES, 2413)


@pytest.mark.parametrize("frequency", [2412, 2413, 5180])
def test_fixed_ethernet_codec_rejects_mismatched_receive_frequency(frequency: int) -> None:
    codec = EthernetCodec(_FIXED_RULES, 2437)
    with pytest.raises(EthernetFrameError, match="endpoint channel"):
        codec.encode(RadioFrame(_BEACON, frequency))


@pytest.mark.parametrize("subtype", [b"\x80", b"\x50"])
def test_ethernet_checks_beacon_and_probe_response_ds_and_ht_channels(subtype: bytes) -> None:
    codec = EthernetCodec(_FIXED_RULES, 2437)
    frame = subtype + _BEACON[1:]
    ds6 = bytes([3, 1, 6])
    ht6 = bytes([61, 22, 6]) + bytes(21)
    ht11 = bytes([61, 22, 11]) + bytes(21)
    packet = _ETHERNET_HEADER + frame + ds6 + ht6
    assert codec.decode(packet).frame == frame + ds6 + ht6
    assert codec.encode(RadioFrame(frame + ds6 + ht6, 2437)) == packet

    for ies, message in (
        (ht11, "beacon channel"),
        (ds6 + ht11, "Contradictory beacon channel"),
        (bytes([3, 1, 149]), "DS Parameter Set channel"),
        (bytes([3, 2, 6, 0]), "DS Parameter Set IE length"),
        (bytes([61, 1, 6]), "HT Operation IE length"),
        (bytes([61, 22, 6]), "Truncated beacon information element"),
        (bytes([0]), "Truncated beacon information element header"),
    ):
        with pytest.raises(EthernetFrameError, match=message):
            codec.decode(_ETHERNET_HEADER + frame + ies)
    with pytest.raises(EthernetFrameError, match="beacon channel"):
        codec.encode(RadioFrame(frame + ht11, 2437))
    with pytest.raises(EthernetFrameError, match="Truncated beacon fixed fields"):
        codec.decode(_ETHERNET_HEADER + frame[:-1])


def test_ethernet_ignores_channel_ies_when_check_disabled() -> None:
    frame = _BEACON + bytes([3, 1, 11])
    codec = EthernetCodec({**_FIXED_RULES, "check_beacon": False}, 2437)
    assert codec.decode(_ETHERNET_HEADER + frame).frame == frame
    assert codec.encode(RadioFrame(frame, 2437)) == _ETHERNET_HEADER + frame


def test_ethernet_keeps_authentication_body_opaque() -> None:
    frame = bytes.fromhex("b0000000 ffffffffffff 020000000001 020000000001 2000 000001000000") + bytes(16)
    codec = EthernetCodec(_FIXED_RULES, 2437)
    packet = _ETHERNET_HEADER + frame
    assert codec.decode(packet).frame == frame
    assert codec.encode(RadioFrame(frame, 2437)) == packet


@pytest.mark.parametrize(
    ("packet", "reason"),
    [
        (_ETHERNET_HEADER + b"\0" * 9, "invalid_frame"),
        (_ETHERNET_HEADER[:12] + b"\x88\xb6" + _BEACON, "unsupported_ethertype"),
        (_ETHERNET_HEADER + b"\x08\0" + bytes(8141), "oversized"),
    ],
)
def test_ethernet_rejects_invalid_packets(packet: bytes, reason: str) -> None:
    codec = EthernetCodec(_FIXED_RULES, 2437)
    with pytest.raises(EthernetFrameError) as error:
        codec.decode(packet)
    assert error.value.reason == reason


@pytest.mark.asyncio
async def test_qemu_stream_reads_exactly_one_packet_at_a_time() -> None:
    packet = _ETHERNET_HEADER + _BEACON
    framed = encode_qemu_stream_frame(packet)
    assert framed == b"\0\0\0\x32" + packet
    reader = asyncio.StreamReader()
    reader.feed_data(framed + b"\0\0\0\x04test")
    assert await read_qemu_stream_frame(reader) == packet
    assert await read_qemu_stream_frame(reader) == b"test"


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [0, 65537])
async def test_qemu_stream_rejects_invalid_prefix_before_waiting_for_body(size: int) -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(struct.pack("!I", size))
    with pytest.raises(ValueError, match="length"):
        await asyncio.wait_for(read_qemu_stream_frame(reader), timeout=1)
