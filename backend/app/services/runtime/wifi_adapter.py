# SPDX-License-Identifier: Apache-2.0
"""Bridge QEMU guest radio attachments to the domain medium."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import math
from pathlib import Path
import time
from typing import Any

from app.services.runtime.wifi_frames import (
    EthernetCodec,
    EthernetFrameError,
    encode_qemu_stream_frame,
    read_qemu_stream_frame,
)
from app.services.runtime.wifi_medium import _close_writer
from app.services.runtime.wifi_session import Delivery, WasmSession
from app.services.runtime.wifi_wire import (
    FramePayloadError,
    RadioFrame,
    encode_frame,
    frequency_band,
    read_frame,
    read_native_hello,
)

SUPPORTED_TRANSPORTS = frozenset({"vwifi-ath9k", "ethernet", "wasm"})
DEFAULT_RATE_LIMIT_FPS = 2000.0
DEFAULT_RATE_BURST = 512


class _TokenBucket:
    def __init__(self, rate: float, burst: int) -> None:
        self._rate = rate
        self._capacity = float(burst)
        self._tokens = float(burst)
        self._updated = time.monotonic()

    def consume(self) -> bool:
        now = time.monotonic()
        self._tokens = min(self._capacity, self._tokens + (now - self._updated) * self._rate)
        self._updated = now
        if self._tokens < 1.0:
            return False
        self._tokens -= 1.0
        return True


def _record_drop(stats: dict[str, Any], reason: str) -> None:
    drops = stats.setdefault("drops", {})
    drops[reason] = drops.get(reason, 0) + 1


async def _open_guest_socket(
    *,
    native: bool,
    session: WasmSession | None,
    directory: Path,
    endpoint_id: str,
    port: int,
    medium_reader: asyncio.StreamReader,
    mrx_task: asyncio.Task[None],
    connect_attempts: int,
    connect_delay: float,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    attempts = max(1, int(connect_attempts))
    suffix = f".{port}" if port else ""
    sock_path = str(directory / f"{endpoint_id}.sock{suffix}")
    for attempt in range(attempts):
        if session is not None:
            session.check_startup()
        if mrx_task.done():
            exc = mrx_task.exception()
            if exc is not None:
                raise exc
            raise ConnectionError("Medium closed before guest socket became ready")
        if medium_reader.at_eof():
            raise ConnectionError("Medium closed before guest socket became ready")

        writer: asyncio.StreamWriter | None = None
        try:
            if session is not None:
                reader, writer = await session.open_guest(sock_path)
            else:
                reader, writer = await asyncio.open_unix_connection(sock_path)
            if native:
                await asyncio.wait_for(read_native_hello(reader, endpoint_id), timeout=1.0)
            return reader, writer
        except BaseException as exc:
            if writer is not None:
                await _close_writer(writer)
            if not isinstance(exc, (OSError, EOFError)):
                raise
            if session is not None:
                session.check_startup()
            if attempt + 1 >= attempts:
                raise ConnectionError(
                    f"Guest socket not ready after {attempts} attempts: {exc}"
                ) from exc
            sleep_task = asyncio.create_task(asyncio.sleep(connect_delay))
            waiting: list[asyncio.Future[Any]] = [mrx_task, sleep_task]
            if session is not None:
                waiting.append(session.startup_failure)
            try:
                await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
            finally:
                if not sleep_task.done():
                    sleep_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await sleep_task

    raise ConnectionError("Guest socket connection attempts exhausted")


async def serve_endpoint(
    endpoint: dict[str, Any],
    medium: Any,
    stats: dict[str, Any],
    *,
    connect_attempts: int = 25,
    connect_delay: float = 0.2,
    queue_maxsize: int = 256,
    rate_limit_fps: float = DEFAULT_RATE_LIMIT_FPS,
    rate_burst: int = DEFAULT_RATE_BURST,
) -> None:
    key = endpoint.get("key")
    transport = endpoint.get("transport")
    raw_dir = endpoint.get("directory")
    endpoint_id = endpoint.get("endpoint")
    if not isinstance(key, str) or not key:
        raise ValueError("Endpoint requires non-empty key")
    if not isinstance(transport, str) or transport not in SUPPORTED_TRANSPORTS:
        raise ValueError(f"Unsupported wireless transport: {transport!r}")
    if not isinstance(raw_dir, str) or not raw_dir:
        raise ValueError("Endpoint requires socket directory")
    if not isinstance(endpoint_id, str) or not endpoint_id:
        raise ValueError("Endpoint requires endpoint id")
    if (
        isinstance(rate_limit_fps, bool)
        or not isinstance(rate_limit_fps, (int, float))
        or not math.isfinite(rate_limit_fps)
        or rate_limit_fps <= 0
    ):
        raise ValueError("rate_limit_fps must be positive and finite")
    if isinstance(rate_burst, bool) or not isinstance(rate_burst, int) or rate_burst <= 0:
        raise ValueError("rate_burst must be a positive integer")

    port_frequency = endpoint.get("frequency")
    receive = endpoint.get("receive")
    if receive not in ("fixed", "guest"):
        raise ValueError(f"Invalid endpoint receive policy: {receive!r}")
    if (receive == "fixed" or port_frequency is not None) and (
        type(port_frequency) is not int or frequency_band(port_frequency) is None
    ):
        raise ValueError("Endpoint requires a valid frequency")
    native = transport == "vwifi-ath9k"
    kind = "vwifi" if native else transport
    rules = endpoint.get("codec")
    if not isinstance(rules, dict) or rules.get("kind") != kind:
        raise ValueError(f"Endpoint requires a {kind} codec")
    ethernet = EthernetCodec(rules, port_frequency) if transport == "ethernet" else None

    stats["transport"] = False
    stats.setdefault("frames", 0)
    stats.setdefault("drops", {})
    stats.pop("error", None)

    rx_queue: asyncio.Queue[Delivery] = asyncio.Queue(maxsize=max(1, queue_maxsize))
    tx_queue: asyncio.Queue[Delivery] = asyncio.Queue(maxsize=max(1, queue_maxsize))
    tx_limiter = _TokenBucket(float(rate_limit_fps), rate_burst)
    rx_limiter = _TokenBucket(float(rate_limit_fps), rate_burst)

    guests: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
    tasks: list[asyncio.Task[None]] = []
    medium_connected = False
    guest_ready = False
    guest_generation = 0

    def set_ready(ready: bool) -> None:
        nonlocal guest_ready, guest_generation
        if guest_ready != ready:
            guest_generation += 1
            guest_ready = ready
            stats["transport"] = ready

    def ready_for_air() -> bool:
        if not medium.is_ready(key):
            _record_drop(stats, "not_ready")
            return False
        if not guest_ready:
            _record_drop(stats, "guest_not_ready")
            return False
        return True

    def can_deliver(generation: tuple[int, int]) -> bool:
        if not ready_for_air():
            return False
        if generation[0] != medium.delivery_generation or generation[1] != guest_generation:
            _record_drop(stats, "stale_generation")
            return False
        return True

    def queue_air(frame: RadioFrame) -> None:
        if not tx_limiter.consume():
            _record_drop(stats, "tx_rate_limit")
            return
        try:
            tx_queue.put_nowait(((medium.delivery_generation, guest_generation), frame))
        except asyncio.QueueFull:
            _record_drop(stats, "tx_queue_full")

    def delivered(frame: RadioFrame) -> None:
        stats["frames"] += 1
        stats["signal_dbm"] = frame.rssi
        stats["last_frame_at"] = time.time()

    try:
        session = WasmSession(endpoint) if transport == "wasm" else None
        medium_reader, medium_writer = await medium.connect(
            key, frequency=port_frequency if receive == "fixed" else None,
        )
        medium_connected = True

        async def medium_rx_loop() -> None:
            while True:
                frame = await read_frame(medium_reader)
                if not ready_for_air():
                    continue
                if not rx_limiter.consume():
                    _record_drop(stats, "rx_rate_limit")
                    continue
                try:
                    rx_queue.put_nowait(((medium.delivery_generation, guest_generation), frame))
                except asyncio.QueueFull:
                    _record_drop(stats, "rx_queue_full")

        # Drain frames that arrive before guest socket activation instead of replaying them.
        mrx_task = asyncio.create_task(medium_rx_loop(), name=f"wifi-mrx-{key}")
        tasks.append(mrx_task)

        directory = Path(raw_dir)
        for port in range(session.port_count if session is not None else 1):
            guests.append(await _open_guest_socket(
                native=native,
                session=session,
                directory=directory,
                endpoint_id=endpoint_id,
                port=port,
                medium_reader=medium_reader,
                mrx_task=mrx_task,
                connect_attempts=connect_attempts,
                connect_delay=connect_delay,
            ))
        for _ in range(2):
            await asyncio.sleep(0)
        if mrx_task.done():
            exc = mrx_task.exception()
            if exc is not None:
                raise exc
            raise ConnectionError("Medium closed before endpoint activation")

        async def medium_tx_loop() -> None:
            while True:
                gen, frame = await tx_queue.get()
                if not can_deliver(gen):
                    continue
                try:
                    framed = encode_frame(frame)
                except ValueError:
                    _record_drop(stats, "invalid_radio")
                    continue
                medium_writer.write(framed)
                await medium_writer.drain()

        tasks.append(asyncio.create_task(medium_tx_loop(), name=f"wifi-mtx-{key}"))
        if session is not None:
            def submit_air(frame: RadioFrame, generation: int) -> None:
                if can_deliver((generation, guest_generation)):
                    queue_air(frame)

            tasks.append(asyncio.create_task(
                session.run(
                    guests, rx_queue, can_deliver=can_deliver, medium_generation=lambda: medium.delivery_generation,
                    submit_air=submit_air, set_ready=set_ready, delivered=delivered,
                ),
                name=f"wifi-wasm-{key}",
            ))
        else:
            guest_reader, writer = guests[0]
            set_ready(True)

            async def guest_tx_loop() -> None:
                while True:
                    gen, frame = await rx_queue.get()
                    if not can_deliver(gen):
                        continue
                    try:
                        if ethernet is None:
                            payload = encode_frame(frame, native=True)
                        else:
                            payload = encode_qemu_stream_frame(ethernet.encode(frame))
                    except EthernetFrameError as exc:
                        _record_drop(stats, exc.reason)
                        continue
                    except ValueError:
                        _record_drop(stats, "invalid_radio")
                        continue
                    writer.write(payload)
                    await writer.drain()
                    delivered(frame)

            async def guest_rx_loop() -> None:
                while True:
                    if ethernet is None:
                        try:
                            frame = await read_frame(guest_reader, native=True)
                        except FramePayloadError:
                            _record_drop(stats, "invalid_radio")
                            continue
                        # QEMU can transmit before the virtual PHY has been tuned.
                        if frame.frequency == 0:
                            _record_drop(stats, "missing_frequency")
                            continue
                        if not ready_for_air():
                            continue
                    else:
                        packet = await read_qemu_stream_frame(guest_reader)
                        if not ready_for_air():
                            continue
                        try:
                            frame = ethernet.decode(packet)
                        except EthernetFrameError as exc:
                            _record_drop(stats, exc.reason)
                            continue
                    queue_air(frame)

            tasks.append(asyncio.create_task(guest_tx_loop(), name=f"wifi-gtx-{key}"))
            tasks.append(asyncio.create_task(guest_rx_loop(), name=f"wifi-grx-{key}"))

        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except Exception as exc:
        stats["error"] = str(exc)
        raise
    finally:
        stats["transport"] = False
        try:
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            try:
                await asyncio.gather(*(_close_writer(writer) for _, writer in guests))
            finally:
                if medium_connected:
                    await medium.disconnect(key)
