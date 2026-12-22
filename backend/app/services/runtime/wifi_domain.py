# SPDX-License-Identifier: Apache-2.0
"""Per-domain wireless runtime lifecycle, netns worker, recovery, and status."""

from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import ExitStack, contextmanager, suppress
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import select
import shutil
import signal
import socket
import stat
import sys
import tempfile
import threading
import time
from typing import Any, Iterator
from uuid import uuid4

from app.services.runtime.wifi_adapter import SUPPORTED_TRANSPORTS, serve_endpoint
from app.services.runtime.wifi_medium import Medium, MediumError, PROTOCOL, verify_peer_pid
from app.services.runtime.wifi_wasm import MAX_MODULE_BYTES, has_unreaped_processors, load_module

fcntl: Any = None
try:
    import fcntl as _fcntl

    fcntl = _fcntl
except ImportError:  # pragma: no cover - non-Linux fallback
    pass

logger = logging.getLogger("nova-ve.wifi_domain")

MAX_RECOVERY_ATTEMPTS = 3
RECOVERY_BACKOFFS_S: tuple[float, ...] = (0.05, 0.15, 0.35)
JOIN_CONNECT_TIMEOUT_S = 5.0
WORKER_READY_TIMEOUT_S = 5.0
RPC_TIMEOUT_S = 10.0
_RPC_LIMIT = 256 * 1024
_ERROR_LIMIT = 512
_ENDPOINT_LIMIT = 256
_LAUNCH_RECORD_LIMIT = 16 * 1024
_WORKER_TERM_WAIT_MS = 4000
_WIFI_RUN_ROOT = Path(os.environ.get("NOVA_VE_WIFI_RUN_ROOT", "/run/nova-ve/wifi"))
_STATUS_ENDPOINT = "Wireless endpoint unavailable"
_STATUS_MEDIUM = "vwifi-medium exited unexpectedly"
_STATUS_APPLY = "Wireless medium state update failed"
_STATUS_OFFLINE = "Wireless domain worker is not running"
_STATUS_UNAVAILABLE = "Wireless worker status unavailable"
_STATUS_PIN = "Cannot verify pinned Wasm module"
_STATUS_STOP = "Wireless domain teardown failed"
_STATUS_RECOVER = f"Wireless domain recovery failed after {MAX_RECOVERY_ATTEMPTS} attempts"
_PUBLIC_ERRORS = frozenset({
    _STATUS_ENDPOINT, _STATUS_MEDIUM, _STATUS_APPLY, _STATUS_OFFLINE, _STATUS_UNAVAILABLE,
    _STATUS_PIN, _STATUS_STOP, _STATUS_RECOVER,
})
_ENDPOINT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_PROFILE_DIGEST = re.compile(r"[0-9a-f]{64}")
_JOIN_ID = re.compile(r"[0-9a-f]{32}")
_ENDPOINT_FIELDS = (
    "key", "node_id", "endpoint", "domain_id", "transport", "attachment", "role",
    "directory", "socket", "mac", "profile", "profile_digest", "receive",
    "codec", "interface_index", "frequency", "channel",
)

_LOCAL_LOCKS_GUARD = threading.Lock()
_LOCAL_LOCKS: dict[tuple[str, str], threading.RLock] = {}


# ---------------------------------------------------------------------------
# Pure stdlib helpers (shared by unprivileged worker and controller paths)
# ---------------------------------------------------------------------------


def _process_start_ticks(pid: int) -> str | None:
    if pid <= 1:
        return None
    try:
        data = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    fields = data.rpartition(")")[2].split()
    if len(fields) <= 19 or fields[0] in {"Z", "X"}:
        return None
    return fields[19]


def _has_supported_attachment(endpoint: dict[str, Any]) -> bool:
    transport = endpoint.get("transport")
    attachment = endpoint.get("attachment")
    if transport != "wasm":
        return isinstance(transport, str) and transport in SUPPORTED_TRANSPORTS and attachment == transport

    codec = endpoint.get("codec")
    if not isinstance(codec, dict) or codec.get("kind") != "wasm":
        return False
    abi = codec.get("abi")
    if type(abi) is not int or abi != 1:
        return False
    digest = codec.get("sha256")
    if not isinstance(digest, str) or not _PROFILE_DIGEST.fullmatch(digest):
        return False
    if attachment == "ethernet":
        index = endpoint.get("interface_index")
        return type(index) is int and index >= 0 and "ports" not in codec
    if attachment == "virtio-serial":
        ports = codec.get("ports")
        return isinstance(ports, list) and 1 <= len(ports) <= 2 and "interface_index" not in endpoint
    return False


def _unlink_non_symlink(path: Path) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(info.st_mode):
        raise FileExistsError(f"Refusing to unlink non-socket path {path}")
    path.unlink(missing_ok=True)


def _endpoint_socket_path(directory: Path, endpoint_id: str) -> Path:
    return directory / f"{endpoint_id}.sock"


def _endpoint_socket_paths(directory: Path, ep: dict[str, Any]) -> Iterator[Path]:
    first = _endpoint_socket_path(directory, ep["endpoint"])
    yield first
    if ep["attachment"] == "virtio-serial" and len(ep["codec"]["ports"]) == 2:
        yield first.with_suffix(".sock.1")


def _public_error(error: object, default: str) -> str:
    if isinstance(error, str) and len(error) <= _ERROR_LIMIT and error in _PUBLIC_ERRORS:
        return error
    return default


def _format_status_entry(
    raw: dict[str, Any],
    *,
    revision: int | None = None,
    domain_error: str | None = None,
) -> dict[str, Any]:
    frames = raw.get("frames")
    entry: dict[str, Any] = {
        "transport": raw.get("transport") is True,
        "frames": min(max(frames, 0), 2**64 - 1) if type(frames) is int else 0,
    }
    signal_dbm = raw.get("signal_dbm")
    if type(signal_dbm) is int and -128 <= signal_dbm <= 127:
        entry.update(signal_dbm=signal_dbm, signal_source="vwifi")
    timestamp = raw.get("last_frame_at")
    if type(timestamp) in {float, int} and 0 <= timestamp <= 2**53:
        entry["last_frame_at"] = float(timestamp)
    if revision is None:
        revision = raw.get("revision")
    if type(revision) is int and 0 <= revision <= 2**63 - 1:
        entry["revision"] = revision
    error = domain_error or raw.get("error")
    if isinstance(error, str) and error:
        entry["error"] = _public_error(error, _STATUS_ENDPOINT)
    return entry


def _merge_worker_status(status: dict[str, Any], response: dict[str, Any]) -> bool:
    raw = response.get("status")
    if not isinstance(raw, dict):
        return False
    revision = response.get("revision")
    for key, item in raw.items():
        if isinstance(item, dict):
            status[key] = _format_status_entry(item, revision=revision)
    return True


def _same_endpoint(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return all(left.get(field) == right.get(field) for field in _ENDPOINT_FIELDS)


def _revision(state: dict[str, Any]) -> int:
    revision = state.get("revision")
    if type(revision) is not int or not 0 <= revision <= 2**63 - 1:
        raise ValueError("Wireless revision must be a non-negative 64-bit integer")
    return revision


class _DomainWorker:
    """Supervise endpoint adapters connected to the domain's external medium."""

    def __init__(
        self,
        *,
        ns: str,
        lab_id: str,
        domain_id: str,
        ctrl_sock: Path,
        server_pid: int,
    ) -> None:
        self.ns = ns
        self.lab_id = lab_id
        self.domain_id = domain_id
        self.ctrl_sock = ctrl_sock
        self.server_pid = server_pid
        self._server_start = _process_start_ticks(server_pid)
        self.medium = Medium(ctrl_sock.parent, server_pid=server_pid, domain=(lab_id, domain_id))
        self.endpoints: dict[str, dict[str, Any]] = {}
        self.stats: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.connect_errors: dict[str, str] = {}
        self.desired_state: dict[str, Any] | None = None
        self.applied_revision: int | None = None
        self._applied_state: dict[str, Any] | None = None
        self.last_error: str | None = None
        self._apply_lock = asyncio.Lock()
        self._membership_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._drain_done = asyncio.Event()
        self._drain_ok = False
        self._clients: set[asyncio.Task] = set()
        self._shutdown_clients: set[asyncio.Task] = set()

    def _server_alive(self) -> bool:
        return self._server_start is not None and _process_start_ticks(self.server_pid) == self._server_start

    async def _supervise_endpoint(self, key: str) -> None:
        endpoint = self.endpoints[key]
        stats = self.stats[key]
        attempt = 0
        while not self._stop_event.is_set():
            try:
                await serve_endpoint(endpoint, self.medium, stats)
            except (OSError, EOFError, RuntimeError, ValueError) as exc:
                logger.debug("Wireless endpoint %s: %s", key, exc)
                stats.update(transport=False, error=_STATUS_ENDPOINT)
                if self.medium.peer_for(key) is None and not str(exc).startswith("Guest socket not ready"):
                    self.connect_errors[key] = _STATUS_ENDPOINT
            else:
                attempt = 0
            if not self._server_alive():
                self.last_error = _STATUS_MEDIUM
                self._stop_event.set()
                return
            delay = min(2.0, 0.1 * (2 ** min(attempt, 4)))
            attempt += 1
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            except TimeoutError:
                continue

    async def _watch_active_endpoints(self) -> None:
        while not self._stop_event.is_set():
            async with self._apply_lock:
                state = self.desired_state
                if state is not None and isinstance(state.get("points"), dict) and any(
                    self.stats[key].get("transport") is True
                    and self.medium.peer_for(key) is not None
                    and (state is not self._applied_state or not self.medium.is_ready(key))
                    for key in state["points"] if key in self.stats
                ):
                    try:
                        await self.medium.apply(state)
                    except MediumError as exc:
                        logger.debug("Wireless medium state update failed: %s", exc)
                        self.last_error = _STATUS_APPLY
                    else:
                        self._applied_state = state
                        self.applied_revision = state["revision"]
                        self.last_error = None
            await asyncio.sleep(0.25 if self.last_error else 0.02)

    def _status_payload(self) -> dict[str, dict[str, Any]]:
        return {
            key: _format_status_entry(
                self.stats[key], revision=self.applied_revision, domain_error=self.last_error,
            )
            for key in sorted(self.endpoints)
        }

    async def _remove_endpoints(self, keys: list[str]) -> None:
        if not keys:
            return
        tasks = [self.tasks[key] for key in keys]
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        # Cancellation of the caller must not interrupt an adapter's teardown.
        await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))
        for key in keys:
            await self.medium.disconnect(key)
            del self.tasks[key]
            del self.endpoints[key]
            del self.stats[key]
            self.connect_errors.pop(key, None)

    async def _await_registrations(self, keys: list[str], node_id: int, *, reattach: bool) -> dict[str, str | None]:
        try:
            async with asyncio.timeout(JOIN_CONNECT_TIMEOUT_S):
                while True:
                    if self._stop_event.is_set():
                        raise RuntimeError("Wireless worker is shutting down")
                    if not self._server_alive():
                        raise RuntimeError("vwifi-medium is not running")
                    peers = {key: self.medium.peer_for(key) for key in keys}
                    if all(peers.values()):
                        return peers
                    for key in keys:
                        task = self.tasks[key]
                        if task.done():
                            task.result()
                            raise RuntimeError(f"Endpoint {key} stopped before connecting")
                        if not reattach and key in self.connect_errors:
                            raise RuntimeError(self.connect_errors[key])
                    await asyncio.sleep(0.02)
        except TimeoutError as exc:
            raise TimeoutError(f"Wireless registrations for node {node_id} did not become ready") from exc

    async def _accept_join_state(self, state: dict[str, Any] | None) -> None:
        if state is None:
            return
        async with self._apply_lock:
            if self.desired_state is None or state["revision"] >= self.desired_state["revision"]:
                if state != self.desired_state:
                    self.desired_state = state

    async def _handle_join(self, req: dict[str, Any]) -> dict[str, Any]:
        node_id = req["node_id"]
        endpoints = req.get("endpoints")
        state = req.get("state")
        if type(node_id) is not int or not isinstance(endpoints, list) or not endpoints:
            raise ValueError("Wireless join requires a node ID and a non-empty endpoint list")
        if state is not None:
            if not isinstance(state, dict):
                raise ValueError("state must be a dict")
            _revision(state)

        async with self._membership_lock:
            if self._stop_event.is_set():
                raise RuntimeError("Wireless worker is shutting down")
            full_set: dict[str, dict[str, Any]] = {}
            for ep in endpoints:
                ep_id = ep["endpoint"]
                key = ep["key"]
                if (
                    not isinstance(ep_id, str) or not _ENDPOINT_ID.fullmatch(ep_id)
                    or key != f"{node_id}:{ep_id}" or key in full_set
                    or ep.get("node_id") != node_id or ep.get("domain_id") != self.domain_id
                    or not _PROFILE_DIGEST.fullmatch(ep.get("profile_digest", ""))
                    or not _JOIN_ID.fullmatch(ep.get("join_id", ""))
                    or not _has_supported_attachment(ep)
                    or not isinstance(ep.get("codec"), dict)
                    or ep.get("receive") not in {"fixed", "guest"}
                ):
                    raise ValueError("Invalid resolved wireless endpoint")
                full_set[key] = ep

            existing = {key: ep for key, ep in self.endpoints.items() if ep["node_id"] == node_id}
            if existing:
                if full_set.keys() != existing.keys() or not all(
                    _same_endpoint(ep, existing[key]) and ep["join_id"] == existing[key]["join_id"]
                    for key, ep in full_set.items()
                ):
                    raise RuntimeError(f"Cannot reattach wireless node {node_id} with a different endpoint profile")
                peers = await self._await_registrations(list(existing), node_id, reattach=True)
                await self._accept_join_state(state)
                return {"ok": True, "peers": peers}

            if len(self.endpoints) + len(full_set) > _ENDPOINT_LIMIT:
                raise ValueError("Wireless domain endpoint limit exceeded")
            keys = list(full_set)
            for key, ep in full_set.items():
                self.endpoints[key] = ep
                self.stats[key] = {"transport": False, "frames": 0, "drops": {}}
                self.tasks[key] = asyncio.create_task(self._supervise_endpoint(key), name=f"wifi-sup-{key}")

            try:
                peers = await self._await_registrations(keys, node_id, reattach=False)
                await self._accept_join_state(state)
                return {"ok": True, "peers": peers, "status": self._status_payload()}
            except BaseException:
                await self._remove_endpoints(keys)
                raise

    async def _handle_leave(self, req: dict[str, Any]) -> dict[str, Any]:
        node_id = int(req["node_id"])
        join_id = req.get("join_id")
        async with self._membership_lock:
            keys = [
                key for key, ep in self.endpoints.items()
                if ep["node_id"] == node_id and (join_id is None or ep["join_id"] == join_id)
            ]
            if not keys:
                return {"ok": True, "remaining": len(self.endpoints)}
            await self._remove_endpoints(keys)
            async with self._apply_lock:
                if self.desired_state is not None and isinstance(self.desired_state.get("points"), dict):
                    self.desired_state["points"] = {
                        key: point for key, point in self.desired_state["points"].items()
                        if not key.startswith(f"{node_id}:")
                    }
        return {"ok": True, "remaining": len(self.endpoints)}

    async def _handle_apply(self, req: dict[str, Any]) -> dict[str, Any]:
        state = req.get("state")
        if not isinstance(state, dict):
            return {"ok": False, "error": "state must be a dict"}
        revision = _revision(state)
        async with self._apply_lock:
            current = self.desired_state
            if current is not None and revision < current["revision"]:
                return {
                    "ok": False,
                    "stale": True,
                    "error": f"Stale revision {revision} rejected (current={current['revision']})",
                    "status": self._status_payload(),
                }
            self.desired_state = state
            try:
                applied = await self.medium.apply(state)
            except MediumError as exc:
                self.last_error = _STATUS_APPLY
                return {"ok": False, "error": str(exc)[:_ERROR_LIMIT], "status": self._status_payload()}
            self._applied_state = state
            self.applied_revision = revision
            self.last_error = None
            return {"ok": True, "applied": applied, "status": self._status_payload()}

    async def _dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        op = req.get("op")
        if op == "shutdown":
            self._stop_event.set()
            await self._drain_done.wait()
            if not self._drain_ok:
                raise RuntimeError("Wireless worker teardown did not complete")
            return {"ok": True}
        if self._stop_event.is_set():
            raise RuntimeError("Wireless worker is shutting down")
        if op == "ping":
            if not self._server_alive():
                raise RuntimeError("vwifi-medium exited")
            await self.medium.check_version()
            return {
                "ok": True, "protocol": PROTOCOL, "ns": self.ns, "server_pid": self.server_pid,
                "revision": self.applied_revision, "endpoints": sorted(self.endpoints),
            }
        if op == "join":
            return await self._handle_join(req)
        if op == "leave":
            return await self._handle_leave(req)
        if op == "apply":
            return await self._handle_apply(req)
        if op == "status":
            if not self._server_alive():
                self.last_error = _STATUS_MEDIUM
            return {"ok": True, "revision": self.applied_revision, "status": self._status_payload()}
        raise ValueError("Unknown wireless worker operation")

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._clients.add(task)
        try:
            if self._drain_done.is_set():
                return
            line = await asyncio.wait_for(reader.readline(), timeout=RPC_TIMEOUT_S)
            if not line:
                return
            try:
                req = json.loads(line)
                if not isinstance(req, dict):
                    raise ValueError("Wireless worker request must be an object")
                if req.get("op") == "shutdown":
                    self._shutdown_clients.add(task)
                resp = await self._dispatch(req)
            except (OSError, EOFError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                resp = {"ok": False, "error": str(exc)[:_ERROR_LIMIT]}
            payload = json.dumps(resp, allow_nan=False).encode("utf-8") + b"\n"
            if len(payload) > _RPC_LIMIT:
                payload = b'{\"ok\":false,\"error\":\"Wireless worker response exceeds limit\"}\n'
            writer.write(payload)
            await asyncio.wait_for(writer.drain(), timeout=0.5)
        except (OSError, TimeoutError, ValueError) as exc:
            logger.debug("Wireless worker RPC failed: %s", exc)
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
            except (OSError, TimeoutError):
                writer.transport.abort()
            finally:
                self._shutdown_clients.discard(task)
                self._clients.discard(task)

    async def _watch_server(self) -> None:
        while not self._stop_event.is_set():
            if not self._server_alive():
                self.last_error = _STATUS_MEDIUM
                self._stop_event.set()
                return
            await asyncio.sleep(0.2)

    async def run(self) -> int:
        deadline = time.monotonic() + WORKER_READY_TIMEOUT_S
        while self._server_alive():
            try:
                await self.medium.check_version()
                break
            except MediumError:
                if time.monotonic() >= deadline:
                    return 1
                await asyncio.sleep(0.05)
        else:
            return 1

        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        bound = None
        old_umask = os.umask(0o177)
        try:
            listener.bind(str(self.ctrl_sock))
            bound = self.ctrl_sock.lstat()
        except BaseException:
            listener.close()
            raise
        finally:
            os.umask(old_umask)

        try:
            server = await asyncio.start_unix_server(self._handle_client, sock=listener, limit=_RPC_LIMIT)
        except BaseException:
            listener.close()
            with suppress(FileNotFoundError):
                if os.path.samestat(bound, self.ctrl_sock.lstat()):
                    self.ctrl_sock.unlink()
            raise

        watchers = [asyncio.create_task(self._watch_server()), asyncio.create_task(self._watch_active_endpoints())]
        loop = asyncio.get_running_loop()
        signals = []
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self._stop_event.set)
            except (NotImplementedError, RuntimeError):
                continue
            signals.append(sig)

        try:
            await self._stop_event.wait()
        finally:
            self._stop_event.set()
            try:
                cancelled = [*watchers, *(self._clients - self._shutdown_clients)]
                for task in cancelled:
                    task.cancel()
                await asyncio.gather(*cancelled, return_exceptions=True)
                await self._remove_endpoints(list(self.endpoints))
                await self.medium.close()
                self._drain_ok = not has_unreaped_processors()
            finally:
                # The controller may request shutdown after the medium has already exited.
                server.close()
                self._drain_done.set()
                for task in self._clients - self._shutdown_clients:
                    task.cancel()
                await asyncio.gather(*self._clients, return_exceptions=True)
                await server.wait_closed()
                for sig in signals:
                    loop.remove_signal_handler(sig)
                with suppress(FileNotFoundError):
                    if os.path.samestat(bound, self.ctrl_sock.lstat()):
                        self.ctrl_sock.unlink()
        return 0 if self._drain_ok and self._server_alive() else 1


def _worker_main(argv: list[str] | None = None) -> int:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        print("wifi worker refuses to run as root", file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(prog="wifi_domain --worker")
    parser.add_argument("--worker", action="store_true", required=True)
    parser.add_argument("--ns", required=True)
    parser.add_argument("--lab-id", required=True)
    parser.add_argument("--domain-id", required=True)
    parser.add_argument("--ctrl-sock", required=True)
    parser.add_argument("--server-pid", type=int, required=True)
    args = parser.parse_args(argv)
    worker = _DomainWorker(
        ns=args.ns,
        lab_id=args.lab_id,
        domain_id=args.domain_id,
        ctrl_sock=Path(args.ctrl_sock),
        server_pid=args.server_pid,
    )
    return asyncio.run(worker.run())


# ---------------------------------------------------------------------------
# Controller / compute-host runtime management (lazy app.* imports)
# ---------------------------------------------------------------------------


def _tmp_dir() -> Path:
    from app.config import get_settings

    return Path(get_settings().TMP_DIR)


def _ensure_private_dir(path: Path) -> Path:
    """Create and verify a service-owned 0700 directory without following symlinks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise OSError(f"Refusing symlink directory {path}")
    if not path.exists():
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        raise OSError(f"Expected plain directory at {path}")
    if hasattr(os, "geteuid") and info.st_uid != os.geteuid():
        raise OSError(f"Untrusted directory owner on {path}")
    os.chmod(path, 0o700)
    checked = os.stat(path, follow_symlinks=False)
    if checked.st_mode & 0o077:
        raise OSError(f"Failed to restrict permissions on {path}")
    return path


def _wifi_root() -> Path:
    return _ensure_private_dir(_tmp_dir() / "wifi")


def _state_dir() -> Path:
    return _ensure_private_dir(_wifi_root() / "domains")


def _locks_dir() -> Path:
    return _ensure_private_dir(_wifi_root() / "locks")


def _lab_token(lab_id: str) -> str:
    """Collision-resistant 96-bit URL-safe lab token (16 chars) for private paths."""
    from app.services import host_net

    try:
        instance_id = host_net.get_instance_id()
    except host_net.HostNetInstanceIdMissing:
        instance_id = "local"
    digest = hashlib.blake2b(f"{instance_id}:{lab_id}".encode("utf-8"), digest_size=12).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _dom_token(lab_id: str, domain_id: str) -> str:
    from app.services import host_net

    try:
        instance_id = host_net.get_instance_id()
    except host_net.HostNetInstanceIdMissing:
        instance_id = "local"
    digest = hashlib.blake2b(
        f"{instance_id}:{lab_id}:{domain_id}".encode("utf-8"), digest_size=12
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _write_dir_owner(directory: Path, lab_id: str, node_id: int) -> None:
    owner_file = directory / ".owner.json"
    if owner_file.is_symlink():
        raise OSError(f"Refusing symlinked owner marker {owner_file}")
    if owner_file.exists():
        try:
            existing = json.loads(owner_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise OSError(f"Unreadable owner marker {owner_file}") from exc
        if not isinstance(existing, dict) or existing.get("lab_id") != lab_id or existing.get("node_id") != int(node_id):
            raise OSError(f"Socket directory {directory} belongs to a different lab or node")
        return
    tmp = directory / ".owner.json.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"lab_id": lab_id, "node_id": int(node_id)}))
        os.replace(tmp, owner_file)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _dir_owned_by(directory: Path, lab_id: str, node_id: int | None = None) -> bool:
    owner_file = directory / ".owner.json"
    try:
        info = os.stat(owner_file, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            return False
        data = json.loads(owner_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or data.get("lab_id") != lab_id:
        return False
    if node_id is not None and data.get("node_id") != int(node_id):
        return False
    return True


def _node_socket_dir(lab_id: str, node_id: int) -> Path:
    w_root = _ensure_private_dir(_tmp_dir() / "w")
    node_dir = _ensure_private_dir(w_root / f"{_lab_token(lab_id)}-{int(node_id)}")
    _write_dir_owner(node_dir, lab_id, int(node_id))
    return node_dir


def _endpoint_directory(ep: dict[str, Any], lab_id: str, node_id: int) -> Path | None:
    raw_dir = ep.get("directory")
    ep_id = ep.get("endpoint")
    if not isinstance(raw_dir, str) or not isinstance(ep_id, str) or not _ENDPOINT_ID.fullmatch(ep_id):
        return None
    directory = Path(raw_dir)
    expected = _tmp_dir() / "w" / f"{_lab_token(lab_id)}-{node_id}"
    if directory != expected or directory.parent.is_symlink():
        return None
    try:
        info = directory.lstat()
    except OSError:
        return None
    if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
            or (hasattr(os, "geteuid") and info.st_uid != os.geteuid())):
        return None
    return directory if _dir_owned_by(directory, lab_id, node_id) else None


def _module_path(directory: Path, ep: dict[str, Any]) -> Path:
    return directory / f"{ep['endpoint']}.{ep['codec']['sha256']}.wasm"


def _verify_pinned_module(ep: dict[str, Any], lab_id: str, node_id: int) -> None:
    directory = _endpoint_directory(ep, lab_id, node_id)
    if directory is None:
        raise RuntimeError(_STATUS_PIN)
    try:
        load_module(directory, ep["endpoint"], ep["codec"]["sha256"])
    except (OSError, ValueError) as exc:
        logger.debug("Wireless endpoint %s pin verification failed: %s", ep["endpoint"], exc)
        raise RuntimeError(_STATUS_PIN) from exc


def _pin_module(directory: Path, ep: dict[str, Any], data: object) -> Path | None:
    digest = ep["codec"]["sha256"]
    if not isinstance(data, bytes) or not 8 <= len(data) <= MAX_MODULE_BYTES:
        raise ValueError("Invalid wireless Wasm module size")
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Wireless Wasm module digest mismatch")

    target = _module_path(directory, ep)
    try:
        target.lstat()
    except FileNotFoundError:
        fd, name = tempfile.mkstemp(prefix=".wasm-", dir=directory)
        stage = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                os.fchmod(stream.fileno(), 0o400)
            # Publish the complete, read-only file without replacing a live pin.
            try:
                os.link(stage, target, follow_symlinks=False)
            except FileExistsError:
                load_module(directory, ep["endpoint"], digest)
            else:
                return target
        finally:
            stage.unlink(missing_ok=True)
    else:
        load_module(directory, ep["endpoint"], digest)
    return None


def _state_path(lab_id: str, domain_id: str) -> Path:
    return _state_dir() / f"{_lab_token(lab_id)}-{_dom_token(lab_id, domain_id)}.json"


@contextmanager
def _domain_lock(lab_id: str, domain_id: str) -> Iterator[None]:
    key = (str(lab_id), str(domain_id))
    with _LOCAL_LOCKS_GUARD:
        tlock = _LOCAL_LOCKS.get(key)
        if tlock is None:
            tlock = threading.RLock()
            _LOCAL_LOCKS[key] = tlock

    with tlock:
        if fcntl is None:
            yield
            return
        locks_dir = _locks_dir()
        lock_file = locks_dir / f"{_lab_token(lab_id)}-{_dom_token(lab_id, domain_id)}.lock"
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_state(lab_id: str, domain_id: str) -> dict[str, Any] | None:
    path = _state_path(lab_id, domain_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("lab_id") != lab_id or data.get("domain_id") != domain_id:
        return None
    return data


def _read_state_readonly(lab_id: str, domain_id: str) -> dict[str, Any] | None:
    path = _tmp_dir() / "wifi" / "domains" / f"{_lab_token(lab_id)}-{_dom_token(lab_id, domain_id)}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("lab_id") != lab_id or data.get("domain_id") != domain_id:
        return None
    return data


def _write_state(lab_id: str, domain_id: str, state: dict[str, Any]) -> None:
    error = state.get("last_error")
    if error is not None and (public := _public_error(error, _STATUS_UNAVAILABLE)) != error:
        state = {**state, "last_error": public}
    path = _state_path(lab_id, domain_id)
    tmp = path.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(state, indent=2))
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _delete_state(lab_id: str, domain_id: str) -> None:
    _state_path(lab_id, domain_id).unlink(missing_ok=True)


def _all_domain_states(lab_id: str | None = None) -> list[dict[str, Any]]:
    sdir = _tmp_dir() / "wifi" / "domains"
    if not sdir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    pattern = "*.json" if lab_id is None else f"{_lab_token(lab_id)}-*.json"
    for path in sorted(sdir.glob(pattern)):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not data.get("lab_id") or not data.get("domain_id"):
            continue
        if lab_id is None or data["lab_id"] == lab_id:
            out.append(data)
    return out


def _process_create_time(pid: int | None) -> float | None:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return None
    import psutil

    try:
        return float(psutil.Process(pid).create_time())
    except psutil.Error:
        return None


def _verify_process_identity(
    pid: int | None,
    expected_create_time: float | None,
    *,
    role: str,
    ns: str | None = None,
    ctrl_sock: str | None = None,
    lab_id: str | None = None,
    domain_id: str | None = None,
    server_pid: int | None = None,
) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False
    if not isinstance(expected_create_time, (int, float)) or isinstance(expected_create_time, bool):
        return False
    import psutil

    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        if proc.create_time() != expected_create_time:
            return False
        cmdline = proc.cmdline()
    except psutil.Error:
        return False

    if not cmdline:
        return False
    if role == "worker":
        if "app.services.runtime.wifi_domain" not in cmdline or "--worker" not in cmdline:
            return False
        for option, value in (
            ("--ns", ns), ("--ctrl-sock", ctrl_sock), ("--lab-id", lab_id),
            ("--domain-id", domain_id), ("--server-pid", server_pid),
        ):
            if value is not None:
                try:
                    idx = cmdline.index(option)
                except ValueError:
                    return False
                if cmdline[idx + 1:idx + 2] != [str(value)]:
                    return False
    elif role == "server":
        medium = Path(os.environ.get("NOVA_VE_VWIFI_MEDIUM", "/opt/nova-ve/bin/vwifi-medium"))
        if not medium.is_absolute() or ctrl_sock is None:
            return False
        directory = Path(ctrl_sock).parent
        if cmdline != [str(medium.resolve()), str(directory / "air.sock"), "-c", str(directory / "air.ctl")]:
            return False
    else:
        return False

    proc_ns = Path(f"/proc/{pid}/ns/net")
    self_ns = Path("/proc/self/ns/net")
    if proc_ns.exists() and self_ns.exists():
        try:
            if os.path.samestat(proc_ns.stat(), self_ns.stat()):
                return False
        except OSError:
            return False
    return True


def _domain_worker_alive(state: dict[str, Any]) -> bool:
    ctrl = state.get("ctrl_sock")
    ns = state.get("ns")
    if state.get("protocol") != PROTOCOL or not isinstance(ctrl, str) or not isinstance(ns, str) or not ns:
        return False
    return _verify_process_identity(
        state.get("worker_pid"), state.get("worker_create_time"), role="worker", ns=ns,
        ctrl_sock=ctrl, lab_id=state["lab_id"], domain_id=state["domain_id"], server_pid=state.get("server_pid"),
    )


def _domain_processes_alive(state: dict[str, Any]) -> bool:
    if not _domain_worker_alive(state) or not _verify_process_identity(
        state.get("server_pid"), state.get("server_create_time"), role="server",
        ns=state["ns"], ctrl_sock=state["ctrl_sock"],
    ):
        return False
    w_ns = Path(f"/proc/{state['worker_pid']}/ns/net")
    s_ns = Path(f"/proc/{state['server_pid']}/ns/net")
    if w_ns.exists() and s_ns.exists():
        try:
            if not os.path.samestat(w_ns.stat(), s_ns.stat()):
                return False
        except OSError:
            return False
    return True


def _is_qemu_runtime_alive(runtime: dict[str, Any]) -> bool:
    pid = runtime.get("pid")
    expected = runtime.get("pid_create_time")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False
    if not isinstance(expected, (int, float)) or isinstance(expected, bool):
        return False
    import psutil

    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        if proc.create_time() != expected:
            return False
    except psutil.Error:
        return False
    return True


def _extract_runtime_wireless_endpoints(
    runtimes: list[dict[str, Any]],
) -> dict[tuple[str, str], dict[str, dict[str, Any]]]:
    """Map ``(lab_id, domain_id)`` -> ``{ep_key: ep_dict}`` for verified live QEMU runtimes."""
    live_map: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for rt in runtimes:
        if not isinstance(rt, dict) or rt.get("lab_cleanup_pending"):
            continue
        wireless_rt = rt.get("wireless")
        if not isinstance(wireless_rt, dict):
            continue
        if rt.get("kind") == "qemu" and not _is_qemu_runtime_alive(rt):
            continue
        lid = str(rt.get("lab_id") or "")
        nid = rt.get("node_id")
        if not lid or not isinstance(nid, int):
            continue
        for ep in wireless_rt.get("endpoints") or []:
            if not isinstance(ep, dict):
                continue
            dom_id = str(ep.get("domain_id") or "")
            ep_id = str(ep.get("endpoint") or "")
            ep_key = str(ep.get("key") or f"{nid}:{ep_id}")
            if not dom_id or not ep_id or ep_key != f"{nid}:{ep_id}":
                continue
            live_map.setdefault((lid, dom_id), {})[ep_key] = ep
    return live_map


def _live_qemu_endpoints_for_lab(lab_id: str) -> dict[str, dict[str, dict[str, Any]]]:
    rt_dir = _tmp_dir() / "node-runtime"
    if not rt_dir.is_dir():
        return {}
    prefix = f"{lab_id}-"
    runtimes: list[dict[str, Any]] = []
    for path in rt_dir.glob("*.json"):
        if not path.stem.startswith(prefix):
            continue
        try:
            rt = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(rt, dict) and rt.get("lab_id") == lab_id:
            runtimes.append(rt)
    extracted = _extract_runtime_wireless_endpoints(runtimes)
    return {dom_id: eps for (lid, dom_id), eps in extracted.items() if lid == lab_id}


def _rpc(state: dict[str, Any], payload: dict[str, Any], *, timeout: float = RPC_TIMEOUT_S) -> dict[str, Any]:
    sock_path = Path(state["ctrl_sock"])
    if not stat.S_ISSOCK(sock_path.lstat().st_mode):
        raise OSError(f"Invalid wireless worker control socket: {sock_path}")
    request = json.dumps(payload, allow_nan=False).encode("utf-8") + b"\n"
    if len(request) > _RPC_LIMIT:
        raise OSError("Wireless worker request exceeds limit")
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(sock_path))
        verify_peer_pid(client, state["worker_pid"])
        client.settimeout(max(0.001, deadline - time.monotonic()))
        client.sendall(request)
        raw = bytearray()
        while len(raw) <= _RPC_LIMIT:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Wireless worker response timed out")
            client.settimeout(remaining)
            chunk = client.recv(min(65536, _RPC_LIMIT + 1 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
            if raw.endswith(b"\n"):
                break
    if len(raw) > _RPC_LIMIT or not raw.endswith(b"\n"):
        raise OSError("Missing or oversized wireless worker response")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise OSError("Invalid response from wireless worker") from exc
    if not isinstance(data, dict):
        raise OSError("Invalid response from wireless worker")
    return data


def _matches_worker(state: dict[str, Any], ping: dict[str, Any]) -> bool:
    return (
        ping.get("ok") is True and ping.get("protocol") == PROTOCOL
        and ping.get("ns") == state["ns"] and ping.get("server_pid") == state["server_pid"]
    )


def _wait_worker_ready(state: dict[str, Any]) -> None:
    deadline = time.monotonic() + WORKER_READY_TIMEOUT_S
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        if not _domain_processes_alive(state):
            raise RuntimeError("Wireless domain processes exited before becoming ready")
        try:
            resp = _rpc(state, {"op": "ping"}, timeout=min(1.5, deadline - time.monotonic()))
            if _matches_worker(state, resp):
                return
            last_err = RuntimeError(str(resp.get("error") or "unexpected wireless worker identity"))
        except (OSError, ValueError) as exc:
            last_err = exc
        time.sleep(0.05)
    raise RuntimeError(f"Wireless domain worker did not become ready: {last_err}")


def _domain_points(
    lab: dict[str, Any], member_list: list[dict[str, Any]],
) -> dict[str, tuple[int | float, int | float]]:
    nodes = lab.get("nodes") or {}
    points: dict[str, tuple[int | float, int | float]] = {}
    for member in member_list:
        node_id = member["node_id"]
        endpoint = member["endpoint"]
        key = f"{node_id}:{endpoint}"
        node = nodes.get(str(node_id)) or {}
        raw_x = node.get("left", 0)
        raw_y = node.get("top", 0)
        if isinstance(raw_x, bool) or not isinstance(raw_x, (int, float)) or not math.isfinite(raw_x):
            raise ValueError(f"Invalid x coordinate for node {node_id}")
        if isinstance(raw_y, bool) or not isinstance(raw_y, (int, float)) or not math.isfinite(raw_y):
            raise ValueError(f"Invalid y coordinate for node {node_id}")
        points[key] = (raw_x, raw_y)
    return points


def _build_domain_state_payload(lab: dict[str, Any], domain: dict[str, Any], revision: int) -> dict[str, Any]:
    raw_members = [m for m in (domain.get("members") or []) if isinstance(m, dict)]
    return {
        "revision": int(revision),
        "mode": str(domain.get("mode") or "fixed"),
        "meters_per_unit": float(domain.get("meters_per_unit") or 0.1),
        "points": _domain_points(lab, raw_members),
    }


def _find_domain_doc(lab: dict[str, Any], domain_id: str) -> dict[str, Any]:
    for dom in lab.get("wireless_domains") or []:
        if isinstance(dom, dict) and str(dom.get("id") or "") == domain_id:
            return dom
    raise ValueError(f"Wireless domain {domain_id!r} not found in lab")


def _desired_domain_state(state: dict[str, Any], lab: dict[str, Any] | None) -> dict[str, Any] | None:
    saved = state.get("state")
    if lab is not None:
        with suppress(ValueError):
            domain = _find_domain_doc(lab, state["domain_id"])
            revision = int((lab.get("meta") or {}).get("revision") or 0)
            if saved is None or revision >= saved["revision"]:
                return _build_domain_state_payload(lab, domain, revision)
    return saved

def _start_domain_locked(lab_id: str, domain_id: str) -> dict[str, Any]:
    from app.services import host_net

    started = host_net.wifi_domain_start(lab_id, domain_id)
    ns = str(started["ns"])
    ctrl_sock = str(started["ctrl_sock"])
    worker_pid = int(started["worker_pid"])
    server_pid = int(started["server_pid"])
    worker_ctime = _process_create_time(worker_pid)
    server_ctime = _process_create_time(server_pid)
    state = {
        "protocol": PROTOCOL,
        "lab_id": lab_id,
        "domain_id": domain_id,
        "ns": ns,
        "ctrl_sock": ctrl_sock,
        "worker_pid": worker_pid,
        "worker_create_time": worker_ctime,
        "server_pid": server_pid,
        "server_create_time": server_ctime,
        "revision": None,
        "state": None,
        "members": {},
        "recovery_exhausted": False,
        "cleanup_pending": False,
        "last_error": None,
    }
    try:
        _wait_worker_ready(state)
    except Exception:
        with suppress(OSError, RuntimeError):
            _stop_domain_processes(lab_id, domain_id, state)
        raise
    return state


def _read_worker_launch_record(ns: str) -> dict[str, Any]:
    root = _WIFI_RUN_ROOT
    if not root.is_absolute() or ".." in root.parts:
        raise OSError("Wireless launch record directory is not trusted")
    for directory in (*reversed(root.parents), root):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise OSError("Wireless launch record directory is not trusted")
    fd = os.open(root / f"{ns}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
                or info.st_size > _LAUNCH_RECORD_LIMIT):
            raise OSError("Wireless launch record is not trusted")
        data = stream.read(_LAUNCH_RECORD_LIMIT + 1)
    record = json.loads(data) if len(data) <= _LAUNCH_RECORD_LIMIT else None
    if not isinstance(record, dict):
        raise ValueError("Wireless launch record is invalid")
    return record


def _signal_domain_worker(lab_id: str, domain_id: str, state: dict[str, Any]) -> None:
    from app.services import host_net

    pid = state.get("worker_pid")
    if type(pid) is not int or pid <= 1 or not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        return
    fd = os.pidfd_open(pid)
    try:
        # Derive the record name independently of service-writable state.
        ns = host_net.wifi_netns_name(lab_id, domain_id)
        if (state.get("ns") != ns or state.get("lab_id") != lab_id or state.get("domain_id") != domain_id
                or state.get("ctrl_sock") != str(_WIFI_RUN_ROOT / ns / "ctrl.sock") or not _domain_worker_alive(state)):
            return
        record = _read_worker_launch_record(ns)
        if (record.get("protocol") != PROTOCOL or record.get("lab_id") != lab_id
                or record.get("domain_id") != domain_id):
            return
        processes = record.get("processes")
        launch = processes.get(str(pid)) if isinstance(processes, dict) else None
        ticks = _process_start_ticks(pid)
        if not isinstance(launch, dict) or ticks is None or launch.get("start_ticks") != int(ticks):
            return
        argv = launch.get("argv")
        if not isinstance(argv, list) or not argv or any(not isinstance(arg, str) or "\0" in arg for arg in argv):
            return
        proc = Path(f"/proc/{pid}")
        namespace = (proc / "ns" / "net").stat()
        credentials = proc.stat()
        if (record.get("netns") != [namespace.st_dev, namespace.st_ino]
                or (record.get("uid"), record.get("gid")) != (credentials.st_uid, credentials.st_gid)
                or os.readlink(proc / "exe").removesuffix(" (deleted)") != argv[0]):
            return
        with (proc / "cmdline").open("rb") as stream:
            if stream.read(_LAUNCH_RECORD_LIMIT + 1) != b"\0".join(map(os.fsencode, argv)) + b"\0":
                return
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        poll = select.poll()
        poll.register(fd, select.POLLIN)
        if not poll.poll(_WORKER_TERM_WAIT_MS):
            logger.debug("Wireless worker did not exit before the shutdown deadline")
    finally:
        os.close(fd)


def _stop_domain_processes(lab_id: str, domain_id: str, state: dict[str, Any] | None) -> None:
    from app.services import host_net

    if state is not None and _domain_worker_alive(state):
        try:
            response = _rpc(state, {"op": "shutdown"})
            if response.get("ok") is not True:
                raise RuntimeError(str(response.get("error") or "Wireless worker refused shutdown"))
        except (OSError, RuntimeError, ValueError) as exc:
            logger.debug("Wireless worker shutdown could not be confirmed: %s", exc)
            try:
                _signal_domain_worker(lab_id, domain_id, state)
            except (OSError, RuntimeError, ValueError) as fallback:
                logger.debug("Wireless worker signal fallback unavailable: %s", fallback)
    host_net.wifi_domain_stop(lab_id, domain_id)


def _stop_domain_and_cleanup_state(lab_id: str, domain_id: str, state: dict[str, Any] | None) -> None:
    """Stop helper/netns and delete persisted state only once teardown succeeds."""
    try:
        _stop_domain_processes(lab_id, domain_id, state)
        if state is not None:
            for ep in (state.get("members") or {}).values():
                if isinstance(ep, dict) and type(ep.get("node_id")) is int:
                    _remove_endpoint_files(ep, lab_id, ep["node_id"])
    except (OSError, RuntimeError) as exc:
        logger.warning("Wireless domain teardown failed: %s", exc)
        if state is not None:
            retained = {**state, "cleanup_pending": True, "last_error": _STATUS_STOP}
            _write_state(lab_id, domain_id, retained)
        raise
    _delete_state(lab_id, domain_id)


def _recover_domain_locked(
    state: dict[str, Any],
    *,
    lab: dict[str, Any] | None = None,
    force: bool = False,
    surviving: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    lab_id = str(state["lab_id"])
    domain_id = str(state["domain_id"])
    if state.get("protocol") != PROTOCOL:
        raise RuntimeError("Cannot recover an unsupported wireless domain protocol; stop and restart its nodes")
    if state.get("recovery_exhausted") and not force:
        raise RuntimeError(_public_error(state.get("last_error"), _STATUS_RECOVER))

    members = state.get("members") or {}
    saved_members = surviving
    if saved_members is None:
        saved_members = {
            key: ep for key, ep in members.items()
            if not isinstance(ep, dict) or not ep.get("pending_join")
        }
    if not saved_members:
        raise RuntimeError("No members remain to recover")
    retired = [ep for key, ep in members.items() if key not in saved_members]

    desired_state = _desired_domain_state(state, lab)

    by_node: dict[int, list[dict[str, Any]]] = {}
    for ep in saved_members.values():
        if not isinstance(ep, dict) or not _has_supported_attachment(ep):
            raise RuntimeError("Cannot recover a wireless domain with an unsupported endpoint attachment")
        node_id = ep.get("node_id")
        if type(node_id) is not int:
            raise RuntimeError("Cannot recover a wireless domain with an invalid endpoint node ID")
        by_node.setdefault(node_id, []).append(ep)

    for node_id, endpoints in by_node.items():
        for ep in endpoints:
            if ep["transport"] == "wasm":
                try:
                    _verify_pinned_module(ep, lab_id, node_id)
                except RuntimeError:
                    failed = {**state, "last_error": _STATUS_PIN, "recovery_exhausted": True}
                    _write_state(lab_id, domain_id, failed)
                    raise

    last_exc: Exception | None = None
    running: dict[str, Any] | None = state
    for attempt in range(MAX_RECOVERY_ATTEMPTS):
        if attempt > 0:
            backoff = RECOVERY_BACKOFFS_S[min(attempt - 1, len(RECOVERY_BACKOFFS_S) - 1)]
            time.sleep(backoff)
        try:
            _stop_domain_processes(lab_id, domain_id, running)
            running = None
            if retired:
                for ep in retired:
                    _remove_endpoint_files(ep, lab_id, ep["node_id"])
                state = {**state, "members": saved_members}
                retired.clear()
            fresh = _start_domain_locked(lab_id, domain_id)
            running = fresh
            for node_id, eps in sorted(by_node.items()):
                resp = _rpc(
                    fresh,
                    {"op": "join", "node_id": node_id, "endpoints": eps, "state": desired_state},
                )
                if not resp.get("ok"):
                    raise RuntimeError(str(resp.get("error") or f"Failed to rejoin node {node_id}"))
            if desired_state is not None:
                apply_resp = _rpc(fresh, {"op": "apply", "state": desired_state})
                if not apply_resp.get("ok"):
                    raise RuntimeError(str(apply_resp.get("error") or "Failed to reapply domain state"))
                fresh["revision"] = int(desired_state["revision"])
                fresh["state"] = desired_state
            fresh["members"] = saved_members
            _write_state(lab_id, domain_id, fresh)
            return fresh
        except Exception as exc:
            last_exc = exc

    logger.warning("Wireless domain %s/%s recovery failed: %s", lab_id, domain_id, last_exc)
    if running is not None:
        try:
            _stop_domain_processes(lab_id, domain_id, running)
        except (OSError, RuntimeError) as exc:
            logger.warning("Wireless worker recovery cleanup failed: %s", exc)
            state = {
                **running, "members": state["members"],
                "state": state.get("state"), "revision": state.get("revision"),
            }
    failed = {**state, "recovery_exhausted": True, "last_error": _STATUS_RECOVER}
    _write_state(lab_id, domain_id, failed)
    raise RuntimeError(_STATUS_RECOVER) from last_exc


def _ensure_domain_running_locked(
    lab_id: str,
    domain_id: str,
    state: dict[str, Any] | None,
    *,
    lab: dict[str, Any],
) -> dict[str, Any]:
    if state is not None:
        if _domain_processes_alive(state):
            try:
                ping = _rpc(state, {"op": "ping"}, timeout=2.0)
                if _matches_worker(state, ping):
                    return state
            except (OSError, json.JSONDecodeError):
                pass
        if any(not ep.get("pending_join") for ep in (state.get("members") or {}).values()):
            return _recover_domain_locked(state, lab=lab, force=True)
        _stop_domain_and_cleanup_state(lab_id, domain_id, state)

    fresh = _start_domain_locked(lab_id, domain_id)
    try:
        _write_state(lab_id, domain_id, fresh)
    except Exception:
        _stop_domain_and_cleanup_state(lab_id, domain_id, fresh)
        raise
    return fresh


def _remove_endpoint_files(ep: dict[str, Any], lab_id: str, node_id: int) -> None:
    if not _has_supported_attachment(ep):
        return
    directory = _endpoint_directory(ep, lab_id, node_id)
    if directory is None:
        return
    for path in _endpoint_socket_paths(directory, ep):
        try:
            _unlink_non_symlink(path)
        except FileExistsError as exc:
            logger.warning("%s", exc)
    if ep["transport"] == "wasm":
        path = _module_path(directory, ep)
        with suppress(FileNotFoundError):
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid():
                path.unlink()


def _leave_single_domain_locked(
    lab_id: str, domain_id: str, node_id: int, *, join_id: str | None = None, keep_domain: bool = False,
) -> None:
    state = _read_state(lab_id, domain_id)
    if state is None:
        return

    members = dict(state.get("members") or {})
    prefix = f"{int(node_id)}:"
    removed = [
        members.pop(key) for key in tuple(members)
        if key.startswith(prefix) and (join_id is None or members[key].get("join_id") == join_id)
    ]
    if not removed:
        return
    if state.get("cleanup_pending") or (not members and not keep_domain):
        _stop_domain_and_cleanup_state(lab_id, domain_id, state)
        return

    if _domain_worker_alive(state):
        resp = _rpc(state, {"op": "leave", "node_id": int(node_id), "join_id": join_id})
        if not resp.get("ok"):
            raise RuntimeError(str(resp.get("error") or "Wireless member could not leave"))

    for ep in removed:
        _remove_endpoint_files(ep, lab_id, node_id)
    state["members"] = members
    if state.get("recovery_exhausted"):
        state.update(recovery_exhausted=False, last_error=None)
    if not keep_domain and isinstance(state.get("state"), dict) and isinstance(state["state"].get("points"), dict):
        state["state"]["points"] = {
            k: v for k, v in state["state"]["points"].items() if not k.startswith(prefix)
        }
    _write_state(lab_id, domain_id, state)


def _retire_moved_endpoints(
    lab_id: str, node_id: int, join_id: str, targets: dict[str, str],
) -> None:
    # Guest sockets and pins belong to the node's endpoint slot, not to a domain.
    for state in _all_domain_states(lab_id):
        domain_id = str(state["domain_id"])
        moved = {
            key for key in state.get("members") or {}
            if key in targets and targets[key] != domain_id
        }
        if not moved:
            continue
        with _domain_lock(lab_id, domain_id):
            saved = _read_state(lab_id, domain_id)
            members = (saved or {}).get("members") or {}
            parked = [members[key] for key in moved if key in members]
            if not parked:
                continue
            live = _live_qemu_endpoints_for_lab(lab_id)
            prefix = f"{node_id}:"
            if (any(ep["join_id"] == join_id for ep in parked)
                    or any(key.startswith(prefix) for endpoints in live.values() for key in endpoints)):
                raise RuntimeError(f"Cannot reattach wireless node {node_id} with a different domain")
            _leave_single_domain_locked(lab_id, domain_id, node_id)


def join_domain(
    lab: dict[str, Any], node_id: int, *,
    members: list[dict[str, Any]] | None = None, join_id: str | None = None,
) -> dict[str, Any]:
    """Join a new node launch, or resume registration using the launch's original ID."""
    from app.services import wireless
    from app.services.runtime import wifi_seed

    lab_id = str(lab.get("id") or "").strip()
    if not lab_id:
        raise ValueError("Lab is missing an id")
    node = (lab.get("nodes") or {}).get(str(node_id))
    if not isinstance(node, dict):
        raise ValueError(f"Node {node_id} not found in lab")

    if members is None:
        members = wireless.members(lab, int(node_id))
    if not members:
        return {}
    if join_id is None:
        join_id = uuid4().hex
    elif not _JOIN_ID.fullmatch(join_id):
        raise ValueError("Invalid wireless launch ID")

    mac_map = wifi_seed.validate_wireless_macs(lab, members=members)

    by_domain: dict[str, list[dict[str, Any]]] = {}
    target_domains = {}
    for member in members:
        domain_id = str(member["domain_id"])
        by_domain.setdefault(domain_id, []).append(member)
        target_domains[f"{node_id}:{member['endpoint']}"] = domain_id

    _retire_moved_endpoints(lab_id, int(node_id), join_id, target_domains)
    radio_dir = _node_socket_dir(lab_id, int(node_id))
    revision = int((lab.get("meta") or {}).get("revision") or 0)

    joined_domains: list[dict[str, Any]] = []
    attached_domains: list[str] = []
    all_endpoints: list[dict[str, Any]] = []

    try:
        for domain_id, dom_members in by_domain.items():
            dom_doc = _find_domain_doc(lab, domain_id)
            dom_state_payload = _build_domain_state_payload(lab, dom_doc, revision)
            ep_payloads: list[dict[str, Any]] = []
            for m in dom_members:
                ep_id = str(m["endpoint"])
                transport = str(m["transport"])
                mac = mac_map[(int(node_id), ep_id)]
                ep_entry: dict[str, Any] = {
                    "key": f"{int(node_id)}:{ep_id}",
                    "node_id": int(node_id),
                    "endpoint": ep_id,
                    "domain_id": domain_id,
                    "transport": transport,
                    "profile": m["profile"],
                    "profile_digest": m["profile_digest"],
                    "attachment": m["attachment"],
                    "receive": m["receive"],
                    "codec": m["codec"],
                    "role": str(m["role"]),
                    "directory": str(radio_dir),
                    "socket": str(_endpoint_socket_path(radio_dir, ep_id)),
                    "mac": mac,
                    "join_id": join_id,
                }
                for opt_key in ("interface_index", "frequency", "channel"):
                    if opt_key in m:
                        ep_entry[opt_key] = m[opt_key]
                if not _ENDPOINT_ID.fullmatch(ep_id) or not _has_supported_attachment(ep_entry):
                    raise ValueError("Invalid resolved wireless endpoint")
                for path in _endpoint_socket_paths(radio_dir, ep_entry):
                    if len(os.fsencode(path)) > 107:
                        raise ValueError(f"Wireless socket path exceeds 107-byte AF_UNIX limit: {path.name}")
                ep_payloads.append(ep_entry)

            with _domain_lock(lab_id, domain_id):
                saved = _read_state(lab_id, domain_id)
                if saved is not None and saved.get("cleanup_pending"):
                    _stop_domain_and_cleanup_state(lab_id, domain_id, saved)
                    saved = None
                current = (saved or {}).get("members") or {}
                existing = {key: ep for key, ep in current.items() if ep["node_id"] == int(node_id)}
                if existing:
                    owner = next(iter(existing.values()))["join_id"]
                    if owner == join_id:
                        if set(existing) != {ep["key"] for ep in ep_payloads} or any(
                            not _same_endpoint(ep, existing[ep["key"]]) for ep in ep_payloads
                        ):
                            raise RuntimeError(f"Cannot reattach wireless node {node_id} with a different endpoint profile")
                    else:
                        prefix = f"{int(node_id)}:"
                        current_qemu = _live_qemu_endpoints_for_lab(lab_id)
                        if any(key.startswith(prefix) for eps in current_qemu.values() for key in eps):
                            raise RuntimeError(f"Cannot reattach wireless node {node_id} while QEMU is running")
                        _leave_single_domain_locked(lab_id, domain_id, int(node_id), join_id=owner, keep_domain=True)
                        saved = _read_state(lab_id, domain_id)
                        existing = {}
                state = _ensure_domain_running_locked(lab_id, domain_id, saved, lab=lab)
                current = state.get("members") or {}
                started_pins: list[Path] = []
                pending = False
                try:
                    seen_macs = {
                        str(ep.get("mac") or "").lower()
                        for key, ep in current.items() if key not in existing
                    }
                    for ep in ep_payloads:
                        ep_mac = ep["mac"].lower()
                        if ep_mac in seen_macs:
                            raise ValueError(
                                f"Wireless MAC collision {ep['mac']} in domain {domain_id!r}"
                            )
                        seen_macs.add(ep_mac)

                    existing_rev = state.get("revision")
                    effective_join_state = dom_state_payload
                    if (
                        existing_rev is not None
                        and int(dom_state_payload["revision"]) < int(existing_rev)
                        and isinstance(state.get("state"), dict)
                    ):
                        kept_state = dict(state["state"])
                        merged_points = dict(dom_state_payload.get("points") or {})
                        merged_points.update(kept_state.get("points") or {})
                        kept_state["points"] = merged_points
                        kept_state["revision"] = int(existing_rev)
                        effective_join_state = kept_state

                    for ep, member in zip(ep_payloads, dom_members, strict=True):
                        if ep["transport"] == "wasm":
                            if existing:
                                _verify_pinned_module(ep, lab_id, int(node_id))
                            elif (pin := _pin_module(radio_dir, ep, member.get("_wasm"))) is not None:
                                started_pins.append(pin)
                        ep["netns"] = state["ns"]
                        ep["ctrl_sock"] = state["ctrl_sock"]
                        ep["pid"] = state["worker_pid"]
                        ep["pid_create_time"] = state["worker_create_time"]
                        ep["server_pid"] = state["server_pid"]
                        ep["server_create_time"] = state["server_create_time"]

                    if not existing:
                        # Keep ownership for rollback without replaying an unacknowledged launch.
                        state["members"] = {**current, **{
                            ep["key"]: {**ep, "pending_join": True} for ep in ep_payloads
                        }}
                        _write_state(lab_id, domain_id, state)
                        pending = True

                    resp = _rpc(
                        state,
                        {
                            "op": "join",
                            "node_id": int(node_id),
                            "endpoints": ep_payloads,
                            "state": effective_join_state,
                        },
                    )
                    if not resp.get("ok"):
                        raise RuntimeError(str(resp.get("error") or f"Failed to join domain {domain_id!r}"))

                    state["members"] = {**current, **{ep["key"]: ep for ep in ep_payloads}}
                    if existing_rev is None or int(dom_state_payload["revision"]) >= int(existing_rev):
                        state["revision"] = int(dom_state_payload["revision"])
                        state["state"] = dom_state_payload
                    else:
                        state["state"] = effective_join_state
                    state["recovery_exhausted"] = False
                    state["cleanup_pending"] = False
                    state["last_error"] = None
                    _write_state(lab_id, domain_id, state)
                except Exception:
                    try:
                        if pending:
                            _leave_single_domain_locked(lab_id, domain_id, int(node_id), join_id=join_id)
                        else:
                            for path in started_pins:
                                path.unlink(missing_ok=True)
                            if not current:
                                state["members"] = current
                                _stop_domain_and_cleanup_state(lab_id, domain_id, state)
                    except (OSError, RuntimeError) as exc:
                        logger.warning("Wireless join rollback failed: %s", exc)
                    raise

                if not existing:
                    attached_domains.append(domain_id)
                joined_domains.append(
                    {
                        "lab_id": lab_id,
                        "domain_id": domain_id,
                        "node_id": int(node_id),
                        "join_id": join_id,
                        "socket": ep_payloads[0]["socket"],
                        "directory": str(radio_dir),
                        "netns": state["ns"],
                        "ctrl_sock": state["ctrl_sock"],
                        "pid": state["worker_pid"],
                        "pid_create_time": state["worker_create_time"],
                        "server_pid": state["server_pid"],
                        "server_create_time": state["server_create_time"],
                        "endpoints": ep_payloads,
                    }
                )
                all_endpoints.extend(ep_payloads)
    except Exception:
        for attached in attached_domains:
            with suppress(Exception):
                with _domain_lock(lab_id, attached):
                    _leave_single_domain_locked(lab_id, attached, int(node_id), join_id=join_id)
        raise

    primary = joined_domains[0]
    return {
        "lab_id": lab_id,
        "node_id": int(node_id),
        "domain_id": primary["domain_id"],
        "join_id": primary["join_id"],
        "socket": primary["socket"],
        "directory": str(radio_dir),
        "netns": primary["netns"],
        "ctrl_sock": primary["ctrl_sock"],
        "pid": primary["pid"],
        "pid_create_time": primary["pid_create_time"],
        "server_pid": primary["server_pid"],
        "server_create_time": primary["server_create_time"],
        "endpoints": all_endpoints,
        "domains": joined_domains,
    }


def leave_domain(runtime: dict[str, Any] | None) -> None:
    """Idempotently remove a node from its wireless domain(s) and clean up empty domains."""
    if not isinstance(runtime, dict) or not runtime:
        return

    lab_id = str(runtime.get("lab_id") or "").strip()
    node_id = runtime.get("node_id")
    domains = runtime.get("domains")
    if isinstance(domains, list) and domains:
        targets = [
            (
                str(item.get("lab_id") or lab_id),
                str(item.get("domain_id") or ""),
                int(item.get("node_id") if item.get("node_id") is not None else node_id),
                item.get("join_id"),
            )
            for item in domains
            if isinstance(item, dict) and item.get("domain_id")
        ]
    elif lab_id and runtime.get("domain_id") and node_id is not None:
        targets = [
            (lab_id, str(runtime["domain_id"]), int(node_id), runtime.get("join_id"))
        ]
    else:
        return

    for t_lab_id, domain_id, t_node_id, join_id in targets:
        if not t_lab_id or not domain_id or not isinstance(join_id, str):
            continue
        with _domain_lock(t_lab_id, domain_id):
            _leave_single_domain_locked(t_lab_id, domain_id, t_node_id, join_id=join_id)


def leave_node(lab_id: str, node_id: int) -> None:
    """Remove any domain membership for ``(lab_id, node_id)`` when runtime metadata is unavailable."""
    if not lab_id:
        return
    for state in _all_domain_states(lab_id):
        domain_id = str(state["domain_id"])
        prefix = f"{int(node_id)}:"
        if any(k.startswith(prefix) for k in (state.get("members") or {})):
            with _domain_lock(lab_id, domain_id):
                _leave_single_domain_locked(lab_id, domain_id, int(node_id))


def _using_remote_cluster() -> bool:
    from app.services.cluster.registry import cluster_registry
    from app.services.node_runtime_service import _LOCAL_EXECUTION

    return bool(cluster_registry.enabled and not _LOCAL_EXECUTION.get())


def sync_domains(lab: dict[str, Any], revision: int) -> dict[str, Any]:
    """Apply persisted wireless domain state (mode, scale, coordinates) to active workers."""
    if _using_remote_cluster():
        from app.services.cluster.service import cluster_service

        return cluster_service.sync_wireless_domains(lab, int(revision))

    lab_id = str(lab.get("id") or "").strip()
    if not lab_id:
        return {}

    status: dict[str, Any] = {}
    for domain in lab.get("wireless_domains") or []:
        if not isinstance(domain, dict):
            continue
        domain_id = str(domain.get("id") or "")
        if not domain_id:
            continue
        state_payload = _build_domain_state_payload(lab, domain, int(revision))
        with _domain_lock(lab_id, domain_id):
            persisted = _read_state(lab_id, domain_id)
            if persisted is None or persisted.get("cleanup_pending") or not persisted.get("members"):
                continue

            current_rev = persisted.get("revision")
            if isinstance(current_rev, int) and int(revision) < current_rev:
                if _domain_processes_alive(persisted):
                    with suppress(OSError, json.JSONDecodeError):
                        cur = _rpc(persisted, {"op": "status"}, timeout=3.0)
                        if cur.get("ok") and _merge_worker_status(status, cur):
                            continue
                for key in persisted.get("members") or {}:
                    status[key] = _format_status_entry(
                        {}, revision=current_rev, domain_error=persisted.get("last_error")
                    )
                continue

            if not _domain_processes_alive(persisted):
                persisted = _recover_domain_locked(persisted, lab=lab, force=True)

            try:
                resp = _rpc(persisted, {"op": "apply", "state": state_payload})
            except (OSError, json.JSONDecodeError):
                persisted = _recover_domain_locked(persisted, lab=lab, force=True)
                resp = _rpc(persisted, {"op": "apply", "state": state_payload})

            if not resp.get("ok") and not resp.get("stale"):
                logger.warning("Wireless domain state update failed: %s", resp.get("error"))
                persisted["last_error"] = _STATUS_APPLY
                _write_state(lab_id, domain_id, persisted)
                raise RuntimeError(_STATUS_APPLY)

            if not resp.get("stale"):
                persisted["revision"] = int(revision)
                persisted["state"] = state_payload
                persisted["last_error"] = None
                persisted["recovery_exhausted"] = False
                _write_state(lab_id, domain_id, persisted)

            _merge_worker_status(status, resp)

    return status


def domain_status(lab: dict[str, Any]) -> dict[str, Any]:
    """Read-only observation of runtime status per ``node_id:endpoint`` for ``lab``."""
    if _using_remote_cluster():
        from app.services.cluster.service import cluster_service

        return cluster_service.wireless_domain_status(lab)

    lab_id = str(lab.get("id") or "").strip()
    if not lab_id:
        return {}

    status: dict[str, Any] = {}
    for domain in lab.get("wireless_domains") or []:
        if not isinstance(domain, dict):
            continue
        domain_id = str(domain.get("id") or "")
        if not domain_id:
            continue
        persisted = _read_state_readonly(lab_id, domain_id)
        if persisted is None:
            continue
        members = persisted.get("members") or {}
        if not members:
            continue

        if persisted.get("cleanup_pending") or not _domain_processes_alive(persisted):
            err = _public_error(persisted.get("last_error"), _STATUS_OFFLINE)
            for key in members:
                status[key] = _format_status_entry(
                    {}, revision=persisted.get("revision"), domain_error=err
                )
            continue

        try:
            resp = _rpc(persisted, {"op": "status"}, timeout=3.0)
            if resp.get("ok") and _merge_worker_status(status, resp):
                continue
            logger.debug("Wireless status RPC failed: %s", resp.get("error") or "invalid response")
        except (OSError, ValueError) as exc:
            logger.debug("Wireless status RPC failed: %s", exc)
        for key in members:
            status[key] = _format_status_entry(
                {}, revision=persisted.get("revision"), domain_error=_STATUS_UNAVAILABLE
            )
    return status


def cleanup_node(lab_id: str, node_id: int) -> None:
    if not lab_id:
        return
    leave_node(lab_id, int(node_id))
    node_dir = _tmp_dir() / "w" / f"{_lab_token(lab_id)}-{int(node_id)}"
    if node_dir.is_dir() and not node_dir.is_symlink() and _dir_owned_by(node_dir, lab_id, int(node_id)):
        shutil.rmtree(node_dir, ignore_errors=True)


def cleanup_lab(lab_data: dict[str, Any]) -> None:
    """Clean up every active wireless domain and socket directory owned by ``lab_data``."""
    if _using_remote_cluster():
        from app.services.cluster.service import cluster_service

        cluster_service.cleanup_wireless_domains(lab_data)

    lab_id = str(lab_data.get("id") or "").strip()
    if not lab_id:
        return

    domain_ids: set[str] = {
        str(d.get("id") or "")
        for d in (lab_data.get("wireless_domains") or [])
        if isinstance(d, dict) and d.get("id")
    }
    for state in _all_domain_states(lab_id):
        domain_ids.add(str(state["domain_id"]))

    for domain_id in sorted(domain_ids):
        with _domain_lock(lab_id, domain_id):
            state = _read_state(lab_id, domain_id)
            _stop_domain_and_cleanup_state(lab_id, domain_id, state)

    w_root = _tmp_dir() / "w"
    if w_root.is_dir():
        prefix = f"{_lab_token(lab_id)}-"
        for entry in w_root.iterdir():
            if (
                entry.name.startswith(prefix)
                and entry.is_dir()
                and not entry.is_symlink()
                and _dir_owned_by(entry, lab_id)
            ):
                shutil.rmtree(entry, ignore_errors=True)


def _load_known_labs_by_id(labs_dir: Path | None) -> dict[str, dict[str, Any]]:
    if labs_dir is None or not labs_dir.is_dir():
        return {}
    from app.services.lab_paths import iter_lab_json_files

    labs: dict[str, dict[str, Any]] = {}
    for lab_file in iter_lab_json_files(labs_dir):
        try:
            raw = json.loads(lab_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        lid = str(raw.get("id") or "").strip() if isinstance(raw, dict) else ""
        if lid:
            labs[lid] = raw
    return labs


def _endpoint_matches_live(persisted: Any, live: dict[str, Any], domain_ns: str) -> bool:
    if not isinstance(persisted, dict) or persisted.get("pending_join") or not _has_supported_attachment(persisted):
        return False
    join_id = persisted.get("join_id")
    if not isinstance(join_id, str) or join_id != live.get("join_id") or not _same_endpoint(persisted, live):
        return False
    if domain_ns and live.get("netns") and live.get("netns") != domain_ns:
        return False
    return True


def _reconcile_domain_state_locked(
    current: dict[str, Any], *, lab: dict[str, Any] | None, force_recovery: bool,
) -> str:
    from app.services.runtime_mutex import RuntimeMutexContention, runtime_mutex

    lab_id = current["lab_id"]
    node_ids = {ep["node_id"] for ep in (current.get("members") or {}).values()}
    try:
        with ExitStack() as locked:
            # Start and stop take the node lock before the domain lock.
            for node_id in sorted(node_ids):
                locked.enter_context(runtime_mutex.acquire_node_sync(lab_id, node_id, timeout=0))
            live = _live_qemu_endpoints_for_lab(lab_id).get(current["domain_id"], {})
            return _reconcile_members_locked(current, live=live, lab=lab, force_recovery=force_recovery)
    except RuntimeMutexContention:
        return "skipped"


def _reconcile_members_locked(
    current: dict[str, Any],
    *,
    live: dict[str, dict[str, Any]],
    lab: dict[str, Any] | None,
    force_recovery: bool,
) -> str:
    lab_id = str(current["lab_id"])
    domain_id = str(current["domain_id"])
    domain_ns = str(current.get("ns") or "")
    members = dict(current.get("members") or {})

    if not members or current.get("cleanup_pending"):
        _stop_domain_and_cleanup_state(lab_id, domain_id, current)
        return "cleaned"

    surviving = {
        k: v
        for k, v in members.items()
        if k in live and _endpoint_matches_live(v, live[k], domain_ns)
    }
    if not surviving:
        _stop_domain_and_cleanup_state(lab_id, domain_id, current)
        return "cleaned"

    membership_changed = len(surviving) != len(members)
    if membership_changed and _domain_processes_alive(current):
        surviving_nids = {int(v["node_id"]) for v in surviving.values() if isinstance(v, dict)}
        dropped_nids = {
            int(v["node_id"])
            for k, v in members.items()
            if k not in surviving and isinstance(v, dict)
        }
        for dropped_nid in sorted(dropped_nids):
            if dropped_nid not in surviving_nids:
                _leave_single_domain_locked(lab_id, domain_id, dropped_nid)
        current = _read_state(lab_id, domain_id)
        if current is None:
            return "cleaned"

    if _domain_processes_alive(current):
        try:
            ping = _rpc(current, {"op": "ping"}, timeout=2.0)
            if _matches_worker(current, ping):
                worker_eps = set(ping.get("endpoints") or [])
                if worker_eps == set(surviving):
                    desired = _desired_domain_state(current, lab)
                    worker_rev = ping.get("revision")
                    changed = False
                    if desired is not None and (type(worker_rev) is not int or desired["revision"] > worker_rev):
                        resp = _rpc(current, {"op": "apply", "state": desired})
                        if resp.get("ok"):
                            current["revision"] = desired["revision"]
                            current["state"] = desired
                            current["last_error"] = None
                            current["recovery_exhausted"] = False
                            changed = True
                        elif not resp.get("stale"):
                            raise RuntimeError(str(resp.get("error") or "Failed to restore persisted wireless state"))
                    retired = current["members"].keys() - surviving.keys()
                    for key in retired:
                        ep = current["members"][key]
                        _remove_endpoint_files(ep, lab_id, ep["node_id"])
                    if retired:
                        current["members"] = surviving
                        if current.get("recovery_exhausted"):
                            current.update(recovery_exhausted=False, last_error=None)
                    if changed or retired:
                        _write_state(lab_id, domain_id, current)
                    return "adopted"
        except (OSError, json.JSONDecodeError):
            pass

    can_retry = force_recovery or membership_changed
    if current.get("recovery_exhausted") and not can_retry:
        return "skipped"

    _recover_domain_locked(current, lab=lab, force=can_retry, surviving=surviving)
    return "recovered"


def recover_active_domains(labs_dir: Path | None = None) -> dict[str, int]:
    """Supervised heartbeat pass: recover dead relays for verified live QEMU members."""
    stats = {"adopted": 0, "recovered": 0, "cleaned": 0, "failed": 0, "skipped": 0}
    states = _all_domain_states()
    if not states:
        return stats

    labs_by_id: dict[str, dict[str, Any]] | None = None
    live_cache: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}

    for state in states:
        lab_id = str(state["lab_id"])
        domain_id = str(state["domain_id"])
        domain_ns = str(state.get("ns") or "")
        if lab_id not in live_cache:
            live_cache[lab_id] = _live_qemu_endpoints_for_lab(lab_id)
        dom_live = live_cache[lab_id].get(domain_id, {})
        members = state.get("members") or {}
        matching = not state.get("cleanup_pending") and bool(members) and all(
            k in dom_live and _endpoint_matches_live(v, dom_live[k], domain_ns)
            for k, v in members.items()
        )
        if matching and state.get("recovery_exhausted"):
            stats["skipped"] += 1
            continue
        if matching and _domain_processes_alive(state):
            try:
                ping = _rpc(state, {"op": "ping"}, timeout=1.5)
                worker_rev = ping.get("revision")
                desired_rev = state.get("revision")
                if (
                    _matches_worker(state, ping) and set(ping.get("endpoints") or []) == set(members)
                    and (desired_rev is None or (type(worker_rev) is int and worker_rev >= desired_rev))
                ):
                    stats["adopted"] += 1
                    continue
            except (OSError, json.JSONDecodeError):
                pass

        if labs_by_id is None:
            labs_by_id = _load_known_labs_by_id(labs_dir)

        with _domain_lock(lab_id, domain_id):
            current = _read_state(lab_id, domain_id)
            if current is None:
                continue
            try:
                outcome = _reconcile_domain_state_locked(current, lab=labs_by_id.get(lab_id), force_recovery=False)
                stats[outcome] = stats.get(outcome, 0) + 1
            except RuntimeError:
                stats["failed"] += 1
            except Exception:
                logger.exception("heartbeat: wireless domain reconcile failed (%s/%s)", lab_id, domain_id)
                stats["failed"] += 1

    return stats


def recover_from_registry(known_labs: dict[str, dict[str, Any]] | None = None) -> dict[str, int]:
    """Reconcile persisted wireless domains after backend restart."""
    from app.services import host_net

    stats = {"adopted": 0, "recovered": 0, "cleaned": 0, "failed": 0, "skipped": 0}

    for state in _all_domain_states():
        lab_id = str(state["lab_id"])
        domain_id = str(state["domain_id"])
        lab = (known_labs or {}).get(lab_id)
        with _domain_lock(lab_id, domain_id):
            current = _read_state(lab_id, domain_id)
            if current is None:
                continue
            try:
                outcome = _reconcile_domain_state_locked(current, lab=lab, force_recovery=True)
                stats[outcome] = stats.get(outcome, 0) + 1
            except (OSError, RuntimeError):
                stats["failed"] += 1

    if known_labs is not None and not host_net.sandbox_mode():
        with suppress(Exception):
            host_net.sweep_orphan_wifi_netns(set(known_labs.keys()))

    return stats


def wireless_supported() -> bool:
    from app.services import host_net

    return host_net.wireless_supported()


if __name__ == "__main__":
    raise SystemExit(_worker_main())
