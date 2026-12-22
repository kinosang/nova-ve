# SPDX-License-Identifier: Apache-2.0
"""Client for the externally provisioned nova-v1 medium."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from hashlib import blake2b
import math
from pathlib import Path
import re
import socket
import struct
from typing import Any

from app.services.runtime.wifi_wire import frequency_band

PROTOCOL = "nova-v1"
_KEY_RE = re.compile(r"[A-Za-z0-9:._-]{1,128}")
_HELLO_MAGIC = 0x52495756
_MODELS = {"fixed": "none", "distance": "log_distance"}
_CTRL_LINE_LIMIT = 1024
_UPDATE_TIMEOUT_S = 4.0
_TX_POWER_DBM = 15.0
_MODEL_PARAMETERS = "path_loss_exp=3.00 ref_distance=1.00 ref_loss_db=40.00 noise_floor=-95.00"
_PEERCRED = struct.Struct("iII")


class MediumError(RuntimeError):
    pass


class MediumUnavailableError(MediumError):
    pass


class MediumRegistrationError(MediumError):
    pass


class MediumValidationError(MediumError, ValueError):
    pass


class MediumApplyError(MediumError):
    pass


@dataclass(slots=True)
class _Connection:
    peer: str
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    receive: str
    rx: str | None = "off"

    def is_open(self) -> bool:
        return not self.writer.is_closing() and not self.reader.at_eof()


def _validate_key(key: Any) -> None:
    if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
        raise MediumValidationError("Invalid wireless endpoint key")


def _finite(value: Any, name: str) -> int | float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            if math.isfinite(value):
                return value
        except OverflowError:
            pass
    raise MediumValidationError(f"{name} must be finite")


def coordinates(raw_points: dict[str, Any], meters_per_unit: float) -> dict[str, tuple[float, float]]:
    scale = _finite(meters_per_unit, "meters_per_unit")
    if scale <= 0:
        raise MediumValidationError("meters_per_unit must be positive")
    if not isinstance(raw_points, dict):
        raise MediumValidationError("points must be a dict")
    points = {}
    for key, point in raw_points.items():
        _validate_key(key)
        if not isinstance(point, (tuple, list)) or len(point) != 2:
            raise MediumValidationError(f"Point for {key!r} must contain x and y")
        points[key] = (_finite(point[0], "x"), _finite(point[1], "y"))
    if not points:
        return {}
    origin_x = min(x for x, _ in points.values())
    origin_y = min(y for _, y in points.values())
    try:
        return {
            key: (float(_finite((x - origin_x) * scale, "distance")),
                  float(_finite((y - origin_y) * scale, "distance")))
            for key, (x, y) in points.items()
        }
    except OverflowError as exc:
        raise MediumValidationError("Projected distance must be finite") from exc


def verify_peer_pid(sock: socket.socket, expected_pid: int) -> None:
    option = getattr(socket, "SO_PEERCRED", None)
    if option is None:
        raise OSError("Wireless Unix sockets require SO_PEERCRED")
    pid, _, _ = _PEERCRED.unpack(sock.getsockopt(socket.SOL_SOCKET, option, _PEERCRED.size))
    if pid != expected_pid:
        raise OSError(f"Wireless Unix socket peer PID {pid} does not match the supervised process")


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), timeout=0.25)
    except (OSError, TimeoutError):
        writer.transport.abort()


def _readback_matches(value: str, expected: tuple[float, ...], *, precision: float) -> bool:
    try:
        actual = tuple(map(float, value.split()))
    except ValueError:
        return False
    return len(actual) == len(expected) and all(
        math.isclose(got, want, rel_tol=0., abs_tol=precision)
        for got, want in zip(actual, expected)
    )


class Medium:
    def __init__(
        self, directory: Path, *, server_pid: int, domain: tuple[str, str], ctrl_timeout: float = 1.0,
    ) -> None:
        self._data_path = directory / "air.sock"
        self._ctrl_path = directory / "air.ctl"
        self._server_pid = server_pid
        self._domain_hash = blake2b("\0".join(domain).encode(), digest_size=15)
        self._ctrl_timeout = ctrl_timeout
        self._lock = asyncio.Lock()
        self._connections: dict[str, _Connection] = {}
        self._ready: set[str] = set()
        self._delivery_generation = 0
        self._highest_revision: int | None = None
        self._latest_state: dict[str, Any] | None = None
        self._confirmed_model: str | None = None
        self._confirmed_positions: dict[str, tuple[float, float]] = {}

    @property
    def delivery_generation(self) -> int:
        return self._delivery_generation

    def peer_for(self, key: str) -> str | None:
        conn = self._connections.get(key)
        return conn.peer if conn is not None and conn.is_open() else None

    def live_peers(self) -> dict[str, str]:
        return {key: conn.peer for key, conn in self._connections.items() if conn.is_open()}

    def is_ready(self, key: str) -> bool:
        return key in self._ready and self.peer_for(key) is not None

    def _peer_name(self, key: str) -> str:
        digest = self._domain_hash.copy()
        digest.update(b"\0")
        digest.update(key.encode("ascii"))
        return f"p{digest.hexdigest()}"

    async def _control(self, *args: str) -> str:
        command = args[0]
        writer = None
        try:
            async with asyncio.timeout(self._ctrl_timeout):
                reader, writer = await asyncio.open_unix_connection(self._ctrl_path, limit=_CTRL_LINE_LIMIT)
                verify_peer_pid(writer.get_extra_info("socket"), self._server_pid)
                writer.write((" ".join(args) + "\n").encode("ascii"))
                await writer.drain()
                response = (await reader.readline()).decode("ascii")
        except (OSError, TimeoutError) as exc:
            raise MediumUnavailableError(f"Wireless medium control {command} unavailable: {exc}") from exc
        except (UnicodeError, ValueError) as exc:
            raise MediumApplyError(f"Malformed wireless medium response to {command}") from exc
        finally:
            if writer is not None:
                await _close_writer(writer)
        if response == "OK\n":
            return ""
        if response.startswith("OK ") and response.endswith("\n"):
            return response[3:-1]
        if response.startswith("ERR ") and response.endswith("\n"):
            raise MediumApplyError(f"Wireless medium rejected {command}: {response[4:-1]}")
        raise MediumApplyError(f"Malformed wireless medium response to {command}")

    async def check_version(self) -> None:
        if await self._control("NOVA_VERSION") != PROTOCOL:
            raise MediumUnavailableError("Wireless medium protocol mismatch")

    async def connect(self, key: str, *, frequency: int | None = None) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        _validate_key(key)
        if frequency is not None and (type(frequency) is not int or frequency_band(frequency) is None):
            raise MediumValidationError("Invalid fixed receive frequency")
        async with self._lock:
            if self.peer_for(key) is not None:
                raise MediumRegistrationError(f"Endpoint {key!r} is already connected")
            await self._disconnect_locked(key)
            peer = self._peer_name(key)
            if any(conn.peer == peer for conn in self._connections.values()):
                raise MediumRegistrationError(f"Wireless medium peer identity collides for {key!r}")
            writer = None
            try:
                async with asyncio.timeout(self._ctrl_timeout):
                    reader, writer = await asyncio.open_unix_connection(self._data_path)
                    verify_peer_pid(writer.get_extra_info("socket"), self._server_pid)
                    name = peer.encode("ascii")
                    writer.write(struct.pack(">I", 5 + len(name)) + struct.pack("<I", _HELLO_MAGIC) + name + b"\0")
                    await writer.drain()
                    if await reader.readexactly(4) != b"\x00\x00\x00\x02" or await reader.readexactly(2) != b"OK":
                        raise MediumRegistrationError(f"Invalid medium registration acknowledgement for {key!r}")
                if await self._control("GET_PEER", peer) != peer or await self._control("GET_RX", peer) != "off":
                    raise MediumRegistrationError(f"Medium registration readback mismatch for {key!r}")
                receive = "guest" if frequency is None else f"fixed {frequency}"
                self._connections[key] = _Connection(peer, reader, writer, receive)
                return reader, writer
            except asyncio.IncompleteReadError as exc:
                raise MediumRegistrationError(f"Medium registration refused for {key!r}") from exc
            except (OSError, TimeoutError) as exc:
                raise MediumUnavailableError(f"Wireless medium registration unavailable for {key!r}: {exc}") from exc
            finally:
                if writer is not None and key not in self._connections:
                    await _close_writer(writer)

    async def _disconnect_locked(self, key: str) -> None:
        if key in self._ready:
            self._ready.remove(key)
            self._delivery_generation += 1
        conn = self._connections.pop(key, None)
        if conn is not None:
            self._confirmed_positions.pop(conn.peer, None)
            await _close_writer(conn.writer)

    async def disconnect(self, key: str) -> None:
        async with self._lock:
            await self._disconnect_locked(key)

    async def close(self) -> None:
        async with self._lock:
            connections = self._connections
            self._connections = {}
            self._confirmed_positions.clear()
            self._ready.clear()
            await asyncio.gather(*(_close_writer(conn.writer) for conn in connections.values()))

    async def _set_rx(self, conn: _Connection, value: str) -> None:
        conn.rx = None
        if await self._control("SET_RX", conn.peer, *value.split()):
            raise MediumApplyError(f"Unexpected receive update response for {conn.peer}")
        if await self._control("GET_RX", conn.peer) != value:
            raise MediumApplyError(f"Receive mode readback mismatch for {conn.peer}")
        conn.rx = value

    async def _set_model(self, model: str) -> None:
        if await self._control("SET_MODEL", model) != f"model = {model}":
            raise MediumApplyError("Propagation model update mismatch")
        if await self._control("GET_MODEL") != f"model={model} {_MODEL_PARAMETERS}":
            raise MediumApplyError("Propagation model readback mismatch")

    async def _set_position(self, peer: str, x: float, y: float) -> None:
        resp = await self._control("SET_POS", peer, repr(x), repr(y), "0")
        if not resp.startswith(f"{peer} pos=("):
            raise MediumApplyError(f"Position update mismatch for {peer}")
        rb = await self._control("GET_POS", peer)
        if not _readback_matches(rb, (x, y, 0.), precision=0.005001):
            raise MediumApplyError(f"Position readback mismatch for {peer}")

    async def _set_power(self, peer: str) -> None:
        resp = await self._control("SET_TXPOWER", peer, str(_TX_POWER_DBM))
        if resp != f"{peer} txpower={_TX_POWER_DBM:.1f}":
            raise MediumApplyError(f"Transmit power update mismatch for {peer}")
        if not _readback_matches(await self._control("GET_TXPOWER", peer), (_TX_POWER_DBM,), precision=0.05):
            raise MediumApplyError(f"Transmit power readback mismatch for {peer}")

    async def _suspend_locked(self) -> None:
        for key, conn in tuple(self._connections.items()):
            if not conn.is_open():
                await self._disconnect_locked(key)
            elif conn.rx != "off":
                await self._set_rx(conn, "off")

    async def _restore_locked(self, changed: set[str], model_changed: bool) -> None:
        try:
            async with asyncio.timeout(self._ctrl_timeout):
                await self._suspend_locked()
                if model_changed and self._confirmed_model is not None:
                    await self._set_model(self._confirmed_model)
                for peer in changed:
                    if peer in self._confirmed_positions:
                        await self._set_position(peer, *self._confirmed_positions[peer])
        except (MediumError, TimeoutError):
            uncertain = [key for key, conn in self._connections.items() if conn.rx != "off"]
            await asyncio.gather(*(self._disconnect_locked(key) for key in uncertain))

    async def apply(self, state: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(state, dict):
            raise MediumValidationError("state must be a dict")
        revision = state.get("revision")
        if type(revision) is not int or revision < 0:
            raise MediumValidationError("revision must be a non-negative integer")
        async with self._lock:
            return await self._apply_locked(state, revision)

    async def _apply_locked(self, state: dict[str, Any], revision: int) -> dict[str, Any]:
        if self._highest_revision is not None and revision < self._highest_revision:
            raise MediumValidationError(f"Stale revision {revision} rejected (current={self._highest_revision})")
        self._highest_revision = revision
        self._latest_state = None
        self._delivery_generation += 1
        self._ready.clear()
        changed: set[str] = set()
        model_changed = False
        try:
            async with asyncio.timeout(_UPDATE_TIMEOUT_S):
                await self._suspend_locked()
                mode = state.get("mode")
                if not isinstance(mode, str) or mode not in _MODELS:
                    raise MediumValidationError("Unsupported wireless domain mode")
                scale = state.get("meters_per_unit")
                coords = coordinates(state.get("points"), scale)
                if mode == "fixed":
                    coords = dict.fromkeys(coords, (0., 0.))
                self._latest_state = {**state, "points": {key: tuple(pt) for key, pt in state["points"].items()}}
                model = _MODELS[mode]
                model_changed = True
                await self._set_model(model)
                targets = {key: conn for key, conn in self._connections.items() if key in coords}
                for key, conn in targets.items():
                    changed.add(conn.peer)
                    await self._set_position(conn.peer, *coords[key])
                    await self._set_power(conn.peer)
                for conn in targets.values():
                    await self._set_rx(conn, conn.receive)
        except (MediumError, TimeoutError, asyncio.CancelledError) as exc:
            await self._restore_locked(changed, model_changed)
            if isinstance(exc, TimeoutError):
                raise MediumUnavailableError("Wireless medium state update timed out") from exc
            raise

        self._confirmed_model = model
        self._confirmed_positions.update((conn.peer, coords[key]) for key, conn in targets.items())
        self._ready.update(targets)
        return {
            "revision": revision,
            "mode": mode,
            "meters_per_unit": scale,
            "model": model,
            "positions": {key: coords[key] for key in targets},
            "peers": {key: conn.peer for key, conn in targets.items()},
            "unsynced": sorted(self._connections.keys() - targets.keys()),
        }

    async def reapply(self) -> dict[str, Any] | None:
        async with self._lock:
            if self._latest_state is None:
                return None
            return await self._apply_locked(self._latest_state, self._latest_state["revision"])
