from __future__ import annotations

import asyncio
import copy

import logging
import math
import re
from collections.abc import Collection, Iterable
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.schemas.node import is_mgmt_access_enabled
from app.services import secret_vault, wireless_profiles
from app.services.cluster.registry import cluster_registry
from app.services.link_utils import _endpoint_key
from app.services.runtime.wifi_frames import frequency_to_channel

logger = logging.getLogger("nova-ve.wireless")

VALID_MODES = frozenset({"fixed", "distance"})
VALID_SECURITY = frozenset({"open", "wpa2"})

SECRET_PREFIX = "wireless-psk"
DEFAULT_METERS_PER_UNIT = 0.1
MAX_DOMAIN_NAME_CHARS = 128
MAX_SSID_BYTES = 32
MAX_CHANNEL = 233
MIN_PSK_CHARS = 8
MAX_PSK_CHARS = 63

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_KEY_PART_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_PSK_RE = re.compile(rf"^[\x20-\x7e]{{{MIN_PSK_CHARS},{MAX_PSK_CHARS}}}$")

_DOMAIN_ALLOWED_KEYS = frozenset({"id", "name", "mode", "meters_per_unit", "members", "area"})
_AREA_KEYS = frozenset({"left", "top", "width", "height"})
_MEMBER_ALLOWED_KEYS = frozenset({
    "node_id",
    "endpoint",
    "auto",
    "ssid",
    "channel",

    "security",
    "psk",
    "clear_psk",
    "psk_saved",
})
_ENDPOINT_ALLOWED_KEYS = frozenset({"id", "profile", "interface_index", "frequency"})
_DORMANT_MEMBER_FIELDS = ("ssid", "channel", "security")
_PUBLIC_ENDPOINT_FIELDS = (
    "id", "profile", "profile_digest", "transport", "attachment",
    "receive", "interface_index", "frequency", "inputs",
)

_sync_locks: dict[str, asyncio.Lock] = {}
_latest_sync_revision: dict[str, int] = {}
_sync_errors: dict[str, tuple[int, str]] = {}


def _base_dir() -> Path:
    return get_settings().BASE_DATA_DIR


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def secret_name(lab_id: str, node_id: int, endpoint: str) -> str:
    if not isinstance(lab_id, str) or not _KEY_PART_RE.fullmatch(lab_id):
        raise ValueError("Invalid lab id for wireless secret.")
    if not _is_int(node_id) or node_id < 1:
        raise ValueError("Invalid node id for wireless secret.")
    if not isinstance(endpoint, str) or not _ID_RE.fullmatch(endpoint):
        raise ValueError("Invalid endpoint id for wireless secret.")
    return f"{SECRET_PREFIX}:{lab_id}:{node_id}:{endpoint}"


def _entry_name(lab_id: str, node_id: int, endpoint: str) -> str | None:
    try:
        return secret_name(lab_id, node_id, endpoint)
    except ValueError:
        return None


def get_psk(lab_id: str, node_id: int, endpoint: str) -> str | None:
    name = _entry_name(lab_id, node_id, endpoint)
    if not name:
        return None
    return secret_vault.get_secret(name, _base_dir())


def has_psk(lab_id: str, node_id: int, endpoint: str) -> bool:
    name = _entry_name(lab_id, node_id, endpoint)
    if not name:
        return False
    return secret_vault.has_secret(name, _base_dir())


def set_psk(lab_id: str, node_id: int, endpoint: str, psk: str) -> None:
    if not isinstance(psk, str) or not _PSK_RE.fullmatch(psk) or psk != psk.strip():
        raise ValueError(
            f"Wireless PSK must be {MIN_PSK_CHARS}-{MAX_PSK_CHARS} printable ASCII characters without leading or trailing whitespace."
        )
    secret_vault.set_secret(secret_name(lab_id, node_id, endpoint), psk, _base_dir())


def clear_psk(lab_id: str, node_id: int, endpoint: str) -> None:
    name = _entry_name(lab_id, node_id, endpoint)
    if name:
        secret_vault.delete_secret(name, _base_dir())


def forget_node_secrets(lab_id: str, node_id: int, endpoint_ids: Iterable[str]) -> None:
    for endpoint_id in endpoint_ids:
        clear_psk(lab_id, node_id, endpoint_id)


def forget_lab_secrets(lab_data: dict[str, Any]) -> None:
    lab_id = str(lab_data.get("id") or "").strip()
    if not lab_id:
        return
    for domain in lab_data.get("wireless_domains") or []:
        if not isinstance(domain, dict):
            continue
        for member in domain.get("members") or []:
            if not isinstance(member, dict):
                continue
            node_id = member.get("node_id")
            endpoint_id = member.get("endpoint")
            if _is_int(node_id) and isinstance(endpoint_id, str):
                clear_psk(lab_id, node_id, endpoint_id)


def validate_template_endpoints(
    raw: Any, *, ethernet: int | None = None, source: str = "template"
) -> list[dict[str, Any]] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError(f"extras.wireless_endpoints on {source} must be a list.")

    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_ifaces: set[int] = set()

    for idx, item in enumerate(raw):
        where = f"extras.wireless_endpoints[{idx}] on {source}"
        if not isinstance(item, dict):
            raise ValueError(f"{where} must be an object.")
        if unknown := item.keys() - _ENDPOINT_ALLOWED_KEYS:
            raise ValueError(f"{where} has unsupported field(s): {', '.join(sorted(map(str, unknown)))}.")

        ep_id = item.get("id")
        if not isinstance(ep_id, str) or not _ID_RE.fullmatch(ep_id):
            raise ValueError(f"{where}.id must be a valid endpoint identifier.")
        if ep_id in seen_ids:
            raise ValueError(f"{where}.id {ep_id!r} is duplicated.")
        seen_ids.add(ep_id)

        reference = item.get("profile")
        if not isinstance(reference, str) or not wireless_profiles.PROFILE_RE.fullmatch(reference):
            raise ValueError(f"{where}.profile must use builtin:, template: or image: and version @1.")

        entry = {"id": ep_id, "profile": reference}
        iface_idx = item.get("interface_index")
        if iface_idx is not None:
            if not _is_int(iface_idx) or iface_idx < 0:
                raise ValueError(f"{where}.interface_index must be a non-negative integer.")
            if ethernet is not None and iface_idx >= ethernet:
                raise ValueError(
                    f"{where}.interface_index ({iface_idx}) exceeds template ethernet count ({ethernet})."
                )
            if iface_idx in seen_ifaces:
                raise ValueError(f"{where}.interface_index {iface_idx} is already reserved by another endpoint.")
            seen_ifaces.add(iface_idx)
            entry["interface_index"] = iface_idx

        if (frequency := item.get("frequency")) is not None:
            if not wireless_profiles.valid_frequency(frequency):
                raise ValueError(f"{where}.frequency must be a supported frequency in MHz.")
            entry["frequency"] = frequency

        if reference.startswith("builtin:"):
            rules = wireless_profiles.resolve(reference)
            _check_endpoint_attachment(entry, rules, where)
        normalized.append(entry)
    return normalized


def _check_endpoint_attachment(
    declaration: dict[str, Any],
    rules: dict[str, Any],
    where: str,
    *,
    seen_serial_ports: set[str] | None = None,
) -> None:
    attachment = rules["attachment"]
    if attachment == "ethernet":
        if "interface_index" not in declaration:
            raise ValueError(f"{where}.interface_index is required for an Ethernet attachment.")
    elif "interface_index" in declaration:
        raise ValueError(f"{where}.interface_index is only valid for Ethernet attachments.")

    codec = rules["codec"]
    source = codec["frequency"]["source"] if codec["kind"] == "ethernet" else None
    fixed = rules["receive"] == "fixed"
    frequency = declaration.get("frequency", rules.get("frequency"))
    if frequency is None and (fixed or source == "endpoint"):
        raise ValueError(f"{where}.frequency is required for fixed-frequency reception or framing.")
    if ((source == "endpoint" and codec["check_beacon"]) or (source == "channel" and fixed)) and (
        frequency_to_channel(frequency) is None
    ):
        raise ValueError(f"{where}.frequency must map to a supported 802.11 channel.")
    if attachment == "virtio-serial" and seen_serial_ports is not None:
        ports = codec["ports"]
        if repeated := seen_serial_ports.intersection(ports):
            raise ValueError(f"{where} serial port {min(repeated)!r} is already reserved by another endpoint.")
        seen_serial_ports.update(ports)


def _template_endpoints(
    node: dict[str, Any],
    *,
    only: Collection[str] | None = None,
    include_hidden: bool = False,
    keep_wasm: bool = False,
) -> list[dict[str, Any]]:
    if only is not None and not only:
        return []
    from app.services.template_service import TemplateError, TemplateNotFound, TemplateService

    template_key = node.get("template")
    node_type = str(node.get("type") or "qemu").strip().lower()
    if node_type != "qemu" or not isinstance(template_key, str) or not template_key:
        return []
    service = TemplateService()
    try:
        template = service.get_template(node_type, template_key)
    except TemplateNotFound:
        return []
    except TemplateError as exc:
        logger.warning("Cannot resolve wireless template %r: %s", template_key, exc)
        raise ValueError(f"Wireless endpoints are unavailable for template {template_key!r}.") from exc

    result = []
    seen_serial_ports: set[str] = set()
    image = node.get("image")
    iface_count = _node_interface_count(node)
    # Non-Ethernet MACs use ordinals relative to all visible radios, even unjoined ones.
    visible_index = 0
    for declaration in template.wireless_endpoints_for_image(image):
        endpoint_id = declaration["id"]
        visible = declaration.get("interface_index", -1) < iface_count
        index = visible_index
        if visible:
            visible_index += 1
        if not visible and not include_hidden:
            continue
        if only is not None and endpoint_id not in only:
            continue

        reference = declaration["profile"]
        directory = service.wireless_profile_directory(template, image, reference)
        rules = wireless_profiles.resolve(reference, directory)
        where = f"Wireless endpoint {endpoint_id!r} on template {template_key!r}"
        _check_endpoint_attachment(declaration, rules, where, seen_serial_ports=seen_serial_ports)
        if not keep_wasm:
            rules.pop("_wasm", None)
        entry = {**rules, **declaration}
        if only is not None and rules["attachment"] != "ethernet":
            entry["endpoint_index"] = index
        result.append(entry)
    return result


def _node_interface_count(node: dict[str, Any]) -> int:
    interfaces = node.get("interfaces")
    if isinstance(interfaces, list):
        return len(interfaces)
    ethernet = node.get("ethernet")
    if _is_int(ethernet) and ethernet >= 0:
        return ethernet
    return 0


def endpoints(node: dict[str, Any], *, only: Collection[str] | None = None) -> list[dict[str, Any]]:
    return _template_endpoints(node, only=only)


def _seed_inputs(endpoint: dict[str, Any]) -> tuple[str | None, tuple[str, ...]]:
    seed = endpoint["seed"]
    renderer = seed["renderer"]
    if renderer == "files":
        trigger = seed["trigger"]
        required = set(seed["required_inputs"])
        if "psk" in required:
            required.add("security")
        required.discard(trigger)
        return trigger, tuple(field for field in endpoint["inputs"] if field in required)

    return None, ()


def available_endpoints(lab: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    nodes = lab.get("nodes") or {}
    if not isinstance(nodes, dict):
        return {}
    result: dict[str, list[dict[str, Any]]] = {}
    for node_id, node in nodes.items():
        if not isinstance(node, dict):
            continue
        try:
            entries = endpoints(node)
        except ValueError as exc:
            logger.warning("Cannot list wireless endpoints for node %s: %s", node_id, exc)
            entries = []
        public = []
        for entry in entries:
            trigger, required = _seed_inputs(entry)

            public.append({
                **{key: entry[key] for key in _PUBLIC_ENDPOINT_FIELDS if key in entry},
                "seed_trigger": trigger,
                "required_inputs": list(required),


            })
        result[str(node_id)] = public
    return result


def _wired_interfaces(lab: dict[str, Any]) -> dict[tuple[int, int], str]:
    wired: dict[tuple[int, int], str] = {}
    for link in lab.get("links") or []:
        if not isinstance(link, dict):
            continue
        link_id = str(link.get("id") or "")
        for side in ("from", "to"):
            end = link.get(side)
            if not isinstance(end, dict):
                continue
            try:
                key = _endpoint_key(end)
            except (KeyError, TypeError, ValueError):
                continue
            if key[0] == "node" and key[2] >= 0:
                wired[(key[1], key[2])] = link_id
    return wired


def _mgmt_nic_index(node: dict[str, Any]) -> int | None:
    if str(node.get("type") or "qemu").strip().lower() != "qemu":
        return None
    extras = node.get("extras")
    if not isinstance(extras, dict) or not is_mgmt_access_enabled(extras):
        return None
    ethernet = _node_interface_count(node)
    position = str(extras.get("mgmt_nic_position") or "last").strip().lower()
    if position == "last":
        return ethernet
    if position == "first" and ethernet > 0:
        return 0
    if position == "manual":
        raw_idx = str(extras.get("mgmt_nic_index", "")).strip()
        if raw_idx.isdecimal():
            idx = int(raw_idx)
            if 0 <= idx <= ethernet:
                return idx
    return None


def _member_host(lab_id: str, node_id: int, node: dict[str, Any]) -> str | None:
    if lab_id:
        entry = cluster_registry.get(lab_id, node_id)
        if entry is not None:
            target = cluster_registry.target(entry)
            if target:
                return str(target)
    for key in ("placement_host_id", "assigned_host_id"):
        host_id = node.get(key)
        if isinstance(host_id, str) and host_id.strip():
            return host_id.strip()
    placed = node.get("placement_host_id")
    if "placement_host_id" in node and placed is None and cluster_registry.enabled:
        return "__auto__"
    return cluster_registry.local_id


def _validate_area(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict) or raw.keys() != _AREA_KEYS:
        raise ValueError("Wireless area must contain left, top, width and height.")
    if any(not _is_int(value) for value in raw.values()):
        raise ValueError("Wireless area coordinates and dimensions must be integers.")
    if raw["width"] <= 0 or raw["height"] <= 0:
        raise ValueError("Wireless area width and height must be positive.")
    return raw


def _domain_members(domain: Any) -> list[dict[str, Any]]:
    if not isinstance(domain, dict):
        raise ValueError("Each wireless domain must be an object.")
    entries = domain.get("members", [])
    if not isinstance(entries, list):
        raise ValueError("Wireless domain members must be a list.")
    return entries


def _member_identity(raw: Any) -> tuple[int, str]:
    if not isinstance(raw, dict):
        raise ValueError("Each wireless domain member must be an object.")
    if unknown := raw.keys() - _MEMBER_ALLOWED_KEYS:
        raise ValueError(f"Unsupported wireless member field(s): {', '.join(sorted(map(str, unknown)))}.")
    if "auto" in raw and raw["auto"] is not True:
        raise ValueError("Wireless member auto must be true when present.")
    node_id = raw.get("node_id")
    if not _is_int(node_id) or node_id < 1:
        raise ValueError("Wireless member node_id must be a positive integer.")
    endpoint_id = raw.get("endpoint")
    if not isinstance(endpoint_id, str) or not _ID_RE.fullmatch(endpoint_id):
        raise ValueError("Wireless member endpoint must be a valid endpoint identifier.")
    return node_id, endpoint_id


def _check_member_interface(
    member_key: tuple[int, str],
    node: dict[str, Any],
    ep: dict[str, Any],
    wired: dict[tuple[int, int], str],
) -> None:
    node_id, endpoint_id = member_key
    if ep["attachment"] == "ethernet":
        iface_idx = ep["interface_index"]
        iface_count = _node_interface_count(node)
        if iface_idx >= iface_count:
            raise ValueError(
                f"Node {node_id} endpoint {endpoint_id!r} requires interface index {iface_idx}, "
                f"but the node only has {iface_count} interface(s)."
            )
        if iface_idx == _mgmt_nic_index(node):
            raise ValueError(
                f"Node {node_id} interface {iface_idx} (endpoint {endpoint_id!r}) "
                "is reserved for the management NIC."
            )
        if (node_id, iface_idx) in wired:
            link_id = wired[(node_id, iface_idx)]
            raise ValueError(
                f"Node {node_id} interface {iface_idx} (endpoint {endpoint_id!r}) "
                f"is already connected by wired link {link_id!r}."
            )


def _normalize_member(
    raw: dict[str, Any],
    member_key: tuple[int, str],
    *,
    domain_id: str,
    has_area: bool,
    node: dict[str, Any],
    ep: dict[str, Any],
    wired: dict[tuple[int, int], str],
    seen_members: dict[tuple[int, str], str],
    domain_hosts: set[str | None],
    lab_id: str,
    previous_members: dict[tuple[int, str], dict[str, Any]],
) -> dict[str, Any]:
    node_id, endpoint_id = member_key
    if member_key in seen_members:
        raise ValueError(
            f"Node {node_id} endpoint {endpoint_id!r} is already a member of domain {seen_members[member_key]!r}."
        )
    seen_members[member_key] = domain_id
    _check_member_interface(member_key, node, ep, wired)

    host = _member_host(lab_id, node_id, node)
    if host == "__auto__":
        raise ValueError(
            f"Node {node_id} uses automatic placement and cannot join wireless domain {domain_id!r}."
        )
    domain_hosts.add(host)
    if len(domain_hosts) > 1:
        raise ValueError(f"Wireless domain {domain_id!r} cannot span multiple compute hosts.")

    previous = previous_members.get(member_key, {})
    allowed = {"node_id", "endpoint", "psk_saved", "auto", *ep["inputs"]}
    if "psk" in allowed:
        allowed.add("clear_psk")
    if unsupported := raw.keys() - allowed:
        rejected = {
            key for key in unsupported
            if key not in _DORMANT_MEMBER_FIELDS or key not in previous
            or type(raw[key]) is not type(previous[key]) or raw[key] != previous[key]
        }
        if rejected:
            raise ValueError(
                f"Node {node_id} endpoint {endpoint_id!r} does not accept input(s): {', '.join(sorted(rejected))}."
            )
        raw = {key: value for key, value in raw.items() if key in allowed}
    member: dict[str, Any] = {"node_id": node_id, "endpoint": endpoint_id}
    if has_area and raw.get("auto") is True:
        member["auto"] = True

    ssid = raw.get("ssid")
    if ssid is not None:
        if not isinstance(ssid, str) or _CONTROL_CHARS_RE.search(ssid):
            raise ValueError("Wireless SSID cannot contain control characters.")
        if ssid:
            if len(ssid.encode("utf-8")) > MAX_SSID_BYTES:
                raise ValueError(f"Wireless SSID must be at most {MAX_SSID_BYTES} UTF-8 bytes.")
            member["ssid"] = ssid

    channel = raw.get("channel")
    if channel is not None:
        if not _is_int(channel) or not 1 <= channel <= MAX_CHANNEL:
            raise ValueError(f"Wireless channel must be an integer between 1 and {MAX_CHANNEL}.")
        member["channel"] = channel


    security = raw.get("security")
    if security is not None:
        if not isinstance(security, str) or security not in VALID_SECURITY:
            raise ValueError(f"Wireless security must be one of {', '.join(sorted(VALID_SECURITY))}.")
        member["security"] = security

    seed = ep["seed"]
    trigger, required = _seed_inputs(ep)
    if trigger in member:
        for field in required:
            if field != "psk" and field not in member:
                raise ValueError(f"Node {node_id} endpoint {endpoint_id!r}: {trigger} requires explicit {field}.")
        if "psk" in required and security != "wpa2":
            raise ValueError(f"Node {node_id} endpoint {endpoint_id!r}: seed PSK requires WPA2 security.")
        for field in seed.get("raw_inputs", ()):
            if field != "psk" and not wireless_profiles.SEED_RAW_VALUE_RE.fullmatch(str(member[field])):
                raise ValueError(f"Node {node_id} endpoint {endpoint_id!r}: raw seed input {field} has unsupported characters.")

    clear_flag = raw.get("clear_psk")
    saved_flag = raw.get("psk_saved")
    if clear_flag is not None and not isinstance(clear_flag, bool):
        raise ValueError("clear_psk must be a boolean.")
    if saved_flag is not None and not isinstance(saved_flag, bool):
        raise ValueError("psk_saved must be a boolean.")

    psk = raw.get("psk")
    if psk is not None:
        if not isinstance(psk, str):
            raise ValueError("Wireless PSK must be a string.")
        if psk:
            if not _PSK_RE.fullmatch(psk) or psk != psk.strip():
                raise ValueError(
                    f"Wireless PSK must be {MIN_PSK_CHARS}-{MAX_PSK_CHARS} printable ASCII characters without leading or trailing whitespace."
                )
            if member.get("security") == "open":
                raise ValueError("Open security does not accept a pre-shared key.")
            if member.get("security") != "wpa2":
                raise ValueError("A wireless files profile requires WPA2 security to accept a pre-shared key.")


    if isinstance(psk, str) and psk:
        member["psk_saved"] = True
    elif psk == "" or clear_flag is True or member.get("security") == "open":
        pass
    elif saved_flag is True:
        member["psk_saved"] = True

    for field in _DORMANT_MEMBER_FIELDS:
        if field not in allowed and field in previous:
            member[field] = previous[field]
    return member


def validate_domains(
    lab: dict[str, Any], domains: list[dict[str, Any]], *,
    endpoints_by_node: dict[int, dict[str, dict[str, Any]]] | None = None,
    previous_domains: Any = None,
    wasm_node_id: int | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(lab, dict):
        raise ValueError("Lab document must be an object.")
    if not isinstance(domains, list):
        raise ValueError("wireless_domains must be a list.")

    nodes = lab.get("nodes") or {}
    if not isinstance(nodes, dict):
        raise ValueError("Lab nodes inventory is invalid.")
    lab_id = str(lab.get("id") or "").strip()
    wired = _wired_interfaces(lab)

    normalized: list[dict[str, Any]] = []
    pending_members: list[list[tuple[tuple[int, str], dict[str, Any]]]] = []
    joined: dict[int, set[str]] = {}
    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    seen_members: dict[tuple[int, str], str] = {}
    if previous_domains is None:
        previous_domains = lab.get("wireless_domains")
    previous_members: dict[tuple[int, str], dict[str, Any]] = {}
    if isinstance(previous_domains, list):
        for domain in previous_domains:
            if not isinstance(domain, dict) or not isinstance(domain.get("members"), list):
                continue
            for item in domain["members"]:
                if not isinstance(item, dict):
                    continue
                node_id, endpoint_id = item.get("node_id"), item.get("endpoint")
                if _is_int(node_id) and isinstance(endpoint_id, str):
                    previous_members[node_id, endpoint_id] = item
    if endpoints_by_node is None:
        endpoints_by_node = {}

    for raw_domain in domains:
        if not isinstance(raw_domain, dict):
            raise ValueError("Each wireless domain must be an object.")
        unknown = set(raw_domain) - _DOMAIN_ALLOWED_KEYS
        if unknown:
            raise ValueError(f"Unsupported wireless domain field(s): {', '.join(sorted(unknown))}.")

        domain_id = raw_domain.get("id")
        if not isinstance(domain_id, str) or not _ID_RE.fullmatch(domain_id):
            raise ValueError("Wireless domain id must be a valid identifier.")
        if domain_id in seen_ids:
            raise ValueError(f"Wireless domain id {domain_id!r} is duplicated.")
        seen_ids.add(domain_id)

        raw_name = raw_domain.get("name")
        if not isinstance(raw_name, str) or _CONTROL_CHARS_RE.search(raw_name):
            raise ValueError("Wireless domain name must be a non-empty string.")
        name = raw_name.strip()
        if not name or len(name) > MAX_DOMAIN_NAME_CHARS:
            raise ValueError(f"Wireless domain name must be 1-{MAX_DOMAIN_NAME_CHARS} characters.")
        name_key = name.casefold()
        if name_key in seen_names:
            raise ValueError(f"Wireless domain name {name!r} is already in use.")
        seen_names.add(name_key)

        mode = raw_domain.get("mode", "fixed")
        if not isinstance(mode, str) or mode not in VALID_MODES:
            raise ValueError(f"Wireless domain mode must be one of {', '.join(sorted(VALID_MODES))}.")

        meters_per_unit = raw_domain.get("meters_per_unit", DEFAULT_METERS_PER_UNIT)
        if isinstance(meters_per_unit, bool) or not isinstance(meters_per_unit, (int, float)):
            raise ValueError("meters_per_unit must be a positive finite number.")
        try:
            scale_value = float(meters_per_unit)
        except OverflowError as exc:
            raise ValueError("meters_per_unit must be a positive finite number.") from exc
        if not math.isfinite(scale_value) or scale_value <= 0:
            raise ValueError("meters_per_unit must be a positive finite number.")

        pending = []
        for raw_member in _domain_members(raw_domain):
            key = _member_identity(raw_member)
            joined.setdefault(key[0], set()).add(key[1])
            pending.append((key, raw_member))
        pending_members.append(pending)
        domain = {
            "id": domain_id,
            "name": name,
            "mode": mode,
            "meters_per_unit": scale_value,
        }
        if "area" in raw_domain:
            domain["area"] = _validate_area(raw_domain["area"]).copy()
        normalized.append(domain)

    for domain, pending in zip(normalized, pending_members, strict=True):
        domain_hosts: set[str | None] = set()
        members_list = []
        for key, raw_member in pending:
            node_id, endpoint_id = key
            node = nodes.get(str(node_id))
            if not isinstance(node, dict):
                raise ValueError(f"Node {node_id} does not exist.")
            if node_id not in endpoints_by_node:
                endpoints_by_node[node_id] = {
                    ep["id"]: ep for ep in _template_endpoints(
                        node, only=joined[node_id], include_hidden=True, keep_wasm=node_id == wasm_node_id,
                    )
                }
            endpoint = endpoints_by_node[node_id].get(endpoint_id)
            if endpoint is None:
                raise ValueError(f"Node {node_id} does not expose wireless endpoint {endpoint_id!r}.")

            members_list.append(_normalize_member(
                raw_member,
                key,
                domain_id=domain["id"],
                has_area="area" in domain,
                node=node,
                ep=endpoint,
                wired=wired,
                seen_members=seen_members,
                domain_hosts=domain_hosts,
                lab_id=lab_id,
                previous_members=previous_members,
            ))
        domain["members"] = members_list

    return normalized


def validate_domains_if_present(lab: dict[str, Any]) -> None:
    if not isinstance(lab, dict):
        return
    domains = lab.get("wireless_domains")
    if domains is not None:
        validate_domains(lab, domains)


def members(lab: dict[str, Any], node_id: int) -> list[dict[str, Any]]:
    if not isinstance(lab, dict) or not _is_int(node_id):
        return []
    raw_domains = lab.get("wireless_domains")
    if raw_domains is None:
        return []
    if isinstance(raw_domains, list) and not any(
        _member_identity(member)[0] == node_id
        for domain in raw_domains
        for member in _domain_members(domain)
    ):
        return []
    endpoints_by_node: dict[int, dict[str, dict[str, Any]]] = {}
    domains = validate_domains(lab, raw_domains, endpoints_by_node=endpoints_by_node, wasm_node_id=node_id)
    ep_map = endpoints_by_node.get(node_id)
    if not ep_map:
        return []

    resolved: list[dict[str, Any]] = []
    for domain in domains:
        for member in domain["members"]:
            if member["node_id"] != node_id:
                continue
            endpoint = ep_map[member["endpoint"]]
            item = {
                **endpoint,
                **{field: member[field] for field in endpoint["inputs"] if field in member},
                "node_id": node_id,
                "endpoint": member["endpoint"],
                "domain_id": domain["id"],
                "domain_name": domain["name"],
                "mode": domain["mode"],
                "meters_per_unit": domain["meters_per_unit"],
            }
            if "psk" in endpoint["inputs"] and "psk_saved" in member:
                item["psk_saved"] = member["psk_saved"]
            resolved.append(item)
    return resolved


def reserved_interfaces(lab: dict[str, Any], node_id: int) -> dict[int, dict[str, Any]]:
    if not isinstance(lab, dict) or not _is_int(node_id):
        return {}
    domains = lab.get("wireless_domains")
    if not isinstance(domains, list) or not domains:
        return {}
    node = (lab.get("nodes") or {}).get(str(node_id))
    if not isinstance(node, dict):
        return {}
    domain_by_endpoint: dict[str, str] = {}
    for domain in domains:
        if not isinstance(domain, dict):
            continue
        for member in domain.get("members") or []:
            if isinstance(member, dict) and member.get("node_id") == node_id:
                domain_by_endpoint[str(member.get("endpoint") or "")] = str(domain.get("id") or "")
    return {
        ep["interface_index"]: {"domain_id": domain_by_endpoint[ep["id"]], "endpoint": ep["id"]}
        for ep in endpoints(node, only=domain_by_endpoint.keys())
        if "interface_index" in ep
    }


def sanitize_domains(domains: Any) -> list[dict[str, Any]]:
    if not isinstance(domains, list):
        return []
    sanitized: list[dict[str, Any]] = []
    for domain in domains:
        if not isinstance(domain, dict):
            continue
        copy_domain = {k: v for k, v in domain.items() if k != "members"}
        raw_members = domain.get("members")
        if isinstance(raw_members, list):
            copy_domain["members"] = [
                {k: v for k, v in member.items() if k not in {"psk", "clear_psk"}}
                for member in raw_members
                if isinstance(member, dict)
            ]
        else:
            copy_domain["members"] = []
        sanitized.append(copy_domain)
    return sanitized


def remove_node_memberships(lab: dict[str, Any], node_id: int) -> list[str]:
    domains = lab.get("wireless_domains")
    if not isinstance(domains, list):
        return []
    removed_endpoints: list[str] = []
    for domain in domains:
        if not isinstance(domain, dict):
            continue
        raw_members = domain.get("members")
        if not isinstance(raw_members, list):
            continue
        kept: list[dict[str, Any]] = []
        for member in raw_members:
            if isinstance(member, dict) and member.get("node_id") == node_id:
                if isinstance(member.get("endpoint"), str):
                    removed_endpoints.append(member["endpoint"])
            else:
                kept.append(member)
        domain["members"] = kept
    return removed_endpoints


def non_empty_deleted_domains(
    old_domains: list[dict[str, Any]], new_domains: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    new_ids = {str(d.get("id") or "") for d in new_domains if isinstance(d, dict)}
    return [
        d
        for d in old_domains
        if isinstance(d, dict) and d.get("members") and str(d.get("id") or "") not in new_ids
    ]


def _member_boot_signature(domain_id: str, member: dict[str, Any]) -> tuple[Any, ...]:
    return (
        domain_id,
        member.get("ssid"),
        member.get("channel"),

        member.get("security"),
    )


def membership_changed_nodes(
    old_domains: list[dict[str, Any]],
    new_domains: list[dict[str, Any]],
    raw_domains: list[dict[str, Any]] | None = None,
) -> set[int]:
    old_map: dict[tuple[int, str], tuple[Any, ...]] = {}
    for domain in old_domains:
        if not isinstance(domain, dict):
            continue
        domain_id = str(domain.get("id") or "")
        for member in domain.get("members") or []:
            if isinstance(member, dict) and _is_int(member.get("node_id")):
                key = (member["node_id"], str(member.get("endpoint") or ""))
                old_map[key] = _member_boot_signature(domain_id, member)

    new_map: dict[tuple[int, str], tuple[Any, ...]] = {}
    for domain in new_domains:
        if not isinstance(domain, dict):
            continue
        domain_id = str(domain.get("id") or "")
        for member in domain.get("members") or []:
            if isinstance(member, dict) and _is_int(member.get("node_id")):
                key = (member["node_id"], str(member.get("endpoint") or ""))
                new_map[key] = _member_boot_signature(domain_id, member)

    changed_nodes: set[int] = set()
    for key in old_map.keys() ^ new_map.keys():
        changed_nodes.add(key[0])
    for key in old_map.keys() & new_map.keys():
        if old_map[key] != new_map[key]:
            changed_nodes.add(key[0])

    if raw_domains:
        for domain in raw_domains:
            if not isinstance(domain, dict):
                continue
            for member in domain.get("members") or []:
                if not isinstance(member, dict) or not _is_int(member.get("node_id")):
                    continue
                if member.get("psk") or member.get("psk") == "" or member.get("clear_psk") is True:
                    changed_nodes.add(member["node_id"])
    return changed_nodes


def prepare_vault_changes(
    lab_id: str,
    old_domains: list[dict[str, Any]],
    validated_domains: list[dict[str, Any]],
    raw_domains: list[dict[str, Any]],
    *,
    endpoints_by_node: dict[int, dict[str, dict[str, Any]]],
) -> tuple[dict[tuple[int, str], str | None], dict[tuple[int, str], str]]:
    if not lab_id:
        return {}, {}
    old_keys = {
        (member["node_id"], str(member["endpoint"]))
        for domain in old_domains
        if isinstance(domain, dict)
        for member in domain.get("members") or []
        if isinstance(member, dict) and _is_int(member.get("node_id")) and isinstance(member.get("endpoint"), str)
    }
    raw_psk_actions: dict[tuple[int, str], tuple[str | None, bool]] = {}
    for domain in raw_domains:
        if not isinstance(domain, dict):
            continue
        for member in domain.get("members") or []:
            if not isinstance(member, dict):
                continue
            node_id = member.get("node_id")
            endpoint_id = member.get("endpoint")
            if _is_int(node_id) and isinstance(endpoint_id, str):
                raw_psk_actions[(node_id, endpoint_id)] = (
                    member.get("psk"),
                    bool(member.get("clear_psk")),
                )

    changes: dict[tuple[int, str], str | None] = {}
    previous: dict[tuple[int, str], str] = {}
    new_keys: set[tuple[int, str]] = set()
    for domain in validated_domains:
        for member in domain.get("members") or []:
            key = (member["node_id"], member["endpoint"])
            new_keys.add(key)
            existing = get_psk(lab_id, key[0], key[1])
            psk, clear_flag = raw_psk_actions.get(key, (None, False))
            endpoint = endpoints_by_node[key[0]][key[1]]
            security = member.get("security")
            open_enabled = security == "open" and "security" in endpoint["inputs"]
            if psk:
                effective = psk
            elif psk == "" or clear_flag or open_enabled:
                effective = None
            else:
                effective = existing

            trigger, required = _seed_inputs(endpoint)
            seed = endpoint["seed"]
            if trigger in member and "psk" in required:
                if effective is None or not _PSK_RE.fullmatch(effective) or effective != effective.strip():
                    raise ValueError(f"Node {key[0]} endpoint {key[1]!r}: WPA2 requires a passphrase.")
                if "psk" in seed.get("raw_inputs", ()) and not wireless_profiles.SEED_RAW_VALUE_RE.fullmatch(effective):
                    raise ValueError(f"Node {key[0]} endpoint {key[1]!r}: raw seed input psk has unsupported characters.")

            if effective != existing:
                changes[key] = effective
                if existing is not None:
                    previous[key] = existing
            if effective is None:
                member.pop("psk_saved", None)
            else:
                member["psk_saved"] = True

    for removed_key in old_keys - new_keys:
        existing = get_psk(lab_id, removed_key[0], removed_key[1])
        if existing is not None:
            changes[removed_key] = None
            previous[removed_key] = existing

    return changes, previous


def commit_vault_changes(
    lab_id: str,
    changes: dict[tuple[int, str], str | None],
    previous: dict[tuple[int, str], str] | None = None,
) -> list[tuple[int, str]]:
    if not lab_id or not changes:
        return []
    applied: list[tuple[int, str]] = []
    try:
        for (node_id, endpoint_id), value in changes.items():
            if value is None:
                clear_psk(lab_id, node_id, endpoint_id)
            else:
                set_psk(lab_id, node_id, endpoint_id, value)
            applied.append((node_id, endpoint_id))
    except BaseException:
        if previous is not None and applied:
            rollback_vault_changes(lab_id, applied, previous)
        raise
    return applied


def rollback_vault_changes(
    lab_id: str,
    changes: Iterable[tuple[int, str]],
    previous: dict[tuple[int, str], str],
) -> None:
    if not lab_id or not changes:
        return
    first_error: BaseException | None = None
    for key in reversed(list(changes)):
        try:
            if key in previous:
                set_psk(lab_id, key[0], key[1], previous[key])
            else:
                clear_psk(lab_id, key[0], key[1])
        except BaseException as exc:
            logger.warning("Failed to roll back wireless secret for %s:%s: %s", key[0], key[1], exc)
            if first_error is None:
                first_error = exc
    if first_error is not None:
        raise first_error


def distance_sync_snapshot(
    old_lab: dict[str, Any], new_lab: dict[str, Any], revision: int
) -> tuple[dict[str, Any], int] | None:
    domains = new_lab.get("wireless_domains") or []
    distance_nodes = {
        member["node_id"]
        for domain in domains
        if isinstance(domain, dict) and domain.get("mode") == "distance"
        for member in domain.get("members") or []
        if isinstance(member, dict) and _is_int(member.get("node_id"))
    }
    if not distance_nodes:
        return None
    old_nodes = old_lab.get("nodes") or {}
    new_nodes = new_lab.get("nodes") or {}
    for nid in distance_nodes:
        old_node = old_nodes.get(str(nid))
        new_node = new_nodes.get(str(nid))
        if not isinstance(new_node, dict):
            continue
        if not isinstance(old_node, dict) or (
            old_node.get("left") != new_node.get("left")
            or old_node.get("top") != new_node.get("top")
        ):
            return copy.deepcopy(new_lab), int(revision)
    return None


def _sync_lock_for(lab_id: str) -> asyncio.Lock:
    lock = _sync_locks.get(lab_id)
    if lock is None:
        lock = asyncio.Lock()
        _sync_locks[lab_id] = lock
    return lock


def _endpoint_keys(lab: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    for domain in lab.get("wireless_domains") or []:
        if not isinstance(domain, dict):
            continue
        for member in domain.get("members") or []:
            if not isinstance(member, dict):
                continue
            node_id = member.get("node_id")
            endpoint_id = member.get("endpoint")
            if _is_int(node_id) and isinstance(endpoint_id, str) and endpoint_id:
                keys.append(f"{node_id}:{endpoint_id}")
    return keys


def _call_sync_domains(lab_snapshot: dict[str, Any], revision: int) -> dict[str, Any]:
    from app.services.runtime import wifi_domain

    lab_id = str(lab_snapshot.get("id") or "").strip()
    try:
        result = wifi_domain.sync_domains(lab_snapshot, revision)
    except Exception as exc:
        logger.warning("wireless sync failed (lab=%s rev=%s): %s", lab_id, revision, exc)
        if lab_id:
            _sync_errors[lab_id] = (revision, str(exc))
        try:
            current_status = wifi_domain.domain_status(lab_snapshot)
        except Exception:
            current_status = {}
        return _merge_sync_error(current_status, lab_snapshot, str(exc))

    if lab_id:
        _sync_errors.pop(lab_id, None)
    return dict(result) if isinstance(result, dict) else {}


def _merge_sync_error(
    base_status: Any, lab: dict[str, Any], error_message: str
) -> dict[str, Any]:
    status = copy.deepcopy(base_status) if isinstance(base_status, dict) else {}
    keys = _endpoint_keys(lab) or list(status.keys())
    for key in keys:
        entry = status.get(key)
        merged = dict(entry) if isinstance(entry, dict) else {"transport": False, "frames": 0}
        merged["error"] = error_message
        status[key] = merged
    return status


async def sync_runtime(lab_snapshot: dict[str, Any], revision: int) -> dict[str, Any]:
    lab_id = str(lab_snapshot.get("id") or "").strip()
    if not lab_id:
        return await asyncio.to_thread(_call_sync_domains, lab_snapshot, revision)
    async with _sync_lock_for(lab_id):
        latest = _latest_sync_revision.get(lab_id, -1)
        if revision < latest:
            return await asyncio.to_thread(runtime_status, lab_snapshot)
        _latest_sync_revision[lab_id] = revision
        return await asyncio.to_thread(_call_sync_domains, lab_snapshot, revision)


def runtime_status(lab: dict[str, Any]) -> dict[str, Any]:
    from app.services.runtime import wifi_domain

    lab_id = str(lab.get("id") or "").strip()
    pending_error = _sync_errors.get(lab_id) if lab_id else None
    try:
        raw = wifi_domain.domain_status(lab)
    except Exception as exc:
        logger.warning("wireless domain_status failed (lab=%s): %s", lab_id, exc)
        message = pending_error[1] if pending_error is not None else str(exc)
        return _merge_sync_error({}, lab, message)

    base = dict(raw) if isinstance(raw, dict) else {}
    if pending_error is not None:
        failed_rev, message = pending_error
        applied_revs = [
            entry.get("revision")
            for entry in base.values()
            if isinstance(entry, dict) and _is_int(entry.get("revision"))
        ]
        if not applied_revs or failed_rev > max(applied_revs):
            return _merge_sync_error(base, lab, message)
        _sync_errors.pop(lab_id, None)
    return base


def cleanup_lab_runtime(lab_data: dict[str, Any]) -> None:
    from app.services.runtime import wifi_domain

    lab_id = str(lab_data.get("id") or "").strip()
    if lab_id:
        _sync_errors.pop(lab_id, None)
        _latest_sync_revision.pop(lab_id, None)
    wifi_domain.cleanup_lab(lab_data)
    forget_lab_secrets(lab_data)
