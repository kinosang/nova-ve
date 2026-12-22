# SPDX-License-Identifier: Apache-2.0
"""Wireless seed media, QEMU attachment arguments, and MAC reservation."""

from __future__ import annotations

from collections.abc import Iterator
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
from typing import Any

from app.config import get_settings
from app.services import wireless
from app.services.mac_address import is_unicast_mac
from app.services.wireless_profiles import SEED_INPUT_RE, SEED_RAW_VALUE_RE

SEED_FORMAT_VERSION = 1
VIRTIO_SERIAL_ID = "nv-wlan-serial"
# QEMU supports 511 ports per controller, including reserved console port 0.
MAX_VIRTIO_SERIAL_DATA_PORTS = 510
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_PSK_ASCII_RE = re.compile(r"^[\x20-\x7e]{8,63}$")
_METADATA_FILE = ".wifi-seed.json"
_SEED_ISO_NAME = "seed.iso"
_MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$")


class SeedConflictError(ValueError):
    """Raised when generated seed media would conflict with user-provided optical media."""


def _validate_id(value: str, label: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(f"Invalid {label}: {value!r}")
    return value


def _validate_dir_arg(directory: Path) -> Path:
    path = Path(directory)
    text = str(path)
    if not text or "," in text or _CONTROL_CHARS_RE.search(text):
        raise ValueError(f"Invalid QEMU socket directory: {directory!r}")
    return path


def ethernet_backend(directory: Path, member: dict[str, Any], netdev_id: str) -> list[str]:
    if member["attachment"] != "ethernet":
        raise ValueError("Expected an Ethernet wireless profile.")
    base = _validate_dir_arg(directory)
    ep = _validate_id(member["endpoint"], "wireless endpoint")
    nid = _validate_id(netdev_id, "QEMU netdev id")
    return [
        "-netdev",
        f"stream,id={nid},server=on,addr.type=unix,addr.path={base / f'{ep}.sock'}",
    ]


def virtio_serial_port_count(members: list[dict[str, Any]]) -> int:
    return sum(len(member["codec"]["ports"]) for member in members if member["attachment"] == "virtio-serial")


def virtio_serial_args(directory: Path, members: list[dict[str, Any]]) -> list[str]:
    port_count = virtio_serial_port_count(members)
    if not port_count:
        return []

    base = _validate_dir_arg(directory)
    args = ["-device", f"virtio-serial-pci,id={VIRTIO_SERIAL_ID},max_ports={port_count + 1}"]
    port_number = 0
    for member in members:
        if member["attachment"] != "virtio-serial":
            continue
        endpoint = _validate_id(member["endpoint"], "wireless endpoint")
        for ordinal, guest_name in enumerate(member["codec"]["ports"]):
            port_number += 1
            port_id = f"{VIRTIO_SERIAL_ID}-{port_number}"
            socket_path = base / (f"{endpoint}.sock.1" if ordinal else f"{endpoint}.sock")
            args += [
                "-chardev", f"socket,id={port_id},path={socket_path},server=on,wait=off",
                "-device", f"virtserialport,id={port_id},bus={VIRTIO_SERIAL_ID}.0,chardev={port_id},name={guest_name}",
            ]
    return args


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _mac_to_int(mac: str) -> int:
    if not isinstance(mac, str) or not _MAC_RE.fullmatch(mac):
        raise ValueError(f"Invalid MAC address: {mac!r}")
    return int(mac.replace(":", ""), 16)


def _wired_mac_for_index(first_mac: str | None, index: int) -> str:
    if not first_mac:
        return f"52:54:00:00:{index // 256:02x}:{index % 256:02x}"
    value = (_mac_to_int(first_mac) + index) & 0xFFFFFFFFFFFF
    mac_hex = f"{value:012x}"
    return ":".join(mac_hex[i : i + 2] for i in range(0, 12, 2))


def _derive_endpoint_mac(lab_id: str, node_id: int, ep_index: int) -> str:
    identity = json.dumps([lab_id, int(node_id), int(ep_index)], separators=(",", ":"))
    digest = hashlib.blake2b(identity.encode("utf-8"), digest_size=5).digest()
    return f"02:{digest.hex(':')}"


def _node_mgmt_index(node: dict[str, Any], ethernet_count: int) -> int | None:
    from app.schemas.node import is_mgmt_access_enabled

    extras = node.get("extras") if isinstance(node.get("extras"), dict) else {}
    if not is_mgmt_access_enabled(extras):
        return None
    pos = str(extras.get("mgmt_nic_position") or "last").strip().lower()
    if pos == "last":
        index: int | None = ethernet_count
    elif pos == "first" and ethernet_count > 0:
        index = 0
    elif pos == "manual":
        raw_idx = extras.get("mgmt_nic_index")
        text = str(raw_idx).strip() if raw_idx is not None else ""
        index = int(text) if text.isdecimal() else None
    else:
        index = None
    if index is None or not 0 <= index <= ethernet_count:
        raise ValueError(
            "A management NIC needs extras.mgmt_nic_position 'last', 'first' on a node with "
            "interfaces, or 'manual' with a mgmt_nic_index from 0 to the interface count."
        )
    return index


def _node_first_mac(node: dict[str, Any]) -> str | None:
    extras = node.get("extras") if isinstance(node.get("extras"), dict) else {}
    first_mac = node.get("firstmac") or extras.get("firstmac")
    return str(first_mac).strip().lower() if first_mac else None


def _resolve_node_endpoint_mac(lab_id: str, node_id: int, node: dict[str, Any], ep: dict[str, Any]) -> str:
    attachment = ep["attachment"]
    if attachment == "ethernet":
        # QEMU boots Ethernet NICs with firstmac + interface_index regardless of planned_mac.
        mac = _wired_mac_for_index(_node_first_mac(node), int(ep["interface_index"]))
        if not is_unicast_mac(mac):
            raise ValueError(
                f"Node {node_id} endpoint {ep['id']!r} resolved non-unicast MAC {mac!r}."
            )
        return mac
    return _derive_endpoint_mac(lab_id, node_id, ep["endpoint_index"])


def validate_wireless_macs(
    lab: dict[str, Any], *, members: list[dict[str, Any]] | None = None,
) -> dict[tuple[int, str], str]:
    """Derive deterministic wireless MACs for all lab members and reject collisions."""
    lab_id = str(lab.get("id") or "").strip() or "lab"
    nodes = lab.get("nodes") or {}
    if not isinstance(nodes, dict):
        return {}

    joined: dict[int, set[str]] = {}
    for domain in lab.get("wireless_domains") or []:
        if not isinstance(domain, dict):
            continue
        for member in domain.get("members") or []:
            if not isinstance(member, dict):
                continue
            nid = member.get("node_id")
            ep_id = member.get("endpoint")
            if _is_int(nid) and isinstance(ep_id, str):
                joined.setdefault(nid, set()).add(ep_id)

    resolved: dict[int, list[dict[str, Any]]] = {}
    for nid, endpoint_ids in joined.items():
        node = nodes.get(str(nid))
        if isinstance(node, dict):
            resolved[nid] = (
                members if members and nid == members[0]["node_id"] else wireless.endpoints(node, only=endpoint_ids)
            )

    wired_owners: dict[str, str] = {}
    for raw_nid, node in nodes.items():
        if not isinstance(node, dict):
            continue
        try:
            nid = int(node.get("id", raw_nid))
        except (TypeError, ValueError):
            continue
        reserved_ifaces = {
            ep["interface_index"] for ep in resolved.get(nid, ()) if ep["attachment"] == "ethernet"
        }
        first_mac_str = _node_first_mac(node)
        interfaces = node.get("interfaces") or []
        raw_ethernet = node.get("ethernet")
        ethernet_count = (
            int(raw_ethernet)
            if _is_int(raw_ethernet) and raw_ethernet >= 0
            else (len(interfaces) if isinstance(interfaces, list) else 0)
        )
        mgmt_index = _node_mgmt_index(node, ethernet_count)
        for idx in range(ethernet_count):
            if idx in reserved_ifaces or idx == mgmt_index:
                continue
            mac = _wired_mac_for_index(first_mac_str, idx)
            wired_owners.setdefault(mac, f"node {nid} interface {idx}")

    assigned: dict[tuple[int, str], str] = {}
    wireless_claims: dict[str, tuple[int, str]] = {}

    for nid, endpoints in resolved.items():
        node = nodes[str(nid)]
        for ep in endpoints:
            ep_id = ep["id"]
            mac = _resolve_node_endpoint_mac(lab_id, nid, node, ep)
            if mac in wired_owners:
                raise ValueError(
                    f"Wireless MAC {mac} on node {nid} endpoint {ep_id!r} collides with {wired_owners[mac]}."
                )
            prior = wireless_claims.get(mac)
            if prior is not None and prior != (nid, ep_id):
                raise ValueError(
                    f"Wireless MAC {mac} on node {nid} endpoint {ep_id!r} collides with "
                    f"node {prior[0]} endpoint {prior[1]!r}."
                )
            wireless_claims[mac] = (nid, ep_id)
            assigned[(nid, ep_id)] = mac

    return assigned


def endpoint_mac(lab: dict[str, Any], node_id: int, endpoint_id: str) -> str:
    """Return the validated, collision-free MAC for ``(node_id, endpoint_id)``."""
    assigned = validate_wireless_macs(lab)
    key = (int(node_id), endpoint_id)
    if key in assigned:
        return assigned[key]

    lab_id = str(lab.get("id") or "").strip() or "lab"
    node = (lab.get("nodes") or {}).get(str(node_id))
    if not isinstance(node, dict):
        raise ValueError(f"Node {node_id} does not exist.")
    eps = wireless.endpoints(node, only={endpoint_id})
    if not eps:
        raise ValueError(f"Node {node_id} does not expose wireless endpoint {endpoint_id!r}.")
    return _resolve_node_endpoint_mac(lab_id, node_id, node, eps[0])


def _validate_psk(raw_psk: Any) -> str:
    if not isinstance(raw_psk, str) or not _PSK_ASCII_RE.fullmatch(raw_psk) or raw_psk != raw_psk.strip():
        raise ValueError(
            "Wireless PSK must be 8-63 printable ASCII characters without leading or trailing whitespace."
        )
    return raw_psk


def _file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def _read_seed_metadata(directory: Path) -> dict[str, Any] | None:
    meta_path = directory / _METADATA_FILE
    if meta_path.is_symlink() or not meta_path.is_file():
        return None
    try:
        saved = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return saved if isinstance(saved, dict) else None


def _managed_iso_sha(target_iso: Path, saved: dict[str, Any] | None) -> str | None:
    if saved is None or saved.get("version") != SEED_FORMAT_VERSION:
        return None
    actual_sha = _file_sha256(target_iso)
    if actual_sha in (saved.get("iso_sha256"), saved.get("pending_iso_sha256")):
        return actual_sha
    return None


def _check_qemu_options_optical_conflict(node: dict[str, Any]) -> None:
    extras = node.get("extras") if isinstance(node.get("extras"), dict) else {}
    raw_opts = extras.get("qemu_options")
    if not raw_opts:
        return
    if not isinstance(raw_opts, str):
        raise ValueError("extras.qemu_options must be a string.")
    tokens = shlex.split(raw_opts)
    for idx, token in enumerate(tokens):
        if token == "-cdrom" or token.startswith("-cdrom="):
            raise SeedConflictError(
                "extras.qemu_options -cdrom override conflicts with generated wireless seed media; "
                "remove the optical override or detach from the wireless domain."
            )
        drive_spec = ""
        if token == "-drive" and idx + 1 < len(tokens):
            drive_spec = tokens[idx + 1]
        elif token.startswith("-drive="):
            drive_spec = token.split("=", 1)[1]
        if drive_spec and "media=cdrom" in drive_spec.lower():
            raise SeedConflictError(
                "extras.qemu_options optical -drive override conflicts with generated wireless seed media; "
                "remove the optical override or detach from the wireless domain."
            )


def _check_image_iso_conflicts(node: dict[str, Any]) -> None:
    image_name = str(node.get("image") or "").strip()
    if not image_name:
        return
    image_dir = get_settings().IMAGES_DIR / "qemu" / image_name
    if not image_dir.is_dir():
        return
    user_isos = sorted(
        repr(entry.name)
        for entry in image_dir.iterdir()
        if entry.suffix.lower() == ".iso" and entry.is_file()
    )
    if user_isos:
        raise SeedConflictError(
            f"User ISO media ({', '.join(user_isos)}) in the node's image "
            "conflicts with generated wireless seed media; remove the user ISO or detach from the wireless domain."
        )


def _check_user_iso_conflicts(
    node: dict[str, Any], directory: Path
) -> tuple[dict[str, Any] | None, str | None]:
    _check_qemu_options_optical_conflict(node)
    _check_image_iso_conflicts(node)

    if directory.is_symlink():
        raise SeedConflictError("Refusing a symlinked node working directory for wireless seed media.")
    target_iso = directory / _SEED_ISO_NAME
    if target_iso.is_symlink():
        raise SeedConflictError(f"Refusing a symlinked {_SEED_ISO_NAME} for wireless seed media.")
    if not directory.exists():
        return None, None

    other_isos = sorted(
        repr(entry.name)
        for entry in directory.iterdir()
        if entry.suffix.lower() == ".iso" and entry.name != _SEED_ISO_NAME
    )
    if other_isos:
        raise SeedConflictError(
            f"User ISO media ({', '.join(other_isos)}) conflicts with generated wireless seed media."
        )
    if target_iso.exists():
        saved = _read_seed_metadata(directory)
        actual_sha = _managed_iso_sha(target_iso, saved) if target_iso.is_file() else None
        if actual_sha is None:
            raise SeedConflictError(
                f"Existing unmanaged {_SEED_ISO_NAME} conflicts with generated wireless seed media."
            )
        return saved, actual_sha
    return None, None


def _seed_digest(
    *,
    lab_id: str,
    node_id: int,
    members: list[dict[str, Any]],
    files: dict[str, str],
) -> str:
    hasher = hashlib.sha256()
    hasher.update(
        json.dumps(
            {
                "version": SEED_FORMAT_VERSION,
                "lab_id": lab_id,
                "node_id": node_id,
                "profiles": sorted((member["endpoint"], member["profile_digest"]) for member in members),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    for name, text in sorted(files.items()):
        for value in (name, text):
            encoded = value.encode("utf-8")
            hasher.update(len(encoded).to_bytes(8, "big"))
            hasher.update(encoded)
    return hasher.hexdigest()


def _write_private_file(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.chmod(path, 0o600)


def _write_metadata_atomic(staging_path: Path, target_dir: Path, payload: dict[str, Any]) -> None:
    meta_tmp = staging_path / _METADATA_FILE
    _write_private_file(
        meta_tmp,
        (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"),
    )
    os.replace(meta_tmp, target_dir / _METADATA_FILE)


def _active_seed_members(members: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for member in members:
        seed = member["seed"]
        if seed["renderer"] == "files" and member.get(seed["trigger"]):
            yield member


def node_wireless_secrets(
    lab: dict[str, Any], node_id: int, *, members: list[dict[str, Any]] | None = None
) -> dict[str, str]:
    """Collect stored wireless PSKs for ``node_id`` on the controller before remote start."""
    if not isinstance(lab, dict):
        return {}
    lab_id = str(lab.get("id") or "").strip()
    if not lab_id:
        return {}
    collected: dict[str, str] = {}
    node_id = int(node_id)
    resolved = wireless.members(lab, node_id) if members is None else members
    for member in _active_seed_members(resolved):
        if member.get("security") != "wpa2":
            continue
        if "psk" in member["seed"]["required_inputs"]:
            endpoint_id = member["endpoint"]
            psk = wireless.get_psk(lab_id, node_id, endpoint_id)
            if psk is not None:
                collected[wireless.secret_name(lab_id, node_id, endpoint_id)] = psk
    return collected


def _resolve_member_psk(
    lab_id: str,
    node_id: int,
    endpoint_id: str,
    secrets: dict[str, str] | None,
) -> str:
    if secrets is not None:
        raw_psk = secrets.get(endpoint_id)
        if raw_psk is None and lab_id:
            raw_psk = secrets.get(wireless.secret_name(lab_id, node_id, endpoint_id))
    else:
        if not lab_id:
            raise ValueError("Lab id is required to resolve WPA2 pre-shared key.")
        raw_psk = wireless.get_psk(lab_id, node_id, endpoint_id)
    return _validate_psk(raw_psk)


def _render_seed_files(
    member: dict[str, Any],
    lab_id: str,
    *,
    secrets: dict[str, str] | None,
) -> dict[str, str]:
    seed = member["seed"]

    inputs = seed["required_inputs"]
    substitutions = {field: str(member[field]) for field in inputs if field != "psk"}
    if "psk" in inputs:
        psk = _resolve_member_psk(lab_id, member["node_id"], member["endpoint"], secrets)
        if "psk" in seed["raw_inputs"] and not SEED_RAW_VALUE_RE.fullmatch(psk):
            raise ValueError("Wireless seed input psk requires a plain-text-safe value; use a JSON seed file.")
        substitutions["psk"] = psk

    def value_for(match: re.Match[str]) -> str:
        return substitutions[match[1]]

    def render_json(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: render_json(item) for key, item in value.items()}
        if isinstance(value, list):
            return [render_json(item) for item in value]
        if isinstance(value, str):
            return SEED_INPUT_RE.sub(value_for, value)
        return value

    return {
        name: json.dumps(render_json(json.loads(text))) + "\n"
        if name.lower().endswith(".json")
        else SEED_INPUT_RE.sub(value_for, text)
        for name, text in seed["files"].items()
    }


def seed_for_node(
    lab: dict[str, Any],
    node_id: int,
    directory: Path,
    *,
    preview: bool = False,
    secrets: dict[str, str] | None = None,
    members: list[dict[str, Any]] | None = None,
) -> Path | None:
    """Build or reuse a node-private ``cidata`` seed ISO when required by a wireless domain."""
    if not isinstance(lab, dict):
        return None
    nodes = lab.get("nodes") or {}
    node = nodes.get(str(node_id))
    if not isinstance(node, dict):
        return None

    resolved = wireless.members(lab, node_id) if members is None else members
    active = list(_active_seed_members(resolved))
    if not active:
        return None
    lab_id = str(lab.get("id") or "").strip()

    claimed: set[str] = set()
    for member in active:
        for filename in member["seed"]["files"]:
            canonical = filename.casefold()
            if canonical in claimed:
                raise SeedConflictError(f"Duplicate wireless seed filename {filename!r} for node {node_id}.")
            claimed.add(canonical)

    target_dir = Path(directory)
    try:
        saved, prior_iso_sha = _check_user_iso_conflicts(node, target_dir)
    except OSError:
        raise SeedConflictError("Unable to inspect wireless seed optical media.") from None
    target_iso = target_dir / _SEED_ISO_NAME
    if preview:
        return target_iso

    files: dict[str, str] = {}
    for member in active:
        files.update(_render_seed_files(member, lab_id, secrets=secrets))
    digest = _seed_digest(lab_id=lab_id or "lab", node_id=node_id, members=active, files=files)
    if saved is not None and "pending_iso_sha256" not in saved and saved.get("digest") == digest:
        os.chmod(target_iso, 0o600)
        return target_iso

    genisoimage = shutil.which("genisoimage")
    if not genisoimage:
        raise RuntimeError("genisoimage is required to build wireless seed media.")

    target_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target_dir, prefix=".wifi-seed-") as staging:
        staging_path = Path(staging)
        content_dir = staging_path / "content"
        content_dir.mkdir(mode=0o700)
        for filename, content in files.items():
            _write_private_file(content_dir / filename, content.encode("utf-8"))

        tmp_iso = staging_path / _SEED_ISO_NAME
        proc = subprocess.run(
            [genisoimage, "-quiet", "-V", "cidata", "-r", "-J", "-o", str(tmp_iso), str(content_dir)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"genisoimage failed (rc={proc.returncode}).")
        if not tmp_iso.is_file() or tmp_iso.stat().st_size == 0:
            raise RuntimeError("genisoimage did not produce wireless seed media.")
        os.chmod(tmp_iso, 0o600)
        new_iso_sha = _file_sha256(tmp_iso)
        pending_meta = {
            "version": SEED_FORMAT_VERSION,
            "iso_sha256": prior_iso_sha or "",
            "pending_iso_sha256": new_iso_sha,
        }
        _write_metadata_atomic(staging_path, target_dir, pending_meta)
        os.replace(tmp_iso, target_iso)
        _write_metadata_atomic(
            staging_path,
            target_dir,
            {
                "version": SEED_FORMAT_VERSION,
                "digest": digest,
                "iso_sha256": new_iso_sha,
            },
        )
    return target_iso


__all__ = [
    "MAX_VIRTIO_SERIAL_DATA_PORTS",
    "SEED_FORMAT_VERSION",
    "VIRTIO_SERIAL_ID",
    "SeedConflictError",
    "endpoint_mac",
    "ethernet_backend",
    "node_wireless_secrets",
    "seed_for_node",
    "validate_wireless_macs",
    "virtio_serial_args",
    "virtio_serial_port_count",
]
