from io import BytesIO
from stat import S_IFIFO, S_IFLNK
from struct import pack_into
from warnings import catch_warnings, simplefilter
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

import pytest

from app.services.wireless_bundle import read_bundle


def _archive(members, *, compression=ZIP_STORED):
    stream = BytesIO()
    with ZipFile(stream, "w", compression=compression) as bundle:
        with catch_warnings():
            simplefilter("ignore", UserWarning)
            for name, data in members:
                bundle.writestr(name, data)
    return stream.getvalue()


def _special_entry(mode):
    entry = ZipInfo("wireless_profiles/sample.cfg")
    entry.create_system = 3
    entry.external_attr = mode << 16
    return entry


def test_bundle_reads_root_yaml_and_flat_assets_with_optional_directory_entry():
    key, yaml, assets = read_bundle(_archive([
        ("wireless_profiles/", b""),
        ("wireless_profiles/demo@1.json", b"{}"),
        ("demo.yaml", b"type: qemu\n"),
        ("wireless_profiles/source.in", b"var=1\n"),
    ]))
    assert key == "demo"
    assert yaml == b"type: qemu\n"
    assert assets == {"demo@1.json": b"{}", "source.in": b"var=1\n"}


@pytest.mark.parametrize(("extra", "error"), [
    ("extra.yml", "one root"),
    ("demo.yml", "duplicate"),
    ("/demo.yaml", "path"),
    ("wireless_profiles/../other.cfg", "path"),
    ("wireless_profiles\\other.cfg", "path"),
    ("wireless_profiles/nested/other.cfg", "path"),
    ("wireless_profiles/CON.txt", "path"),
    ("wireless_profiles/other.py", "type"),
    ("wireless_profiles/SAMPLE.cfg", "duplicate"),
    (_special_entry(S_IFLNK), "regular file"),
    (_special_entry(S_IFIFO), "regular file"),
])
def test_bundle_rejects_ambiguous_paths_and_non_data_members(extra, error):
    content = _archive([
        ("demo.yml", b"type: qemu\n"),
        (extra, b"invalid"),
        ("wireless_profiles/sample.cfg", b"var=1\n"),
    ])
    with pytest.raises(ValueError, match=error):
        read_bundle(content)


def test_bundle_requires_root_yaml():
    with pytest.raises(ValueError, match="exactly one root YAML"):
        read_bundle(_archive([("wireless_profiles/sample.cfg", b"var=1\n")]))


@pytest.mark.parametrize("fault", ["encrypted", "bad_crc", "truncated", "nul_name", "prefixed"])
def test_bundle_rejects_unreadable_or_malformed_zip(fault):
    content = bytearray(_archive([("demo.yml", b"type: qemu\n")]))
    if fault == "encrypted":
        central = content.index(b"PK\x01\x02")
        pack_into("<H", content, 6, 1)
        pack_into("<H", content, central + 8, 1)
    elif fault == "bad_crc":
        content[content.index(b"type: qemu")] = ord("m")
    elif fault == "truncated":
        del content[-10:]
    elif fault == "nul_name":
        name = b"demo.yml"
        first = content.index(name)
        second = content.index(name, first + len(name))
        content[first + 4] = content[second + 4] = 0
    else:
        content[:0] = b"archive wrapper\n"
    with pytest.raises(ValueError, match={
        "encrypted": "encrypted", "bad_crc": "Invalid template ZIP archive", "nul_name": "path",
        "truncated": "Invalid template ZIP archive", "prefixed": "Invalid template ZIP archive",
    }[fault]):
        read_bundle(bytes(content))


def test_bundle_limits_archive_size_before_reading_members():
    content = _archive([("demo.yml", b"type: qemu\n"), ("wireless_profiles/large.cfg", b"x" * (4 * 1024 * 1024))])
    with pytest.raises(ValueError, match="4 MiB"):
        read_bundle(content)


def test_bundle_limits_expanded_size_across_members():
    content = _archive([
        ("demo.yml", b"type: qemu\n"),
        *((f"wireless_profiles/file-{i}.cfg", b"x" * (512 * 1024)) for i in range(8)),
    ], compression=ZIP_DEFLATED)
    with pytest.raises(ValueError, match="4 MiB"):
        read_bundle(content)


def test_bundle_limits_yaml_independent_of_total_size():
    content = _archive([("demo.yml", b"#" * (256 * 1024 + 1))], compression=ZIP_DEFLATED)
    with pytest.raises(ValueError, match="256 KiB"):
        read_bundle(content)


def test_bundle_accepts_64_files_but_rejects_65():
    members = [("demo.yml", b"type: qemu\n")] + [
        (f"wireless_profiles/radio-{i}.txt", f"value={i}\n") for i in range(64)
    ]
    _, _, assets = read_bundle(_archive(members[:-1]))
    assert assets["radio-62.txt"] == b"value=62\n"
    with pytest.raises(ValueError, match="64 files"):
        read_bundle(_archive(members))
