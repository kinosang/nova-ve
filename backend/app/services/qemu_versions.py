"""Installed side-by-side QEMU version registry (#278).

nova-ve's install.sh optionally provisions multi-version QEMU builds under
``/opt/nova-ve/qemu/<version>/`` (companion ``nova-ve-qemu`` deb packages).
Each tree is self-contained::

    /opt/nova-ve/qemu/<version>/bin/qemu-system-<arch>

This module is the single authority on what is installed: the boot-time
binary resolution, the ``/api/system/qemu-versions`` listing, and the node
form dropdown all read through it. The distribution QEMU
(``Settings.QEMU_BINARY``) stays the global default and is untouched by
anything here.
"""

from __future__ import annotations

import functools
import os
import re
import stat
import subprocess
from pathlib import Path

from app.config import get_settings

_VERSION_DIR_RE = re.compile(r"^[0-9]+(\.[0-9]+)+$")
VWIFI_VERSION = "10.2.1"
KVM_DEVICE = Path("/dev/kvm")
VWIFI_QEMU_DATA = Path("/usr/share/qemu")
VWIFI_SEABIOS = Path("/usr/share/seabios/bios-256k.bin")
_VWIFI_PROPERTIES = {"chardev": "str", "macaddr": "str", "node_id": "str"}
_KVM_GET_API_VERSION = 0xAE00
_KVM_API_VERSION = 12


def _version_sort_key(version: str) -> tuple[int, ...]:
    """Numeric-aware sort key so 4.10.0 sorts after 4.2.0."""
    return tuple(int(part) for part in version.split("."))


def _versions_root() -> Path:
    return Path(get_settings().QEMU_VERSIONS_ROOT)


def version_binary(version: str, arch: str = "x86_64") -> Path:
    """Path where ``<version>``'s ``qemu-system-<arch>`` would live."""
    return _versions_root() / version / "bin" / f"qemu-system-{arch}"


def installed_versions(arch: str = "x86_64") -> list[str]:
    """Versions currently installed under the registry root.

    A directory counts as installed only when its version-named binary
    exists. Sorted ascending, oldest first (numeric-aware). Returns ``[]``
    when the root does not exist — a host without the pack simply offers no
    alternatives.
    """
    root = _versions_root()
    if not root.is_dir():
        return []
    found: list[str] = []
    for entry in root.iterdir():
        if not entry.is_dir() or not _VERSION_DIR_RE.match(entry.name):
            continue
        if version_binary(entry.name, arch).is_file():
            found.append(entry.name)
    return sorted(found, key=_version_sort_key)


def resolve_version_binary(version: str, arch: str = "x86_64") -> Path | None:
    """Resolve a requested registry version to its binary path.

    Returns ``None`` when the version is not installed (the caller turns
    that into the typed boot error — never a bare FileNotFoundError).
    """
    if not _VERSION_DIR_RE.fullmatch(version):
        return None
    binary = version_binary(version, arch)
    return binary if binary.is_file() else None


def vwifi_binary_path() -> Path:
    return _versions_root() / "vwifi" / "bin" / "qemu-system-x86_64"


@functools.lru_cache(maxsize=8)
def _probe_vwifi(binary: Path, _file_identity: tuple[int, ...]) -> bool:
    if _binary_version(str(binary)) != VWIFI_VERSION:
        return False
    try:
        out = subprocess.run(
            [str(binary), "-device", "vwifi-ath9k,help"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    properties = dict(re.findall(r"^[ \t]+([\w-]+)=<([^>]+)>", out.stdout + "\n" + out.stderr, re.MULTILINE))
    return _VWIFI_PROPERTIES.items() <= properties.items()


def resolve_vwifi_binary() -> Path | None:
    """Resolve the dedicated executable only when its version and radio ABI match."""
    try:
        binary = vwifi_binary_path().resolve(strict=True)
        info = binary.stat()
    except (OSError, RuntimeError):
        return None
    if not stat.S_ISREG(info.st_mode) or not os.access(binary, os.X_OK):
        return None
    identity = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
    return binary if _probe_vwifi(binary, identity) else None


def vwifi_kvm_available() -> bool:
    try:
        with KVM_DEVICE.open("r+b", buffering=0) as device:
            from fcntl import ioctl

            return ioctl(device, _KVM_GET_API_VERSION) == _KVM_API_VERSION
    except (ImportError, OSError):
        return False


def vwifi_available() -> bool:
    return vwifi_kvm_available() and resolve_vwifi_binary() is not None


@functools.lru_cache(maxsize=8)
def _cached_binary_version(binary: str) -> str:
    """Parse ``<binary> --version`` once per binary path."""
    return _binary_version(binary)


def _binary_version(binary: str) -> str:
    try:
        out = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    match = re.search(r"version\s+([0-9][^\s,)]*)", out.stdout)
    return match.group(1) if match else "unknown"


def default_version() -> str:
    """Version string of the distribution QEMU (``Settings.QEMU_BINARY``)."""
    settings = get_settings()
    return _cached_binary_version(settings.QEMU_BINARY)


def catalog() -> dict[str, object]:
    """Payload for ``GET /api/system/qemu-versions``."""
    versions = installed_versions()
    return {
        "default": {
            "binary": get_settings().QEMU_BINARY,
            "version": default_version(),
        },
        "versions": [
            {
                "version": version,
                "binary": str(version_binary(version)),
            }
            for version in versions
        ],
    }
