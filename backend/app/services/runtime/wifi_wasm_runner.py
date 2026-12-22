# SPDX-License-Identifier: Apache-2.0
"""Isolated core-Wasm runner with no host capabilities in the instance."""

from __future__ import annotations

import struct
import sys

import wasmtime

_MAX_MODULE_BYTES = 512 * 1024
_MAX_EVENT_BYTES = 65535
_MAX_MEMORY_BYTES = 8 * 1024 * 1024
_FUEL = 1_000_000
_HEADER = struct.Struct("<i")
_EVENT = struct.Struct("<BBH")

_INVALID_MODULE = -1
_IMPORTS = -2
_ABI = -3
_BUFFER = -4
_INIT = -5
_OUT_OF_FUEL = -6
_TRAP = -7
_OUTPUT_LENGTH = -8


class _Rejected(Exception):
    pass


def _instantiate(data: bytes) -> tuple[wasmtime.Store, wasmtime.Memory, wasmtime.Func, int]:
    if not data.startswith(b"\x00asm\x01\x00\x00\x00"):
        raise _Rejected(_INVALID_MODULE)

    config = wasmtime.Config()
    config.consume_fuel = True
    config.parallel_compilation = False
    config.cranelift_opt_level = "none"
    config.wasm_component_model = False
    config.wasm_threads = False
    config.wasm_multi_memory = False
    config.wasm_memory64 = False
    config.wasm_custom_page_sizes = False
    config.wasm_function_references = False
    config.wasm_gc = False
    # Keep the native reservation small enough to enforce a separate compiler/process limit.
    config.memory_reservation = _MAX_MEMORY_BYTES
    config.memory_guard_size = 65536
    config.memory_reservation_for_growth = 0
    engine = wasmtime.Engine(config)
    try:
        module = wasmtime.Module(engine, data)
    except wasmtime.WasmtimeError as exc:
        raise _Rejected(_INVALID_MODULE) from exc
    if module.imports:
        raise _Rejected(_IMPORTS)

    types = {item.name: item.type for item in module.exports if item.name in ("memory", "buffer", "event")}
    if not isinstance(types.get("memory"), wasmtime.MemoryType):
        raise _Rejected(_ABI)
    i32 = wasmtime.ValType.i32()
    for name, count in (("buffer", 0), ("event", 3)):
        ty = types.get(name)
        if not isinstance(ty, wasmtime.FuncType) or ty.params != [i32] * count or ty.results != [i32]:
            raise _Rejected(_ABI)

    store = wasmtime.Store(engine)
    store.set_limits(memory_size=_MAX_MEMORY_BYTES, table_elements=4096, instances=1, tables=1, memories=1)
    store.set_fuel(_FUEL)
    exports = wasmtime.Instance(store, module, []).exports(store)
    memory, buffer, event = exports["memory"], exports["buffer"], exports["event"]
    assert isinstance(memory, wasmtime.Memory)
    assert isinstance(buffer, wasmtime.Func) and isinstance(event, wasmtime.Func)
    offset = buffer(store)
    if not 0 <= offset <= memory.data_len(store) - _MAX_EVENT_BYTES:
        raise _Rejected(_BUFFER)
    return store, memory, event, offset


def _run(validate: bool) -> None:
    source, sink = sys.stdin.buffer, sys.stdout.buffer
    if validate:
        data = source.read(_MAX_MODULE_BYTES + 1)
    else:
        header = source.read(_HEADER.size)
        if len(header) != _HEADER.size:
            return
        (size,) = _HEADER.unpack(header)
        if not 0 < size <= _MAX_MODULE_BYTES:
            return
        data = source.read(size)
        if len(data) != size:
            return

    try:
        if len(data) > _MAX_MODULE_BYTES:
            raise _Rejected(_INVALID_MODULE)
        store, memory, event, offset = _instantiate(data)
    except _Rejected as exc:
        sink.write(_HEADER.pack(exc.args[0]))
        return
    except wasmtime.Trap as exc:
        sink.write(_HEADER.pack(_OUT_OF_FUEL if exc.trap_code == wasmtime.TrapCode.OUT_OF_FUEL else _INIT))
        return
    except wasmtime.WasmtimeError:
        sink.write(_HEADER.pack(_INIT))
        return

    sink.write(_HEADER.pack(0))
    sink.flush()
    if validate:
        return
    del data
    while True:
        header = source.read(_EVENT.size)
        if len(header) != _EVENT.size:
            return
        kind, port, size = _EVENT.unpack(header)
        if size and source.readinto(memory.get_buffer_ptr(store, size, offset)) != size:
            return
        store.set_fuel(_FUEL)
        try:
            length = event(store, kind, port, size)
        except wasmtime.Trap as exc:
            sink.write(_HEADER.pack(_OUT_OF_FUEL if exc.trap_code == wasmtime.TrapCode.OUT_OF_FUEL else _TRAP))
            return
        except wasmtime.WasmtimeError:
            sink.write(_HEADER.pack(_TRAP))
            return
        if not 0 <= length <= _MAX_EVENT_BYTES:
            sink.write(_HEADER.pack(_OUTPUT_LENGTH))
            return
        sink.write(_HEADER.pack(length))
        if length:
            # Fetch the view after event(), which may have grown or moved linear memory.
            sink.write(memory.get_buffer_ptr(store, length, offset))
        sink.flush()


if __name__ == "__main__":
    if sys.platform == "linux":
        import ctypes
        import os
        import resource
        import signal

        libc = ctypes.CDLL(None, use_errno=True)
        zero = ctypes.c_ulong(0)
        if libc.prctl(1, ctypes.c_ulong(signal.SIGKILL), zero, zero, zero) != 0:  # PR_SET_PDEATHSIG
            raise OSError(ctypes.get_errno(), "Could not arm Wasm runner parent-death signal")
        # The launcher may have exited before prctl armed the signal.
        if os.getppid() != int(sys.argv[1]):
            sys.exit(1)

        cap = 512 * 1024 * 1024
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        resource.setrlimit(resource.RLIMIT_AS, (cap if soft == resource.RLIM_INFINITY else min(soft, cap), hard))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    _run(sys.argv[2:] == ["--validate"])
