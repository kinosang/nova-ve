# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import os
from pathlib import Path
import struct
import tempfile

import pytest

from app.services.runtime.wifi_medium import (
    Medium,
    MediumApplyError,
    MediumRegistrationError,
    MediumUnavailableError,
    MediumValidationError,
    coordinates,
)


async def _close(writer):
    writer.close()
    with suppress(OSError):
        await writer.wait_closed()


class _Air:
    """Private Unix socket stand-in using the medium's line and HELLO protocols."""

    def __init__(self):
        self.peers = {}
        self.model = "none"
        self.commands = []
        self.bad_position_peer = None
        self.bad_model_once = False
        self.ack = b"\0\0\0\2OK"
        self.data_closed = asyncio.Event()
        self.hold_model = None

    async def data(self, reader, writer):
        peer = None
        try:
            size, = struct.unpack(">I", await reader.readexactly(4))
            hello = await reader.readexactly(size)
            assert hello[:4] == b"VWIR"
            assert hello[-1:] == b"\0"
            peer_id = hello[4:-1].decode("ascii")
            if peer_id in self.peers:
                return
            peer = {"pos": (0., 0., 0.), "power": 15., "rx": "off"}
            self.peers[peer_id] = peer
            writer.write(self.ack)
            await writer.drain()
            await reader.read()
        finally:
            if peer is not None:
                del self.peers[peer_id]
            self.data_closed.set()
            await _close(writer)

    async def control(self, reader, writer):
        try:
            raw = await reader.readline()
            cmd, *args = raw.decode("ascii").split()
            self.commands.append((cmd, *args))
            peer = self.peers.get(args[0]) if args else None
            if cmd == "NOVA_VERSION":
                response = "OK nova-v1"
            elif cmd == "GET_MODEL":
                if self.hold_model:
                    self.hold_model[0].set()
                    await self.hold_model[1].wait()
                exponent = "0.00" if self.bad_model_once else "3.00"
                self.bad_model_once = False
                response = (
                    f"OK model={self.model} path_loss_exp={exponent} ref_distance=1.00 "
                    "ref_loss_db=40.00 noise_floor=-95.00"
                )
            elif cmd == "SET_MODEL":
                self.model = args[0]
                response = f"OK model = {self.model}"
            elif peer is None:
                response = "ERR not found"
            elif cmd == "GET_PEER":
                response = f"OK {args[0]}"
            elif cmd == "SET_POS":
                peer["pos"] = tuple(map(float, args[1:]))
                xyz = ",".join(f"{value:.2f}" for value in peer["pos"])
                response = f"OK {args[0]} pos=({xyz})"
            elif cmd == "GET_POS":
                pos = peer["pos"]
                if args[0] == self.bad_position_peer:
                    self.bad_position_peer = None
                    pos = (500., 500., 500.)
                response = "OK " + " ".join(f"{value:.2f}" for value in pos)
            elif cmd == "SET_TXPOWER":
                peer["power"] = float(args[1])
                response = f"OK {args[0]} txpower={peer['power']:.1f}"
            elif cmd == "GET_TXPOWER":
                response = f"OK {peer['power']:.1f}"
            elif cmd == "SET_RX":
                peer["rx"] = " ".join(args[1:])
                response = "OK"
            elif cmd == "GET_RX":
                response = f"OK {peer['rx']}"
            else:
                raise AssertionError(cmd)
            writer.write(response.encode("ascii") + b"\n")
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer.drain()
        finally:
            await _close(writer)


@asynccontextmanager
async def _air(*, timeout=0.5, domain=("lab", "radio")):
    cluster = _Air()
    with tempfile.TemporaryDirectory(prefix="nva-") as root:
        directory = Path(root)
        async with (
            await asyncio.start_unix_server(cluster.data, directory / "air.sock"),
            await asyncio.start_unix_server(cluster.control, directory / "air.ctl"),
        ):
            medium = Medium(directory, server_pid=os.getpid(), domain=domain, ctrl_timeout=timeout)
            try:
                yield cluster, medium
            finally:
                if cluster.hold_model:
                    cluster.hold_model[1].set()
                await medium.close()


def _state(revision, *, scale=0.1, mode="distance", points=None):
    return {
        "revision": revision,
        "meters_per_unit": scale,
        "mode": mode,
        "points": {"1:radio0": [-10, 15], "2:radio0": [0, 15]} if points is None else points,
    }


def test_coordinates_project_relative_origin_to_meters_without_compression():
    assert coordinates({"left": (-2, 30.5), "right": (100000, 33)}, 0.5) == {
        "left": (0., 0.), "right": (50001., 1.25),
    }


@pytest.mark.parametrize("point, scale", [((2, 0), 1e308), ((float("inf"), 0), 0.1), ((0, 0), 0.), ((0, 0), True)])
def test_coordinates_reject_non_finite_projection_or_invalid_scale(point, scale):
    with pytest.raises(MediumValidationError):
        coordinates({"a": (0, 0), "b": point}, scale)


@pytest.mark.asyncio
async def test_apply_meter_transitions_and_a_late_revision_leave_verified_state_intact():
    async with _air() as (air, medium):
        await asyncio.gather(medium.connect("1:radio0", frequency=2412), medium.connect("2:radio0"))
        first, second = (medium.peer_for(k) for k in ("1:radio0", "2:radio0"))
        assert first != second
        assert air.peers[first]["rx"] == air.peers[second]["rx"] == "off"
        for revision, scale, distance in ((1, 0.1, 1.), (2, 1., 10.), (3, 0.1, 1.)):
            result = await medium.apply(_state(revision, scale=scale))
            assert result["positions"]["2:radio0"] == (distance, 0.)
            assert air.peers[second]["pos"] == (distance, 0., 0.)
            assert air.peers[first]["rx"] == "fixed 2412"
            assert air.peers[second]["rx"] == "guest"
        with pytest.raises(MediumValidationError, match="Stale revision"):
            await medium.apply(_state(2, scale=3.))
        assert air.peers[second]["pos"] == (1., 0., 0.)
        assert medium.is_ready("2:radio0")


@pytest.mark.asyncio
async def test_failed_readback_restores_confirmed_positions_and_keeps_delivery_isolated():
    async with _air() as (air, medium):
        await medium.connect("1:radio0")
        await medium.connect("2:radio0")
        peer = medium.peer_for("2:radio0")
        await medium.apply(_state(1))
        previous_generation = medium.delivery_generation
        air.bad_position_peer = peer
        with pytest.raises(MediumApplyError, match="readback"):
            await medium.apply(_state(2, scale=10.))
        assert medium.delivery_generation > previous_generation
        assert air.peers[peer]["pos"] == (1., 0., 0.)
        assert all(item["rx"] == "off" for item in air.peers.values())
        assert not medium.is_ready("2:radio0")
        with pytest.raises(MediumValidationError, match="Stale revision"):
            await medium.apply(_state(1))
        await medium.reapply()
        assert air.peers[peer]["pos"] == (100., 0., 0.)
        assert medium.is_ready("2:radio0")


@pytest.mark.asyncio
async def test_reconnected_peer_reuses_stable_name_and_reapplies_latest_state():
    async with _air() as (air, medium):
        await medium.connect("1:radio0")
        _, writer = await medium.connect("2:radio0", frequency=5745)
        await medium.apply(_state(1))
        old = medium.peer_for("2:radio0")
        with pytest.raises(MediumRegistrationError, match="already connected"):
            await medium.connect("2:radio0")
        assert not writer.is_closing()
        await medium.disconnect("2:radio0")
        await asyncio.wait_for(air.data_closed.wait(), 1.)
        await medium.connect("2:radio0", frequency=5745)
        new = medium.peer_for("2:radio0")
        assert new == old
        assert air.peers[new]["rx"] == "off"
        await medium.reapply()
        assert air.peers[new]["pos"] == (1., 0., 0.)
        assert air.peers[new]["rx"] == "fixed 5745"


@pytest.mark.asyncio
async def test_full_model_readback_mismatch_keeps_peers_isolated():
    async with _air() as (air, medium):
        await medium.connect("1:radio0")
        await medium.apply(_state(1))
        air.bad_model_once = True
        with pytest.raises(MediumApplyError, match="model readback"):
            await medium.apply(_state(2))
        assert air.peers[medium.peer_for("1:radio0")]["rx"] == "off"
        assert not medium.is_ready("1:radio0")


@pytest.mark.asyncio
async def test_peer_name_is_domain_scoped_and_not_affected_by_join_order():
    async with _air() as (_, medium):
        await medium.connect("1:radio0")
        original = medium.peer_for("1:radio0")
    async with _air() as (_, medium):
        await medium.connect("2:radio0")
        await medium.connect("1:radio0")
        assert medium.peer_for("1:radio0") == original
    async with _air(domain=("other", "radio")) as (_, medium):
        await medium.connect("1:radio0")
        assert medium.peer_for("1:radio0") != original


@pytest.mark.asyncio
async def test_peer_name_collision_cannot_alias_an_open_registration(monkeypatch):
    async with _air() as (air, medium):
        monkeypatch.setattr(medium, "_peer_name", lambda _key: "identical")
        await medium.connect("1:radio0")
        with pytest.raises(MediumRegistrationError, match="identity collides"):
            await medium.connect("2:radio0")
        assert medium.live_peers() == {"1:radio0": "identical"}
        assert set(air.peers) == {"identical"}


@pytest.mark.asyncio
async def test_missing_registration_ack_times_out_and_closes_only_pending_socket():
    async with _air(timeout=0.1) as (air, medium):
        await medium.connect("1:radio0")
        await medium.apply(_state(1))
        air.ack = b""
        with pytest.raises(MediumUnavailableError, match="registration"):
            await medium.connect("2:radio0")
        await asyncio.wait_for(air.data_closed.wait(), 1.)
        assert medium.peer_for("2:radio0") is None
        assert air.peers[medium.peer_for("1:radio0")]["rx"] == "guest"
        assert medium.is_ready("1:radio0")


@pytest.mark.asyncio
async def test_cancelled_update_keeps_existing_peers_off_until_verified_retry():
    async with _air() as (air, medium):
        await medium.connect("1:radio0")
        await medium.apply(_state(1))
        air.hold_model = (asyncio.Event(), asyncio.Event())
        update = asyncio.create_task(medium.apply(_state(2, mode="fixed")))
        entered, release = air.hold_model
        try:
            await asyncio.wait_for(entered.wait(), 1.)
            update.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await update
            assert air.peers[medium.peer_for("1:radio0")]["rx"] == "off"
            assert not medium.is_ready("1:radio0")
        finally:
            release.set()
            if not update.done():
                update.cancel()
                await asyncio.gather(update, return_exceptions=True)


async def _command(path, command):
    reader, writer = await asyncio.open_unix_connection(path)
    try:
        writer.write(f"{command}\n".encode("ascii"))
        await writer.drain()
        return await asyncio.wait_for(reader.readline(), 1.)
    finally:
        await _close(writer)


@pytest.mark.skipif(not os.environ.get("NOVA_VE_VWIFI_MEDIUM"), reason="requires an external nova-v1 medium")
@pytest.mark.asyncio
async def test_real_medium_reports_verified_models_positions_and_receive_state():
    binary = Path(os.environ["NOVA_VE_VWIFI_MEDIUM"])
    assert binary.is_absolute()
    with tempfile.TemporaryDirectory(prefix="nva-") as root:
        directory = Path(root)
        path = directory / "air.ctl"
        proc = await asyncio.create_subprocess_exec(binary, directory / "air.sock", "-c", path)
        medium = Medium(directory, server_pid=proc.pid, domain=("lab", "radio"))
        try:
            async with asyncio.timeout(2.):
                while True:
                    assert proc.returncode is None
                    try:
                        await medium.check_version()
                        break
                    except MediumUnavailableError:
                        await asyncio.sleep(0.01)
            foreign = Medium(directory, server_pid=os.getpid(), domain=("lab", "radio"))
            with pytest.raises(MediumUnavailableError, match="peer PID"):
                await foreign.check_version()
            with pytest.raises(MediumUnavailableError, match="peer PID"):
                await foreign.connect("1:radio0")
            assert foreign.live_peers() == {}
            await medium.connect("1:radio0", frequency=2412)
            await medium.connect("2:radio0")
            first = medium.peer_for("1:radio0")
            second = medium.peer_for("2:radio0")
            assert await _command(path, f"GET_RX {second}") == b"OK off\n"
            await medium.apply(_state(1, scale=1.))
            assert await _command(path, f"GET_POS {second}") == b"OK 10.00 0.00 0.00\n"
            assert await _command(path, f"GET_RX {first}") == b"OK fixed 2412\n"
            assert await _command(path, f"GET_RX {second}") == b"OK guest\n"
            await medium.apply(_state(2, mode="fixed", points={"1:radio0": [0, 0]}))
            assert (await _command(path, "GET_MODEL")).startswith(b"OK model=none ")
            assert await _command(path, f"GET_RX {second}") == b"OK off\n"
        finally:
            await medium.close()
            if proc.returncode is None:
                proc.terminate()
            await asyncio.wait_for(proc.wait(), 2.)
