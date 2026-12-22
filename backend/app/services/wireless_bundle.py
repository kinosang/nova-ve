from __future__ import annotations

import errno
import re
import stat
import zlib
from contextlib import ExitStack, contextmanager
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import TYPE_CHECKING, Iterator
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from app.services import wireless_profiles
from app.services.wireless import _check_endpoint_attachment

if TYPE_CHECKING:
    from app.services.template_service import TemplateDefinition

MAX_BUNDLE_BYTES = 4 * 1024 * 1024
MAX_TEMPLATE_YAML_BYTES = 256 * 1024
_MAX_FILES = 64
_PROFILE_DIR = wireless_profiles.PROFILE_DIRNAME
_MANIFEST = ".bundle-assets"
_ROOT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,124}")
_RESOURCE_SUFFIXES = wireless_profiles.SEED_RAW_SUFFIXES | {".in", ".json", ".wasm"}


def _resource_name(name: str) -> bool:
    return wireless_profiles._flat_name(name) or (
        name.endswith(".json") and wireless_profiles.PROFILE_RE.fullmatch(f"template:{name[:-5]}") is not None
    )


def _read_entry(bundle: ZipFile, entry: ZipInfo) -> bytes:
    with bundle.open(entry) as stream:
        data = stream.read(entry.file_size + 1)
    if len(data) != entry.file_size:
        raise ValueError("Invalid template ZIP entry size.")
    return data


def read_bundle(content: bytes) -> tuple[str, bytes, dict[str, bytes]]:
    if len(content) > MAX_BUNDLE_BYTES:
        raise ValueError("Template ZIP files must be 4 MiB or smaller.")
    if not content.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        raise ValueError("Invalid template ZIP archive.")
    try:
        with ZipFile(BytesIO(content)) as bundle:
            members = bundle.infolist()
            dirs = [entry for entry in members if entry.is_dir()]
            if len(members) - len(dirs) > _MAX_FILES:
                raise ValueError("A template ZIP may contain at most 64 files.")
            if sum(entry.file_size for entry in members) > MAX_BUNDLE_BYTES:
                raise ValueError("Expanded template ZIP files must be 4 MiB or smaller in total.")
            if any(entry.flag_bits & 1 for entry in members):
                raise ValueError("Template ZIP files must not contain encrypted entries.")
            if any(entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED) for entry in members):
                raise ValueError("Template ZIP files must use stored or deflated entries.")
            if len(dirs) > 1 or any(
                entry.orig_filename != f"{_PROFILE_DIR}/" or entry.file_size
                or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFDIR)
                for entry in dirs
            ):
                raise ValueError("Template ZIP contains an invalid directory path.")
            for entry in dirs:
                _read_entry(bundle, entry)

            seen: set[str] = set()
            key = ""
            assets: dict[str, ZipInfo] = {}
            template: ZipInfo | None = None
            for entry in members:
                if entry.is_dir():
                    continue
                path = entry.orig_filename
                if (folded := path.casefold()) in seen:
                    raise ValueError("Template ZIP contains a duplicate path.")
                seen.add(folded)
                if stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG) or entry.external_attr & 0x18:
                    raise ValueError("Each template ZIP file entry must be a regular file.")

                if path.startswith(f"{_PROFILE_DIR}/"):
                    name = path.removeprefix(f"{_PROFILE_DIR}/")
                    if not _resource_name(name):
                        raise ValueError("Template ZIP contains an invalid wireless resource path.")
                    if Path(name).suffix.lower() not in _RESOURCE_SUFFIXES:
                        raise ValueError("Template ZIP contains an unsupported wireless resource file type.")
                    assets[name] = entry
                else:
                    if not _ROOT_NAME_RE.fullmatch(path):
                        raise ValueError("Template ZIP contains an invalid root file path.")
                    root = Path(path)
                    if template is not None or root.suffix.lower() not in {".yml", ".yaml"}:
                        raise ValueError("Template ZIP must contain exactly one root YAML file.")
                    if not wireless_profiles.valid_image_name(root.stem):
                        raise ValueError("Template ZIP contains an invalid root template name.")
                    if entry.file_size > MAX_TEMPLATE_YAML_BYTES:
                        raise ValueError("Template YAML files must be 256 KiB or smaller.")
                    key, template = root.stem, entry
            if template is None:
                raise ValueError("Template ZIP must contain exactly one root YAML file.")
            return key, _read_entry(bundle, template), {name: _read_entry(bundle, entry) for name, entry in assets.items()}
    except (BadZipFile, EOFError, NotImplementedError, RuntimeError, UnicodeError, zlib.error) as exc:
        raise ValueError("Invalid template ZIP archive.") from exc


def _validate_assets(template: TemplateDefinition, directory: Path, assets: dict[str, bytes]) -> None:
    groups = [template.extras.get("wireless_endpoints") or []]
    groups.extend(version["wireless_endpoints"] for version in template.wireless_endpoint_versions)
    resources: set[str] = set()
    for group in groups:
        serial_ports: set[str] = set()
        for endpoint in group:
            reference = endpoint["profile"]
            if not reference.startswith("template:"):
                continue
            rule = wireless_profiles.resolve(reference, endpoint["role"], (directory, (_PROFILE_DIR,)), resources=resources)
            _check_endpoint_attachment(
                endpoint, rule, f"Wireless endpoint {endpoint['id']!r}", seen_serial_ports=serial_ports,
            )
    if unused := assets.keys() - resources:
        raise ValueError(f"Template ZIP contains unreferenced wireless resources: {', '.join(sorted(unused))}.")


def _remove_empty(path: Path) -> None:
    try:
        path.rmdir()
    except OSError as exc:
        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
            raise


@contextmanager
def publish_assets(target: Path, template: TemplateDefinition, assets: dict[str, bytes]) -> Iterator[None]:
    if target.parent.is_symlink():
        raise ValueError("Template ZIP requires a real QEMU templates directory.")
    target.parent.mkdir(parents=True, exist_ok=True)
    owner = target.with_suffix("")
    profiles = owner / _PROFILE_DIR
    with ExitStack() as rollback:
        with TemporaryDirectory(prefix=".bundle-", dir=target.parent) as temporary:
            root = Path(temporary)
            staged = root / _PROFILE_DIR
            staged.mkdir()
            for name, data in assets.items():
                (staged / name).write_bytes(data)
            _validate_assets(template, root, assets)
            (staged / _MANIFEST).write_text("\n".join(sorted(assets)), encoding="ascii")
            owner.mkdir()
            rollback.callback(_remove_empty, owner)
            staged.rename(profiles)
            rollback.callback(_remove_empty, profiles)
            for name in (*assets, _MANIFEST):
                rollback.callback((profiles / name).unlink, missing_ok=True)
        yield  # The caller publishes the YAML after the resources are in place.
        rollback.pop_all()


def delete_template(target: Path) -> None:
    owner = target.with_suffix("")
    profiles = owner / _PROFILE_DIR
    if (
        target.suffix != ".yml" or owner.is_symlink() or profiles.is_symlink()
        or not (profiles / _MANIFEST).exists()
    ):
        target.unlink()
        return
    try:
        manifest = wireless_profiles._managed_path(target.parent, (owner.name, _PROFILE_DIR, _MANIFEST), 8192)
    except (FileNotFoundError, NotADirectoryError):
        target.unlink()
        return
    names = manifest.decode("ascii").splitlines()
    if len(names) >= _MAX_FILES or len(set(names)) != len(names) or any(not _resource_name(name) for name in names):
        raise ValueError("Invalid wireless bundle asset manifest.")

    # Keep the private recovery directory if the filesystem also prevents rollback.
    recovery = Path(mkdtemp(prefix=f".bundle-delete-{owner.name}-", dir=target.parent))
    recovery_profiles = recovery / _PROFILE_DIR
    moved: list[tuple[Path, Path]] = []
    try:
        recovery_profiles.mkdir()
        staged_yaml = recovery / ".template"
        target.rename(staged_yaml)
        moved.append((target, staged_yaml))
        for name in (*names, _MANIFEST):
            path = profiles / name
            if path.is_dir() and not path.is_symlink():
                continue
            staged = recovery_profiles / name
            try:
                path.rename(staged)
            except FileNotFoundError:
                continue
            moved.append((path, staged))
    except OSError:
        for path, staged in reversed(moved):
            staged.rename(path)
        _remove_empty(recovery_profiles)
        recovery.rmdir()
        raise
    for _, staged in moved:
        staged.unlink()
    recovery_profiles.rmdir()
    recovery.rmdir()
    _remove_empty(profiles)
    _remove_empty(owner)
