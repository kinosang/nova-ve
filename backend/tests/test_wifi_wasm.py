# SPDX-License-Identifier: Apache-2.0
"""Integration tests for isolated wireless processors and their staged modules."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import hashlib
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
from types import SimpleNamespace

import pytest
from wasmtime import wat2wasm

from app.services.runtime import wifi_wasm


def _module(
    body: str = "i32.const 0",
    *,
    declarations: str = "",
    memory: str = "1",
    buffer: str = ' (func (export "buffer") (result i32) i32.const 1)',
    event: str = '(func (export "event") (param i32 i32 i32) (result i32)',
) -> bytes:
    return bytes(wat2wasm(f'''(module
        {declarations}
        (memory (export "memory") {memory})
        {buffer}
        {event} {body}))'''))


@pytest.mark.asyncio
async def test_events_use_the_fixed_buffer_and_keep_state_per_instance() -> None:
    module = _module('''
        i32.const 1 global.get $count i32.store8
        i32.const 2 local.get 0 local.get 1 i32.add i32.store8
        global.get $count i32.const 1 i32.add global.set $count
        local.get 2''', declarations="(global $count (mut i32) (i32.const 1))")
    wifi_wasm.validate_module(module)

    async with wifi_wasm.Processor(module) as first, wifi_wasm.Processor(module) as second:
        assert await first.event(2, 1, b"1234") == b"\x01\x0334"
        assert await first.event(2, 0, b"567") == b"\x02\x027"
        assert await second.event(2, 0, b"xyz") == b"\x01\x02z"

    async with wifi_wasm.Processor(module) as fresh:
        assert await fresh.event(2, 0, b"abc") == b"\x01\x02c"


@pytest.mark.asyncio
async def test_event_payload_boundary_preserves_arbitrary_bytes() -> None:
    module = _module("local.get 2")
    payload = bytes(range(256)) * 255 + bytes(range(255))
    async with wifi_wasm.Processor(module) as processor:
        assert await processor.event(2, 0, payload) == payload
        with pytest.raises(ValueError):
            await processor.event(2, 0, payload + b"x")
        assert await processor.event(2, 0, b"new") == b"new"


@pytest.mark.parametrize("import_namespace", ["host", "wasi_snapshot_preview1"])
def test_modules_cannot_import_host_functions(import_namespace: str) -> None:
    module = _module(declarations=f'(import "{import_namespace}" "read" (func))')
    with pytest.raises(ValueError, match="imports"):
        wifi_wasm.validate_module(module)


@pytest.mark.parametrize("module", [
    _module(buffer=""),
    _module(buffer='(func (export "buffer") (result i64) i64.const 1)'),
    _module(event='(func (export "event") (param i32 i32 i64) (result i32)'),
    _module(buffer='(func (export "buffer") (result i32) i32.const -1)'),
    _module(buffer='(func (export "buffer") (result i32) i32.const 2)'),
])
def test_validation_rejects_wrong_abi_or_short_buffer(module: bytes) -> None:
    with pytest.raises(ValueError, match="ABI|buffer"):
        wifi_wasm.validate_module(module)


@pytest.mark.parametrize("module", [b"(module)", b"\x00asm\x01\x00\x00\x00" + bytes(512 * 1024)])
def test_validation_accepts_only_bounded_binary_modules(module: bytes) -> None:
    with pytest.raises(ValueError):
        wifi_wasm.validate_module(module)


def test_validation_rejects_initial_memory_above_limit() -> None:
    with pytest.raises(ValueError, match="initialize"):
        wifi_wasm.validate_module(_module(memory="129"))


def test_start_function_also_runs_under_fuel_limit() -> None:
    module = _module(declarations="(func $start (loop br 0)) (start $start)")
    with pytest.raises(ValueError, match="fuel"):
        wifi_wasm.validate_module(module)


@pytest.mark.asyncio
async def test_invalid_module_cannot_start_an_unvalidated_processor() -> None:
    module = _module(declarations='(import "host" "read" (func))')
    with pytest.raises(ValueError, match="imports"):
        async with wifi_wasm.Processor(module):
            pytest.fail("Processor accepted a module with an import")


@pytest.mark.asyncio
async def test_guest_can_grow_memory_up_to_the_limit_only() -> None:
    module = _module('''
        local.get 2 memory.grow local.set 0
        i32.const 1 local.get 0 i32.store8
        i32.const 1''')
    async with wifi_wasm.Processor(module) as processor:
        assert await processor.event(2, 0, bytes(127)) == b"\x01"
        assert await processor.event(2, 0, b"x") == b"\xff"
        assert await processor.event(2, 0, b"") == b"\x80"


@pytest.mark.asyncio
async def test_fuel_exhaustion_ends_only_the_faulting_processor() -> None:
    module = _module('''
        local.get 2 i32.eqz
        if (loop br 0) end
        local.get 2''')
    async with wifi_wasm.Processor(module) as faulty, wifi_wasm.Processor(module) as healthy:
        with pytest.raises(RuntimeError, match="fuel"):
            await faulty.event(4, 0, b"")
        with pytest.raises(RuntimeError, match="not running"):
            await faulty.event(2, 0, b"retry")
        assert await healthy.event(2, 0, b"unaffected") == b"unaffected"


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [-1, 65536])
async def test_invalid_output_length_fails_the_entire_event(length: int) -> None:
    async with wifi_wasm.Processor(_module(f"i32.const {length}")) as processor:
        with pytest.raises(RuntimeError, match="output length"):
            await processor.event(2, 0, b"input")


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(signal, "SIGSTOP"), reason="requires POSIX process suspension")
async def test_stalled_runner_is_killed_and_reaped_at_event_deadline() -> None:
    async with wifi_wasm.Processor(_module("local.get 2")) as processor:
        process = processor._process
        assert process is not None
        assert wifi_wasm.has_unreaped_processors()
        process.send_signal(signal.SIGSTOP)
        with pytest.raises(RuntimeError, match="timed out"):
            await processor.event(2, 0, b"wait")
        assert process.returncode == -signal.SIGKILL
        assert not wifi_wasm.has_unreaped_processors()


@pytest.mark.parametrize(
    ("no_site", "adjacent_venv", "use_adjacent"),
    [(False, True, False), (True, True, True), (True, False, False)],
)
def test_interpreter_selection_for_system_python(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_site: bool,
    adjacent_venv: bool,
    use_adjacent: bool,
) -> None:
    root = tmp_path / "backend"
    runner = root / "app" / "services" / "runtime" / "wifi_wasm_runner.py"
    venv_python = root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if adjacent_venv:
        venv_python.parent.mkdir(parents=True)
        venv_python.touch()
    system_python = tmp_path / "system" / "bin" / "python"
    monkeypatch.setattr(wifi_wasm, "_RUNNER", runner)
    monkeypatch.setattr(
        wifi_wasm, "sys", SimpleNamespace(executable=str(system_python), flags=SimpleNamespace(no_site=no_site)),
    )
    assert wifi_wasm._runner_command()[0] == str(venv_python if use_adjacent else system_python)


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="requires Linux PID descriptors")
async def test_stopped_runner_dies_when_its_parent_is_killed() -> None:
    program = """
import asyncio, os, signal, sys
from app.services.runtime.wifi_wasm import Processor

async def main():
    async with Processor(bytes.fromhex(sys.argv[1])) as processor:
        child = processor._process
        print(child.pid, flush=True)
        child.send_signal(signal.SIGSTOP)
        os.waitid(os.P_PID, child.pid, os.WSTOPPED)
        print("stopped", flush=True)
        await asyncio.Event().wait()

asyncio.run(main())
"""
    parent = await asyncio.create_subprocess_exec(
        sys.executable, "-c", program, _module().hex(),
        cwd=Path(wifi_wasm.__file__).resolve().parents[3],
        stdout=asyncio.subprocess.PIPE,
    )
    assert parent.stdout is not None
    try:
        line = await asyncio.wait_for(parent.stdout.readline(), 5)
        pidfd = os.pidfd_open(int(line))
        try:
            assert await asyncio.wait_for(parent.stdout.readline(), 2) == b"stopped\n"
            parent.kill()
            assert await asyncio.wait_for(parent.wait(), 2) == -signal.SIGKILL
            assert select.select([pidfd], [], [], 2)[0] == [pidfd]
        finally:
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            os.close(pidfd)
    finally:
        if parent.returncode is None:
            with suppress(ProcessLookupError):
                parent.kill()
            await asyncio.wait_for(parent.wait(), 2)


@pytest.mark.asyncio
async def test_canceled_start_is_tracked_until_real_runner_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    start = asyncio.create_subprocess_exec
    spawned = asyncio.get_running_loop().create_future()
    deliver_process = asyncio.Event()

    async def delay_start(*args, **kwargs):
        process = await start(*args, **kwargs)
        spawned.set_result(process)
        await deliver_process.wait()
        return process

    monkeypatch.setattr(wifi_wasm.asyncio, "create_subprocess_exec", delay_start)
    processor = wifi_wasm.Processor(_module())
    enter = asyncio.create_task(processor.__aenter__())
    process = None
    try:
        process = await asyncio.wait_for(asyncio.shield(spawned), 2)
        enter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await enter
        assert wifi_wasm.has_unreaped_processors()

        deliver_process.set()
        await asyncio.wait_for(process.wait(), 2)
        assert not wifi_wasm.has_unreaped_processors()
    finally:
        deliver_process.set()
        if not enter.done():
            enter.cancel()
            with suppress(asyncio.CancelledError):
                await enter
        if process is not None and process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await asyncio.wait_for(process.wait(), 2)


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux parent-death signaling")
def test_runner_rejects_missing_expected_parent() -> None:
    command = [sys.executable, "-I", "-B", str(wifi_wasm._RUNNER), "0", "--validate"]
    result = subprocess.run(command, input=_module(), capture_output=True, timeout=5, check=False)
    assert result.returncode != 0
    assert result.stdout == b""


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="requires no-follow managed files")
def test_staged_module_requires_matching_digest_and_private_regular_file(tmp_path: Path) -> None:
    module = _module()
    digest = hashlib.sha256(module).hexdigest()
    path = tmp_path / f"endpoint-1.{digest}.wasm"
    path.write_bytes(module)
    path.chmod(0o600)
    assert wifi_wasm.load_module(tmp_path, "endpoint-1", digest) == module

    path.write_bytes(_module("i32.const 1"))
    with pytest.raises(ValueError, match="digest"):
        wifi_wasm.load_module(tmp_path, "endpoint-1", digest)

    path.write_bytes(module)
    path.chmod(0o644)
    with pytest.raises(ValueError, match="private"):
        wifi_wasm.load_module(tmp_path, "endpoint-1", digest)

    path.rename(tmp_path / "actual.wasm")
    (tmp_path / "actual.wasm").chmod(0o600)
    path.symlink_to("actual.wasm")
    with pytest.raises(ValueError):
        wifi_wasm.load_module(tmp_path, "endpoint-1", digest)

    with pytest.raises(ValueError):
        wifi_wasm.load_module(tmp_path, "../endpoint-1", digest)
