# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Copying base images and user templates to the host that needs them (#436).

Only immutable inputs travel. Writable node disks never do. An image file that
exists on the target with different content is a conflict, not something to
overwrite: running nodes may use it as a backing file. IOL licence files stay
on the host they were installed on.
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import subprocess
import tempfile
import threading
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Iterator
from uuid import uuid4

from app.config import get_settings
from app.services.cluster.protocol import ClusterError
from app.services.runtime.wifi_wasm import MAX_MODULE_BYTES
from app.services.wireless_profiles import PROFILE_DIRNAME

_digest_cache: dict[tuple[int, int, int, int, int], str] = {}
_digest_lock = threading.Lock()


def root_path(root: str) -> Path:
    settings = get_settings()
    if root == "images":
        return Path(settings.IMAGES_DIR)
    if root == "templates":
        return Path(settings.USER_TEMPLATES_DIR)
    raise ClusterError("invalid_request", "Unknown artifact root.", status=400)


def _parts(relative: str) -> list[str]:
    parts = relative.split("/")
    if any(part in ("", "..", ".") or any(c in part for c in "\\:\0") for part in parts):
        raise ClusterError("invalid_request", "Invalid artifact path.", status=400)
    return parts


def safe_path(root: str, relative: str) -> Path:
    base = root_path(root).resolve()
    target = base.joinpath(*_parts(relative))
    if not target.parent.resolve().is_relative_to(base):
        raise ClusterError("invalid_request", "Artifact path leaves its root.", status=400)
    return target


@contextmanager
def _artifact_parent(root: str, relative: str, *, create: bool = False) -> Iterator[tuple[int, str]]:
    parts = _parts(relative)
    base = root_path(root).resolve()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if create:
        base.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        try:
            parent = os.open(base, flags)
            stack.callback(os.close, parent)
            for part in parts[:-1]:
                if create:
                    with suppress(FileExistsError):
                        os.mkdir(part, dir_fd=parent)
                parent = os.open(part, flags, dir_fd=parent)
                stack.callback(os.close, parent)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise ClusterError("invalid_request", "Artifact path contains a linked or invalid directory.",
                                   status=400) from exc
            raise
        yield parent, parts[-1]


def _open_file(parent: int, filename: str) -> BinaryIO:
    try:
        descriptor = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ClusterError("invalid_request", "Artifact path names a linked file.", status=400) from exc
        raise
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise ClusterError("invalid_request", "Artifact path must name a regular file.", status=400)
    return os.fdopen(descriptor, "rb")


@contextmanager
def open_artifact(root: str, relative: str, *, allow_media_alias: bool = False) -> Iterator[BinaryIO]:
    if allow_media_alias and root == "images":
        parts = _parts(relative)
        if parts[0] == "qemu" and Path(parts[-1]).suffix in (".qcow2", ".iso") and not _managed_asset(relative):
            base = root_path(root).resolve()
            try:
                target = base.joinpath(*parts).resolve(strict=True).relative_to(base).as_posix()
            except (ValueError, RuntimeError) as exc:
                raise ClusterError("invalid_request", "Media alias must stay within the image root.",
                                   status=400) from exc
            if _managed_asset(target):
                raise ClusterError("invalid_request", "Media alias names a managed wireless resource.", status=400)
            relative = target
    with _artifact_parent(root, relative) as (parent, filename), _open_file(parent, filename) as handle:
        yield handle


def _digest_key(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _file_digest(handle: BinaryIO, info: os.stat_result) -> str:
    key = _digest_key(info)
    with _digest_lock:
        cached = _digest_cache.get(key)
    if cached:
        return cached
    digest = hashlib.file_digest(handle, "sha256").hexdigest()
    if _digest_key(os.fstat(handle.fileno())) != key:
        raise ClusterError("transfer_failed", "The artifact changed while it was read.")
    with _digest_lock:
        _digest_cache[key] = digest
    return digest


def _managed_asset(relative: str) -> bool:
    return any(part.casefold() == PROFILE_DIRNAME for part in _parts(relative)[:-1])


def _ordinary_files(directory: Path) -> Iterator[Path]:
    for parent, dirs, files in os.walk(directory):
        dirs[:] = [name for name in dirs if name.casefold() != PROFILE_DIRNAME]
        for file in files:
            path = Path(parent) / file
            if path.is_file():
                yield path


def image_files(node: dict[str, Any]) -> list[str]:
    """Paths under the images root that this host would use to start ``node``.

    Empty when the image is not available here. Docker images are handled by
    reference, see :func:`docker_image_id`.
    """
    images = root_path("images")
    kind = str(node.get("type") or "")
    name = str(node.get("image") or "").strip()
    found: list[Path] = []
    try:
        if kind == "qemu" and name:
            directory = safe_path("images", f"qemu/{name}")
            if directory.is_dir():
                found = sorted(_ordinary_files(directory))
                if not any(p.suffix in (".qcow2", ".iso") for p in found):
                    found = []
        elif kind in ("iol", "iou"):
            from app.services.runtime.iol import IolLauncher

            found = [IolLauncher.resolve_image(node, images / "iol")]
        elif kind == "dynamips":
            from app.services.node_runtime_service import NodeRuntimeService
            from app.services.runtime.dynamips import DynamipsLauncher

            template = NodeRuntimeService()._dynamips_template_for_node(node)
            found = [DynamipsLauncher._resolve_image_path(template)]
    except ClusterError:
        raise
    except Exception:  # noqa: BLE001 - every resolver failure means "not here"
        return []
    relative = []
    for path in found:
        try:
            relative.append(path.relative_to(images).as_posix())
        except ValueError:
            return []
    return relative


def template_files(node: dict[str, Any]) -> list[str]:
    """Operator-defined templates for the node's runtime."""
    base = root_path("templates")
    kind = str(node.get("type") or "")
    if not base.is_dir() or not kind:
        return []
    return sorted(
        relative.as_posix()
        for relative in (path.relative_to(base) for path in _ordinary_files(base))
        if len(relative.parts) == 1 or kind in relative.parts[:-1]
    )


def manifest(files: Iterable[tuple[str, str]], *, immutable: bool = False) -> list[dict[str, Any]]:
    entries = []
    for root, relative in files:
        with open_artifact(root, relative, allow_media_alias=not immutable) as handle:
            info = os.fstat(handle.fileno())
            entry = {"root": root, "path": relative, "size": info.st_size, "sha256": _file_digest(handle, info)}
        if immutable:
            entry["immutable"] = True
        entries.append(entry)
    return entries


def _conflict(root: str, relative: str) -> ClusterError:
    reason = "image_conflict" if root == "images" else "artifact_conflict"
    return ClusterError(reason, f"The target host holds a different file at {root}/{relative}.")


def missing(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    wanted = []
    for entry in entries:
        root, relative = str(entry.get("root")), str(entry.get("path"))
        try:
            with open_artifact(root, relative) as handle:
                info = os.fstat(handle.fileno())
                if info.st_size == entry["size"] and _file_digest(handle, info) == entry["sha256"]:
                    continue
        except FileNotFoundError:
            pass
        else:
            if root == "images" or entry.get("immutable") is True or _managed_asset(relative):
                raise _conflict(root, relative)
        wanted.append(entry)
    return wanted


def receive(
    root: str, relative: str, sha256: str, chunks: Iterable[bytes], *, immutable: bool = False,
) -> None:
    managed = immutable or _managed_asset(relative)
    with _artifact_parent(root, relative, create=True) as (parent, filename):
        temporary = f".incoming-{uuid4().hex}"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        digest = hashlib.sha256()
        size = 0
        try:
            with os.fdopen(descriptor, "wb") as handle:
                for chunk in chunks:
                    if managed:
                        size += len(chunk)
                        if size > MAX_MODULE_BYTES:
                            raise ClusterError("transfer_failed", "The managed artifact is too large.")
                    digest.update(chunk)
                    handle.write(chunk)
                if digest.hexdigest() != sha256:
                    raise ClusterError("transfer_failed", "The transferred artifact failed verification.")
                os.fchmod(handle.fileno(), 0o644)
            if managed or root == "images":
                try:
                    os.link(temporary, filename, src_dir_fd=parent, dst_dir_fd=parent)
                except FileExistsError:
                    with _open_file(parent, filename) as existing:
                        if _file_digest(existing, os.fstat(existing.fileno())) != sha256:
                            raise _conflict(root, relative) from None
            else:
                os.replace(temporary, filename, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=parent)


# -- docker ----------------------------------------------------------------


def _docker(*args: str) -> list[str]:
    from app.services.node_runtime_service import NodeRuntimeService

    binary = NodeRuntimeService._resolve_binary("docker")
    if not binary:
        raise ClusterError("incompatible_runtime", "Docker is not installed on this host.")
    return [binary, "--host", get_settings().DOCKER_HOST, *args]


def docker_image_id(reference: str) -> str | None:
    if not reference or reference.startswith("-"):
        return None
    try:
        result = subprocess.run(
            _docker("image", "inspect", "--format", "{{.Id}}", reference),
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired, ClusterError):
        return None
    return result.stdout.strip() or None if result.returncode == 0 else None


def docker_save(reference: str) -> BinaryIO:
    """Export an image to an anonymous temporary file."""
    if not reference or reference.startswith("-"):
        raise ClusterError("missing_image", "Invalid image reference.")
    handle = tempfile.TemporaryFile()
    result = subprocess.run(_docker("save", reference), stdout=handle, stderr=subprocess.PIPE, timeout=1800)
    if result.returncode:
        handle.close()
        raise ClusterError("missing_image", f"Could not export Docker image {reference}.")
    handle.seek(0)
    return handle


def docker_load(chunks: Iterable[bytes]) -> None:
    with tempfile.NamedTemporaryFile() as handle:
        for chunk in chunks:
            handle.write(chunk)
        handle.flush()
        result = subprocess.run(
            _docker("load", "--input", handle.name), capture_output=True, text=True, timeout=1800
        )
    if result.returncode:
        raise ClusterError("transfer_failed", "The target host could not load the Docker image.")
