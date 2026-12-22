# SPDX-License-Identifier: Apache-2.0
"""Run one guest attachment against a fresh wireless processor instance."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
import json
from pathlib import Path
from struct import Struct
from typing import Any

from app.services.mac_address import is_unicast_mac
from app.services.runtime.wifi_frames import encode_qemu_stream_frame, read_qemu_stream_frame
from app.services.runtime.wifi_wasm import MAX_EVENT_BYTES, Processor, load_module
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
from app.services.wireless_profiles import ROLES

_CONNECT, _GUEST, _MEDIUM, _TIMER, _DISCONNECT = range(1, 6)
_WRITE_GUEST, _SEND_AIR, _SET_READY, _ARM_TIMER = range(1, 5)
_RECORD = Struct("<BBH")
_AIR = Struct("<HhH")
_DELAY = Struct("<I")
_MAX_RECORDS = 32
_ETHERNET_HEADER = 14
_STARTUP_BUFFER_LIMIT = MAX_EVENT_BYTES + PREFIX.size
_WRITE_TIMEOUT_S = 1.0

Delivery = tuple[tuple[int, int], RadioFrame]


class _GuestReader(asyncio.StreamReader):
    def __init__(self, startup_failure: asyncio.Future[Exception]) -> None:
        super().__init__(limit=_STARTUP_BUFFER_LIMIT)
        self._startup_failure = startup_failure
        self._startup_bytes = 0

    def feed_data(self, data: bytes) -> None:
        if not self._startup_failure.done():
            self._startup_bytes += len(data)
            if self._startup_bytes > _STARTUP_BUFFER_LIMIT:
                self._startup_failure.set_result(ValueError("Wasm guest filled its startup buffer"))
                return
        super().feed_data(data)

    def feed_eof(self) -> None:
        # StreamReader.at_eof() stays false while startup data is buffered.
        if not self._startup_failure.done():
            self._startup_failure.set_result(EOFError("Wasm guest closed during startup"))
        super().feed_eof()

    def set_exception(self, exc: Exception) -> None:
        if not self._startup_failure.done():
            self._startup_failure.set_result(exc)
        super().set_exception(exc)


class WasmSession:
    def __init__(self, endpoint: dict[str, Any]) -> None:
        rules = endpoint["codec"]
        attachment = endpoint.get("attachment")
        if type(rules.get("abi")) is not int or rules["abi"] != 1:
            raise ValueError("Unsupported Wasm session ABI")
        ports = rules.get("ports")
        if attachment == "virtio-serial" and isinstance(ports, list) and 1 <= len(ports) <= 2:
            self.port_count = len(ports)
        elif attachment == "ethernet" and "ports" not in rules:
            self.port_count = 1
        else:
            raise ValueError("Invalid Wasm guest attachment")
        self._ethernet = attachment == "ethernet"
        role, mac = endpoint.get("role"), endpoint.get("mac")
        if not isinstance(role, str) or role not in ROLES or not isinstance(mac, str) or not is_unicast_mac(mac):
            raise ValueError("Invalid Wasm endpoint role or MAC")
        self._tx_mac = bytes.fromhex(mac.replace(":", ""))
        digest = rules.get("sha256")
        self._module = load_module(Path(endpoint["directory"]), endpoint["endpoint"], digest)
        self._metadata_tag = b"\x00wasm-v1\x00" + bytes.fromhex(digest)
        self._config = json.dumps(
            {"role": role, "mac": mac, "frequency": endpoint.get("frequency")}, separators=(",", ":"),
        ).encode("utf-8")
        self.startup_failure: asyncio.Future[Exception] = asyncio.get_running_loop().create_future()

    async def open_guest(self, path: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        loop = asyncio.get_running_loop()
        reader = _GuestReader(self.startup_failure)
        protocol = asyncio.StreamReaderProtocol(reader)
        transport, _ = await loop.create_unix_connection(lambda: protocol, path)
        return reader, asyncio.StreamWriter(transport, protocol, reader, loop)

    def check_startup(self) -> None:
        if self.startup_failure.done():
            raise self.startup_failure.result()

    def _decode_batch(self, batch: bytes) -> list[tuple[int, int, bytes | RadioFrame | int]]:
        records: list[tuple[int, int, bytes | RadioFrame | int]] = []
        start = 0
        while start < len(batch):
            if len(records) == _MAX_RECORDS or len(batch) - start < _RECORD.size:
                raise ValueError("Invalid Wasm output batch header or record count")
            op, port, size = _RECORD.unpack_from(batch, start)
            start += _RECORD.size
            end = start + size
            if end > len(batch) or port >= (self.port_count if op == _WRITE_GUEST else 1):
                raise ValueError("Invalid Wasm output record length or port")
            record: bytes | RadioFrame | int
            if op == _WRITE_GUEST:
                if size < (_ETHERNET_HEADER if self._ethernet else 1):
                    raise ValueError("Invalid Wasm guest packet length")
                data = batch[start:end]
                record = encode_qemu_stream_frame(data) if self._ethernet else data
            elif op == _SEND_AIR:
                if size < _AIR.size:
                    raise ValueError("Truncated Wasm air record")
                frequency, rssi, length = _AIR.unpack_from(batch, start)
                frame_start = start + _AIR.size
                frame_end = frame_start + length
                envelope_size = len(self._metadata_tag) + ETHERNET_METADATA_ENVELOPE_SIZE if frame_end < end else 0
                if (
                    not MIN_DOT11_FRAME_SIZE <= length <= size - _AIR.size
                    or size - _AIR.size + envelope_size > MAX_FRAME_BODY_SIZE
                    or not -128 <= rssi <= 127
                    or frequency_band(frequency) is None
                ):
                    raise ValueError("Invalid Wasm air record frequency, signal, or size")
                metadata = pack_ethernet_metadata(self._metadata_tag, batch[frame_end:end]) if envelope_size else b""
                record = RadioFrame(
                    batch[frame_start:frame_end], frequency, tx_mac=self._tx_mac, rssi=rssi, metadata=metadata,
                )
            elif op == _SET_READY and size == 1 and batch[start] in (0, 1):
                record = batch[start]
            elif op == _ARM_TIMER and size == _DELAY.size:
                (record,) = _DELAY.unpack_from(batch, start)
                if not 10 <= record <= 60_000:
                    raise ValueError("Wasm timer delay outside 10–60000 ms")
            else:
                raise ValueError("Invalid Wasm output operation or payload")
            records.append((op, port, record))
            start = end
        return records

    async def _read_guest(self, reader: asyncio.StreamReader) -> bytes:
        if self._ethernet:
            packet = await read_qemu_stream_frame(reader, max_size=MAX_EVENT_BYTES)
            if len(packet) < _ETHERNET_HEADER:
                raise ValueError("Truncated Ethernet packet for Wasm session")
            return packet
        packet = await reader.read(MAX_EVENT_BYTES)
        if not packet:
            raise EOFError("Wasm guest serial port closed")
        return packet

    def _medium_payload(self, radio: RadioFrame) -> bytes:
        metadata = ethernet_metadata_payload(radio.metadata)
        context = metadata[len(self._metadata_tag):] if metadata and metadata.startswith(self._metadata_tag) else b""
        return b"".join((_AIR.pack(radio.frequency, radio.rssi, len(radio.frame)), radio.frame, context))

    async def run(
        self,
        guests: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]],
        incoming: asyncio.Queue[Delivery],
        *,
        can_deliver: Callable[[tuple[int, int]], bool],
        medium_generation: Callable[[], int],
        submit_air: Callable[[RadioFrame, int], None],
        set_ready: Callable[[bool], None],
        delivered: Callable[[RadioFrame], None],
    ) -> None:
        loop = asyncio.get_running_loop()
        deadline = None
        pending: dict[asyncio.Task[bytes] | asyncio.Task[Delivery], tuple[int, int]] = {}

        self.check_startup()
        async with Processor(self._module) as proc:
            async def event(
                kind: int, port: int, payload: bytes = b"", delivery: Delivery | None = None,
            ) -> None:
                nonlocal deadline
                if delivery is not None:
                    if not can_deliver(delivery[0]):
                        return
                    payload = self._medium_payload(delivery[1])
                generation = medium_generation()
                batch = self._decode_batch(await proc.event(kind, port, payload))
                if kind == _CONNECT:
                    self.check_startup()
                    self.startup_failure.cancel()
                if delivery is not None and not can_deliver(delivery[0]):
                    return
                touched = set()
                for op, dest, data in batch:
                    if isinstance(data, bytes):
                        writer = guests[dest][1]
                        writer.write(data)
                        touched.add(writer)
                    elif isinstance(data, RadioFrame):
                        submit_air(data, generation)
                    elif op == _SET_READY:
                        set_ready(bool(data))
                    else:
                        deadline = loop.time() + data / 1000
                if touched:
                    async with asyncio.timeout(_WRITE_TIMEOUT_S):
                        for writer in touched:
                            await writer.drain()
                    if delivery is not None:
                        delivered(delivery[1])

            try:
                self.check_startup()
                await event(_CONNECT, 0, self._config)
                for port, (reader, _) in enumerate(guests):
                    pending[asyncio.create_task(self._read_guest(reader))] = (_GUEST, port)
                pending[asyncio.create_task(incoming.get())] = (_MEDIUM, 0)
                while True:
                    wait = None if deadline is None else deadline - loop.time()
                    if wait is not None and wait <= 0:
                        deadline = None
                        await event(_TIMER, 0)
                        continue
                    done, _ = await asyncio.wait(pending, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                    # If any port closed, discard the other completions from this session.
                    completions = [(pending[task], task.result()) for task in pending if task in done]
                    for task in done:
                        del pending[task]
                    for (kind, port), result in completions:
                        if kind == _GUEST:
                            assert isinstance(result, bytes)
                            await event(kind, port, result)
                            pending[asyncio.create_task(self._read_guest(guests[port][0]))] = (kind, port)
                        else:
                            assert isinstance(result, tuple)
                            await event(kind, port, delivery=result)
                            pending[asyncio.create_task(incoming.get())] = (kind, port)
            finally:
                set_ready(False)
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                with suppress(ValueError, RuntimeError):
                    await proc.event(_DISCONNECT, 0, b"")
