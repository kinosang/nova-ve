# SPDX-License-Identifier: Apache-2.0
"""Integration tests for wifi_adapter over UNIX sockets and loopback TCP."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
import hashlib
from pathlib import Path
import socket
import struct
import tempfile
from typing import Any

import pytest
from wasmtime import wat2wasm

from app.services.runtime.wifi_adapter import _close_writer, serve_endpoint
from app.services.runtime.wifi_frames import (
    EthernetCodec,
    encode_qemu_stream_frame,
    read_qemu_stream_frame,
)
from app.services.runtime.wifi_medium import MediumUnavailableError
from app.services.runtime.wifi_wire import RadioFrame, encode_frame, read_frame


_FIXED_CODEC = {
    "kind": "ethernet", "format": "fixed-test", "ethertype": 0x88B5, "header_length": 14,
    "frequency": {"source": "endpoint"}, "check_beacon": True,
}
_CHANNEL_CODEC = {
    "kind": "ethernet", "format": "channel-test", "ethertype": 0x88B6, "header_length": 17,
    "frequency": {"source": "channel", "offset": 14, "size": 1, "endian": "little"},
    "check_beacon": True,
}


def _short_tmp_dir() -> tempfile.TemporaryDirectory[str]:
    base = "/tmp" if Path("/tmp").is_dir() else None
    return tempfile.TemporaryDirectory(dir=base, prefix="nv-wifi-")


def _sample_beacon(bssid: bytes, seq: int = 0x0120) -> bytes:
    return (
        bytes.fromhex("80000000ffffffffffff")
        + bssid
        + bssid
        + struct.pack("<H", seq)
        + bytes(12)
    )


class _LoopbackVwifiServer:
    """In-process relay exercising the managed wire between live streams."""

    def __init__(self, rx_level: int = -44) -> None:
        self.rx_level = rx_level
        self.clients: list[asyncio.StreamWriter] = []
        self.received_from_clients: list[RadioFrame] = []
        self.server: asyncio.AbstractServer | None = None
        self.port: int = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for writer in list(self.clients):
            with suppress(OSError):
                writer.close()
        self.clients.clear()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    async def _handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self.clients.append(writer)
        try:
            while True:
                frame = await read_frame(reader)
                self.received_from_clients.append(frame)
                framed = encode_frame(replace(frame, rssi=self.rx_level))
                for peer in list(self.clients):
                    if peer is not writer:
                        peer.write(framed)
                        await peer.drain()
        except (asyncio.IncompleteReadError, OSError):
            pass
        finally:
            if writer in self.clients:
                self.clients.remove(writer)
            with suppress(OSError):
                writer.close()


class _LoopbackMedium:
    """Test Medium double backed by real loopback TCP connections."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.ready: dict[str, bool] = {}
        self.writers: dict[str, asyncio.StreamWriter] = {}
        self.disconnected: list[str] = []
        self.frequencies: dict[str, int | None] = {}
        self._delivery_generation = 0

    @property
    def delivery_generation(self) -> int:
        return self._delivery_generation

    def bump_generation(self) -> int:
        self._delivery_generation += 1
        return self._delivery_generation

    def is_ready(self, key: str) -> bool:
        return self.ready.get(key, True)

    async def connect(
        self, key: str, *, frequency: int | None,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        self.frequencies[key] = frequency
        self._delivery_generation += 1
        try:
            reader, writer = await asyncio.open_connection(self.host, self.port)
        except OSError as exc:
            raise MediumUnavailableError(f"vwifi unavailable: {exc}") from exc
        self.writers[key] = writer
        return reader, writer

    async def disconnect(self, key: str) -> None:
        self.disconnected.append(key)
        writer = self.writers.pop(key, None)
        if writer is not None:
            with suppress(OSError):
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)


async def _wait_until(predicate: Any, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("Timed out waiting for condition")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_ethernet_relay_preserves_matching_headers_and_rebuilds_foreign_headers() -> None:
    relay = _LoopbackVwifiServer(rx_level=-55)
    await relay.start()
    medium = _LoopbackMedium("127.0.0.1", relay.port)
    with _short_tmp_dir() as tmp:
        peers = {}
        listeners = []
        tasks = []
        try:
            for key, codec, frequency in (
                ("sender", _CHANNEL_CODEC, None),
                ("matching", _CHANNEL_CODEC, None),
                ("fixed", _FIXED_CODEC, 5745),
            ):
                directory = Path(tmp) / key
                directory.mkdir()
                opened = asyncio.Queue()
                listeners.append(await asyncio.start_unix_server(
                    lambda r, w, opened=opened: opened.put_nowait((r, w)),
                    directory / "radio0.sock",
                ))
                stats: dict[str, Any] = {}
                tasks.append(asyncio.create_task(serve_endpoint({
                    "key": key, "transport": "ethernet", "codec": codec,
                    "receive": "fixed" if frequency else "guest", "frequency": frequency,
                    "directory": str(directory), "endpoint": "radio0",
                }, medium, stats, connect_delay=0.01)))
                reader, writer = await asyncio.wait_for(opened.get(), timeout=1)
                peers[key] = reader, writer, stats
                await _wait_until(lambda: stats["transport"])

            beacon = _sample_beacon(bytes.fromhex("020000000001"), seq=0x0340)
            original_header = bytes.fromhex("0a0000000001 0a0000000002 88b6 95 1234")
            fixed_header = bytes.fromhex("ffffffffffff 020000000001 88b5")
            sender_reader, sender_writer, sender_stats = peers["sender"]
            sender_writer.write(encode_qemu_stream_frame(original_header + beacon))
            await sender_writer.drain()

            matching_reader, _, matching_stats = peers["matching"]
            fixed_reader, fixed_writer, _ = peers["fixed"]
            assert await asyncio.wait_for(read_qemu_stream_frame(matching_reader), timeout=1) == original_header + beacon
            assert await asyncio.wait_for(read_qemu_stream_frame(fixed_reader), timeout=1) == fixed_header + beacon
            assert matching_stats["signal_dbm"] == -55
            assert medium.frequencies == {"sender": None, "matching": None, "fixed": 5745}

            fixed_writer.write(encode_qemu_stream_frame(fixed_header + beacon))
            await fixed_writer.drain()
            sender_header = bytes.fromhex("ffffffffffff 020000000001 88b6 95 0000")
            assert await asyncio.wait_for(read_qemu_stream_frame(sender_reader), timeout=1) == sender_header + beacon
            assert sender_stats["signal_dbm"] == -55
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for _, writer, _ in peers.values():
                writer.close()
                await writer.wait_closed()
            for listener in listeners:
                listener.close()
                await listener.wait_closed()
            await relay.stop()


@pytest.mark.asyncio
async def test_guest_close_aborts_when_peer_does_not_drain() -> None:
    local, peer = socket.socketpair()
    peer.setblocking(False)
    local.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
    _, writer = await asyncio.open_connection(sock=local)
    try:
        data = b"x" * (256 * 1024)
        writer.write(data)
        assert writer.transport.get_write_buffer_size() > 0
        await _close_writer(writer)
        assert writer.transport.get_write_buffer_size() == 0

        total = 0
        loop = asyncio.get_running_loop()
        async with asyncio.timeout(2):
            while received := await loop.sock_recv(peer, 4096):
                total += len(received)
        assert total < len(data)
    finally:
        writer.transport.abort()
        peer.close()


class _SlowStreamWriter:
    """Proxy wrapping a real StreamWriter so drain() stalls deterministically in tests."""

    def __init__(self, inner: asyncio.StreamWriter, gate: asyncio.Event) -> None:
        self._inner = inner
        self._gate = gate

    def write(self, data: bytes) -> None:
        self._inner.write(data)

    async def drain(self) -> None:
        await self._gate.wait()
        await self._inner.drain()

    def close(self) -> None:
        self._inner.close()

    async def wait_closed(self) -> None:
        await self._inner.wait_closed()


@pytest.mark.asyncio
async def test_slow_receiver_drops_without_blocking_fast_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _LoopbackVwifiServer(rx_level=-36)
    await server.start()
    medium = _LoopbackMedium("127.0.0.1", server.port)
    slow_gate = asyncio.Event()
    real_open_unix = asyncio.open_unix_connection

    async def gated_open_unix(path: str, *args: Any, **kwargs: Any) -> Any:
        reader, writer = await real_open_unix(path, *args, **kwargs)
        if Path(path).parent.name == "slow":
            return reader, _SlowStreamWriter(writer, slow_gate)
        return reader, writer

    monkeypatch.setattr(asyncio, "open_unix_connection", gated_open_unix)

    with _short_tmp_dir() as tmp:
        root = Path(tmp)
        for name in ("tx", "fast", "slow"):
            (root / name).mkdir()

        conns: dict[str, list[tuple[asyncio.StreamReader, asyncio.StreamWriter]]] = {
            "tx": [],
            "fast": [],
            "slow": [],
        }
        srvs = [
            await asyncio.start_unix_server(
                lambda r, w, k=k: conns[k].append((r, w)),
                str(root / k / "radio0.sock"),
            )
            for k in ("tx", "fast", "slow")
        ]

        tx_stats: dict[str, Any] = {}
        fast_stats: dict[str, Any] = {}
        slow_stats: dict[str, Any] = {}

        tx_task = asyncio.create_task(
            serve_endpoint(
                {
                    "key": "1:radio0",
                    "transport": "ethernet",
                    "codec": _FIXED_CODEC,
                    "receive": "fixed",
                    "directory": str(root / "tx"),
                    "endpoint": "radio0",
                    "frequency": 2437,
                },
                medium,
                tx_stats,
                connect_delay=0.01,
            )
        )
        fast_task = asyncio.create_task(
            serve_endpoint(
                {
                    "key": "2:radio0",
                    "transport": "ethernet",
                    "codec": _FIXED_CODEC,
                    "receive": "fixed",
                    "directory": str(root / "fast"),
                    "endpoint": "radio0",
                    "frequency": 2437,
                },
                medium,
                fast_stats,
                connect_delay=0.01,
                queue_maxsize=256,
            )
        )
        slow_task = asyncio.create_task(
            serve_endpoint(
                {
                    "key": "3:radio0",
                    "transport": "ethernet",
                    "codec": _FIXED_CODEC,
                    "receive": "fixed",
                    "directory": str(root / "slow"),
                    "endpoint": "radio0",
                    "frequency": 2437,
                },
                medium,
                slow_stats,
                connect_delay=0.01,
                queue_maxsize=2,
            )
        )

        try:
            await _wait_until(
                lambda: tx_stats.get("transport")
                and fast_stats.get("transport")
                and slow_stats.get("transport")
            )
            await _wait_until(lambda: all(conns.values()))

            _, tx_w = conns["tx"][0]
            fast_r, _ = conns["fast"][0]

            frame = _sample_beacon(bytes.fromhex("020000000001"))
            pkt = (b"\xff" * 6) + bytes.fromhex("020000000001") + b"\x88\xb5" + frame

            total = 50
            for _ in range(total):
                tx_w.write(encode_qemu_stream_frame(pkt))
                await tx_w.drain()

            received = 0
            while received < total:
                got = await asyncio.wait_for(read_qemu_stream_frame(fast_r), timeout=3.0)
                assert got[14:] == frame
                received += 1

            await _wait_until(lambda: fast_stats["frames"] == total)
            await _wait_until(lambda: slow_stats["drops"].get("rx_queue_full", 0) > 0)
            assert fast_stats["drops"].get("rx_queue_full", 0) == 0
        finally:
            slow_gate.set()
            for t in (tx_task, fast_task, slow_task):
                t.cancel()
            await asyncio.gather(tx_task, fast_task, slow_task, return_exceptions=True)
            for s in srvs:
                s.close()
            await server.stop()


@pytest.mark.asyncio
async def test_per_endpoint_rate_budget_and_pre_ready_drain() -> None:
    server = _LoopbackVwifiServer(rx_level=-45)
    await server.start()
    medium = _LoopbackMedium("127.0.0.1", server.port)

    with _short_tmp_dir() as tmp:
        root = Path(tmp)
        for name in ("tx", "rx", "rx_lim", "pre"):
            (root / name).mkdir()

        conns: dict[str, list[tuple[asyncio.StreamReader, asyncio.StreamWriter]]] = {
            "tx": [],
            "rx": [],
            "rx_lim": [],
            "pre": [],
        }
        tx_srv = await asyncio.start_unix_server(
            lambda r, w: conns["tx"].append((r, w)), str(root / "tx" / "radio0.sock")
        )
        rx_srv = await asyncio.start_unix_server(
            lambda r, w: conns["rx"].append((r, w)), str(root / "rx" / "radio0.sock")
        )
        rx_lim_srv = await asyncio.start_unix_server(
            lambda r, w: conns["rx_lim"].append((r, w)), str(root / "rx_lim" / "radio0.sock")
        )
        pre_srv: asyncio.AbstractServer | None = None

        medium.ready["3:radio0"] = False
        tx_stats: dict[str, Any] = {}
        rx_stats: dict[str, Any] = {}
        rx_lim_stats: dict[str, Any] = {}
        pre_stats: dict[str, Any] = {}

        tx_task = asyncio.create_task(
            serve_endpoint(
                {
                    "key": "1:radio0",
                    "transport": "ethernet",
                    "codec": _FIXED_CODEC,
                    "receive": "fixed",
                    "directory": str(root / "tx"),
                    "endpoint": "radio0",
                    "frequency": 2437,
                },
                medium,
                tx_stats,
                connect_delay=0.01,
                rate_limit_fps=1.0,
                rate_burst=2,
            )
        )
        rx_task = asyncio.create_task(
            serve_endpoint(
                {
                    "key": "2:radio0",
                    "transport": "ethernet",
                    "codec": _FIXED_CODEC,
                    "receive": "fixed",
                    "directory": str(root / "rx"),
                    "endpoint": "radio0",
                    "frequency": 2437,
                },
                medium,
                rx_stats,
                connect_delay=0.01,
                rate_limit_fps=1.0,
                rate_burst=2,
            )
        )
        rx_lim_task = asyncio.create_task(
            serve_endpoint(
                {
                    "key": "4:radio0",
                    "transport": "ethernet",
                    "codec": _FIXED_CODEC,
                    "receive": "fixed",
                    "directory": str(root / "rx_lim"),
                    "endpoint": "radio0",
                    "frequency": 2437,
                },
                medium,
                rx_lim_stats,
                connect_delay=0.01,
                rate_limit_fps=1.0,
                rate_burst=1,
            )
        )
        pre_task = asyncio.create_task(
            serve_endpoint(
                {
                    "key": "3:radio0",
                    "transport": "ethernet",
                    "codec": _FIXED_CODEC,
                    "receive": "fixed",
                    "directory": str(root / "pre"),
                    "endpoint": "radio0",
                    "frequency": 2437,
                },
                medium,
                pre_stats,
                connect_attempts=40,
                connect_delay=0.02,
            )
        )

        try:
            await _wait_until(
                lambda: tx_stats.get("transport")
                and rx_stats.get("transport")
                and rx_lim_stats.get("transport")
                and len(server.clients) == 4
                and conns["tx"]
                and conns["rx"]
                and conns["rx_lim"]
            )

            _, tx_w = conns["tx"][0]
            rx_r, _ = conns["rx"][0]

            frame = _sample_beacon(bytes.fromhex("020000000001"))
            pkt = (b"\xff" * 6) + bytes.fromhex("020000000001") + b"\x88\xb5" + frame
            for _ in range(6):
                tx_w.write(encode_qemu_stream_frame(pkt))
            await tx_w.drain()

            # tx rate_burst=2 forwards 2 frames and drops 4; rx_lim rate_burst=1 drops 1 of those 2.
            await _wait_until(lambda: tx_stats["drops"].get("tx_rate_limit", 0) == 4)
            await _wait_until(lambda: rx_stats["frames"] == 2)
            await _wait_until(
                lambda: rx_lim_stats["frames"] == 1
                and rx_lim_stats["drops"].get("rx_rate_limit", 0) == 1
            )
            assert (await read_qemu_stream_frame(rx_r))[14:] == frame
            assert (await read_qemu_stream_frame(rx_r))[14:] == frame

            # Pre-ready frames arrived on 3:radio0 before its QEMU socket opened; verify drained & discarded.
            await _wait_until(lambda: pre_stats["drops"].get("not_ready", 0) == 2)
            pre_srv = await asyncio.start_unix_server(
                lambda r, w: conns["pre"].append((r, w)), str(root / "pre" / "radio0.sock")
            )
            await _wait_until(lambda: pre_stats.get("transport") and conns["pre"])
            medium.ready["3:radio0"] = True
            pre_r, _ = conns["pre"][0]
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(pre_r.read(1), timeout=0.05)
            assert pre_stats["frames"] == 0
        finally:
            for t in (tx_task, rx_task, rx_lim_task, pre_task):
                t.cancel()
            await asyncio.gather(
                tx_task, rx_task, rx_lim_task, pre_task, return_exceptions=True
            )
            tx_srv.close()
            rx_srv.close()
            rx_lim_srv.close()
            if pre_srv is not None:
                pre_srv.close()
            await server.stop()


@pytest.mark.asyncio
async def test_unready_socket_readiness_gate_oversized_and_negative_control() -> None:
    # 1) Negative control: establish a working pair, stop vwifi, and verify no lateral forwarding.
    server = _LoopbackVwifiServer(rx_level=-40)
    await server.start()
    medium = _LoopbackMedium("127.0.0.1", server.port)

    with _short_tmp_dir() as tmp:
        root = Path(tmp)
        (root / "a").mkdir()
        (root / "b").mkdir()
        conns_a: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
        conns_b: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
        srv_a = await asyncio.start_unix_server(
            lambda r, w: conns_a.append((r, w)), str(root / "a" / "radio0.sock")
        )
        srv_b = await asyncio.start_unix_server(
            lambda r, w: conns_b.append((r, w)), str(root / "b" / "radio0.sock")
        )
        stats_a: dict[str, Any] = {}
        stats_b: dict[str, Any] = {}
        task_a = asyncio.create_task(
            serve_endpoint(
                {
                    "key": "1:radio0",
                    "transport": "ethernet",
                    "codec": _FIXED_CODEC,
                    "receive": "fixed",
                    "directory": str(root / "a"),
                    "endpoint": "radio0",
                    "frequency": 2437,
                },
                medium,
                stats_a,
                connect_delay=0.01,
            )
        )
        task_b = asyncio.create_task(
            serve_endpoint(
                {
                    "key": "2:radio0",
                    "transport": "ethernet",
                    "codec": _FIXED_CODEC,
                    "receive": "fixed",
                    "directory": str(root / "b"),
                    "endpoint": "radio0",
                    "frequency": 2437,
                },
                medium,
                stats_b,
                connect_delay=0.01,
            )
        )
        try:
            await _wait_until(
                lambda: stats_a.get("transport") and stats_b.get("transport") and conns_a and conns_b
            )
            _, a_w = conns_a[0]
            b_r, _ = conns_b[0]

            frame = _sample_beacon(bytes.fromhex("020000000001"))
            pkt = (b"\xff" * 6) + bytes.fromhex("020000000001") + b"\x88\xb5" + frame
            a_w.write(encode_qemu_stream_frame(pkt))
            await a_w.drain()
            assert (await read_qemu_stream_frame(b_r))[14:] == frame
            assert stats_b["frames"] == 1

            # Disconnect vwifi: both endpoints tear down cleanly and cannot laterally deliver.
            await server.stop()
            for task in (task_a, task_b):
                with pytest.raises((EOFError, OSError)):
                    await asyncio.wait_for(task, timeout=2.0)
            assert stats_a["transport"] is False
            assert stats_b["transport"] is False
            assert "1:radio0" in medium.disconnected
            assert "2:radio0" in medium.disconnected
            assert await asyncio.wait_for(b_r.read(1), timeout=1.0) == b""

            # Reconnecting while vwifi is down raises MediumUnavailableError with zero lateral transfer.
            retry_stats: dict[str, Any] = {}
            with pytest.raises(MediumUnavailableError):
                await serve_endpoint(
                    {
                        "key": "1:radio0",
                        "transport": "ethernet",
                        "codec": _FIXED_CODEC,
                        "receive": "fixed",
                        "directory": str(root / "a"),
                        "endpoint": "radio0",
                        "frequency": 2437,
                    },
                    medium,
                    retry_stats,
                    connect_attempts=1,
                    connect_delay=0.01,
                )
            assert retry_stats["transport"] is False
            assert stats_b["frames"] == 1
        finally:
            for t in (task_a, task_b):
                if not t.done():
                    t.cancel()
            await asyncio.gather(task_a, task_b, return_exceptions=True)
            srv_a.close()
            srv_b.close()
            await server.stop()

    # 2) Unready QEMU UNIX socket disconnects Medium cleanly after bounded attempts.
    server = _LoopbackVwifiServer()
    await server.start()
    medium = _LoopbackMedium("127.0.0.1", server.port)

    with _short_tmp_dir() as tmp:
        missing_dir = Path(tmp) / "missing"
        missing_dir.mkdir()
        missing_stats: dict[str, Any] = {}
        with pytest.raises(ConnectionError, match="not ready"):
            await serve_endpoint(
                {
                    "key": "10:radio0",
                    "transport": "ethernet",
                    "codec": _CHANNEL_CODEC,
                    "receive": "guest",
                    "directory": str(missing_dir),
                    "endpoint": "radio0",
                },
                medium,
                missing_stats,
                connect_attempts=2,
                connect_delay=0.01,
            )
        assert missing_stats["transport"] is False
        assert "10:radio0" in medium.disconnected

    # 3) Readiness and managed frame size gate guest traffic before it reaches the medium.
    with _short_tmp_dir() as tmp:
        ep_dir = Path(tmp) / "gated"
        ep_dir.mkdir()
        conns: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
        srv = await asyncio.start_unix_server(
            lambda r, w: conns.append((r, w)), str(ep_dir / "radio0.sock")
        )
        medium.ready["11:radio0"] = False
        gated_stats: dict[str, Any] = {}
        task = asyncio.create_task(
            serve_endpoint(
                {
                    "key": "11:radio0",
                    "transport": "ethernet",
                    "codec": _CHANNEL_CODEC,
                    "receive": "guest",
                    "directory": str(ep_dir),
                    "endpoint": "radio0",
                },
                medium,
                gated_stats,
                connect_delay=0.01,
            )
        )
        try:
            await _wait_until(lambda: gated_stats.get("transport") and conns)
            _, guest_w = conns[0]

            beacon = _sample_beacon(bytes.fromhex("02000000000b"))
            hdr = bytes.fromhex("ffffffffffff 02000000000b 88b6 01 0000")
            guest_w.write(encode_qemu_stream_frame(hdr + beacon))
            await guest_w.drain()
            await _wait_until(lambda: gated_stats["drops"].get("not_ready", 0) == 1)
            assert server.received_from_clients == []

            medium.ready["11:radio0"] = True
            guest_w.write(encode_qemu_stream_frame(hdr + beacon + bytes(8192)))
            await guest_w.drain()
            await _wait_until(lambda: gated_stats["drops"].get("oversized", 0) == 1)
            assert server.received_from_clients == []
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert gated_stats["transport"] is False
            assert "11:radio0" in medium.disconnected
            srv.close()
            await server.stop()


@pytest.mark.asyncio
async def test_medium_eof_tears_down_paired_tasks_and_guest_sockets() -> None:
    server = _LoopbackVwifiServer()
    await server.start()
    medium = _LoopbackMedium("127.0.0.1", server.port)

    with _short_tmp_dir() as tmp:
        ep_dir = Path(tmp) / "eof"
        ep_dir.mkdir()
        conns: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
        srv = await asyncio.start_unix_server(
            lambda r, w: conns.append((r, w)), str(ep_dir / "radio0.sock")
        )
        stats: dict[str, Any] = {}
        task = asyncio.create_task(
            serve_endpoint(
                {
                    "key": "12:radio0",
                    "transport": "ethernet",
                    "codec": _CHANNEL_CODEC,
                    "receive": "guest",
                    "directory": str(ep_dir),
                    "endpoint": "radio0",
                },
                medium,
                stats,
                connect_delay=0.01,
            )
        )
        try:
            await _wait_until(lambda: stats.get("transport") and conns)
            guest_r, _ = conns[0]

            # Stop the vwifi server so medium_reader sees EOF.
            await server.stop()
            with pytest.raises((EOFError, OSError)):
                await asyncio.wait_for(task, timeout=2.0)

            assert stats["transport"] is False
            assert "error" in stats
            assert "12:radio0" in medium.disconnected
            # Guest socket was closed on adapter teardown.
            assert await asyncio.wait_for(guest_r.read(1), timeout=1.0) == b""
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            srv.close()
            await server.stop()


@pytest.mark.asyncio
async def test_stale_queued_frames_discarded_across_delivery_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _LoopbackVwifiServer(rx_level=-42)
    await server.start()
    medium = _LoopbackMedium("127.0.0.1", server.port)
    slow_gate = asyncio.Event()
    real_open_unix = asyncio.open_unix_connection

    async def gated_open_unix(path: str, *args: Any, **kwargs: Any) -> Any:
        reader, writer = await real_open_unix(path, *args, **kwargs)
        if Path(path).parent.name == "rx":
            return reader, _SlowStreamWriter(writer, slow_gate)
        return reader, writer

    monkeypatch.setattr(asyncio, "open_unix_connection", gated_open_unix)

    with _short_tmp_dir() as tmp:
        root = Path(tmp)
        (root / "tx").mkdir()
        (root / "rx").mkdir()
        conns: dict[str, list[tuple[asyncio.StreamReader, asyncio.StreamWriter]]] = {
            "tx": [],
            "rx": [],
        }
        tx_srv = await asyncio.start_unix_server(
            lambda r, w: conns["tx"].append((r, w)), str(root / "tx" / "radio0.sock")
        )
        rx_srv = await asyncio.start_unix_server(
            lambda r, w: conns["rx"].append((r, w)), str(root / "rx" / "radio0.sock")
        )
        tx_stats: dict[str, Any] = {}
        rx_stats: dict[str, Any] = {}
        tx_task = asyncio.create_task(
            serve_endpoint(
                {
                    "key": "1:radio0",
                    "transport": "ethernet",
                    "codec": _FIXED_CODEC,
                    "receive": "fixed",
                    "directory": str(root / "tx"),
                    "endpoint": "radio0",
                    "frequency": 2437,
                },
                medium,
                tx_stats,
                connect_delay=0.01,
            )
        )
        rx_task = asyncio.create_task(
            serve_endpoint(
                {
                    "key": "2:radio0",
                    "transport": "ethernet",
                    "codec": _FIXED_CODEC,
                    "receive": "fixed",
                    "directory": str(root / "rx"),
                    "endpoint": "radio0",
                    "frequency": 2437,
                },
                medium,
                rx_stats,
                connect_delay=0.01,
            )
        )

        try:
            await _wait_until(
                lambda: tx_stats.get("transport")
                and rx_stats.get("transport")
                and conns["tx"]
                and conns["rx"]
            )
            _, tx_w = conns["tx"][0]
            rx_r, _ = conns["rx"][0]

            # Frame 1 enters guest_tx_loop and stalls in _SlowStreamWriter.drain();
            # frames 2 and 3 remain buffered in rx_queue stamped with the old generation.
            f1 = _sample_beacon(bytes.fromhex("020000000001"), seq=0x0010)
            f2 = _sample_beacon(bytes.fromhex("020000000001"), seq=0x0020)
            f3 = _sample_beacon(bytes.fromhex("020000000001"), seq=0x0030)
            for frame in (f1, f2, f3):
                pkt = (b"\xff" * 6) + bytes.fromhex("020000000001") + b"\x88\xb5" + frame
                tx_w.write(encode_qemu_stream_frame(pkt))
            await tx_w.drain()
            await _wait_until(lambda: len(server.received_from_clients) == 3)
            await asyncio.sleep(0.02)

            # Simulate Medium.apply() invalidating queued frames across a distance/mode update.
            medium.ready["2:radio0"] = False
            medium.bump_generation()
            medium.ready["2:radio0"] = True

            # Release slow writer; f2 and f3 must be discarded as stale_generation.
            slow_gate.set()
            await _wait_until(lambda: rx_stats["drops"].get("stale_generation", 0) == 2)
            assert (await read_qemu_stream_frame(rx_r))[14:] == f1

            # New frame sent under the new generation delivers normally.
            f4 = _sample_beacon(bytes.fromhex("020000000001"), seq=0x0040)
            tx_w.write(
                encode_qemu_stream_frame(
                    (b"\xff" * 6) + bytes.fromhex("020000000001") + b"\x88\xb5" + f4
                )
            )
            await tx_w.drain()
            assert (await read_qemu_stream_frame(rx_r))[14:] == f4
            assert rx_stats["frames"] == 2
        finally:
            slow_gate.set()
            for t in (tx_task, rx_task):
                t.cancel()
            await asyncio.gather(tx_task, rx_task, return_exceptions=True)
            tx_srv.close()
            rx_srv.close()
            await server.stop()


@pytest.mark.asyncio
async def test_ath9k_consumes_open_hello_and_bridges_native_frames() -> None:
    server = _LoopbackVwifiServer(rx_level=-48)
    await server.start()
    medium = _LoopbackMedium("127.0.0.1", server.port)
    with _short_tmp_dir() as tmp:
        peers = {}
        guests = []
        tasks = []
        try:
            for name in ("radio0", "radio1"):
                directory = Path(tmp) / name
                directory.mkdir()
                opened = asyncio.Queue()
                guest_server = await asyncio.start_unix_server(
                    lambda r, w, opened=opened: opened.put_nowait((r, w)),
                    directory / f"{name}.sock",
                )
                guests.append(guest_server)
                stats: dict[str, Any] = {}
                tasks.append(asyncio.create_task(serve_endpoint({
                    "key": name, "transport": "vwifi-ath9k", "codec": {"kind": "vwifi"},
                    "receive": "guest", "directory": str(directory), "endpoint": name,
                }, medium, stats, connect_delay=0.01)))
                reader, writer = await asyncio.wait_for(opened.get(), timeout=1)
                if name == "radio0":
                    # The first QEMU chardev connection closes without announcing.
                    writer.close()
                    await writer.wait_closed()
                    reader, writer = await asyncio.wait_for(opened.get(), timeout=1)
                peers[name] = reader, writer, stats

            for name, (reader, writer, stats) in peers.items():
                assert stats["transport"] is False
                if name == "radio1":
                    pre_hello = RadioFrame(_sample_beacon(bytes.fromhex("020000000001")), 2412)
                    server.clients[1].write(encode_frame(pre_hello))
                    await server.clients[1].drain()
                    await _wait_until(lambda: stats["drops"].get("guest_not_ready") == 1)
                writer.write(b"\0\0\0\x0bVWIR" + name.encode("ascii") + b"\0")
                await writer.drain()
                await _wait_until(lambda: stats["transport"])
                assert medium.frequencies[name] is None
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(reader.read(1), timeout=0.05)

            frame = RadioFrame(
                _sample_beacon(bytes.fromhex("021122334455")), 2412,
                tx_mac=bytes.fromhex("021122334455"), rate=0x84, tsf=0x123456789,
                channel_flags=0x0009, bond_frequency=2432, center_freq1=2422,
            )
            sender = peers["radio0"][1]
            # A bounded invalid frame must not prevent parsing the following frame.
            native = encode_frame(frame, native=True)
            short_header = native[4:10] + b"\x09\0" + native[12:44]
            sender.write(b"\0\0\0\x31" + short_header + frame.frame[:9])
            sender.write(encode_frame(replace(frame, frequency=0), native=True))
            sender.write(native)
            await sender.drain()
            result = await asyncio.wait_for(read_frame(peers["radio1"][0], native=True), timeout=1)
            assert result == replace(frame, rssi=-48)
            assert server.received_from_clients == [frame]
            assert peers["radio0"][2]["drops"] == {"invalid_radio": 1, "missing_frequency": 1}

            header = bytes.fromhex("ffffffffffff 021122334455 88b6 01 1234")
            ethernet = EthernetCodec(_CHANNEL_CODEC, None).decode(header + frame.frame)
            server.clients[1].write(encode_frame(replace(frame, metadata=ethernet.metadata)))
            await server.clients[1].drain()
            result = await asyncio.wait_for(read_frame(peers["radio1"][0], native=True), timeout=1)
            assert result == frame
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for _, writer, _ in peers.values():
                writer.close()
                await writer.wait_closed()
            for guest in guests:
                guest.close()
                await guest.wait_closed()
            await server.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("hello", [b"\0\0\0\x0bVWIRradio1\0", b"\0\0\0\x0cVWIRradio0\0\x01"])
async def test_ath9k_rejects_wrong_identity_or_flagged_hello(hello: bytes) -> None:
    server = _LoopbackVwifiServer()
    await server.start()
    medium = _LoopbackMedium("127.0.0.1", server.port)
    with _short_tmp_dir() as tmp:
        opened = asyncio.get_running_loop().create_future()
        guest = await asyncio.start_unix_server(
            lambda r, w: opened.set_result((r, w)), Path(tmp) / "radio0.sock",
        )
        stats: dict[str, Any] = {}
        task = asyncio.create_task(serve_endpoint({
            "key": "peer", "transport": "vwifi-ath9k", "codec": {"kind": "vwifi"},
            "receive": "guest", "directory": tmp, "endpoint": "radio0",
        }, medium, stats))
        try:
            reader, writer = await asyncio.wait_for(opened, timeout=1)
            writer.write(hello)
            await writer.drain()
            with pytest.raises(ValueError, match="(?i)hello"):
                await asyncio.wait_for(task, timeout=1)
            assert await asyncio.wait_for(reader.read(1), timeout=1) == b""
            assert stats["transport"] is False
            assert not server.received_from_clients
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            guest.close()
            if opened.done() and not opened.cancelled():
                _, writer = opened.result()
                writer.close()
                await writer.wait_closed()
            await guest.wait_closed()
            await server.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("frequency", [None, 0, 5901, 7126])
async def test_fixed_endpoint_rejects_missing_or_out_of_band_frequency(frequency: int | None) -> None:
    medium = _LoopbackMedium("127.0.0.1", 1)
    with pytest.raises(ValueError, match="valid frequency"):
        await serve_endpoint(
            {
                "key": "1:radio0", "transport": "ethernet", "codec": _FIXED_CODEC, "receive": "fixed",
                "directory": "unused", "endpoint": "radio0", "frequency": frequency,
            },
            medium,
            {},
        )


@pytest.mark.asyncio
async def test_wasm_ethernet_roundtrip_scopes_metadata_and_limits_air_batches() -> None:
    wat = r'''(module
      (memory (export "memory") 1)
      (func (export "buffer") (result i32) i32.const 0)
      (data (i32.const 1024) "\ff\ff\ff\ff\ff\ff\02\00\00\00\00\00\88\b5")
      (data (i32.const 1040) "\6c\09\e2\ff\0a\00\d4\00\00\00\ff\ff\ff\ff\ff\ff")
      (func (export "event") (param $kind i32) (param i32) (param $len i32) (result i32)
        (local $size i32)
        local.get $kind i32.const 1 i32.eq if
          i32.const 0 i32.const 65539 i32.store
          i32.const 4 i32.const 1 i32.store8
          i32.const 5 return
        end
        local.get $kind i32.const 2 i32.eq if
          i32.const 20 i32.const 0 local.get $len memory.copy
          i32.const 4 i32.const 1040 i32.const 16 memory.copy
          i32.const 0 i32.const 2 i32.store16
          i32.const 2 local.get $len i32.const 16 i32.add i32.store16
          local.get $len i32.const 20 i32.add local.tee $size
          i32.const 0 local.get $size memory.copy
          local.get $size i32.const 2 i32.mul return
        end
        local.get $kind i32.const 3 i32.eq if
          local.get $len i32.const 16 i32.eq if
            i32.const 4 i32.const 1024 i32.const 14 memory.copy
            i32.const 14 local.set $size
          else
            local.get $len i32.const 16 i32.sub local.set $size
            i32.const 4 i32.const 16 local.get $size memory.copy
          end
          i32.const 0 i32.const 1 i32.store16
          i32.const 2 local.get $size i32.store16
          local.get $size i32.const 4 i32.add return
        end
        i32.const 0))'''
    module = bytes(wat2wasm(wat))
    foreign = bytes(wat2wasm(wat.replace(r"\88\b5", r"\88\b6")))
    relay = _LoopbackVwifiServer(rx_level=-48)
    await relay.start()
    medium = _LoopbackMedium("127.0.0.1", relay.port)
    peers = {}
    listeners = []
    tasks = []
    with _short_tmp_dir() as tmp:
        try:
            async with asyncio.timeout(8):
                for key, code in (("sender", module), ("matching", module), ("foreign", foreign)):
                    directory = Path(tmp) / key
                    directory.mkdir()
                    digest = hashlib.sha256(code).hexdigest()
                    path = directory / f"radio0.{digest}.wasm"
                    path.write_bytes(code)
                    path.chmod(0o600)
                    accepted = asyncio.Queue()
                    listeners.append(await asyncio.start_unix_server(
                        lambda reader, writer, q=accepted: q.put_nowait((reader, writer)),
                        directory / "radio0.sock",
                    ))
                    stats = {}
                    tasks.append(asyncio.create_task(serve_endpoint({
                        "key": key, "endpoint": "radio0", "transport": "wasm",
                        "attachment": "ethernet", "interface_index": 0, "receive": "fixed", "frequency": 2412,
                        "directory": str(directory), "mac": "02:00:00:00:00:42", "role": "ap",
                        "codec": {"kind": "wasm", "abi": 1, "module": "radio.wasm", "sha256": digest},
                    }, medium, stats, rate_burst=1, rate_limit_fps=0.01)))
                    reader, writer = await accepted.get()
                    peers[key] = reader, writer, stats
                    await _wait_until(lambda: stats["transport"])

                packet = bytes.fromhex("0a0000000001 0a0000000002 88b5") + b"opaque"
                _, sender, send_stats = peers["sender"]
                framed = struct.pack("!I", len(packet)) + packet
                sender.write(framed[:2])
                await sender.drain()
                sender.write(framed[2:])
                matching, _, matching_stats = peers["matching"]
                foreign_reader, _, _ = peers["foreign"]
                assert await read_qemu_stream_frame(matching) == packet
                assert await read_qemu_stream_frame(foreign_reader) == bytes.fromhex(
                    "ffffffffffff 020000000000 88b6",
                )
                assert [(f.frequency, f.tx_mac, f.frame) for f in relay.received_from_clients] == [
                    (2412, bytes.fromhex("020000000042"), bytes.fromhex("d4000000ffffffffffff")),
                ]
                assert send_stats["drops"] == {"tx_rate_limit": 1}
                assert matching_stats["frames"] == 1
                assert matching_stats["signal_dbm"] == -48
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for _, writer, _ in peers.values():
                writer.close()
                await writer.wait_closed()
            for listener in listeners:
                listener.close()
                await listener.wait_closed()
            await relay.stop()
