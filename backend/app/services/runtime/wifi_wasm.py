# SPDX-License-Identifier: Apache-2.0
"""Managed module loading and bounded execution over private subprocess pipes."""

from __future__ import annotations

import asyncio
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import sys

MAX_MODULE_BYTES = 512 * 1024
MAX_EVENT_BYTES = 65535

_RUNNER = Path(__file__).resolve().with_name("wifi_wasm_runner.py")
_START_TIMEOUT_S = 3.0
_EVENT_TIMEOUT_S = 1.0
_STOP_TIMEOUT_S = 1.0
_MAGIC = b"\x00asm\x01\x00\x00\x00"
_ENDPOINT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_HEADER = struct.Struct("<i")
_EVENT = struct.Struct("<BBH")
_ERRORS = {
    -1: "Invalid Wasm module binary",
    -2: "Wasm module imports are unsupported",
    -3: "Wasm module has an incompatible export ABI",
    -4: "Wasm buffer does not fit in linear memory",
    -5: "Wasm module could not initialize within sandbox limits",
    -6: "Wasm execution exhausted fuel",
    -7: "Wasm event trapped",
    -8: "Invalid Wasm output length",
}
_STARTING: set[asyncio.Task[asyncio.subprocess.Process]] = set()
_RUNNERS: set[asyncio.subprocess.Process] = set()


def has_unreaped_processors() -> bool:
    _RUNNERS.difference_update({process for process in _RUNNERS if process.returncode is not None})
    return bool(_STARTING or _RUNNERS)


def _check_binary(data: bytes) -> None:
    if not isinstance(data, bytes) or len(data) > MAX_MODULE_BYTES or not data.startswith(_MAGIC):
        raise ValueError("Expected a raw Wasm module of at most 512 KiB")


def _runner_command(*args: str) -> list[str]:
    # Python 3.12 -S reports the base prefix even when launched through a venv.
    exe = Path(sys.executable)
    if sys.flags.no_site and not (exe.parent.parent / "pyvenv.cfg").is_file():
        scripts = "Scripts/python.exe" if os.name == "nt" else "bin/python"
        installed = _RUNNER.parents[3] / ".venv" / scripts
        if installed.is_file():
            exe = installed
    return [str(exe), "-I", "-B", str(_RUNNER), str(os.getpid()), *args]


@lru_cache(maxsize=16)
def _validate_binary(data: bytes) -> None:
    try:
        proc = subprocess.run(
            _runner_command("--validate"), input=data, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, cwd=_RUNNER.anchor, env={},
            timeout=_START_TIMEOUT_S, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Wasm validation timed out") from exc
    except OSError as exc:
        raise ValueError("Wasm sandbox could not start") from exc
    if proc.returncode != 0 or len(proc.stdout) != _HEADER.size:
        raise ValueError("Wasm sandbox could not initialize; check the backend environment")
    (status,) = _HEADER.unpack(proc.stdout)
    if status != 0:
        raise ValueError(_ERRORS.get(status, "Invalid Wasm sandbox response"))


def validate_module(data: bytes) -> None:
    _check_binary(data)
    _validate_binary(data)


def load_module(directory: Path, endpoint: str, sha256: str) -> bytes:
    if not isinstance(endpoint, str) or not _ENDPOINT.fullmatch(endpoint):
        raise ValueError("Invalid Wasm endpoint name")
    if not isinstance(sha256, str) or not _DIGEST.fullmatch(sha256):
        raise ValueError("Invalid Wasm module digest")
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        raise ValueError("No-follow Wasm module loading is unavailable")

    try:
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(
                f"{endpoint}.{sha256}.wasm", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
        finally:
            os.close(directory_fd)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)):
                raise ValueError("Wasm module must be a private regular file")
            if not len(_MAGIC) <= info.st_size <= MAX_MODULE_BYTES:
                raise ValueError("Invalid Wasm module size")
            data = stream.read(MAX_MODULE_BYTES + 1)
    except OSError as exc:
        raise ValueError("Could not open the staged Wasm module") from exc

    if len(data) != info.st_size:
        raise ValueError("Wasm module size changed while reading")
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("Wasm module digest mismatch")
    _check_binary(data)
    return data


def _kill_runner(process: asyncio.subprocess.Process) -> None:
    try:
        process.kill()
    except ProcessLookupError:
        # A faulting runner can exit before its pipe response is read.
        pass
    assert process.stdin is not None
    process.stdin.close()


def _observe_start(task: asyncio.Task[asyncio.subprocess.Process]) -> None:
    _STARTING.discard(task)
    if not task.cancelled() and task.exception() is None:
        _RUNNERS.add(task.result())


def _kill_abandoned_start(task: asyncio.Task[asyncio.subprocess.Process]) -> None:
    if not task.cancelled() and task.exception() is None:
        _kill_runner(task.result())


async def _start_runner() -> asyncio.subprocess.Process:
    start = asyncio.create_task(asyncio.create_subprocess_exec(
        *_runner_command(), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, cwd=_RUNNER.anchor, env={},
    ))
    _STARTING.add(start)
    start.add_done_callback(_observe_start)
    try:
        # The creator can be canceled after the OS starts a child but before Python returns it.
        return await asyncio.shield(start)
    except asyncio.CancelledError:
        start.add_done_callback(_kill_abandoned_start)
        raise


class Processor:
    def __init__(self, data: bytes) -> None:
        _check_binary(data)
        self._data = data
        self._process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    async def __aenter__(self) -> Processor:
        if self._process is not None:
            raise RuntimeError("Wasm processor is already running")
        try:
            async with asyncio.timeout(_START_TIMEOUT_S):
                process = await _start_runner()
                self._process = process
                writer, reader = process.stdin, process.stdout
                assert writer is not None and reader is not None
                writer.write(_HEADER.pack(len(self._data)))
                writer.write(self._data)
                await writer.drain()
                (status,) = _HEADER.unpack(await reader.readexactly(_HEADER.size))
                if status != 0:
                    raise ValueError(_ERRORS.get(status, "Invalid Wasm sandbox response"))
        except TimeoutError as exc:
            await self._stop()
            raise RuntimeError("Wasm processor startup timed out") from exc
        except (OSError, asyncio.IncompleteReadError) as exc:
            await self._stop()
            raise RuntimeError("Wasm sandbox could not start; check the backend environment") from exc
        except (ValueError, asyncio.CancelledError):
            await self._stop()
            raise
        return self

    async def event(self, kind: int, port: int, payload: bytes) -> bytes:
        if type(kind) is not int or not 1 <= kind <= 5:
            raise ValueError("Invalid Wasm event kind")
        if type(port) is not int or port not in (0, 1) or (port and kind != 2):
            raise ValueError("Invalid Wasm event port")
        if not isinstance(payload, bytes) or len(payload) > MAX_EVENT_BYTES:
            raise ValueError("Expected a Wasm event payload of at most 65535 bytes")

        async with self._lock:
            process = self._process
            if process is None:
                raise RuntimeError("Wasm processor is not running")
            writer, reader = process.stdin, process.stdout
            assert writer is not None and reader is not None
            try:
                async with asyncio.timeout(_EVENT_TIMEOUT_S):
                    writer.write(_EVENT.pack(kind, port, len(payload)))
                    writer.write(payload)
                    await writer.drain()
                    (length,) = _HEADER.unpack(await reader.readexactly(_HEADER.size))
                    if not 0 <= length <= MAX_EVENT_BYTES:
                        raise RuntimeError(_ERRORS.get(length, "Invalid Wasm output length"))
                    return await reader.readexactly(length)
            except TimeoutError as exc:
                await self._stop()
                raise RuntimeError("Wasm event timed out") from exc
            except (OSError, asyncio.IncompleteReadError) as exc:
                await self._stop()
                raise RuntimeError("Wasm runner closed its event pipe") from exc
            except (RuntimeError, asyncio.CancelledError):
                await self._stop()
                raise

    async def __aexit__(self, *exc: object) -> None:
        await self._stop()

    async def _stop(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        _kill_runner(process)
        try:
            await asyncio.wait_for(process.wait(), _STOP_TIMEOUT_S)
        except TimeoutError as exc:
            raise RuntimeError("Wasm runner did not exit after termination") from exc
        _RUNNERS.discard(process)
