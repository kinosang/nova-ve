# SPDX-License-Identifier: Apache-2.0
"""Integration tests for stateful Wasm sessions over private UNIX sockets."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
import hashlib
from pathlib import Path
import socket
import struct
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from wasmtime import wat2wasm

from app.services.runtime.wifi_adapter import serve_endpoint
from app.services.runtime.wifi_wasm import Processor
from app.services.runtime.wifi_wire import RadioFrame, encode_frame


def _module(body: str, declarations: str = "") -> bytes:
    return bytes(wat2wasm(f'''(module
        (memory (export "memory") 1)
        (func (export "buffer") (result i32) i32.const 0)
        {declarations}
        (func (export "event") (param $kind i32) (param $port i32) (param $len i32)
          (result i32) {body}))'''))


class _SessionRig:
    def __init__(self, directory: Path, module: bytes, ports: list[str]) -> None:
        digest = hashlib.sha256(module).hexdigest()
        path = directory / f"radio.{digest}.wasm"
        path.write_bytes(module)
        path.chmod(0o600)
        self.endpoint = {
            "key": "1:radio", "transport": "wasm", "attachment": "virtio-serial",
            "directory": str(directory), "endpoint": "radio", "role": "ap", "receive": "guest",
            "mac": "02:aa:00:00:00:01",
            "codec": {"kind": "wasm", "abi": 1, "module": "radio.wasm", "ports": ports, "sha256": digest},
        }
        self.directory = directory
        self.stats = {}
        self.servers = []
        self.tasks = []
        self.writers = []
        self.medium_writers = asyncio.Queue()
        self.medium = SimpleNamespace(
            delivery_generation=1, is_ready=lambda _: True,
            connect=AsyncMock(side_effect=self._connect_medium),
            disconnect=AsyncMock(side_effect=self._disconnect_medium),
        )
        self.bridge_writer = None

    async def _connect_medium(self, key: str, *, frequency: int | None):
        bridge, peer = socket.socketpair()
        _, peer_writer = await asyncio.open_connection(sock=peer)
        self.writers.append(peer_writer)
        self.medium_writers.put_nowait(peer_writer)
        reader, self.bridge_writer = await asyncio.open_connection(sock=bridge)
        return reader, self.bridge_writer

    async def _disconnect_medium(self, key: str) -> None:
        self.bridge_writer.close()
        await self.bridge_writer.wait_closed()

    async def listen(self, port: int):
        accepted = asyncio.Queue()

        def accept(reader, writer):
            self.writers.append(writer)
            accepted.put_nowait((reader, writer))

        filename = "radio.sock" if port == 0 else f"radio.sock.{port}"
        self.servers.append(await asyncio.start_unix_server(accept, self.directory / filename))
        return accepted

    def launch(self):
        task = asyncio.create_task(serve_endpoint(self.endpoint, self.medium, self.stats, connect_delay=0.05))
        self.tasks.append(task)
        return task

    async def close(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for server in self.servers:
            server.close()
        for writer in self.writers:
            writer.close()
        for server in self.servers:
            await server.wait_closed()
        for writer in self.writers:
            with suppress(OSError):
                await writer.wait_closed()


@asynccontextmanager
async def _session(module: bytes, *ports: str) -> AsyncIterator[_SessionRig]:
    base = "/tmp" if Path("/tmp").is_dir() else None
    with tempfile.TemporaryDirectory(dir=base, prefix="nv-wasm-") as directory:
        rig = _SessionRig(Path(directory), module, list(ports))
        try:
            yield rig
        finally:
            await rig.close()


@pytest.mark.asyncio
async def test_two_serial_ports_activate_together_and_route_raw_bytes() -> None:
    module = _module('''
      local.get $kind i32.const 1 i32.eq if
        i32.const 4 i32.const 0 local.get $len memory.copy
        i32.const 0 i32.const 257 i32.store16
        i32.const 2 local.get $len i32.store16
        local.get $len i32.const 4 i32.add i32.const 65539 i32.store
        local.get $len i32.const 8 i32.add i32.const 1 i32.store8
        local.get $len i32.const 9 i32.add return
      end
      local.get $kind i32.const 2 i32.eq if
        i32.const 4 i32.const 0 local.get $len memory.copy
        i32.const 0 i32.const 1 i32.store8
        i32.const 1 i32.const 1 local.get $port i32.xor i32.store8
        i32.const 2 local.get $len i32.store16
        local.get $len i32.const 4 i32.add return
      end
      i32.const 0''')
    async with _session(module, "control", "frames") as rig, asyncio.timeout(5):
        port0 = await rig.listen(0)
        task = rig.launch()
        reader0, writer0 = await port0.get()
        assert rig.stats["transport"] is False
        writer0.write(b"\x00\xff")
        port1 = await rig.listen(1)
        reader1, writer1 = await port1.get()
        config = b'{"role":"ap","mac":"02:aa:00:00:00:01","frequency":null}'
        assert await reader1.readexactly(len(config) + 2) == config + b"\x00\xff"
        assert rig.stats["transport"] is True
        writer1.write(b"second")
        assert await reader0.readexactly(6) == b"second"
        writer1.close()
        with pytest.raises(EOFError):
            await task
        assert await reader0.read() == b""


def _startup_output_module() -> bytes:
    return _module('''
      local.get $kind i32.const 1 i32.eq if
        i32.const 0 i32.const 65539 i32.store
        i32.const 4 i32.const 1 i32.store8
        i32.const 5 i32.const 65537 i32.store
        i32.const 9 i32.const 33 i32.store8
        i32.const 10 return
      end
      i32.const 0''')


@pytest.mark.asyncio
async def test_buffered_serial_eof_stops_startup_before_second_port_is_available() -> None:
    async with _session(_startup_output_module(), "control", "frames") as rig, asyncio.timeout(5):
        port0 = await rig.listen(0)
        task = rig.launch()
        reader, writer = await port0.get()
        writer.write(b"buffered")
        writer.write_eof()
        with pytest.raises(EOFError):
            await task
        assert await reader.read() == b""
        assert rig.stats["transport"] is False


@pytest.mark.asyncio
async def test_serial_eof_during_connect_discards_ready_and_guest_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect_result = asyncio.Event()
    saw_eof = asyncio.Event()
    release = asyncio.Event()
    event = Processor.event
    feed_eof = asyncio.StreamReader.feed_eof

    async def hold_connect(self: Processor, kind: int, port: int, payload: bytes) -> bytes:
        result = await event(self, kind, port, payload)
        if kind == 1:
            connect_result.set()
            await release.wait()
        return result

    def note_eof(self: asyncio.StreamReader) -> None:
        feed_eof(self)
        saw_eof.set()

    monkeypatch.setattr(Processor, "event", hold_connect)
    monkeypatch.setattr(asyncio.StreamReader, "feed_eof", note_eof)
    async with _session(_startup_output_module(), "control", "frames") as rig, asyncio.timeout(5):
        port0 = await rig.listen(0)
        port1 = await rig.listen(1)
        task = rig.launch()
        reader, _ = await port0.get()
        _, closing_peer = await port1.get()
        await connect_result.wait()
        closing_peer.write(b"buffered")
        closing_peer.write_eof()
        await saw_eof.wait()
        release.set()
        with pytest.raises(EOFError):
            await task
        assert await reader.read() == b""
        assert rig.stats["transport"] is False


@pytest.mark.asyncio
async def test_timer_replacement_is_one_shot_and_readiness_gates_medium() -> None:
    module = _module('''
      local.get $kind i32.const 1 i32.eq if
        i32.const 0 i32.const 65537 i32.store
        i32.const 4 i32.const 63 i32.store8
        i32.const 5 return
      end
      local.get $kind i32.const 2 i32.eq if
        i32.const 0 i32.const 262148 i32.store
        i32.const 4 i32.const 50 i32.store
        i32.const 8 i32.const 262148 i32.store
        i32.const 12 i32.const 10 i32.store
        i32.const 16 return
      end
      local.get $kind i32.const 4 i32.eq if
        i32.const 0 i32.const 65539 i32.store
        i32.const 4 i32.const 1 i32.store8
        i32.const 5 i32.const 65537 i32.store
        i32.const 9 i32.const 84 i32.store8
        i32.const 10 return
      end
      local.get $kind i32.const 3 i32.eq if
        i32.const 0 i32.const 65537 i32.store
        i32.const 4 i32.const 82 i32.store8
        i32.const 5 return
      end
      i32.const 0''')
    async with _session(module, "control") as rig, asyncio.timeout(5):
        port = await rig.listen(0)
        rig.launch()
        medium = await rig.medium_writers.get()
        reader, writer = await port.get()
        assert await reader.readexactly(1) == b"?"
        assert rig.stats["transport"] is False
        frame = encode_frame(RadioFrame(b"\xd4\0\0\0\xff\xff\xff\xff\xff\xff", 2412, rssi=-47))
        medium.write(frame)
        async with asyncio.timeout(1):
            while rig.stats["drops"].get("guest_not_ready") != 1:
                await asyncio.sleep(0.01)
        writer.write(b"start")
        assert await reader.readexactly(1) == b"T"
        assert rig.stats["transport"] is True
        medium.write(frame)
        assert await reader.readexactly(1) == b"R"
        assert rig.stats["frames"] == 1
        assert rig.stats["signal_dbm"] == -47
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(reader.readexactly(1), timeout=0.1)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_tail", [
    b"\x01",                          # truncated header
    b"\x01\x00\x02\x00x",            # truncated body
    b"\x01\x01\x01\x00x",            # absent guest port
    b"\x03\x01\x01\x00\x01",         # non-guest operation on port 1
    b"\x03\x00\x01\x00\x02",         # invalid readiness value
    b"\x04\x00\x04\x00\x09\0\0\0",   # timer below minimum
    b"\x04\x00\x04\x00\x61\xea\0\0", # timer above maximum
    b"\x05\x00\x00\x00",             # unknown operation
    b"\x01\x00\x01\x00x" * 32,        # overall batch above the record limit
    struct.pack("<BBHHhH", 2, 0, 16, 5901, -30, 10) + bytes(10),
    struct.pack("<BBHHhH", 2, 0, 16, 2412, -129, 10) + bytes(10),
    struct.pack("<BBHHhH", 2, 0, 16, 2412, -30, 11) + bytes(10),
    struct.pack("<BBHHhH", 2, 0, 8198, 2412, -30, 10) + bytes(8192),
])
async def test_invalid_wasm_batch_never_delivers_valid_prefix(invalid_tail: bytes) -> None:
    batch = b"\x01\x00\x01\x00x" + invalid_tail
    wat_bytes = "".join(f"\\{byte:02x}" for byte in batch)
    module = _module(f'''
      local.get $kind i32.const 1 i32.eq if
        i32.const 0 i32.const 1024 i32.const {len(batch)} memory.copy
        i32.const {len(batch)} return
      end
      i32.const 0''', f'(data (i32.const 1024) "{wat_bytes}")')
    async with _session(module, "control") as rig, asyncio.timeout(5):
        port = await rig.listen(0)
        task = rig.launch()
        reader, _ = await port.get()
        with pytest.raises(ValueError, match="Wasm"):
            await task
        assert await reader.read() == b""
        assert rig.stats["transport"] is False


@pytest.mark.asyncio
async def test_reconnect_creates_a_fresh_wasm_instance() -> None:
    module = _module('''
      local.get $kind i32.const 5 i32.eq if
        i32.const 0 i32.const 65537 i32.store
        i32.const 4 i32.const 255 i32.store8
        i32.const 5 return
      end
      global.get $count i32.const 1 i32.add global.set $count
      i32.const 0 i32.const 65537 i32.store
      i32.const 4 global.get $count i32.store8
      i32.const 5''', '(global $count (mut i32) (i32.const 0))')
    async with _session(module, "control") as rig, asyncio.timeout(5):
        port = await rig.listen(0)
        for _ in range(2):
            task = rig.launch()
            reader, writer = await port.get()
            assert await reader.readexactly(1) == b"\x01"
            writer.write(b"ping")
            assert await reader.readexactly(1) == b"\x02"
            writer.write_eof()
            with pytest.raises(EOFError):
                await task
            assert await reader.read() == b""
