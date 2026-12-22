# SPDX-License-Identifier: Apache-2.0
"""The agent's execution contract and its mutually authenticated transport (#436)."""

import asyncio
import re
import hashlib
import io
import json
import socket
import ssl
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from app import cluster_agent
from app.services.cluster import artifacts, pki
from app.services.cluster.agent_client import RemoteAgent
from app.services.cluster.agent_core import AgentCore
from app.services.cluster.protocol import ClusterError, HostUnreachable
from app.services.cluster.registry import cluster_registry
from app.services.cluster.relay import console_relay, tunnel_connect
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import cluster_service
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from tests.cluster_fakes import LAB_ID, cluster_env, node, write_lab  # noqa: F401

HOST_ID = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def runtime(cluster_env, monkeypatch):
    """Stand-in for process launch, keeping the real agent logic around it."""
    state = {"starts": 0, "running": set(), "error": None}

    def start(self, lab, node_id, **_kwargs):
        state["starts"] += 1
        if state["error"]:
            raise NodeRuntimeError(state["error"])
        state["running"].add(node_id)

    monkeypatch.setattr(NodeRuntimeService, "start_node", start)
    monkeypatch.setattr(
        NodeRuntimeService, "stop_node", lambda self, lab, node_id, **_: state["running"].discard(node_id)
    )
    monkeypatch.setattr(
        NodeRuntimeService, "is_node_running", lambda self, lab_id, node_id: node_id in state["running"]
    )
    return state


def request(operation_id, revision, action="start"):
    lab = {"id": LAB_ID, "nodes": {"1": node(1)}}
    return {"operation_id": operation_id, "revision": revision, "action": action, "lab": lab, "node_id": 1}


def _write_ethernet_profile(template):
    profiles = template.with_suffix("") / "wireless_profiles"
    profiles.mkdir(parents=True)
    (profiles / "radio@1.json").write_text(json.dumps({
        "attachment": "ethernet",
        "transport": "ethernet",
        "receive": "fixed",
        "default_frequency": 2437,
        "codec": {
            "kind": "ethernet", "format": "sample", "ethertype": 0x88B5,
            "header_length": 14, "frequency": {"source": "endpoint"},
            "check_beacon": False,
        },
        "roles": {
            "ap": {"inputs": [], "seed": {"renderer": "none"}},
            "sta": {"inputs": [], "seed": {"renderer": "none"}},
        },
    }), encoding="utf-8")


@pytest.fixture
def radio_templates(cluster_env):
    templates = cluster_env.settings.USER_TEMPLATES_DIR / "qemu"
    templates.mkdir()
    ethernet = templates / "ethernet-radio.yml"
    ethernet.write_text(
        "type: qemu\nname: Ethernet radio\nethernet: 1\nextras:\n  wireless_endpoints:\n"
        '    - {id: radio0, profile: "template:radio@1", role: ap, interface_index: 0}\n',
        encoding="utf-8",
    )
    _write_ethernet_profile(ethernet)
    (templates / "native-radio.yml").write_text(
        "type: qemu\nname: Native radio\nethernet: 1\nextras:\n  wireless_endpoints:\n"
        '    - {id: radio0, profile: "builtin:vwifi-ath9k@1", role: sta}\n',
        encoding="utf-8",
    )


def test_operation_ids_are_idempotent_and_revisions_fence_delayed_requests(cluster_env, runtime):
    core = AgentCore(mirror_labs=True)
    first = core.execute(request("op-1", 1))
    assert first["state"] == "succeeded" and first["running"] is True
    assert core.execute(request("op-1", 1)) == first and runtime["starts"] == 1
    assert (cluster_env.settings.LABS_DIR / f"{LAB_ID}.json").exists()
    # A restarted agent still returns the original result.
    assert AgentCore(mirror_labs=True).execute(request("op-1", 1))["finished_at"] == first["finished_at"]
    core.execute(request("op-3", 3, "stop"))
    with pytest.raises(ClusterError) as caught:
        core.execute(request("op-2", 2))
    assert caught.value.reason == "stale_operation"
    assert runtime["running"] == set() and runtime["starts"] == 1


def test_failures_and_interrupted_operations_are_reported(cluster_env, runtime):
    core = AgentCore(mirror_labs=False)
    runtime["error"] = "no kvm"
    failed = core.execute(request("op-1", 1))
    assert (failed["state"], failed["error"], failed["running"]) == ("failed", "no kvm", False)
    assert not (cluster_env.settings.LABS_DIR / f"{LAB_ID}.json").exists()
    journal = cluster_env.settings.TMP_DIR / "agent-ops" / "op-op-2.json"
    journal.write_text('{"operation_id": "op-2", "state": "running"}')
    assert core.operation("op-2")["state"] == "interrupted"
    runtime["error"] = None
    assert core.execute(request("op-2", 2))["state"] == "succeeded"
    assert core.operation("absent")["state"] == "unknown"


def test_identifiers_cannot_leave_the_agent_directories(cluster_env, runtime):
    core = AgentCore(mirror_labs=True)
    bad = request("op-1", 1)
    bad["lab"]["id"] = "../../etc"
    with pytest.raises(ClusterError):
        core.execute(bad)
    with pytest.raises(ClusterError):
        core.operation("../x")


@pytest.mark.parametrize(
    "changed",
    [{"profile_digest": "0" * 64}, {"role": "sta"}, {"interface_index": 1}, {"frequency": 2412}],
    ids=["descriptor", "role", "ethernet-index", "frequency"],
)
def test_wireless_commit_revalidates_the_actual_launch_snapshot(cluster_env, radio_templates, monkeypatch, changed):
    from app.services import wireless
    from app.services.cluster import wireless_start
    from app.services.runtime import wifi_domain

    core = AgentCore(mirror_labs=True)
    payload = request("wireless-launch", 1)
    lab = payload["lab"]
    lab["nodes"]["1"].update(
        template="ethernet-radio", assigned_host_id=HOST_ID, interfaces=[{"id": 0, "name": "eth0"}],
    )
    lab["wireless_domains"] = [{"id": "rf", "name": "Radio", "members": [
        {"node_id": 1, "endpoint": "radio0"},
    ]}]
    members = wireless.members(lab, 1)
    payload["wireless_start"] = wireless_start.intent(members, HOST_ID)
    monkeypatch.setattr(wifi_domain, "wireless_supported", lambda: True)
    core.query("wireless_preflight", LAB_ID, 1, {
        "lab": lab, "wireless_start": payload["wireless_start"],
    })
    launched = set()

    def start(self, lab_data, node_id, *, wireless_preflight, **_kwargs):
        wireless_preflight([{**members[0], **changed}])
        launched.add(node_id)

    monkeypatch.setattr(NodeRuntimeService, "start_node", start)
    result = core.execute(payload)
    assert (result["state"], result["reason"], result["running"]) == (
        "failed", "wireless_profile_mismatch", False,
    )
    assert not launched
    assert not (cluster_env.settings.LABS_DIR / f"{LAB_ID}.json").exists()


@pytest.mark.parametrize(
    ("intent_change", "peer_host", "expected"),
    [
        ({"digest": "0" * 64}, HOST_ID, "wireless_profile_mismatch"),
        ({"protocol": "legacy"}, HOST_ID, "wireless_protocol_unsupported"),
        ({}, "a-different-host", "wireless_cross_host"),
    ],
)
def test_wireless_preflight_refuses_an_incompatible_definition_without_writing_files(
    cluster_env, radio_templates, monkeypatch, intent_change, peer_host, expected,
):
    from app.services import wireless
    from app.services.cluster import wireless_start
    from app.services.runtime import wifi_domain

    lab = request("wireless-preflight", 1)["lab"]
    lab["nodes"]["1"].update(
        template="ethernet-radio", assigned_host_id=HOST_ID, interfaces=[{"id": 0, "name": "eth0"}],
    )
    lab["nodes"]["2"] = node(2, template="native-radio", assigned_host_id=HOST_ID)
    lab["wireless_domains"] = [{"id": "rf", "name": "Radio", "members": [
        {"node_id": 1, "endpoint": "radio0"}, {"node_id": 2, "endpoint": "radio0"},
    ]}]
    intent = {**wireless_start.intent(wireless.members(lab, 1), HOST_ID), **intent_change}
    lab["nodes"]["2"]["assigned_host_id"] = peer_host
    monkeypatch.setattr(wifi_domain, "wireless_supported", lambda: True)
    core = AgentCore(mirror_labs=True)
    lab_dir, tmp_dir = cluster_env.settings.LABS_DIR, cluster_env.settings.TMP_DIR
    before = set(lab_dir.rglob("*")) | set(tmp_dir.rglob("*"))

    with pytest.raises(ClusterError) as caught:
        core.query("wireless_preflight", LAB_ID, 1, {
            "lab": lab, "wireless_start": intent,
        })
    assert caught.value.reason == expected
    assert (set(lab_dir.rglob("*")) | set(tmp_dir.rglob("*"))) == before


@pytest.mark.parametrize(
    ("extras", "error"),
    [
        ({"architecture": "aarch64"}, "x86_64"),
        ({"qemu_version": "10.2.0"}, "10.2.1"),
        ({"qemu_options": "-device vwifi-ath9k"}, "managed vwifi-ath9k PCI"),
        ({"qemu_options": "-accel tcg"}, "requires KVM"),
        ({"qemu_options": "-accel=tcg"}, "separate argument"),
        ({"qemu_options": "-accel"}, "requires an argument"),
        ({"qemu_options": "-M q35,accel=tcg"}, "requires KVM"),
        ({"qemu_options": "-machine microvm"}, "PCI machine"),
        ({"architecture": " x86_64 ", "qemu_version": " 10.2.1 ",
          "qemu_options": "-machine q35,accel=kvm"}, None),
    ],
    ids=[
        "architecture", "version", "device", "accelerator", "joined-accelerator",
        "missing-accelerator", "machine-accelerator", "machine", "compatible",
    ],
)
def test_ath9k_preflight_checks_selected_qemu_before_writing_files(
    cluster_env, radio_templates, monkeypatch, extras, error,
):
    from app.services import qemu_versions, wireless
    from app.services.cluster import wireless_start
    from app.services.runtime import wifi_domain

    lab = request("ath9k-config", 1)["lab"]
    lab["nodes"]["1"].update(template="native-radio", assigned_host_id=HOST_ID, extras=extras)
    lab["wireless_domains"] = [{"id": "rf", "name": "Radio", "members": [
        {"node_id": 1, "endpoint": "radio0"},
    ]}]
    start = wireless_start.intent(wireless.members(lab, 1), HOST_ID)
    bios = cluster_env.tmp / "bios-256k.bin"
    bios.touch()
    monkeypatch.setattr(wifi_domain, "wireless_supported", lambda: True)
    monkeypatch.setattr(qemu_versions, "vwifi_kvm_available", lambda: True)
    monkeypatch.setattr(qemu_versions, "resolve_vwifi_binary", lambda: cluster_env.tmp / "patched-qemu")
    monkeypatch.setattr(qemu_versions, "VWIFI_QEMU_DATA", cluster_env.tmp / "qemu-data")
    monkeypatch.setattr(qemu_versions, "VWIFI_SEABIOS", bios)
    core = AgentCore(mirror_labs=True)
    before = set(cluster_env.tmp.rglob("*"))
    args = {"lab": lab, "wireless_start": start}

    if error is None:
        assert core.query("wireless_preflight", LAB_ID, 1, args) == {"ok": True}
    else:
        with pytest.raises(ClusterError, match=error) as caught:
            core.query("wireless_preflight", LAB_ID, 1, args)
        assert caught.value.reason == "runtime_error"
    assert set(cluster_env.tmp.rglob("*")) == before


def test_ethernet_wireless_preflight_accepts_without_probing_radio_or_writing_files(
    cluster_env, radio_templates, monkeypatch,
):
    from app.services import qemu_versions, wireless
    from app.services.cluster import wireless_start
    from app.services.runtime import wifi_domain

    lab = request("ethernet-preflight", 1)["lab"]
    lab["nodes"]["1"].update(
        template="ethernet-radio", assigned_host_id=HOST_ID, interfaces=[{"id": 0, "name": "eth0"}],
        extras={"qemu_version": "10.2.0", "qemu_options": "-accel tcg"},
    )
    lab["wireless_domains"] = [{"id": "rf", "name": "Radio", "members": [
        {"node_id": 1, "endpoint": "radio0"},
    ]}]
    start = wireless_start.intent(wireless.members(lab, 1), HOST_ID)
    monkeypatch.setattr(wifi_domain, "wireless_supported", lambda: True)
    monkeypatch.setattr(qemu_versions, "vwifi_kvm_available", lambda: pytest.fail("Unexpected radio KVM probe"))
    monkeypatch.setattr(qemu_versions, "resolve_vwifi_binary", lambda: pytest.fail("Unexpected radio binary probe"))
    core = AgentCore(mirror_labs=True)
    before = set(cluster_env.tmp.rglob("*"))

    assert core.query("wireless_preflight", LAB_ID, 1, {"lab": lab, "wireless_start": start}) == {"ok": True}
    assert set(cluster_env.tmp.rglob("*")) == before


@pytest.mark.parametrize("unjoined", [
    '    - {id: unused, profile: "template:radio@1", role: sta, interface_index: 0}\n',
    '    - {id: unused, profile: "builtin:vwifi-ath9k@1", role: sta}\n',
], ids=["ethernet", "pci"])
def test_wireless_preflight_rejects_changed_radio_ordinal_before_writing_files(cluster_env, unjoined):
    from app.services import wireless
    from app.services.cluster import wireless_start

    lab = request("radio-ordinal", 1)["lab"]
    lab["nodes"]["1"].update(template="worker-radio", assigned_host_id=HOST_ID,
                             interfaces=[{"id": 0, "name": "eth0"}])
    lab["wireless_domains"] = [{"id": "rf", "name": "Radio", "members": [
        {"node_id": 1, "endpoint": "radio0"},
    ]}]
    template = cluster_env.settings.USER_TEMPLATES_DIR / "qemu" / "worker-radio.yml"
    _write_ethernet_profile(template)
    header = "type: qemu\nname: Worker radio\nethernet: 1\nextras:\n  wireless_endpoints:\n"
    radio = '    - {id: radio0, profile: "builtin:vwifi-ath9k@1", role: ap}\n'
    template.write_text(header + radio, encoding="utf-8")
    controller_members = wireless.members(lab, 1)
    assert [(m["endpoint"], m["endpoint_index"]) for m in controller_members] == [("radio0", 0)]
    start = wireless_start.intent(controller_members, HOST_ID)

    template.write_text(header + unjoined + radio, encoding="utf-8")
    worker_members = wireless.members(lab, 1)
    assert [(m["endpoint"], m["endpoint_index"]) for m in worker_members] == [("radio0", 1)]
    core = AgentCore(mirror_labs=True)
    before = set(cluster_env.tmp.rglob("*"))

    with pytest.raises(ClusterError) as caught:
        core.query("wireless_preflight", LAB_ID, 1, {"lab": lab, "wireless_start": start})
    assert caught.value.reason == "wireless_profile_mismatch"
    assert set(cluster_env.tmp.rglob("*")) == before


def test_ath9k_preflight_checks_worker_binary_even_with_matching_profiles(cluster_env, radio_templates, monkeypatch):
    from app.services import qemu_versions, wireless
    from app.services.cluster import wireless_start
    from app.services.runtime import wifi_domain

    lab = request("ath9k-preflight", 1)["lab"]
    lab["nodes"]["1"].update(template="native-radio", assigned_host_id=HOST_ID)
    lab["wireless_domains"] = [{"id": "rf", "name": "Radio", "members": [
        {"node_id": 1, "endpoint": "radio0"},
    ]}]
    start = wireless_start.intent(wireless.members(lab, 1), HOST_ID)
    monkeypatch.setattr(wifi_domain, "wireless_supported", lambda: True)
    monkeypatch.setattr(qemu_versions, "vwifi_kvm_available", lambda: True)
    monkeypatch.setattr(qemu_versions, "resolve_vwifi_binary", lambda: None)
    core = AgentCore(mirror_labs=True)

    caps = core.status()["capabilities"]
    assert (caps["wireless"], caps["wireless_protocol"], caps["wireless_ath9k"]) == (True, "nova-v1", False)
    with pytest.raises(ClusterError) as caught:
        core.query("wireless_preflight", LAB_ID, 1, {"lab": lab, "wireless_start": start})
    assert caught.value.reason == "wireless_ath9k_unavailable"


def test_wireless_preflight_target_must_match_agent_identity(cluster_env):
    from fastapi.testclient import TestClient

    from app.services.cluster.agent_app import create_agent_app

    core = AgentCore(mirror_labs=True)
    with TestClient(create_agent_app(core, HOST_ID)) as client:
        response = client.post("/v1/query", headers={"X-Nova-Host-Id": HOST_ID}, json={
            "name": "wireless_preflight", "lab_id": LAB_ID, "node_id": 1,
            "args": {"wireless_start": {"host_id": "other-host", "protocol": "nova-v1"}},
        })
    assert response.status_code == 403
    assert response.json()["reason"] == "wrong_host"


def test_wireless_start_cannot_omit_preflight_contract(cluster_env, radio_templates, runtime):
    payload = request("wireless-unchecked", 1)
    lab = payload["lab"]
    lab["nodes"]["1"].update(template="native-radio", assigned_host_id=HOST_ID)
    lab["wireless_domains"] = [{"id": "rf", "name": "Radio", "members": [
        {"node_id": 1, "endpoint": "radio0"},
    ]}]

    result = AgentCore(mirror_labs=True).execute(payload)
    assert result["reason"] == "wireless_protocol_unsupported"
    assert runtime["starts"] == 0
    assert not (cluster_env.settings.LABS_DIR / f"{LAB_ID}.json").exists()


def test_regular_artifact_discovery_excludes_wireless_profile_resources(cluster_env, monkeypatch):
    import os
    from pathlib import Path

    image = cluster_env.settings.IMAGES_DIR / "qemu" / "img"
    templates = cluster_env.settings.USER_TEMPLATES_DIR
    for root in (image, templates / "qemu" / "sample"):
        profile = root / "wireless_profiles"
        profile.mkdir(parents=True)
        (profile / "descriptor.json").write_text("{}")
        (profile / "seed-data.txt").write_text("profile-only content")
    (image / "disk.qcow2").touch()
    (templates / "qemu" / "sample.yml").touch()

    scandir = os.scandir

    def exclude_sidecar_walk(path):
        assert Path(path).name != "wireless_profiles"
        return scandir(path)

    with monkeypatch.context() as context:
        context.setattr(os, "scandir", exclude_sidecar_walk)
        assert artifacts.image_files(node(1)) == ["qemu/img/disk.qcow2"]
        assert artifacts.template_files(node(1)) == ["qemu/sample.yml"]


def test_artifacts_transfer_once_verify_and_never_overwrite_images(cluster_env):
    payload = b"disk"
    digest = hashlib.sha256(payload).hexdigest()
    entry = {"root": "images", "path": "qemu/img/hda.qcow2", "size": len(payload), "sha256": digest}
    assert artifacts.missing([entry]) == [entry]
    with pytest.raises(ClusterError) as caught:
        artifacts.receive("images", entry["path"], digest, [b"tampered"])
    assert caught.value.reason == "transfer_failed"
    assert artifacts.missing([entry]) == [entry]
    artifacts.receive("images", entry["path"], digest, [payload])
    assert artifacts.missing([entry]) == []
    assert artifacts.image_files({"type": "qemu", "image": "img"}) == [entry["path"]]
    with pytest.raises(ClusterError) as conflict:
        artifacts.missing([{**entry, "sha256": "0" * 64}])
    assert conflict.value.reason == "image_conflict"
    for path in ("../escape", "/etc/passwd", "a/../../b"):
        with pytest.raises(ClusterError):
            artifacts.receive("images", path, digest, [payload])


@pytest.mark.parametrize("linked", ["directory", "file"])
def test_managed_artifacts_reject_symlinked_destination(cluster_env, linked):
    templates = cluster_env.settings.USER_TEMPLATES_DIR
    (templates / "qemu").mkdir()
    local = cluster_env.tmp / "local"
    local.mkdir()
    existing = local / "sample.yml"
    existing.write_bytes(b"local template")
    if linked == "directory":
        (templates / "qemu" / "other").symlink_to(local, target_is_directory=True)
    else:
        (templates / "qemu" / "other").mkdir()
        (templates / "qemu" / "other" / "sample.yml").symlink_to(existing)
    data = b"replicated template"
    digest = hashlib.sha256(data).hexdigest()
    entry = {"root": "templates", "path": "qemu/other/sample.yml", "sha256": digest,
             "size": len(data), "immutable": True}
    with pytest.raises(ClusterError) as check:
        artifacts.missing([entry])
    assert check.value.reason == "invalid_request"
    with pytest.raises(ClusterError) as receive:
        artifacts.receive("templates", entry["path"], digest, [data], immutable=True)
    assert receive.value.reason == "invalid_request"
    assert existing.read_bytes() == b"local template"


def test_managed_profile_upload_cannot_replace_local_content(cluster_env):
    root = cluster_env.settings.USER_TEMPLATES_DIR
    relative = "qemu/sample/wireless_profiles/serial.wasm"
    profile = root / relative
    profile.parent.mkdir(parents=True)
    profile.write_bytes(b"locally installed module")
    data = b"different module"
    with pytest.raises(ClusterError) as caught:
        artifacts.receive("templates", relative, hashlib.sha256(data).hexdigest(), [data])
    assert caught.value.reason == "artifact_conflict"
    assert profile.read_bytes() == b"locally installed module"


@pytest.mark.parametrize("retarget", [None, "sidecar", "outside"])
def test_remote_artifact_upload_allows_only_safe_media_alias_sources(cluster_env, monkeypatch, retarget):
    root = cluster_env.settings.IMAGES_DIR
    alias = root / "qemu/img/hda.qcow2"
    alias.parent.mkdir(parents=True)
    disk = root / "qemu/shared/disk.qcow2"
    disk.parent.mkdir()
    disk.write_bytes(b"original disk contents")
    sidecar = alias.parent / "wireless_profiles" / "private.cfg"
    sidecar.parent.mkdir()
    sidecar.write_bytes(b"unselected sidecar")
    outside = cluster_env.tmp / "outside.qcow2"
    outside.write_bytes(b"outside the image root")
    alias.symlink_to("../shared/disk.qcow2")

    entries = artifacts.manifest([("images", path) for path in artifacts.image_files(node(1))])
    agent = RemoteAgent(HOST_ID, "127.0.0.1", 443, ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    uploaded = {}

    def request(method, path, **kwargs):
        if method == "POST":
            if retarget:
                alias.unlink()
                alias.symlink_to(sidecar if retarget == "sidecar" else outside)
            return httpx.Response(200, json={"missing": entries})
        uploaded[kwargs["params"]["path"]] = b"".join(kwargs["content"])
        return httpx.Response(200)

    monkeypatch.setattr(agent, "_request", request)
    if retarget:
        with pytest.raises(ClusterError) as caught:
            agent.sync_artifacts(entries)
        assert caught.value.reason == "invalid_request"
        assert uploaded == {}
    else:
        assert agent.sync_artifacts(entries) == 1
        assert uploaded == {"qemu/img/hda.qcow2": b"original disk contents"}


def test_existing_media_alias_is_not_followed_as_an_artifact_destination(cluster_env):
    root = cluster_env.settings.IMAGES_DIR
    relative = "qemu/img/hda.qcow2"
    alias = root / relative
    alias.parent.mkdir(parents=True)
    disk = root / "qemu/disk.qcow2"
    data = b"existing disk"
    disk.write_bytes(data)
    alias.symlink_to("../disk.qcow2")
    digest = hashlib.sha256(data).hexdigest()
    entry = {"root": "images", "path": relative, "size": len(data), "sha256": digest}

    with pytest.raises(ClusterError) as manifest:
        artifacts.manifest([("images", relative)], immutable=True)
    assert manifest.value.reason == "invalid_request"
    with pytest.raises(ClusterError) as check:
        artifacts.missing([entry])
    assert check.value.reason == "invalid_request"
    with pytest.raises(ClusterError) as receive:
        artifacts.receive("images", relative, digest, [data])
    assert receive.value.reason == "invalid_request"
    assert disk.read_bytes() == data and alias.is_symlink()


def test_remote_artifact_upload_requires_agent_to_acknowledge_immutable_mode(cluster_env, monkeypatch):
    templates = cluster_env.settings.USER_TEMPLATES_DIR
    (templates / "sample.yml").write_text("selected template")
    entries = artifacts.manifest([("templates", "sample.yml")], immutable=True)
    agent = RemoteAgent(HOST_ID, "127.0.0.1", 443, ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    uploaded = []

    def request(method, path, **kwargs):
        if method == "POST":
            return httpx.Response(200, json={"missing": entries})
        uploaded.extend(kwargs["content"])
        return httpx.Response(200)

    monkeypatch.setattr(agent, "_request", request)
    with pytest.raises(ClusterError) as caught:
        agent.sync_artifacts(entries)
    assert caught.value.reason == "wireless_protocol_unsupported"
    assert uploaded == []


def test_remote_artifact_check_cannot_request_files_outside_offered_manifest(cluster_env, monkeypatch):
    images = cluster_env.settings.IMAGES_DIR
    (images / "additional.txt").write_text("not offered for transfer")
    legitimate = {"root": "images", "path": "qemu/img/hda.qcow2", "size": 4, "sha256": "1" * 64}
    extra = {"root": "images", "path": "additional.txt", "size": 24, "sha256": "2" * 64}
    agent = RemoteAgent(HOST_ID, "127.0.0.1", 443, ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    uploaded = []

    def request(method, path, **kwargs):
        if method == "POST":
            return httpx.Response(200, json={"missing": [extra]})
        uploaded.extend(kwargs["content"])
        return httpx.Response(200)

    monkeypatch.setattr(agent, "_request", request)
    with pytest.raises(ClusterError) as caught:
        agent.sync_artifacts([legitimate])
    assert caught.value.reason == "transfer_failed"
    assert uploaded == []


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class _Server:
    def __init__(self, coroutine_factory):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.factory = coroutine_factory

    def __enter__(self):
        async def begin():
            ready, self.stop = asyncio.Event(), asyncio.Event()
            self.task = asyncio.create_task(self.factory(ready, self.stop))
            await asyncio.wait_for(ready.wait(), 10)

        asyncio.run_coroutine_threadsafe(begin(), self.loop).result(15)
        return self

    def __exit__(self, *_exc):
        async def end():
            self.stop.set()
            await asyncio.wait_for(self.task, 10)

        asyncio.run_coroutine_threadsafe(end(), self.loop).result(15)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


def _issue(directory, authority, host_id):
    key = pki.new_key()
    pki.write_private(directory / "agent.key", key)
    pki.write_private(directory / "agent.crt", authority.sign_agent(pki.new_csr(key), host_id))
    pki.write_private(directory / "ca.crt", authority.ca_pem())


def test_agent_requires_mutual_tls_bound_to_its_host_id_and_tunnels_consoles(
    cluster_env, monkeypatch, tmp_path
):
    authority = cluster_registry.pki()
    directory = tmp_path / "agent"
    _issue(directory, authority, HOST_ID)

    echo = socket.socket()
    echo.bind(("127.0.0.1", 0))
    echo.listen()

    def serve_echo():
        while True:
            try:
                connection, _ = echo.accept()
            except OSError:
                return
            with connection:
                connection.sendall(b"banner ")
                connection.sendall(connection.recv(64))

    threading.Thread(target=serve_echo, daemon=True).start()
    monkeypatch.setattr(AgentCore, "status", lambda self: {"ok": True})

    def query(self, name, lab_id, node_id, args):
        if node_id != 1:
            raise ClusterError("runtime_error", "Node is not running", status=400)
        return {"port": echo.getsockname()[1]}

    monkeypatch.setattr(AgentCore, "query", query)
    monkeypatch.setattr(AgentCore, "_perform", lambda self, *args: {
        "state": "succeeded", "running": True, "has_data": True,
    })

    async def capture(self, lab, node_id, interface_index, limits):
        data = b"x" * 20000 if interface_index == 9 else b"PCAP"
        return {"pcap": data, "filename": '../evil".pcap',
                "headers": {"X-Capture-Packets": "1", "Set-Cookie": "stolen=1"}}

    monkeypatch.setattr(AgentCore, "capture", capture)
    config = {"host_id": HOST_ID, "listen": "127.0.0.1", "port": _free_port(), "tunnel_port": _free_port()}

    with _Server(lambda ready, stop: cluster_agent.serve(config, directory, ready, stop)):
        context = authority.client_context()
        assert RemoteAgent(HOST_ID, "127.0.0.1", config["port"], context).status() == {"ok": True}
        agent = RemoteAgent(HOST_ID, "127.0.0.1", config["port"], context)
        assert agent.execute(request("op-9", 1))["running"] is True
        assert agent.operation("op-9")["state"] == "succeeded"
        captured = asyncio.run(agent.capture({"id": LAB_ID}, 1, 0, {}))
        assert captured["pcap"] == b"PCAP"
        # The controller names the file and forwards capture metadata only.
        assert re.fullmatch(r"node1-if0-\d+\.pcap", captured["filename"])
        assert captured["headers"] == {"x-capture-packets": "1"}
        with pytest.raises(ClusterError) as oversized:
            asyncio.run(agent.capture({"id": LAB_ID}, 1, 9, {"max_bytes": 4096}))
        assert oversized.value.reason == "capture_failed"
        # A streamed upload larger than one chunk arrives intact.
        payload = bytes(range(256)) * 12000
        digest = hashlib.sha256(payload).hexdigest()
        agent._request(
            "PUT", "/artifacts/images", params={"path": "qemu/up/hda.qcow2", "sha256": digest},
            content=iter([payload[:1000000], payload[1000000:]]), timeout=30,
        )
        assert (cluster_env.settings.IMAGES_DIR / "qemu/up/hda.qcow2").read_bytes() == payload
        template = cluster_env.settings.USER_TEMPLATES_DIR / "sample.yml"
        template.write_bytes(b"agent-local template")
        entries = artifacts.manifest([("templates", "sample.yml")], immutable=True)
        assert agent.sync_artifacts(entries) == 0
        with pytest.raises(ClusterError) as conflict:
            agent._request(
                "PUT", "/artifacts/templates",
                params={"path": "sample.yml", "sha256": hashlib.sha256(b"edited template").hexdigest(),
                        "immutable": "true"},
                content=iter([b"edited template"]),
            )
        assert conflict.value.reason == "artifact_conflict"
        assert template.read_bytes() == b"agent-local template"
        with pytest.raises(ClusterError) as rejected:
            agent._request(
                "PUT", "/artifacts/images", params={"path": "../x", "sha256": digest},
                content=iter([b"x"]),
            )
        assert rejected.value.reason == "invalid_request"
        # Another host id: the certificate does not name it.
        with pytest.raises(HostUnreachable):
            RemoteAgent("other", "127.0.0.1", config["port"], context).status()
        url = f"https://127.0.0.1:{config['port']}/v1/status"
        sni = {"sni_hostname": pki.agent_server_name(HOST_ID)}
        anonymous = ssl.create_default_context(cafile=str(authority.ca_cert_path))
        # A different agent's certificate is not valid for client authentication.
        other = tmp_path / "other"
        _issue(other, authority, "33333333-3333-3333-3333-333333333333")
        impostor = ssl.create_default_context(cafile=str(authority.ca_cert_path))
        impostor.load_cert_chain(other / "agent.crt", other / "agent.key")
        for bad in (anonymous, impostor):
            with pytest.raises((httpx.HTTPError, OSError)):
                with httpx.Client(verify=bad, trust_env=False) as client:
                    client.get(url, headers={"X-Nova-Host-Id": HOST_ID}, extensions=sni)
        with httpx.Client(verify=context, trust_env=False) as client:
            assert client.get(url, headers={"X-Nova-Host-Id": "x"}, extensions=sni).status_code == 403

        async def connect(node_id=1):
            return await tunnel_connect(
                "127.0.0.1", config["tunnel_port"], context, pki.agent_server_name(HOST_ID),
                {"lab_id": LAB_ID, "node_id": node_id},
            )

        port = console_relay.ensure(("test", config["port"]), "127.0.0.1", connect)
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            client.sendall(b"hello")
            received = b""
            while len(received) < 12:
                chunk = client.recv(64)
                assert chunk
                received += chunk
        assert received == b"banner hello"
        console_relay.close(("test",))
        with pytest.raises(OSError, match="not running"):
            asyncio.run(connect(2))
    echo.close()


def test_agent_tunnel_reaches_only_the_ports_a_nodes_runtime_owns(cluster_env, monkeypatch, tmp_path):
    authority = cluster_registry.pki()
    directory = tmp_path / "agent"
    _issue(directory, authority, HOST_ID)

    def listener(banner: bytes) -> socket.socket:
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen()

        def serve():
            while True:
                try:
                    connection, _ = server.accept()
                except OSError:
                    return
                with connection:
                    connection.sendall(banner)

        threading.Thread(target=serve, daemon=True).start()
        return server

    console, forward, stranger = listener(b"console"), listener(b"forward"), listener(b"stranger")
    monkeypatch.setattr(AgentCore, "status", lambda self: {"ok": True})
    monkeypatch.setattr(AgentCore, "query", lambda self, name, lab_id, node_id, args: {
        "port": console.getsockname()[1],
        "port_forwards": [{"id": "web", "protocol": "tcp", "host_port": forward.getsockname()[1]}],
    })
    config = {"host_id": HOST_ID, "listen": "127.0.0.1", "port": _free_port(), "tunnel_port": _free_port()}

    with _Server(lambda ready, stop: cluster_agent.serve(config, directory, ready, stop)):
        context = authority.client_context()

        async def banner(**request):
            reader, _writer = await tunnel_connect(
                "127.0.0.1", config["tunnel_port"], context, pki.agent_server_name(HOST_ID),
                {"lab_id": LAB_ID, "node_id": 1, **request},
            )
            return await asyncio.wait_for(reader.readline(), 5)

        assert asyncio.run(banner()) == b"console"
        assert asyncio.run(banner(forward="web")) == b"forward"
        with pytest.raises(OSError, match="unknown port forward"):
            asyncio.run(banner(forward="stranger"))
    for server in (console, forward, stranger):
        server.close()


def test_a_remote_nodes_tcp_forwards_become_ports_on_the_controller(monkeypatch):
    monkeypatch.setattr(cluster_registry, "hosts", {HOST_ID: {"id": HOST_ID, "address": "10.0.0.5", "tunnel_port": 8443}})
    monkeypatch.setattr(cluster_registry, "target", lambda entry: HOST_ID)
    monkeypatch.setattr(cluster_registry, "pki", lambda: SimpleNamespace(client_context=lambda: None))
    monkeypatch.setattr(cluster_registry, "query", lambda name, entry, **args: {
        "console": "ssh", "host": "127.0.0.1", "port": 20001,
        "port_forwards": [
            {"id": "console-primary", "protocol": "tcp", "host_port": 20001, "console_role": "primary", "mode": "proxy"},
            {"id": "web", "protocol": "tcp", "host_port": 40001, "console_role": None, "mode": "proxy"},
            {"id": "dns", "protocol": "udp", "host_port": 40002, "console_role": None, "mode": "proxy"},
        ],
    })
    relays = {}

    def ensure(key, bind, connector):
        return relays.setdefault((key, bind), 30001 + len(relays))

    monkeypatch.setattr("app.services.cluster.registry.console_relay.ensure", ensure)
    node = {"lab_id": LAB_ID, "node_id": 7}

    console = cluster_registry.console({}, node, "primary")

    assert list(relays) == [
        ((LAB_ID, 7, "primary", HOST_ID, "127.0.0.1"), "127.0.0.1"),
        ((LAB_ID, 7, "forward", "web", HOST_ID, "127.0.0.1"), "127.0.0.1"),
    ]
    assert console["port"] == 30001
    assert console["port_forwards"] == [
        {
            "id": "console-primary", "protocol": "tcp", "host_port": 20001, "console_role": "primary",
            "mode": "proxy", "host": "127.0.0.1", "port": 30001,
        },
        {
            "id": "web", "protocol": "tcp", "host_port": 40001, "console_role": None,
            "mode": "proxy", "host": "127.0.0.1", "port": 30002,
        },
        {"id": "dns", "protocol": "udp", "host_port": 40002, "console_role": None, "mode": "proxy"},
    ]


def test_fencing_one_node_keeps_the_mirrored_lab_of_its_running_siblings(
    cluster_env, runtime, monkeypatch,
):
    def console(self, lab, node_id, mode="primary"):
        return {"node_id": node_id, "name": self._node_data(lab, node_id)["name"], "port": 1}

    monkeypatch.setattr(NodeRuntimeService, "console_info", console)
    core = AgentCore(mirror_labs=True)
    lab = {"id": LAB_ID, "nodes": {"1": node(1), "2": node(2)}}
    for node_id in (1, 2):
        core.execute({"operation_id": f"op-{node_id}", "revision": 1, "action": "start",
                      "lab": lab, "node_id": node_id})
    cluster_registry.put({
        "lab_id": LAB_ID, "node_id": 1, "host_id": HOST_ID, "state": "unknown", "kind": "qemu",
        "revision": 1, "link_digest": "observed",
    })
    monkeypatch.setattr(cluster_registry, "agent", lambda _host_id: core)
    cluster_service._fence(HOST_ID, cluster_registry.get(LAB_ID, 1))
    assert runtime["running"] == {2}
    assert core.query("console", LAB_ID, 2, {})["name"] == "n2"
    assert set(core.load_lab(LAB_ID)["nodes"]) == {"1", "2"}


def test_a_reset_agent_cannot_prove_a_known_node_stopped(cluster_env, runtime):
    stop = {**request("op-1", 5, "stop"), "expect_known": True}
    result = AgentCore(mirror_labs=True).execute(stop)
    assert (result["state"], result["running"], result["reason"]) == (
        "failed", None, "host_unknown_state",
    )
    # Asking again must not turn the refused request into knowledge.
    again = AgentCore(mirror_labs=True).execute({**stop, "operation_id": "op-again", "revision": 7})
    assert again["running"] is None
    assert AgentCore(mirror_labs=True).inventory() == []
    # A request that never reached the host can still be fenced.
    fenced = AgentCore(mirror_labs=True).execute(
        {**request("op-2", 6, "stop"), "lab": {"id": "other", "nodes": {}}, "expect_known": False}
    )
    assert fenced["running"] is False


def test_inventory_proves_stops_from_the_journal_and_admits_failed_probes(
    cluster_env, runtime, monkeypatch,
):
    core = AgentCore(mirror_labs=False)
    assert core.inventory() == []
    core.execute(request("op-1", 1))
    core.execute(request("op-2", 2, "stop"))
    assert core.inventory() == [{"lab_id": LAB_ID, "node_id": 1, "running": False}]
    record = {"lab_id": LAB_ID, "node_id": 1, "kind": "docker", "container_name": "c"}
    monkeypatch.setattr(NodeRuntimeService, "_runtime_record",
                        lambda self, *a, include_stopped=False, **k: record if include_stopped else None)
    # The container runtime does not answer: neither running nor stopped.
    monkeypatch.setattr(NodeRuntimeService, "_quota_runtime_liveness", lambda self, item: None)
    assert core.inventory()[0]["running"] is None


def test_the_cluster_authority_is_created_once_and_never_silently_replaced(cluster_env):
    directory = cluster_env.tmp / "authority"
    with ThreadPoolExecutor(4) as pool:
        pems = set(pool.map(lambda _: pki.ControllerPki(directory).ca_pem(), range(4)))
    assert len(pems) == 1
    pki.ControllerPki(directory).client_context()
    (directory / "ca.key").unlink()
    with pytest.raises(ClusterError) as caught:
        pki.ControllerPki(directory, may_create_ca=False).client_context()
    assert caught.value.reason == "ca_unavailable"
    assert (directory / "ca.crt").read_bytes() in pems


def test_enrollment_reads_its_token_from_standard_input(monkeypatch):
    seen = []
    # ``main`` sets this for the agent process; keep it out of later tests.
    monkeypatch.setenv("NOVA_VE_AGENT_MODE", "true")
    monkeypatch.setattr(cluster_agent, "enroll", lambda args: seen.append(args.token))
    monkeypatch.setattr(sys, "stdin", io.StringIO("id.secret\n"))
    cluster_agent.main(["enroll", "--controller", "http://c", "--ca-fingerprint", "ab", "--token-stdin"])
    assert seen == ["id.secret"]


def test_agent_replugs_a_docker_interface_with_its_mac():
    """A re-plug on a worker host keeps the MAC the node started with."""
    attached = []
    wanted = {"interface_index": 1, "network_id": 2, "bridge_name": "br", "mac": "aa:bb:cc:00:00:01"}
    node_runtime = SimpleNamespace(
        _runtime_record=lambda _lab_id, _node_id: {"kind": "docker", "interface_attachments": []},
        _node_data=lambda _lab, _node_id: {},
        _docker_attachments=lambda _lab, _node: [wanted],
        _ensure_attachment_bridges=lambda _lab, _attachments: None,
        attach_docker_interface=lambda *args, **kwargs: attached.append((args, kwargs)),
    )

    result = AgentCore._reconcile_links(None, node_runtime, {}, "lab", 1)

    assert result == {"attached": [1], "detached": []}
    assert attached == [(("lab", 1, 2, 1), {"bridge_name": "br", "planned_mac": "aa:bb:cc:00:00:01"})]
