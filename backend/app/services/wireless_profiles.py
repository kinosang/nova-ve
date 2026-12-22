from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
from typing import Any

from app.services.runtime import wifi_wasm
from app.services.runtime.wifi_wire import frequency_band

BUILTIN_DIR = Path(__file__).resolve().parents[2] / "wireless_profiles"
PROFILE_DIRNAME = "wireless_profiles"
_ID_PATTERN = r"[a-z0-9][a-z0-9_-]{0,62}"
PROFILE_RE = re.compile(rf"(builtin|template|image):({_ID_PATTERN})@1")
ROLES = frozenset({"ap", "sta"})
_RADIO_INPUTS = ("ssid", "channel", "security", "psk")
_ATTACHMENTS = frozenset({"ethernet", "virtio-serial", "vwifi-ath9k"})
_FILE_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")
_PORT_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,30}")
_IMAGE_NAME_RE = re.compile(r'[^/\\:\x00-\x1f\x7f<>"|?*]{1,255}')
SEED_INPUT_RE = re.compile(r"\$\{([a-z_][a-z_0-9]*)\}")
SEED_RAW_SUFFIXES = frozenset({".cfg", ".conf", ".txt"})
_SEED_RAW_PATTERN = r"[A-Za-z0-9_.:-]"
SEED_RAW_VALUE_RE = re.compile(rf"{_SEED_RAW_PATTERN}+")
_SEED_RAW_LINE_RE = re.compile(rf"[A-Za-z_][A-Za-z0-9_.-]*=(?:{_SEED_RAW_PATTERN}|{SEED_INPUT_RE.pattern})*")
_MAX_SEED_JSON_DEPTH = 32
_WINDOWS_DEVICES = frozenset({"aux", "con", "nul", "prn", *(f"com{i}" for i in range(1, 10)),
                              *(f"lpt{i}" for i in range(1, 10))})
_MAX_FILE_BYTES = 64 * 1024
_MAX_SEED_FILES = 8
_MAX_ETHERNET_HEADER = 256

ProfileDirectory = tuple[Path, tuple[str, ...]]


def _managed_path(root: Path, parts: tuple[str, ...], limit: int | None) -> bytes:
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        raise OSError("descriptor-relative no-follow opens are not supported")
    if any(part in ("", ".", "..") or "/" in part or "\\" in part for part in parts):
        raise OSError("managed paths must use relative file names")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as opened:
        directory = os.open(root.resolve(strict=True), flags)
        opened.callback(os.close, directory)
        for part in parts[:-1]:
            directory = os.open(part, flags, dir_fd=directory)
            opened.callback(os.close, directory)
        descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        stream = opened.enter_context(os.fdopen(descriptor, "rb"))
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("non-regular or linked file")
        if limit is None:
            return b""
        if info.st_size > limit:
            raise OSError("file exceeds size limit")
        data = stream.read(limit + 1)
        final = os.fstat(stream.fileno())
        if len(data) > limit or (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
            final.st_size, final.st_mtime_ns, final.st_ctime_ns
        ):
            raise OSError("file exceeds size limit or changed while reading")
        return data


def template_directory(root: Path, path: Path, reference: str) -> ProfileDirectory:
    try:
        rel = path.relative_to(root)
        _managed_path(root, rel.parts, None)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"Wireless profile {reference!r} requires a real managed template.") from exc
    return root, (*rel.parts[:-1], path.stem, PROFILE_DIRNAME)


def valid_image_name(value: Any) -> bool:
    return (
        isinstance(value, str)
        and _IMAGE_NAME_RE.fullmatch(value) is not None
        and value == value.strip() and not value.endswith(".")
        and value.split(".", 1)[0].lower() not in _WINDOWS_DEVICES
    )


def _read(directory: ProfileDirectory, name: str, reference: str, *, kind: str) -> str:
    root, parts = directory
    try:
        return _managed_path(root, (*parts, name), _MAX_FILE_BYTES).decode("utf-8")
    except (OSError, UnicodeError, RuntimeError) as exc:
        raise ValueError(f"Wireless profile {reference!r} has a missing, invalid or oversized {kind}.") from exc


def _unique_object(entries: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in entries:
        if key in result:
            raise ValueError("duplicate object field")
        result[key] = value
    return result


def _object(raw: Any, fields: set[str], where: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be an object.")
    if unknown := raw.keys() - fields:
        raise ValueError(f"{where} has unsupported field(s): {', '.join(sorted(unknown))}.")
    return raw


def _integer(value: Any, minimum: int, maximum: int, where: str) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{where} must be an integer between {minimum} and {maximum}.")
    return value


def valid_frequency(value: Any) -> bool:
    return type(value) is int and frequency_band(value) is not None


def _codec(raw: Any, attachment: str, where: str) -> dict[str, Any]:
    if attachment != "ethernet":
        entry = _object(raw, {"kind"}, where)
        if entry.get("kind") != "vwifi":
            raise ValueError(f"{where}.kind is incompatible with the attachment.")
        return entry

    entry = _object(raw, {"kind", "format", "ethertype", "header_length", "frequency", "check_beacon", "header_hex"}, where)
    name = entry.get("format")
    if entry.get("kind") != "ethernet" or not isinstance(name, str) or not re.fullmatch(_ID_PATTERN, name):
        raise ValueError(f"{where} requires Ethernet kind and a valid format identifier.")
    _integer(entry.get("ethertype"), 0x600, 0xFFFF, f"{where}.ethertype")
    size = _integer(entry.get("header_length"), 14, _MAX_ETHERNET_HEADER, f"{where}.header_length")
    if type(entry.get("check_beacon")) is not bool:
        raise ValueError(f"{where}.check_beacon must be a boolean.")
    freq = _object(entry.get("frequency"), {"source", "offset", "size", "endian"}, f"{where}.frequency")
    source = freq.get("source")
    if source == "endpoint":
        _object(freq, {"source"}, f"{where}.frequency")
    elif source in ("channel", "mhz"):
        width = freq.get("size")
        if type(width) is not int or width not in (1, 2, 4) or (source == "mhz" and width == 1):
            raise ValueError(f"{where}.frequency.size is incompatible with {source!r}.")
        offset = freq.get("offset")
        if type(offset) is not int or not 14 <= offset <= size - width:
            raise ValueError(f"{where}.frequency.offset overlaps or exceeds the framing header.")
        if freq.get("endian") not in ("little", "big"):
            raise ValueError(f"{where}.frequency.endian must be 'little' or 'big'.")
    else:
        raise ValueError(f"{where}.frequency.source must be 'endpoint', 'channel' or 'mhz'.")
    if "header_hex" in entry:
        header = entry["header_hex"]
        if not isinstance(header, str) or len(header) != size * 2 or not re.fullmatch(r"[0-9a-fA-F]+", header):
            raise ValueError(f"{where}.header_hex must match the header length.")
        entry["header_hex"] = header.lower()
    return entry


def _flat_name(value: Any) -> bool:
    return (isinstance(value, str) and _FILE_RE.fullmatch(value) is not None and not value.endswith(".")
            and value.split(".", 1)[0].lower() not in _WINDOWS_DEVICES)


def _wasm_codec(
    raw: Any, attachment: str, where: str, directory: ProfileDirectory,
) -> tuple[dict[str, Any], bytes]:
    fields = {"kind", "abi", "module"}
    if attachment == "virtio-serial":
        fields.add("ports")
    entry = _object(raw, fields, where)
    if entry.get("kind") != "wasm":
        raise ValueError(f"{where}.kind must be 'wasm'.")
    abi = entry.get("abi")
    if type(abi) is not int or abi != 1:
        raise ValueError(f"{where}.abi must be 1.")
    module = entry.get("module")
    if not _flat_name(module) or not module.endswith(".wasm"):
        raise ValueError(f"{where}.module must be a flat .wasm filename.")
    if attachment == "virtio-serial":
        ports = entry.get("ports")
        if (not isinstance(ports, list) or not 1 <= len(ports) <= 2
            or any(not isinstance(port, str) or not _PORT_RE.fullmatch(port) for port in ports)
            or len(set(ports)) != len(ports)):
            raise ValueError(f"{where}.ports must contain one or two distinct valid serial port names.")

    root, parts = directory
    try:
        data = _managed_path(root, (*parts, module), wifi_wasm.MAX_MODULE_BYTES)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"{where}.module is missing, invalid or oversized.") from exc
    try:
        wifi_wasm.validate_module(data)
    except ValueError as exc:
        raise ValueError(f"{where}.module: {exc}.") from exc
    return {**entry, "sha256": hashlib.sha256(data).hexdigest()}, data


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


def _collect_seed_inputs(text: str, inputs: list[str], found: set[str], where: str) -> None:
    cursor = 0
    for match in SEED_INPUT_RE.finditer(text):
        if match[1] not in inputs or text.find("${", cursor, match.start()) != -1:
            raise ValueError(f"{where} resource has invalid or undeclared substitutions.")
        found.add(match[1])
        cursor = match.end()
    if "\0" in text or text.find("${", cursor) != -1:
        raise ValueError(f"{where} resource has invalid content or substitutions.")


def _collect_json_seed_inputs(
    item: Any, inputs: list[str], found: set[str], where: str, depth: int = 0,
) -> None:
    if depth > _MAX_SEED_JSON_DEPTH:
        raise ValueError(f"{where} JSON resource exceeds its nesting limit.")
    if isinstance(item, str):
        _collect_seed_inputs(item, inputs, found, where)
    elif isinstance(item, list):
        for value in item:
            _collect_json_seed_inputs(value, inputs, found, where, depth + 1)
    elif isinstance(item, dict):
        for key, value in item.items():
            if "${" in key:
                raise ValueError(f"{where} JSON resource cannot substitute object keys.")
            _collect_json_seed_inputs(value, inputs, found, where, depth + 1)


def _seed(
    raw: Any,
    inputs: list[str],
    role: str,
    directory: ProfileDirectory,
    reference: str,
    resource_names: set[str] | None,
) -> dict[str, Any]:
    where = f"Wireless profile {reference!r} role {role!r}.seed"
    seed = _object(raw, {"renderer", "trigger", "files"}, where)
    renderer = seed.get("renderer")
    if renderer == "none":
        _object(seed, {"renderer"}, where)
        if inputs:
            raise ValueError(f"{where}.renderer 'none' cannot declare seed inputs.")
        return seed
    if renderer != "files":
        raise ValueError(f"{where}.renderer is unsupported.")
    trigger = seed.get("trigger")
    if trigger != "ssid" or "ssid" not in inputs:
        raise ValueError(f"{where}.trigger must be a declared ssid input.")
    resources = seed.get("files")
    if not isinstance(resources, dict) or not 1 <= len(resources) <= _MAX_SEED_FILES:
        raise ValueError(f"{where}.files must contain 1–{_MAX_SEED_FILES} resources.")
    files = {}
    names = set()
    required: set[str] = set()
    raw_inputs: set[str] = set()
    for filename, resource in resources.items():
        if not _flat_name(filename) or filename.lower() in names:
            raise ValueError(f"{where} has an invalid or duplicated output filename.")
        names.add(filename.lower())
        if not _flat_name(resource):
            raise ValueError(f"{where} has an invalid resource filename.")
        suffix = Path(filename).suffix.lower()
        if suffix != ".json" and suffix not in SEED_RAW_SUFFIXES:
            raise ValueError(f"{where} requires a JSON, CFG, CONF or TXT data output filename.")
        text = _read(directory, resource, reference, kind="seed resource")
        if suffix == ".json":
            try:
                data = json.loads(
                    text, object_pairs_hook=_unique_object, parse_constant=_finite_float, parse_float=_finite_float,
                )
            except (ValueError, RecursionError) as exc:
                raise ValueError(f"{where} resource must be valid JSON with unique keys and finite numbers.") from exc
            _collect_json_seed_inputs(data, inputs, required, where)
        else:
            for line in text.split("\n"):
                line = line.removesuffix("\r")
                if line and not _SEED_RAW_LINE_RE.fullmatch(line):
                    raise ValueError(f"{where} raw resource must contain only inert key=value lines.")
                _collect_seed_inputs(line, inputs, raw_inputs, where)
        files[filename] = text
        if resource_names is not None:
            resource_names.add(resource)
    required.update(raw_inputs)
    return {
        "renderer": renderer, "trigger": trigger, "files": files,
        "required_inputs": [field for field in inputs if field in required],
        "raw_inputs": [field for field in inputs if field in raw_inputs],
    }


def resolve(
    reference: str,
    role: str,
    directory: ProfileDirectory | None = None,
    *,
    resources: set[str] | None = None,
) -> dict[str, Any]:
    match = PROFILE_RE.fullmatch(reference)
    if match is None:
        raise ValueError("Wireless endpoint profile must use builtin:, template: or image: and version @1.")
    scope, name = match.groups()
    if scope == "builtin":
        if name != "vwifi-ath9k":
            raise ValueError(f"Wireless profile {reference!r} is not a supported builtin profile.")
        directory = BUILTIN_DIR.parent, (BUILTIN_DIR.name,)
    if directory is None:
        raise ValueError(f"Wireless profile {reference!r} has no managed source.")
    declaration = f"{name}@1.json"
    text = _read(directory, declaration, reference, kind="declaration")
    where = f"Wireless profile {reference!r}"
    try:
        raw = json.loads(text, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{where} must contain valid JSON without duplicate fields.") from exc
    entry = _object(raw, {"attachment", "transport", "receive", "codec", "roles", "default_frequency"}, where)
    attachment, transport, receive = entry.get("attachment"), entry.get("transport"), entry.get("receive")
    if not isinstance(attachment, str) or attachment not in _ATTACHMENTS:
        raise ValueError(f"{where}.attachment is unsupported.")
    if transport == "wasm":
        valid_transport = attachment in ("ethernet", "virtio-serial")
    else:
        valid_transport = attachment != "virtio-serial" and transport == attachment
    if not valid_transport:
        raise ValueError(f"{where}.transport is incompatible with the attachment.")
    if receive not in ("fixed", "guest") or (attachment == "vwifi-ath9k" and receive != "guest"):
        raise ValueError(f"{where}.receive is incompatible with the attachment.")
    frequency = entry.get("default_frequency")
    if "default_frequency" in entry and not valid_frequency(frequency):
        raise ValueError(f"{where}.default_frequency must be a supported frequency in MHz.")
    roles = _object(entry.get("roles"), set(ROLES), f"{where}.roles")
    if role not in roles:
        raise ValueError(f"{where} does not support role {role!r}.")
    names = {declaration} if resources is not None else None
    normalized_roles = {}
    for key, raw_role in roles.items():
        role_entry = _object(raw_role, {"inputs", "seed"}, f"{where} role {key!r}")
        fields = role_entry.get("inputs")
        if (not isinstance(fields, list) or len(fields) > len(_RADIO_INPUTS)
            or any(field not in _RADIO_INPUTS for field in fields) or len(set(fields)) != len(fields)
            or ("psk" in fields and "security" not in fields)):
            raise ValueError(f"{where} role {key!r} has invalid inputs.")
        inputs = [item for item in _RADIO_INPUTS if item in fields]
        normalized_roles[key] = {
            "inputs": inputs,
            "seed": _seed(role_entry.get("seed"), inputs, key, directory, reference, names),
        }

    wasm = None
    if transport == "wasm":
        codec, wasm = _wasm_codec(entry.get("codec"), attachment, f"{where}.codec", directory)
        if names is not None:
            names.add(codec["module"])
    else:
        codec = _codec(entry.get("codec"), attachment, f"{where}.codec")

    canonical = {"attachment": attachment, "transport": transport, "receive": receive, "codec": codec,
                 "roles": normalized_roles, "default_frequency": frequency}
    digest = hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()
    normalized = {"profile": reference, "profile_digest": digest, "attachment": attachment, "transport": transport,
                  "receive": receive, "codec": codec, "role": role, **normalized_roles[role]}
    if frequency is not None:
        normalized["frequency"] = frequency
    if wasm is not None:
        normalized["_wasm"] = wasm
    if resources is not None and names is not None:
        resources.update(names)
    return normalized
