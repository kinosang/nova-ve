# SPDX-License-Identifier: Apache-2.0
"""Tests for wireless seed media, Ethernet attachment arguments, and MAC reservation."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest
import yaml

from app.services import secret_vault, wireless
from app.services.runtime import wifi_seed
from app.services.template_service import invalidate_template_cache

@pytest.fixture()
def seed_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    templates_dir = tmp_path / "templates"
    qemu_dir = templates_dir / "qemu"
    qemu_dir.mkdir(parents=True)
    for role in ("ap", "sta"):
        (qemu_dir / f"native-{role}.yml").write_text(yaml.safe_dump({
            "type": "qemu", "name": f"Native {role}", "ethernet": 1,
            "extras": {"wireless_endpoints": [
                {"id": "radio0", "profile": "builtin:vwifi-ath9k@1", "role": role},
            ]},
        }), encoding="utf-8")
    images_dir = tmp_path / "images"
    data_dir = tmp_path / "data"
    images_dir.mkdir(parents=True)
    data_dir.mkdir(parents=True)
    settings = SimpleNamespace(
        TEMPLATES_DIR=templates_dir,
        USER_TEMPLATES_DIR=None,
        IMAGES_DIR=images_dir,
        BASE_DATA_DIR=data_dir,
        TMP_DIR=tmp_path / "tmp",
        LABS_DIR=tmp_path / "labs",
    )
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.wireless.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.runtime.wifi_seed.get_settings", lambda: settings)
    invalidate_template_cache()
    return settings


def _wireless_lab(
    *,
    lab_id: str = "lab-wifi-1",
    nodes: dict | None = None,
    members: list | None = None,
) -> dict:
    return {
        "schema": 2,
        "id": lab_id,
        "meta": {"name": "wireless-test", "revision": 1},
        "nodes": nodes or {},
        "networks": {},
        "links": [],
        "wireless_domains": (
            [
                {
                    "id": "dom-1",
                    "name": "Lab WLAN",
                    "mode": "fixed",
                    "meters_per_unit": 0.1,
                    "members": members or [],
                }
            ]
            if members is not None
            else []
        ),
    }


def _qemu_node(node_id: int, template: str) -> dict:
    return {
        "id": node_id,
        "name": f"node-{node_id}",
        "type": "qemu",
        "template": template,
        "image": "sample-image",
        "ethernet": 1,
        "interfaces": [{"index": 0, "name": "wired0"}],
        "extras": {},
    }


def _native_node(node_id: int = 1, role: str = "ap") -> dict:
    return _qemu_node(node_id, f"native-{role}")


def _custom_seed_node(seed_env, tmp_path: Path, declarations: dict, *, role: str = "ap") -> dict:
    template_root = tmp_path / "user-templates"
    qemu_dir = template_root / "qemu"
    profiles_dir = qemu_dir / "sample-radio" / "wireless_profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    endpoints = []
    for index, (name, (inputs, filename, content)) in enumerate(declarations.items()):
        source = f"{name}.in"
        (profiles_dir / source).write_text(content, encoding="utf-8")
        (profiles_dir / f"{name}@1.json").write_text(
            json.dumps({
                "attachment": "ethernet",
                "transport": "ethernet",
                "receive": "fixed",
                "default_frequency": 2412,
                "codec": {
                    "kind": "ethernet",
                    "format": "sample",
                    "ethertype": 0x88B5,
                    "header_length": 14,
                    "frequency": {"source": "endpoint"},
                    "check_beacon": False,
                },
                "roles": {
                    role: {
                        "inputs": inputs,
                        "seed": {"renderer": "files", "trigger": "ssid", "files": {filename: source}},
                    },
                },
            }),
            encoding="utf-8",
        )
        endpoints.append({
            "id": name,
            "profile": f"template:{name}@1",
            "role": role,
            "interface_index": index,
        })
    (qemu_dir / "sample-radio.yml").write_text(
        yaml.safe_dump({
            "type": "qemu",
            "name": "Sample Radio",
            "ethernet": len(endpoints),
            "extras": {"wireless_endpoints": endpoints},
        }),
        encoding="utf-8",
    )
    seed_env.USER_TEMPLATES_DIR = template_root
    invalidate_template_cache()
    return {
        **_qemu_node(1, "sample-radio"),
        "ethernet": len(endpoints),
        "interfaces": [{"index": idx, "name": f"eth{idx}"} for idx in range(len(endpoints))],
        "extras": {"firstmac": "50:00:00:00:01:00"},
    }


def _sample_seed_node(seed_env, tmp_path: Path, *, role: str = "ap", wpa2: bool = False) -> dict:
    if wpa2:
        inputs = ["ssid", "security", "psk"]
        content = '{"ssid":"${ssid}","security":"${security}","psk":"${psk}"}'
        filename = "radio.json"
    else:
        inputs = ["ssid", "channel", "security"] if role == "ap" else ["ssid", "security"]
        content = "ssid=${ssid}\n" + ("channel=${channel}\n" if role == "ap" else "") + "security=${security}\n"
        filename = "radio.cfg"
    node = _custom_seed_node(seed_env, tmp_path, {"radio0": (inputs, filename, content)}, role=role)
    if role == "sta":
        node["id"] = 2
    return node


def _capture_genisoimage(monkeypatch: pytest.MonkeyPatch, captured: list[dict[str, str]]) -> None:
    orig_which = shutil.which
    orig_run = subprocess.run

    def scoped_which(name, *args, **kwargs):
        if name == "genisoimage":
            return "/usr/bin/genisoimage"
        return orig_which(name, *args, **kwargs)

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "/usr/bin/genisoimage":
            iso_out = Path(cmd[cmd.index("-o") + 1])
            content_dir = Path(cmd[-1])
            files = {
                entry.name: entry.read_text(encoding="utf-8")
                for entry in sorted(content_dir.iterdir())
                if entry.is_file()
            }
            captured.append(files)
            iso_out.write_bytes(b"ISO-FAKE-" + str(len(captured)).encode("ascii"))
            return SimpleNamespace(returncode=0, stderr="")
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr("app.services.runtime.wifi_seed.shutil.which", scoped_which)
    monkeypatch.setattr("app.services.runtime.wifi_seed.subprocess.run", fake_run)


# ---- Ethernet QEMU arguments -----------------------------------------------


def test_ethernet_backend_emits_unix_stream_server(tmp_path: Path):
    """Unit: ethernet_backend produces QEMU stream UNIX server netdev args."""
    args = wifi_seed.ethernet_backend(
        tmp_path, {"attachment": "ethernet", "transport": "ethernet", "endpoint": "radio0"}, "net2"
    )
    assert args == [
        "-netdev",
        f"stream,id=net2,server=on,addr.type=unix,addr.path={tmp_path / 'radio0.sock'}",
    ]


def test_ethernet_backend_rejects_invalid_identifiers(tmp_path: Path):
    """Unit: invalid endpoint or netdev ids are refused before reaching QEMU argv."""
    with pytest.raises(ValueError, match="wireless endpoint"):
        wifi_seed.ethernet_backend(tmp_path, {"attachment": "ethernet", "endpoint": "../bad"}, "net0")
    with pytest.raises(ValueError, match="netdev id"):
        wifi_seed.ethernet_backend(tmp_path, {"attachment": "ethernet", "endpoint": "radio0"}, "net0,server=off")


def test_ethernet_backend_rejects_pci_wireless_even_with_an_endpoint_id(tmp_path: Path):
    with pytest.raises(ValueError, match="Ethernet"):
        wifi_seed.ethernet_backend(tmp_path, {"attachment": "vwifi-ath9k", "endpoint": "radio0"}, "net0")


def test_serial_args_keep_guest_names_separate_from_socket_ordinals(tmp_path: Path):
    args = wifi_seed.virtio_serial_args(tmp_path, [
        {"attachment": "virtio-serial", "endpoint": "radio.a", "codec": {"ports": ["frames", "control"]}},
        {"attachment": "virtio-serial", "endpoint": "radio.b", "codec": {"ports": ["status"]}},
    ])
    assert args == [
        "-device", "virtio-serial-pci,id=nv-wlan-serial,max_ports=4",
        "-chardev", f"socket,id=nv-wlan-serial-1,path={tmp_path / 'radio.a.sock'},server=on,wait=off",
        "-device", "virtserialport,id=nv-wlan-serial-1,bus=nv-wlan-serial.0,chardev=nv-wlan-serial-1,name=frames",
        "-chardev", f"socket,id=nv-wlan-serial-2,path={tmp_path / 'radio.a.sock.1'},server=on,wait=off",
        "-device", "virtserialport,id=nv-wlan-serial-2,bus=nv-wlan-serial.0,chardev=nv-wlan-serial-2,name=control",
        "-chardev", f"socket,id=nv-wlan-serial-3,path={tmp_path / 'radio.b.sock'},server=on,wait=off",
        "-device", "virtserialport,id=nv-wlan-serial-3,bus=nv-wlan-serial.0,chardev=nv-wlan-serial-3,name=status",
    ]


def test_serial_args_reject_endpoint_path_components(tmp_path: Path):
    with pytest.raises(ValueError, match="wireless endpoint"):
        wifi_seed.virtio_serial_args(tmp_path, [
            {"attachment": "virtio-serial", "endpoint": "../radio", "codec": {"ports": ["status"]}},
        ])


# ---- seed_for_node ---------------------------------------------------------


def test_seed_for_node_returns_none_without_wireless_domain_or_without_ssid(seed_env, tmp_path: Path):
    """Integration: nodes outside wireless domains or AP/STA without SSID emit no seed and preserve user ISOs."""
    img_dir = seed_env.IMAGES_DIR / "qemu" / "sample-image"
    img_dir.mkdir(parents=True)
    user_iso = img_dir / "cdrom.iso"
    user_iso.write_bytes(b"USER-ISO")

    node = _sample_seed_node(seed_env, tmp_path)
    work_dir = tmp_path / "work" / "1"
    lab_no_domain = _wireless_lab(nodes={"1": node})
    assert wifi_seed.seed_for_node(lab_no_domain, 1, work_dir) is None

    lab_no_ssid = _wireless_lab(nodes={"1": node}, members=[{"node_id": 1, "endpoint": "radio0"}])
    assert wifi_seed.seed_for_node(lab_no_ssid, 1, work_dir) is None
    assert not work_dir.exists()
    assert user_iso.read_bytes() == b"USER-ISO"


def test_radio_only_profile_preserves_user_optical_media(seed_env, tmp_path: Path):
    node = _native_node()
    image_dir = seed_env.IMAGES_DIR / "qemu" / node["image"]
    image_dir.mkdir(parents=True)
    iso = image_dir / "cdrom.iso"
    iso.write_bytes(b"USER-ISO")
    lab = _wireless_lab(nodes={"1": node}, members=[{"node_id": 1, "endpoint": "radio0"}])
    work_dir = tmp_path / "work"
    for preview in (True, False):
        assert wifi_seed.seed_for_node(lab, 1, work_dir, preview=preview) is None
    assert not work_dir.exists()
    assert iso.read_bytes() == b"USER-ISO"


def test_seed_for_node_rejects_incomplete_ap_or_sta_seed_and_invalid_lengths(
    seed_env, tmp_path: Path
):
    """Integration: AP requires channel and security when SSID is set, STA requires security, and limits are enforced."""
    ap_no_channel = _wireless_lab(
        nodes={"1": _sample_seed_node(seed_env, tmp_path)},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": "LabNet", "security": "open"}],
    )
    with pytest.raises(ValueError, match="channel"):
        wifi_seed.seed_for_node(ap_no_channel, 1, tmp_path / "ap1")

    ap_no_security = _wireless_lab(
        nodes={"1": _sample_seed_node(seed_env, tmp_path)},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": "LabNet", "channel": 6}],
    )
    with pytest.raises(ValueError, match="security"):
        wifi_seed.seed_for_node(ap_no_security, 1, tmp_path / "ap2")

    sta_no_security = _wireless_lab(
        nodes={"2": _sample_seed_node(seed_env, tmp_path, role="sta")},
        members=[{"node_id": 2, "endpoint": "radio0", "ssid": "LabNet"}],
    )
    with pytest.raises(ValueError, match="security"):
        wifi_seed.seed_for_node(sta_no_security, 2, tmp_path / "sta1")

    # 11 3-byte UTF-8 characters = 33 bytes (> 32-byte 802.11 SSID limit).
    utf8_ssid = "\u4e2d" * 11
    ap_long_utf8 = _wireless_lab(
        nodes={"1": _sample_seed_node(seed_env, tmp_path)},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": utf8_ssid, "channel": 6, "security": "open"}],
    )
    with pytest.raises(ValueError, match="32 UTF-8 bytes"):
        wifi_seed.seed_for_node(ap_long_utf8, 1, tmp_path / "ap-utf8")

    # WPA2 passphrases outside 8-63 printable ASCII bytes fail before generating config.
    ap_wpa2 = _wireless_lab(
        nodes={"1": _sample_seed_node(seed_env, tmp_path, wpa2=True)},
        members=[
            {"node_id": 1, "endpoint": "radio0", "ssid": "LabNet", "security": "wpa2", "psk_saved": True}
        ],
    )
    for bad_psk in ("short7", "x" * 64):
        with pytest.raises(ValueError, match="8-63 printable ASCII"):
            wifi_seed.seed_for_node(ap_wpa2, 1, tmp_path / "ap-psk", secrets={"radio0": bad_psk})


def test_custom_ethernet_seeds_select_inputs_per_endpoint_and_merge_active_files(seed_env, tmp_path, monkeypatch):
    captured: list[dict[str, str]] = []
    _capture_genisoimage(monkeypatch, captured)
    node = _custom_seed_node(seed_env, tmp_path, {
        "network": (["ssid", "security", "psk"], "radio.cfg", "network=${ssid}\nkey=${psk}\n"),
        "secondary": (["ssid", "channel"], "secondary.cfg", "ssid=${ssid}\nchannel=${channel}\n"),
    })
    lab = _wireless_lab(
        nodes={"1": node},
        members=[
            {"node_id": 1, "endpoint": "network", "ssid": "Lab-Net", "security": "wpa2"},
            {"node_id": 1, "endpoint": "secondary"},
        ],
    )
    work_dir = tmp_path / "work"
    iso_path = work_dir / "seed.iso"

    assert wifi_seed.seed_for_node(lab, 1, work_dir, preview=True) == iso_path
    assert not work_dir.exists()

    secret = "private-key-123"
    wireless.set_psk(lab["id"], 1, "network", secret)
    wireless.set_psk(lab["id"], 1, "secondary", "unrelated-key")
    scoped = wifi_seed.node_wireless_secrets(lab, 1)
    assert scoped == {wireless.secret_name(lab["id"], 1, "network"): secret}
    secret_vault.delete_secret(wireless.secret_name(lab["id"], 1, "network"), seed_env.BASE_DATA_DIR)

    assert wifi_seed.seed_for_node(lab, 1, work_dir, secrets=scoped) == iso_path
    assert captured == [{"radio.cfg": "network=Lab-Net\nkey=private-key-123\n"}]
    assert secret not in (work_dir / ".wifi-seed.json").read_text(encoding="utf-8")
    assert wifi_seed.seed_for_node(lab, 1, work_dir, secrets=scoped) == iso_path
    assert len(captured) == 1

    lab["wireless_domains"][0]["members"][1].update(ssid="Aux-Net", channel=11)
    wifi_seed.seed_for_node(lab, 1, work_dir, secrets=scoped)
    assert captured[1] == {
        "radio.cfg": "network=Lab-Net\nkey=private-key-123\n",
        "secondary.cfg": "ssid=Aux-Net\nchannel=11\n",
    }
    assert wifi_seed.endpoint_mac(lab, 1, "secondary") == "50:00:00:00:01:01"


def test_json_seed_substitutes_only_values_and_preserves_wifi_punctuation(seed_env, tmp_path, monkeypatch):
    captured: list[dict[str, str]] = []
    _capture_genisoimage(monkeypatch, captured)
    node = _custom_seed_node(seed_env, tmp_path, {
        "radio0": (
            ["ssid", "security", "psk"], "radio.json",
            r'{"network":"${ssid}","details":["wifi:${ssid}","\u0024{psk}"],"static":{"enabled":true}}',
        ),
    })
    ssid = 'LAB"${psk}\\;='
    psk = 'private"key\\;=123'
    lab = _wireless_lab(
        nodes={"1": node},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": ssid, "security": "wpa2"}],
    )
    work_dir = tmp_path / "work"
    assert wifi_seed.seed_for_node(lab, 1, work_dir, preview=True) == work_dir / "seed.iso"
    assert not work_dir.exists()
    wireless.set_psk(lab["id"], 1, "radio0", psk)
    scoped = wifi_seed.node_wireless_secrets(lab, 1)
    secret_vault.delete_secret(wireless.secret_name(lab["id"], 1, "radio0"), seed_env.BASE_DATA_DIR)
    wifi_seed.seed_for_node(lab, 1, work_dir, secrets=scoped)
    assert json.loads(captured[0]["radio.json"]) == {
        "network": ssid, "details": [f"wifi:{ssid}", psk], "static": {"enabled": True},
    }


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("radio.json", '{"${ssid}":"value"}'),
        ("radio.json", '{"network":${ssid}}'),
        ("radio.json", '{"network":"${ssid}","network":"fixed"}'),
        ("radio.json", '{"network":"${ssid}","scale":1e999}'),
        ("radio.cfg", 'network="${ssid}"\n'),
        ("radio.conf", '[section]\nnetwork=${ssid}\n'),
        ("radio.txt", '#!/bin/sh\nnetwork=${ssid}\n'),
        ("setup.sh", 'network=LabNet\n'),
    ],
)
def test_custom_seed_rejects_unsupported_file_syntax_in_preview_and_launch(seed_env, tmp_path, filename, content):
    node = _custom_seed_node(seed_env, tmp_path, {
        "radio0": (["ssid"], filename, content),
    })
    lab = _wireless_lab(
        nodes={"1": node},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": "LabNet"}],
    )
    work_dir = tmp_path / "work"
    for preview in (True, False):
        with pytest.raises(ValueError, match="seed"):
            wifi_seed.seed_for_node(lab, 1, work_dir, preview=preview)
    assert not work_dir.exists()


@pytest.mark.parametrize("ssid", ['Lab"Net', "Lab\\Net", "Lab;Net", "Lab=Net", "Lab Net"])
def test_flat_seed_rejects_delimiters_in_public_inputs_before_writing(seed_env, tmp_path, ssid):
    node = _custom_seed_node(seed_env, tmp_path, {
        "radio0": (["ssid"], "radio.cfg", "network=${ssid}\n"),
    })
    lab = _wireless_lab(
        nodes={"1": node},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": ssid}],
    )
    work_dir = tmp_path / "work"
    for preview in (True, False):
        with pytest.raises(ValueError, match="ssid") as error:
            wifi_seed.seed_for_node(lab, 1, work_dir, preview=preview)
        assert ssid not in str(error.value)
    assert not work_dir.exists()


def test_flat_seed_rejects_secret_delimiters_without_echoing_passphrase(seed_env, tmp_path):
    node = _custom_seed_node(seed_env, tmp_path, {
        "radio0": (["ssid", "security", "psk"], "radio.cfg", "key=${psk}\n"),
    })
    lab = _wireless_lab(
        nodes={"1": node},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": "LabNet", "security": "wpa2"}],
    )
    psk = 'private"key\\;=123'
    work_dir = tmp_path / "work"
    with pytest.raises(ValueError, match="psk") as error:
        wifi_seed.seed_for_node(lab, 1, work_dir, secrets={"radio0": psk})
    assert psk not in str(error.value)
    assert not work_dir.exists()


@pytest.mark.parametrize("security, reason", [(None, "explicit security"), ("open", "PSK requires WPA2")])
def test_custom_seed_does_not_substitute_psk_without_wpa2(seed_env, tmp_path, security, reason):
    node = _custom_seed_node(seed_env, tmp_path, {
        "radio0": (["ssid", "security", "psk"], "radio.cfg", "key=${psk}\n"),
    })
    lab = _wireless_lab(
        nodes={"1": node},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": "LabNet", "security": security}],
    )
    work_dir = tmp_path / "work"
    for preview in (True, False):
        with pytest.raises(ValueError, match=reason):
            wifi_seed.seed_for_node(lab, 1, work_dir, preview=preview, secrets={"radio0": "secret-key"})
    assert not work_dir.exists()


def test_custom_seed_requires_referenced_input_only_after_trigger(seed_env, tmp_path):
    node = _custom_seed_node(seed_env, tmp_path, {
        "radio0": (["ssid", "channel"], "radio.cfg", "channel=${channel}\n"),
    })
    lab = _wireless_lab(nodes={"1": node}, members=[{"node_id": 1, "endpoint": "radio0"}])
    work_dir = tmp_path / "work"
    assert wifi_seed.seed_for_node(lab, 1, work_dir) is None

    lab["wireless_domains"][0]["members"][0]["ssid"] = "LabNet"
    for preview in (True, False):
        with pytest.raises(ValueError, match="channel"):
            wifi_seed.seed_for_node(lab, 1, work_dir, preview=preview)
    assert not work_dir.exists()


def test_custom_seed_rejects_case_insensitive_filename_collision(seed_env, tmp_path):
    node = _custom_seed_node(seed_env, tmp_path, {
        "radio0": (["ssid"], "radio.cfg", "network=${ssid}\n"),
        "radio1": (["ssid"], "Radio.cfg", "other=${ssid}\n"),
    })
    lab = _wireless_lab(
        nodes={"1": node},
        members=[
            {"node_id": 1, "endpoint": "radio0", "ssid": "One"},
            {"node_id": 1, "endpoint": "radio1", "ssid": "Two"},
        ],
    )
    work_dir = tmp_path / "work"
    for preview in (True, False):
        with pytest.raises(wifi_seed.SeedConflictError, match="(?i)radio\\.cfg"):
            wifi_seed.seed_for_node(lab, 1, work_dir, preview=preview)
    assert not work_dir.exists()


def test_custom_seed_builder_failure_reports_status_without_printing_seed_contents(seed_env, tmp_path, monkeypatch):
    node = _custom_seed_node(seed_env, tmp_path, {
        "radio0": (["ssid", "security", "psk"], "radio.cfg", "key=${psk}\n"),
    })
    lab = _wireless_lab(
        nodes={"1": node},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": "LabNet", "security": "wpa2"}],
    )
    secret = "private-key-123"
    _capture_genisoimage(monkeypatch, [])
    monkeypatch.setattr(
        wifi_seed.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=17, stderr=secret)
    )
    work_dir = tmp_path / "work"
    with pytest.raises(RuntimeError, match=r"genisoimage failed \(rc=17\)") as error:
        wifi_seed.seed_for_node(lab, 1, work_dir, secrets={"radio0": secret})
    assert secret not in str(error.value)
    assert not (work_dir / "seed.iso").exists()
    assert not (work_dir / ".wifi-seed.json").exists()


def test_seed_for_node_reuses_iso_until_rendered_config_changes(
    seed_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Integration: unchanged restarts reuse the ISO; a changed configuration rebuilds it."""
    captured: list[dict[str, str]] = []
    _capture_genisoimage(monkeypatch, captured)

    lab = _wireless_lab(
        nodes={"1": _sample_seed_node(seed_env, tmp_path)},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": "NetA", "channel": 6, "security": "open"}],
    )
    ap_dir = tmp_path / "ap"
    assert wifi_seed.seed_for_node(lab, 1, ap_dir) == ap_dir / "seed.iso"
    wifi_seed.seed_for_node(lab, 1, ap_dir)
    assert len(captured) == 1

    lab["wireless_domains"][0]["members"][0]["ssid"] = "NetB"
    wifi_seed.seed_for_node(lab, 1, ap_dir)
    assert len(captured) == 2
    assert captured == [
        {"radio.cfg": "ssid=NetA\nchannel=6\nsecurity=open\n"},
        {"radio.cfg": "ssid=NetB\nchannel=6\nsecurity=open\n"},
    ]


def test_seed_uses_launch_member_snapshot_when_lab_membership_changes(seed_env, tmp_path, monkeypatch):
    captured: list[dict[str, str]] = []
    _capture_genisoimage(monkeypatch, captured)
    lab = _wireless_lab(
        nodes={"1": _sample_seed_node(seed_env, tmp_path)},
        members=[],
    )
    empty_members = wireless.members(lab, 1)
    lab["wireless_domains"][0]["members"].append(
        {"node_id": 1, "endpoint": "radio0", "ssid": "PlannedNet", "channel": 6, "security": "open"}
    )
    planned_members = wireless.members(lab, 1)
    lab["wireless_domains"][0]["members"][0]["ssid"] = "NewNet"
    work_dir = tmp_path / "work"

    assert wifi_seed.seed_for_node(lab, 1, work_dir, members=empty_members) is None
    assert wifi_seed.seed_for_node(lab, 1, work_dir, members=planned_members) == work_dir / "seed.iso"
    assert captured == [{"radio.cfg": "ssid=PlannedNet\nchannel=6\nsecurity=open\n"}]


def test_secret_collection_uses_launch_snapshot_instead_of_current_members(seed_env, tmp_path):
    lab = _wireless_lab(
        nodes={"2": _sample_seed_node(seed_env, tmp_path, role="sta", wpa2=True)},
        members=[{"node_id": 2, "endpoint": "radio0", "ssid": "PlannedNet", "security": "wpa2"}],
    )
    wireless.set_psk(lab["id"], 2, "radio0", "planned-secret")
    planned_members = wireless.members(lab, 2)
    assert wifi_seed.node_wireless_secrets(lab, 2, members=[]) == {}

    lab["wireless_domains"][0]["members"][0].pop("ssid")
    scoped = wifi_seed.node_wireless_secrets(lab, 2, members=planned_members)
    assert scoped == {wireless.secret_name(lab["id"], 2, "radio0"): "planned-secret"}
    assert wifi_seed.node_wireless_secrets(lab, 2) == {}


def test_seed_for_node_preserves_and_conflicts_on_user_or_replaced_iso(
    seed_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Integration: user optical media or externally replaced seed.iso raises SeedConflictError without overwriting."""
    captured: list[dict[str, str]] = []
    _capture_genisoimage(monkeypatch, captured)

    img_dir = seed_env.IMAGES_DIR / "qemu" / "sample-image"
    img_dir.mkdir(parents=True)
    user_iso = img_dir / "cdrom.iso"
    user_iso.write_bytes(b"USER-ISO")

    lab = _wireless_lab(
        nodes={"1": _sample_seed_node(seed_env, tmp_path)},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": "LabNet", "channel": 6, "security": "open"}],
    )
    with pytest.raises(wifi_seed.SeedConflictError, match="cdrom.iso"):
        wifi_seed.seed_for_node(lab, 1, tmp_path / "ap-work")
    assert user_iso.read_bytes() == b"USER-ISO"
    assert captured == []

    user_iso.unlink()
    managed_dir = tmp_path / "managed"
    seed_path = wifi_seed.seed_for_node(lab, 1, managed_dir)
    assert seed_path is not None
    # Externally replacing seed.iso while leaving .wifi-seed.json intact must still be rejected.
    seed_path.write_bytes(b"USER-REPLACED-ISO")
    lab["wireless_domains"][0]["members"][0]["ssid"] = "ChangedNet"
    for preview in (True, False):
        with pytest.raises(wifi_seed.SeedConflictError, match="seed.iso") as error:
            wifi_seed.seed_for_node(lab, 1, managed_dir, preview=preview)
        assert str(managed_dir) not in str(error.value)
    assert seed_path.read_bytes() == b"USER-REPLACED-ISO"


def test_optical_conflict_reports_media_name_without_work_directory(seed_env, tmp_path):
    lab = _wireless_lab(
        nodes={"1": _sample_seed_node(seed_env, tmp_path)},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": "LabNet", "channel": 6, "security": "open"}],
    )
    work_dir = tmp_path / "private-work-dir"
    work_dir.mkdir()
    (work_dir / "manual.iso").write_bytes(b"USER-ISO")
    for preview in (True, False):
        with pytest.raises(wifi_seed.SeedConflictError, match="manual.iso") as error:
            wifi_seed.seed_for_node(lab, 1, work_dir, preview=preview)
        assert str(work_dir) not in str(error.value)


def test_optical_inspection_failure_omits_private_path(seed_env, tmp_path, monkeypatch):
    lab = _wireless_lab(
        nodes={"1": _sample_seed_node(seed_env, tmp_path)},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": "LabNet", "channel": 6, "security": "open"}],
    )
    work_dir = tmp_path / "private-work-dir"
    work_dir.mkdir()
    iterdir = Path.iterdir

    def inspect_directory(path):
        if path == work_dir:
            raise PermissionError(13, "Permission denied", str(work_dir))
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", inspect_directory)
    for preview in (True, False):
        with pytest.raises(wifi_seed.SeedConflictError, match="Unable to inspect") as error:
            wifi_seed.seed_for_node(lab, 1, work_dir, preview=preview)
        assert str(work_dir) not in str(error.value)


def test_seed_rejects_missing_remote_key_and_multiline_stored_key(seed_env, tmp_path):
    node = _sample_seed_node(seed_env, tmp_path, role="sta", wpa2=True)
    lab = _wireless_lab(
        nodes={"2": node},
        members=[{"node_id": 2, "endpoint": "radio0", "ssid": "LabNet", "security": "wpa2"}],
    )
    secret_key = wireless.secret_name(lab["id"], 2, "radio0")
    wireless.set_psk(lab["id"], 2, "radio0", "local-password")
    with pytest.raises(ValueError, match="8-63 printable ASCII"):
        wifi_seed.seed_for_node(lab, 2, tmp_path / "remote-empty", secrets={})

    secret_vault.set_secret(secret_key, "goodpass\nsecond-line", seed_env.BASE_DATA_DIR)
    with pytest.raises(ValueError, match="8-63 printable ASCII"):
        wifi_seed.seed_for_node(lab, 2, tmp_path / "local-invalid")


@pytest.mark.skipif(shutil.which("genisoimage") is None, reason="genisoimage not installed on host")
def test_seed_for_node_builds_real_cidata_iso_with_private_permissions(seed_env, tmp_path: Path):
    """Integration: real genisoimage produces a readable cidata ISO with private 0600 mode."""
    lab = _wireless_lab(
        nodes={"1": _sample_seed_node(seed_env, tmp_path)},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": "RealIso", "channel": 6, "security": "open"}],
    )
    work_dir = tmp_path / "real-ap"
    iso_path = wifi_seed.seed_for_node(lab, 1, work_dir)
    assert iso_path is not None and iso_path.is_file()
    if os.name == "posix":
        assert (iso_path.stat().st_mode & 0o777) == 0o600
    with iso_path.open("rb") as handle:
        handle.seek(32768)
        pvd = handle.read(72)
    assert pvd[0:7] == b"\x01CD001\x01"
    assert pvd[40:72].decode("ascii").strip() == "cidata"
    if shutil.which("isoinfo"):
        listing = subprocess.check_output(["isoinfo", "-R", "-f", "-i", str(iso_path)], text=True)
        assert listing.splitlines() == ["/radio.cfg"]


# ---- MAC reservation & collision checks ------------------------------------


def test_launch_keeps_the_radio_mac_when_an_unjoined_endpoint_is_inserted(seed_env, tmp_path):
    node = _custom_seed_node(seed_env, tmp_path, {"spare": (["ssid"], "spare.cfg", "ssid=${ssid}\n")})
    lab = _wireless_lab(nodes={"1": node}, members=[{"node_id": 1, "endpoint": "radio0"}])
    template = seed_env.USER_TEMPLATES_DIR / "qemu" / "sample-radio.yml"
    payload = yaml.safe_load(template.read_text(encoding="utf-8"))
    declarations = payload["extras"]["wireless_endpoints"]
    payload["ethernet"] = 4
    declarations[0]["interface_index"] = 3
    declarations.append({"id": "radio0", "role": "ap", "profile": "builtin:vwifi-ath9k@1"})

    def publish():
        template.write_text(yaml.safe_dump(payload), encoding="utf-8")
        invalidate_template_cache()

    publish()
    original = wifi_seed.endpoint_mac(lab, 1, "radio0")
    selected = wireless.members(lab, 1)
    declarations[0]["interface_index"] = 0
    publish()
    assert wifi_seed.endpoint_mac(lab, 1, "radio0") != original
    assert wifi_seed.validate_wireless_macs(lab, members=selected)[1, "radio0"] == original


def test_selected_mac_allocation_preserves_ordinal_without_unjoined_profile(seed_env, tmp_path):
    node = _custom_seed_node(seed_env, tmp_path, {"spare": (["ssid"], "spare.cfg", "ssid=${ssid}\n")})
    qemu_dir = seed_env.USER_TEMPLATES_DIR / "qemu"
    template = qemu_dir / "sample-radio.yml"
    payload = yaml.safe_load(template.read_text(encoding="utf-8"))
    payload["extras"]["wireless_endpoints"].extend([
        {"id": "radio0", "role": "ap", "profile": "builtin:vwifi-ath9k@1"},
        {"id": "radio1", "role": "ap", "profile": "builtin:vwifi-ath9k@1"},
    ])
    template.write_text(yaml.safe_dump(payload), encoding="utf-8")
    invalidate_template_cache()
    lab = _wireless_lab(
        nodes={"1": node, "2": {**node, "id": 2}},
        members=[{"node_id": 1, "endpoint": "radio0"}, {"node_id": 2, "endpoint": "radio0"}],
    )

    expected = wifi_seed.validate_wireless_macs(lab)
    unjoined_mac = wifi_seed.endpoint_mac(lab, 2, "radio1")
    (qemu_dir / "sample-radio/wireless_profiles/spare@1.json").unlink()
    invalidate_template_cache()

    assert wifi_seed.validate_wireless_macs(lab) == expected
    assert wifi_seed.validate_wireless_macs(lab, members=wireless.members(lab, 1)) == expected
    assert wifi_seed.endpoint_mac(lab, 2, "radio1") == unjoined_mac


def test_mac_reservation_uses_wired_indices_for_ethernet_and_unique_addresses_for_native_radios(seed_env, tmp_path):
    ethernet_node = _custom_seed_node(seed_env, tmp_path, {
        "radio0": (["ssid"], "radio0.cfg", "ssid=${ssid}\n"),
        "radio1": (["ssid"], "radio1.cfg", "ssid=${ssid}\n"),
    })
    ethernet_node.update(id=9, ethernet=4, interfaces=[{"index": index} for index in range(4)])
    template = seed_env.USER_TEMPLATES_DIR / "qemu" / "sample-radio.yml"
    payload = yaml.safe_load(template.read_text(encoding="utf-8"))
    payload["ethernet"] = 4
    for index, endpoint in enumerate(payload["extras"]["wireless_endpoints"], 2):
        endpoint["interface_index"] = index
    template.write_text(yaml.safe_dump(payload), encoding="utf-8")
    invalidate_template_cache()

    lab = _wireless_lab(
        nodes={"1": _native_node(), "2": _native_node(2, "sta"), "9": ethernet_node},
        members=[
            {"node_id": 1, "endpoint": "radio0"},
            {"node_id": 2, "endpoint": "radio0"},
            {"node_id": 9, "endpoint": "radio0"},
            {"node_id": 9, "endpoint": "radio1"},
        ],
    )
    macs = wifi_seed.validate_wireless_macs(lab)
    assert macs[9, "radio0"] == "50:00:00:00:01:02"
    assert macs[9, "radio1"] == "50:00:00:00:01:03"
    mac1, mac2 = macs[1, "radio0"], macs[2, "radio0"]
    assert mac1 != mac2
    assert mac1 == wifi_seed.endpoint_mac(lab, 1, "radio0")
    assert mac2 == wifi_seed.endpoint_mac(lab, 2, "radio0")

    ethernet_node["extras"]["firstmac"] = mac1
    with pytest.raises(ValueError, match="collides with node 9 interface 0"):
        wifi_seed.validate_wireless_macs(lab)


def test_seed_for_node_does_not_reuse_stale_iso_after_interrupted_replacement(
    seed_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Integration: pending replacement metadata prevents stale ISO reuse and recovers cleanly."""
    captured: list[dict[str, str]] = []
    _capture_genisoimage(monkeypatch, captured)

    lab = _wireless_lab(
        nodes={"1": _sample_seed_node(seed_env, tmp_path)},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": "NetA", "channel": 6, "security": "open"}],
    )
    ap_dir = tmp_path / "ap-interrupted"
    iso_path = wifi_seed.seed_for_node(lab, 1, ap_dir)
    assert iso_path is not None
    old_bytes = iso_path.read_bytes()
    old_sha = hashlib.sha256(old_bytes).hexdigest()

    # Simulate interruption after writing pending metadata for NetB but before replacing seed.iso.
    meta_path = ap_dir / ".wifi-seed.json"
    meta_path.write_text(
        json.dumps(
            {
                "version": wifi_seed.SEED_FORMAT_VERSION,
                "iso_sha256": old_sha,
                "pending_iso_sha256": "f" * 64,
            }
        ),
        encoding="utf-8",
    )
    lab["wireless_domains"][0]["members"][0]["ssid"] = "NetB"
    rebuilt = wifi_seed.seed_for_node(lab, 1, ap_dir)
    assert rebuilt == iso_path
    assert len(captured) == 2
    assert captured[1] == {"radio.cfg": "ssid=NetB\nchannel=6\nsecurity=open\n"}
    assert iso_path.read_bytes() != old_bytes
    finalized = json.loads(meta_path.read_text(encoding="utf-8"))
    assert "pending_iso_sha256" not in finalized


def test_seed_replacement_retry_keeps_prior_iso_managed_if_interrupted_again(seed_env, tmp_path, monkeypatch):
    captured: list[dict[str, str]] = []
    _capture_genisoimage(monkeypatch, captured)
    lab = _wireless_lab(
        nodes={"1": _sample_seed_node(seed_env, tmp_path)},
        members=[{"node_id": 1, "endpoint": "radio0", "ssid": "NetA", "channel": 6, "security": "open"}],
    )
    work_dir = tmp_path / "work"
    iso = wifi_seed.seed_for_node(lab, 1, work_dir)
    published = iso.read_bytes()
    (work_dir / ".wifi-seed.json").write_text(
        json.dumps({
            "version": wifi_seed.SEED_FORMAT_VERSION,
            "iso_sha256": "f" * 64,
            "pending_iso_sha256": hashlib.sha256(published).hexdigest(),
        }),
        encoding="utf-8",
    )
    lab["wireless_domains"][0]["members"][0]["ssid"] = "NetB"
    replace = os.replace

    def interrupt_iso_replace(source, target):
        if target == iso:
            raise OSError("interrupted before replacing seed.iso")
        replace(source, target)

    with monkeypatch.context() as scoped:
        scoped.setattr(wifi_seed.os, "replace", interrupt_iso_replace)
        with pytest.raises(OSError, match="interrupted before replacing"):
            wifi_seed.seed_for_node(lab, 1, work_dir)
    assert iso.read_bytes() == published
    assert wifi_seed.seed_for_node(lab, 1, work_dir) == iso
    assert iso.read_bytes() != published
    assert captured[-1] == {"radio.cfg": "ssid=NetB\nchannel=6\nsecurity=open\n"}


def test_seed_for_node_rejects_qemu_options_optical_overrides_in_boot_and_preview(
    seed_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Integration: extras.qemu_options -cdrom or optical -drive overrides fail in boot and preview."""
    captured: list[dict[str, str]] = []
    _capture_genisoimage(monkeypatch, captured)

    ap = _sample_seed_node(seed_env, tmp_path)
    for opt in ("-cdrom /tmp/user.iso", "-cdrom=/tmp/user.iso", "-drive file=/tmp/user.iso,media=cdrom"):
        ap["extras"] = {"qemu_options": opt}
        lab = _wireless_lab(
            nodes={"1": ap},
            members=[{"node_id": 1, "endpoint": "radio0", "ssid": "LabNet", "channel": 6, "security": "open"}],
        )
        with pytest.raises(wifi_seed.SeedConflictError, match="qemu_options"):
            wifi_seed.seed_for_node(lab, 1, Path("<work-dir>"), preview=True)
        with pytest.raises(wifi_seed.SeedConflictError, match="qemu_options"):
            wifi_seed.seed_for_node(lab, 1, tmp_path / "ap-opt")
    assert captured == []


def test_validate_wireless_macs_checks_final_wired_nic_when_mgmt_position_is_last(
    seed_env,
):
    """Integration: mgmt_nic_position='last' occupies index=ethernet, so NIC ethernet-1 remains wired and checked."""
    ap = _native_node()
    wired_node = {
        "id": 5,
        "name": "router5",
        "type": "qemu",
        "template": "linux",
        "ethernet": 2,
        "interfaces": [],
        "extras": {"mgmt_access": "true", "mgmt_nic_position": "last", "firstmac": "00:00:00:00:00:00"},
    }
    lab = _wireless_lab(
        nodes={"1": ap, "5": wired_node},
        members=[{"node_id": 1, "endpoint": "radio0"}],
    )
    radio_mac = wifi_seed.endpoint_mac(lab, 1, "radio0")
    # Only NIC 1 should overlap the reserved radio address.
    first_int = int(radio_mac.replace(":", ""), 16) - 1
    wired_node["extras"]["firstmac"] = ":".join(f"{first_int:012x}"[i : i + 2] for i in range(0, 12, 2))
    with pytest.raises(ValueError, match="interface 1"):
        wifi_seed.validate_wireless_macs(lab)
