# SPDX-License-Identifier: Apache-2.0
"""Runtime lifecycle, recovery, QEMU/network wiring, and cluster tests for wireless domains."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import psutil
import pytest

from app.services import host_net
from app.services.cluster.agent_core import AgentCore
from app.services.cluster.protocol import ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import ClusterService
from app.services.network_service import NetworkService
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from app.services.runtime import wifi_domain, wifi_wasm
from app.services.runtime_mutex import runtime_mutex
from tests.conftest import _stub_host_net_for_qemu_start


_ETHERNET_CODEC = {
    "kind": "ethernet",
    "format": "test-radio",
    "ethertype": 0x88B5,
    "header_length": 14,
    "frequency": {"source": "endpoint"},
    "check_beacon": False,
}


@pytest.fixture(autouse=True)
def _reset_node_runtime():
    NodeRuntimeService.reset_registry()
    NodeRuntimeService.reset_metrics_cache()
    yield
    NodeRuntimeService.reset_registry()
    NodeRuntimeService.reset_metrics_cache()


@pytest.fixture
def wifi_env(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="nv-") as td:
        root = Path(td)
        tmp_dir = root / "t"
        labs_dir = root / "l"
        images_dir = root / "i"
        templates_dir = root / "tpl"
        tmp_dir.mkdir()
        labs_dir.mkdir()
        images_dir.mkdir()
        (templates_dir / "qemu").mkdir(parents=True)

        id_file = root / "instance_id"
        id_file.write_text("inst-test-01\n", encoding="utf-8")
        monkeypatch.setenv("NOVA_VE_INSTANCE_ID_FILE", str(id_file))

        settings = SimpleNamespace(
            LABS_DIR=labs_dir,
            IMAGES_DIR=images_dir,
            TMP_DIR=tmp_dir,
            BASE_DATA_DIR=root,
            TEMPLATES_DIR=templates_dir,
            USER_TEMPLATES_DIR=None,
            QEMU_BINARY="qemu-system-x86_64",
            QEMU_IMG_BINARY="qemu-img",
            QEMU_VERSIONS_ROOT="",
            DOCKER_HOST="unix:///var/run/docker.sock",
            EXTERNAL_CONSOLE_HOST="",
        )
        monkeypatch.setattr("app.config.get_settings", lambda: settings)
        monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: settings)
        monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
        monkeypatch.setattr("app.services.lab_service.get_settings", lambda: settings)
        monkeypatch.setattr("app.services.wireless._base_dir", lambda: root)

        for name in ("wlan-native", "wlan-eth", "wlan-configurable"):
            native = name == "wlan-native"
            reference = "builtin:vwifi-ath9k@1" if native else "template:radio@1"
            endpoint = {"id": "radio0", "profile": reference, "role": "ap"}
            if not native:
                endpoint["interface_index"] = 2
                if name == "wlan-configurable":
                    role = {
                        "inputs": ["ssid", "channel", "security", "psk"],
                        "seed": {"renderer": "files", "trigger": "ssid", "files": {"radio.json": "radio.json"}},
                    }
                else:
                    role = {"inputs": [], "seed": {"renderer": "none"}}
                profiles = templates_dir / "qemu" / name / "wireless_profiles"
                profiles.mkdir(parents=True)
                (profiles / "radio@1.json").write_text(
                    json.dumps({
                        "attachment": "ethernet", "transport": "ethernet", "receive": "fixed",
                        "default_frequency": 2412, "codec": _ETHERNET_CODEC, "roles": {"ap": role},
                    }),
                    encoding="utf-8",
                )
                if name == "wlan-configurable":
                    (profiles / "radio.json").write_text(
                        json.dumps({field: f"${{{field}}}" for field in role["inputs"]}),
                        encoding="utf-8",
                    )
            (templates_dir / "qemu" / f"{name}.yml").write_text(
                json.dumps({
                    "type": "qemu", "name": name, "ethernet": 1 if native else 3,
                    "extras": {"wireless_endpoints": [endpoint]},
                }),
                encoding="utf-8",
            )
        yield settings


def _make_lab(
    lab_id: str = "lab-w1",
    *,
    domain_id: str = "dom1",
    domain_name: str = "Office",
    mode: str = "fixed",
    revision: int = 1,
    node_ids: tuple[int, ...] = (7, 8),
    template: str = "wlan-eth",
) -> dict:
    nodes = {}
    members = []
    for idx, nid in enumerate(node_ids):
        nodes[str(nid)] = {
            "id": nid,
            "name": f"node-{nid}",
            "type": "qemu",
            "template": template,
            "image": "wlan-img",
            "ethernet": 1 if template == "wlan-native" else 3,
            "left": 100 + idx * 50,
            "top": 200,
        }
        if idx:
            nodes[str(nid)]["firstmac"] = f"52:54:00:00:{idx:02x}:00"
        members.append({"node_id": nid, "endpoint": "radio0"})
    return {
        "schema": 2,
        "id": lab_id,
        "meta": {"name": lab_id, "revision": revision},
        "nodes": nodes,
        "networks": {},
        "links": [],
        "wireless_domains": [
            {
                "id": domain_id,
                "name": domain_name,
                "mode": mode,
                "meters_per_unit": 0.1,
                "members": members,
            }
        ],
    }


class _FakeWorkerProcess:
    """In-process UNIX socket worker simulating the netns-isolated worker."""

    def __init__(self, ctrl_sock: Path, ns: str, server_pid: int, worker_pid: int) -> None:
        self.ctrl_sock = ctrl_sock
        self.ns = ns
        self.server_pid = server_pid
        self.worker_pid = worker_pid
        self.endpoints: dict[str, dict] = {}
        self.applied_states: list[dict] = []
        self.last_revision: int | None = None
        self.fail_join_nodes: set[int] = set()
        self.fail_apply = False
        self.alive = True
        self._stop = False
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        ctrl_sock.parent.mkdir(parents=True, exist_ok=True)
        ctrl_sock.unlink(missing_ok=True)
        self._srv.bind(str(ctrl_sock))
        self._srv.listen(16)
        self._srv.settimeout(0.05)

    def serve_forever_in_thread(self):
        import threading

        def _loop():
            while not self._stop:
                try:
                    conn, _ = self._srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    raw = b""
                    while not raw.endswith(b"\n"):
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        raw += chunk
                    if not raw:
                        continue
                    req = json.loads(raw.decode("utf-8"))
                    resp = self._dispatch(req)
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

        thread = threading.Thread(target=_loop, daemon=True)
        thread.start()
        return thread

    def _dispatch(self, req: dict) -> dict:
        op = req.get("op")
        if op == "ping":
            return {
                "ok": True,
                "protocol": "nova-v1",
                "ns": self.ns,
                "server_pid": self.server_pid,
                "revision": self.last_revision,
                "endpoints": sorted(self.endpoints),
            }
        if op == "join":
            nid = int(req["node_id"])
            if nid in self.fail_join_nodes:
                return {"ok": False, "error": f"simulated join failure for node {nid}"}
            for ep in req["endpoints"]:
                self.endpoints[ep["key"]] = ep
            state = req.get("state")
            if state is not None:
                rev = int(state["revision"])
                if self.last_revision is None or rev >= self.last_revision:
                    self.last_revision = rev
                    self.applied_states.append(state)
            return {"ok": True}
        if op == "leave":
            nid = int(req["node_id"])
            prefix = f"{nid}:"
            for k in [k for k in self.endpoints if k.startswith(prefix)]:
                self.endpoints.pop(k, None)
            return {"ok": True, "remaining": len(self.endpoints)}
        if op == "apply":
            state = req["state"]
            rev = int(state["revision"])
            if self.last_revision is not None and rev < self.last_revision:
                return {"ok": False, "stale": True, "error": "stale"}
            if self.fail_apply:
                return {"ok": False, "error": "wireless medium apply failed"}
            self.last_revision = rev
            self.applied_states.append(state)
            status = {
                k: {
                    "transport": True,
                    "frames": 2,
                    "signal_dbm": -45,
                    "last_frame_at": 1700000000.0,
                    "revision": rev,
                }
                for k in self.endpoints
            }
            return {"ok": True, "revision": self.last_revision, "status": status}
        if op == "status":
            status = {
                k: {
                    "transport": True,
                    "frames": 2,
                    "signal_dbm": -45,
                    "last_frame_at": 1700000000.0,
                    "revision": self.last_revision,
                }
                for k in self.endpoints
            }
            return {"ok": True, "revision": self.last_revision, "status": status}
        if op == "shutdown":
            return {"ok": True}
        return {"ok": False, "error": f"unknown op {op}"}

    def close(self) -> None:
        self._stop = True
        self.alive = False
        try:
            self._srv.close()
        except OSError:
            pass
        self.ctrl_sock.unlink(missing_ok=True)


def _install_fake_domain_cluster(wifi_env, monkeypatch):
    """Stub host_net.wifi_domain_start/stop and process verification with opaque ctrl_sock."""
    workers: dict[tuple[str, str], _FakeWorkerProcess] = {}
    start_calls: list[tuple[str, str]] = []
    stop_calls: list[tuple[str, str]] = []
    next_pid = [50000]

    def fake_start(lab_id: str, domain_id: str) -> dict:
        start_calls.append((lab_id, domain_id))
        ns = host_net.wifi_netns_name(lab_id, domain_id)
        ctrl_sock = wifi_env.TMP_DIR / "run-wifi" / ns / "ctrl.sock"
        spid = next_pid[0]
        wpid = spid + 1
        next_pid[0] += 10
        worker = _FakeWorkerProcess(ctrl_sock, ns, spid, wpid)
        worker.serve_forever_in_thread()
        workers[(lab_id, domain_id)] = worker
        return {"ns": ns, "ctrl_sock": str(ctrl_sock), "server_pid": spid, "worker_pid": wpid}

    def fake_stop(lab_id: str, domain_id: str) -> None:
        stop_calls.append((lab_id, domain_id))
        worker = workers.pop((lab_id, domain_id), None)
        if worker is not None:
            worker.close()

    def fake_alive(state: dict) -> bool:
        key = (state["lab_id"], state["domain_id"])
        worker = workers.get(key)
        return (
            worker is not None
            and worker.alive
            and state.get("worker_pid") == worker.worker_pid
            and state.get("server_pid") == worker.server_pid
        )

    monkeypatch.setattr("app.services.host_net.wifi_domain_start", fake_start)
    monkeypatch.setattr("app.services.host_net.wifi_domain_stop", fake_stop)
    verify_peer = wifi_domain.verify_peer_pid
    monkeypatch.setattr(wifi_domain, "verify_peer_pid", lambda sock, _pid: verify_peer(sock, os.getpid()))
    monkeypatch.setattr(wifi_domain, "_process_create_time", lambda pid: 1000.0 if pid else None)
    monkeypatch.setattr(wifi_domain, "_domain_processes_alive", fake_alive)
    monkeypatch.setattr(
        wifi_domain,
        "_verify_process_identity",
        lambda pid, ctime, *, role, **identity: any(
            w.alive
            and ((role == "worker" and pid == w.worker_pid) or (role == "server" and pid == w.server_pid))
            and ctime == 1000.0
            for w in workers.values()
        ),
    )
    return workers, start_calls, stop_calls


# ---------------------------------------------------------------------------
# Integration: lifecycle, concurrency, rollback, isolation, recovery
# ---------------------------------------------------------------------------


def test_integration_concurrent_join_shared_domain_and_ordered_leave(wifi_env, monkeypatch) -> None:
    """Integration: concurrent starts share one worker with private 0700 state and distinct sockets."""
    workers, start_calls, stop_calls = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab = _make_lab("lab-conc")
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(wifi_domain.join_domain, lab, 7)
            f2 = pool.submit(wifi_domain.join_domain, lab, 8)
            one = f1.result(timeout=5)
            two = f2.result(timeout=5)

        assert one["domain_id"] == two["domain_id"] == "dom1"
        assert one["pid"] == two["pid"]
        assert one["ctrl_sock"] == two["ctrl_sock"]
        assert one["socket"] != two["socket"]
        assert Path(one["ctrl_sock"]).is_socket()
        assert len(start_calls) == 1
        assert (stat.S_IMODE((wifi_env.TMP_DIR / "wifi").stat().st_mode)) == 0o700

        wifi_domain.leave_domain(one)
        assert Path(two["ctrl_sock"]).is_socket()
        assert stop_calls == []

        # Idempotent repeat on already-left node does not disturb node 8.
        wifi_domain.leave_domain(one)
        assert Path(two["ctrl_sock"]).is_socket()

        wifi_domain.leave_domain(two)
        assert not Path(two["ctrl_sock"]).exists()
        assert stop_calls == [("lab-conc", "dom1")]
    finally:
        for w in list(workers.values()):
            w.close()


def test_first_join_failure_rolls_back_newly_started_domain(wifi_env, monkeypatch) -> None:
    """Integration: failure on first member join tears down the newly started domain."""
    workers, start_calls, stop_calls = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab = _make_lab("lab-fail1")

    orig_start = host_net.wifi_domain_start

    def start_and_fail_join(lab_id: str, domain_id: str) -> dict:
        info = orig_start(lab_id, domain_id)
        workers[(lab_id, domain_id)].fail_join_nodes.add(7)
        return info

    monkeypatch.setattr("app.services.host_net.wifi_domain_start", start_and_fail_join)
    try:
        with pytest.raises(RuntimeError, match="simulated join failure"):
            wifi_domain.join_domain(lab, 7)

        assert len(start_calls) == 1
        assert stop_calls == [("lab-fail1", "dom1")]
        assert wifi_domain._all_domain_states() == []
    finally:
        for w in list(workers.values()):
            w.close()


def test_integration_second_node_failure_keeps_first_member_alive(wifi_env, monkeypatch) -> None:
    """Integration: failure on second node join rolls back only the failing node."""
    workers, _starts, stop_calls = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab = _make_lab("lab-fail2")
    try:
        one = wifi_domain.join_domain(lab, 7)
        worker = workers[("lab-fail2", "dom1")]
        worker.fail_join_nodes.add(8)

        with pytest.raises(RuntimeError, match="simulated join failure"):
            wifi_domain.join_domain(lab, 8)

        assert Path(one["ctrl_sock"]).is_socket()
        assert stop_calls == []
        assert set(worker.endpoints) == {"7:radio0"}

        wifi_domain.leave_domain(one)
        assert not Path(one["ctrl_sock"]).exists()
        assert stop_calls == [("lab-fail2", "dom1")]
    finally:
        for w in list(workers.values()):
            w.close()


def test_leave_domain_retains_state_when_helper_stop_fails(wifi_env, monkeypatch) -> None:
    """Integration: ownership state is retained if wifi_domain_stop fails."""
    workers, _starts, _stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab = _make_lab("lab-retain", node_ids=(7,))
    try:
        rt = wifi_domain.join_domain(lab, 7)
        monkeypatch.setattr(
            "app.services.host_net.wifi_domain_stop",
            Mock(side_effect=host_net.HostNetError(f"refused uncertain pid in {rt['ctrl_sock']}")),
        )
        with pytest.raises(host_net.HostNetError, match="refused uncertain pid"):
            wifi_domain.leave_domain(rt)

        retained = wifi_domain._read_state_readonly("lab-retain", "dom1")
        assert retained is not None
        assert retained["cleanup_pending"] is True
        assert retained["last_error"] == "Wireless domain teardown failed"
        assert wifi_domain.domain_status(lab)["7:radio0"]["error"] == "Wireless domain teardown failed"
    finally:
        for w in list(workers.values()):
            w.close()


def test_integration_same_domain_name_isolated_across_labs(wifi_env, monkeypatch) -> None:
    """Integration: identical domain ID and name in two labs stay isolated on start and cleanup."""
    workers, _starts, stop_calls = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab_a = _make_lab("lab-alpha", domain_id="shared", domain_name="SharedWLAN")
    lab_b = _make_lab("lab-beta", domain_id="shared", domain_name="SharedWLAN")
    try:
        rt_a = wifi_domain.join_domain(lab_a, 7)
        rt_b = wifi_domain.join_domain(lab_b, 7)
        assert rt_a["netns"] != rt_b["netns"]
        assert rt_a["ctrl_sock"] != rt_b["ctrl_sock"]
        assert rt_a["socket"] != rt_b["socket"]
        assert rt_a["pid"] != rt_b["pid"]

        wifi_domain.cleanup_lab(lab_a)
        assert not Path(rt_a["ctrl_sock"]).exists()
        assert Path(rt_b["ctrl_sock"]).is_socket()
        assert ("lab-alpha", "shared") in stop_calls
        assert ("lab-beta", "shared") not in stop_calls

        wifi_domain.leave_domain(rt_b)
    finally:
        for w in list(workers.values()):
            w.close()


def test_heartbeat_defers_inflight_launch_and_refreshes_live_members_after_it_finishes(wifi_env, monkeypatch):
    workers, _starts, stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab_id = "lab-inflight"
    lab = _make_lab(lab_id, node_ids=(7,))
    joined = threading.Event()
    release = threading.Event()
    records = wifi_env.TMP_DIR / "node-runtime"
    records.mkdir()

    def launch():
        with runtime_mutex.acquire_node_sync(lab_id, 7, timeout=0):
            radio = wifi_domain.join_domain(lab, 7)
            joined.set()
            if not release.wait(2):
                raise TimeoutError("test did not release QEMU launch")
            runtime = {
                "lab_id": lab_id, "node_id": 7, "kind": "qemu",
                "pid": os.getpid(), "pid_create_time": psutil.Process().create_time(), "wireless": radio,
            }
            (records / f"{lab_id}-7.json").write_text(json.dumps(runtime))

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            start = pool.submit(launch)
            try:
                assert joined.wait(2)
                assert wifi_domain.recover_active_domains()["skipped"] == 1
                assert wifi_domain.domain_status(lab)["7:radio0"]["transport"]
                assert not stops

                read_live = wifi_domain._live_qemu_endpoints_for_lab

                def cached_live_before_launch_completed(lid):
                    live = read_live(lid)
                    if not release.is_set():
                        release.set()
                        start.result(timeout=2)
                    return live

                monkeypatch.setattr(wifi_domain, "_live_qemu_endpoints_for_lab", cached_live_before_launch_completed)
                assert wifi_domain.recover_active_domains()["adopted"] == 1
                assert not stops
            finally:
                release.set()
                start.result(timeout=2)
    finally:
        for worker in workers.values():
            worker.close()


def test_inactive_wireless_refresh_defers_cleanup_while_node_lock_is_held(wifi_env, monkeypatch):
    workers, _starts, stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab_id = "lab-inflight-refresh"
    lab = _make_lab(lab_id, node_ids=(7,))
    node_locked = threading.Event()
    release = threading.Event()
    records = wifi_env.TMP_DIR / "node-runtime"
    records.mkdir()

    def hold_node():
        with runtime_mutex.acquire_node_sync(lab_id, 7, timeout=0):
            node_locked.set()
            if not release.wait(2):
                raise TimeoutError("test did not release node operation")

    try:
        runtime = {"lab_id": lab_id, "node_id": 7, "kind": "qemu", "wireless": wifi_domain.join_domain(lab, 7)}
        path = records / f"{lab_id}-7.json"
        path.write_text(json.dumps(runtime))
        NodeRuntimeService._registry[f"{lab_id}:7"] = runtime
        with ThreadPoolExecutor(max_workers=1) as pool:
            operation = pool.submit(hold_node)
            try:
                assert node_locked.wait(2)
                NodeRuntimeService._discard_inactive_runtime(runtime, wifi_env)
                assert path.is_file()
                assert not stops
            finally:
                release.set()
                operation.result(timeout=2)
        NodeRuntimeService._discard_inactive_runtime(runtime, wifi_env)
        assert not path.exists()
        assert stops == [(lab_id, "dom1")]
    finally:
        for worker in workers.values():
            worker.close()


def test_domain_status_is_readonly_and_heartbeat_recovers_dead_workers(wifi_env, monkeypatch) -> None:
    """Reliability: domain_status is observation-only; heartbeat recovers dead relays up to 3 tries."""
    workers, start_calls, stop_calls = _install_fake_domain_cluster(wifi_env, monkeypatch)
    monkeypatch.setattr(wifi_domain, "RECOVERY_BACKOFFS_S", (0.01, 0.01, 0.01))
    lab = _make_lab("lab-hb-rec", mode="distance", revision=4, node_ids=(7,))
    (wifi_env.LABS_DIR / "lab-hb-rec.json").write_text(json.dumps(lab), encoding="utf-8")

    rt_dir = wifi_env.TMP_DIR / "node-runtime"
    rt_dir.mkdir(parents=True, exist_ok=True)

    try:
        one = wifi_domain.join_domain(lab, 7)
        rt_rec = {
            "lab_id": "lab-hb-rec",
            "node_id": 7,
            "kind": "qemu",
            "pid": os.getpid(),
            "pid_create_time": psutil.Process(os.getpid()).create_time(),
            "wireless": one,
        }
        (rt_dir / "lab-hb-rec-7.json").write_text(json.dumps(rt_rec), encoding="utf-8")
        old_pid = one["pid"]
        assert len(start_calls) == 1

        # Kill worker; GET domain_status must observe failure without mutating or respawning.
        workers[("lab-hb-rec", "dom1")].close()
        obs = wifi_domain.domain_status(lab)
        assert obs["7:radio0"]["transport"] is False
        assert "not running" in obs["7:radio0"]["error"]
        assert len(start_calls) == 1
        assert stop_calls == []

        # Supervised heartbeat detects live QEMU + dead worker and recovers.
        hb_stats = wifi_domain.recover_active_domains(wifi_env.LABS_DIR)
        assert hb_stats["recovered"] == 1
        assert workers[("lab-hb-rec", "dom1")].worker_pid != old_pid
        assert wifi_domain.domain_status(lab)["7:radio0"]["transport"] is True

        # Exhaust 3 recovery attempts -> marks recovery_exhausted and explicit error.
        workers[("lab-hb-rec", "dom1")].close()
        monkeypatch.setattr(
            "app.services.host_net.wifi_domain_start",
            Mock(side_effect=host_net.HostNetError("vwifi-medium missing")),
        )
        hb_fail = wifi_domain.recover_active_domains(wifi_env.LABS_DIR)
        assert hb_fail["failed"] == 1
        err_status = wifi_domain.domain_status(lab)
        assert err_status["7:radio0"]["transport"] is False
        assert "recovery failed after 3 attempts" in err_status["7:radio0"]["error"]

        # Subsequent heartbeat skips exhausted recovery rather than spinning.
        hb_skip = wifi_domain.recover_active_domains(wifi_env.LABS_DIR)
        assert hb_skip["skipped"] == 1
    finally:
        for w in list(workers.values()):
            w.close()


def test_integration_backend_restart_adopts_live_restores_revision_and_ignores_dead_qemu(
    wifi_env, monkeypatch
) -> None:
    """Integration: startup recovery verifies QEMU liveness and reapplies authoritative revision."""
    workers, _starts, stop_calls = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab = _make_lab("lab-adopt", mode="distance", revision=2, node_ids=(7,))
    try:
        rt = wifi_domain.join_domain(lab, 7)
        # Simulate backend interrupted after lab.json bumped to rev 5 before sync_domains ran.
        lab["meta"]["revision"] = 5
        lab["nodes"]["7"]["left"] = 420
        (wifi_env.LABS_DIR / "lab-adopt.json").write_text(json.dumps(lab), encoding="utf-8")

        state_dir = wifi_env.TMP_DIR / "node-runtime"
        state_dir.mkdir(parents=True, exist_ok=True)
        rt_record = {
            "lab_id": "lab-adopt",
            "node_id": 7,
            "kind": "qemu",
            "pid": os.getpid(),
            "pid_create_time": psutil.Process(os.getpid()).create_time(),
            "wireless": rt,
        }
        (state_dir / "lab-adopt-7.json").write_text(json.dumps(rt_record), encoding="utf-8")
        monkeypatch.setattr("app.services.host_net.sweep_orphan_wifi_netns", lambda _ids: [])

        NodeRuntimeService.reconcile_orphan_qemu()
        worker = workers[("lab-adopt", "dom1")]
        assert worker.last_revision == 5
        assert worker.applied_states[-1]["points"]["7:radio0"] == [420, 200]
        assert stop_calls == []

        # If QEMU pid is dead/recycled on restart, domain is cleaned up rather than adopted.
        rt_record["pid_create_time"] = 1.0
        (state_dir / "lab-adopt-7.json").write_text(json.dumps(rt_record), encoding="utf-8")
        NodeRuntimeService.reset_registry()
        NodeRuntimeService.reconcile_orphan_qemu()
        assert ("lab-adopt", "dom1") in stop_calls
        assert not Path(rt["ctrl_sock"]).exists()
    finally:
        for w in list(workers.values()):
            w.close()


def test_adopting_worker_uses_newest_persisted_revision_when_lab_snapshot_is_late(wifi_env, monkeypatch):
    workers, _starts, stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab = _make_lab("lab-revision", mode="distance", revision=5, node_ids=(7,))
    try:
        lab["nodes"]["7"]["left"] = 900
        runtime = wifi_domain.join_domain(lab, 7)
        worker = workers[("lab-revision", "dom1")]
        worker.last_revision = 2
        stale = _make_lab("lab-revision", mode="distance", revision=3, node_ids=(7,))
        records = wifi_env.TMP_DIR / "node-runtime"
        records.mkdir()
        (records / "lab-revision-7.json").write_text(json.dumps({
            "lab_id": "lab-revision", "node_id": 7, "kind": "qemu",
            "pid": os.getpid(), "pid_create_time": psutil.Process().create_time(), "wireless": runtime,
        }))
        state = wifi_domain._read_state("lab-revision", "dom1")
        result = wifi_domain._reconcile_domain_state_locked(state, lab=stale, force_recovery=False)
        assert result == "adopted"
        assert not stops
        assert worker.applied_states[-1]["points"]["7:radio0"] == [900, 200]
        assert worker.last_revision == 5
    finally:
        for worker in workers.values():
            worker.close()


def test_process_identity_verification_rejects_recycled_pid_and_wrong_cmdline(monkeypatch) -> None:
    """Unit: real _verify_process_identity fails closed on create_time drift or cmdline mismatch."""
    real_proc = psutil.Process(os.getpid())
    assert not wifi_domain._verify_process_identity(
        os.getpid(), real_proc.create_time() - 50.0, role="worker", ns="nve-0000-w11112222"
    )
    assert not wifi_domain._verify_process_identity(
        os.getpid(), real_proc.create_time(), role="worker", ns="nve-0000-w11112222"
    )
    assert not wifi_domain._verify_process_identity(
        os.getpid(), real_proc.create_time(), role="server", ns="nve-0000-w11112222"
    )

    fake_proc = Mock()
    fake_proc.is_running.return_value = True
    fake_proc.status.return_value = psutil.STATUS_RUNNING
    fake_proc.create_time.return_value = 1234.5
    fake_proc.cmdline.return_value = [
        "/usr/bin/python3",
        "-m",
        "app.services.runtime.wifi_domain",
        "--worker",
        "--ns",
        "nve-aaaa-wbbbbcccc",
    ]
    monkeypatch.setattr(psutil, "Process", lambda _pid: fake_proc)
    assert wifi_domain._verify_process_identity(
        99999, 1234.5, role="worker", ns="nve-aaaa-wbbbbcccc"
    )
    assert not wifi_domain._verify_process_identity(
        99999, 1234.5, role="worker", ns="nve-aaaa-wdddddddd"
    )
    assert not wifi_domain._verify_process_identity(
        99999, 1234.4, role="worker", ns="nve-aaaa-wbbbbcccc"
    )


def test_domain_record_without_protocol_cannot_be_adopted_or_replayed(wifi_env, monkeypatch):
    monkeypatch.setattr(wifi_domain, "_verify_process_identity", Mock(return_value=True))
    old = {
        "lab_id": "lab-old", "domain_id": "radio", "ns": "old",
        "worker_pid": 4401, "server_pid": 4402, "ctrl_sock": "/irrelevant/ctrl.sock",
        "members": {"7:radio0": {"node_id": 7}},
    }
    assert not wifi_domain._domain_processes_alive(old)
    launch = Mock()
    monkeypatch.setattr(host_net, "wifi_domain_start", launch)
    with pytest.raises(RuntimeError, match="unsupported wireless domain protocol"):
        wifi_domain._recover_domain_locked(old)
    launch.assert_not_called()


def test_recovery_refuses_a_persisted_endpoint_with_an_unsupported_attachment(monkeypatch):
    launch, stop = Mock(), Mock()
    monkeypatch.setattr(host_net, "wifi_domain_start", launch)
    monkeypatch.setattr(host_net, "wifi_domain_stop", stop)
    state = {
        "protocol": "nova-v1", "lab_id": "lab-unsupported", "domain_id": "radio",
        "members": {"7:radio0": {"node_id": 7, "attachment": "example-radio", "transport": "example-radio"}},
    }

    with pytest.raises(RuntimeError, match="unsupported endpoint attachment"):
        wifi_domain._recover_domain_locked(state)
    launch.assert_not_called()
    stop.assert_not_called()


def test_worker_and_adapter_import_under_the_isolated_launch_options():
    result = subprocess.run(
        [
            sys.executable, "-B", "-P", "-S", "-c",
            "import sys; from app.services.runtime import wifi_domain, wifi_adapter; "
            "assert 'app.config' not in sys.modules and 'yaml' not in sys.modules",
        ],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr


def test_stale_runtime_leave_keeps_replacement_endpoint_in_shared_domain(wifi_env, monkeypatch):
    workers, _starts, stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab = _make_lab("lab-stale-leave")
    try:
        old = wifi_domain.join_domain(lab, 7)
        other = wifi_domain.join_domain(lab, 8)
        retry = wifi_domain.join_domain(lab, 7, join_id=old["join_id"])
        assert retry["join_id"] == old["join_id"]
        records = wifi_env.TMP_DIR / "node-runtime"
        records.mkdir()
        (records / "lab-stale-leave-7.json").write_text(json.dumps({
            "lab_id": "lab-stale-leave", "node_id": 7, "kind": "qemu",
            "pid": os.getpid(), "pid_create_time": 1.0, "wireless": old,
        }))
        replacement = wifi_domain.join_domain(lab, 7)
        assert replacement["pid"] == old["pid"]
        assert replacement["join_id"] != old["join_id"]
        wifi_domain.leave_domain(old)
        worker = workers[("lab-stale-leave", "dom1")]
        assert set(worker.endpoints) == {"7:radio0", "8:radio0"}
        assert not stops
        wifi_domain.leave_domain(replacement)
        wifi_domain.leave_domain(other)
        assert stops == [("lab-stale-leave", "dom1")]
    finally:
        for worker in workers.values():
            worker.close()


def test_public_status_hides_missing_worker_socket_path(wifi_env, monkeypatch):
    workers, _starts, _stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab = _make_lab("lab-private-diagnostics", node_ids=(7,))
    try:
        runtime = wifi_domain.join_domain(lab, 7)
        Path(runtime["ctrl_sock"]).unlink()
        entry = wifi_domain.domain_status(lab)["7:radio0"]
        assert entry["transport"] is False
        assert entry["error"] == "Wireless worker status unavailable"
    finally:
        for worker in workers.values():
            worker.close()


def test_worker_status_bounds_diagnostics_and_ignores_non_finite_time(wifi_env):
    worker = wifi_domain._DomainWorker(
        ns="test", lab_id="lab", domain_id="radio",
        ctrl_sock=wifi_env.TMP_DIR / "ctrl.sock", server_pid=4021,
    )
    worker.endpoints["7:radio0"] = {}
    worker.stats["7:radio0"] = {
        "frames": 10**30, "transport": True, "last_frame_at": float("inf"), "error": "x" * 4096,
    }
    payload = json.loads(json.dumps(worker._status_payload(), allow_nan=False))
    status = payload["7:radio0"]
    assert status["transport"] and status["frames"] == 2**64 - 1
    assert "last_frame_at" not in status
    assert 0 < len(status["error"]) < 4096


def test_socket_cleanup_preserves_non_socket_entries(wifi_env):
    directory = wifi_domain._node_socket_dir("lab-foreign", 7)
    path = directory / "radio0.sock"
    path.write_text("not ours")
    with pytest.raises(OSError, match="non-socket"):
        wifi_domain._unlink_non_symlink(path)
    assert path.read_text() == "not ours"


@pytest.mark.asyncio
async def test_worker_does_not_replace_an_existing_control_socket(wifi_env, monkeypatch):
    path = wifi_env.TMP_DIR / "ctrl.sock"
    worker = wifi_domain._DomainWorker(
        ns="test", lab_id="lab", domain_id="radio", ctrl_sock=path, server_pid=4021,
    )
    monkeypatch.setattr(worker, "_server_alive", Mock(return_value=True))
    monkeypatch.setattr(worker.medium, "check_version", AsyncMock())
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as owner:
        owner.bind(str(path))
        owner.listen()
        with pytest.raises(OSError):
            await worker.run()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.connect(str(path))
        accepted, _ = owner.accept()
        accepted.close()


def test_join_uses_the_launch_profile_snapshot(wifi_env, monkeypatch):
    from app.services import wireless

    workers, _starts, _stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab = _make_lab("lab-snapshot", node_ids=(7,))
    snapshot = wireless.members(lab, 7)
    monkeypatch.setattr(
        wireless, "members",
        lambda *_args: [{**snapshot[0], "profile_digest": "f" * 64}],
    )
    try:
        runtime = wifi_domain.join_domain(lab, 7, members=snapshot)
        worker = workers[("lab-snapshot", "dom1")]
        assert worker.endpoints["7:radio0"]["profile_digest"] == snapshot[0]["profile_digest"]
        assert runtime["endpoints"][0]["profile_digest"] == snapshot[0]["profile_digest"]
    finally:
        for worker in workers.values():
            worker.close()


def test_live_endpoint_cannot_be_reattached_with_a_changed_profile(wifi_env, monkeypatch):
    workers, _starts, stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab = _make_lab("lab-reattach", node_ids=(7,))
    try:
        first = wifi_domain.join_domain(lab, 7)
        records = wifi_env.TMP_DIR / "node-runtime"
        records.mkdir()
        (records / "lab-reattach-7.json").write_text(json.dumps({
            "lab_id": "lab-reattach", "node_id": 7, "kind": "qemu",
            "pid": os.getpid(), "pid_create_time": psutil.Process().create_time(), "wireless": first,
        }))
        assert first["endpoints"][0]["profile"] == "template:radio@1"
        assert first["endpoints"][0]["codec"] == _ETHERNET_CODEC
        from app.services import wireless
        resolve = wireless.members

        def modified(*args):
            return [{**member, "profile_digest": "f" * 64} for member in resolve(*args)]

        monkeypatch.setattr(wireless, "members", modified)
        with pytest.raises(RuntimeError, match="reattach"):
            wifi_domain.join_domain(lab, 7)
        assert not stops
        assert set(workers[("lab-reattach", "dom1")].endpoints) == {"7:radio0"}
        assert wifi_domain.domain_status(lab)["7:radio0"]["transport"]
    finally:
        for worker in workers.values():
            worker.close()


@pytest.fixture
def wasm_serial_lab(wifi_env):
    # (module (memory (export "memory") 1 1)
    #   (func (export "buffer") (result i32) i32.const 0)
    #   (func (export "event") (param i32 i32 i32) (result i32) i32.const 0))
    module = bytes.fromhex(
        "0061736d01000000010c026000017f60037f7f7f017f0303020001050401010101"
        "071b03066d656d6f72790200066275666665720000056576656e740001"
        "0a0b02040041000b040041000b"
    )
    template_dir = wifi_env.TEMPLATES_DIR / "qemu"
    (template_dir / "wlan-serial.yml").write_text(json.dumps({
        "type": "qemu", "name": "wlan-serial", "ethernet": 3,
        "extras": {"wireless_endpoints": [{"id": "radio0", "profile": "template:radio@1", "role": "ap"}]},
    }))
    profiles = template_dir / "wlan-serial" / "wireless_profiles"
    profiles.mkdir(parents=True)
    (profiles / "radio@1.json").write_text(json.dumps({
        "attachment": "virtio-serial", "transport": "wasm", "receive": "guest",
        "codec": {"kind": "wasm", "abi": 1, "module": "radio.wasm", "ports": ["control", "frames"]},
        "roles": {"ap": {"inputs": [], "seed": {"renderer": "none"}}},
    }))
    source = profiles / "radio.wasm"
    source.write_bytes(module)
    return _make_lab("lab-pin", template="wlan-serial"), source, module


def _persist_live_wireless(wifi_env, runtime):
    lab_id, node_id = runtime["lab_id"], runtime["node_id"]
    records = wifi_env.TMP_DIR / "node-runtime"
    records.mkdir(exist_ok=True)
    record = records / f"{lab_id}-{node_id}.json"
    record.write_text(json.dumps({
        "lab_id": lab_id, "node_id": node_id, "kind": "qemu",
        "pid": os.getpid(), "pid_create_time": psutil.Process().create_time(), "wireless": runtime,
    }))
    return record


def test_serial_restart_reuses_private_pin_after_source_removal(wifi_env, monkeypatch, wasm_serial_lab):
    lab, source, module = wasm_serial_lab
    workers, _starts, _stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    dispatch = _FakeWorkerProcess._dispatch
    observed = []

    def check_pin_before_join(worker, request):
        if request["op"] == "join":
            ep, = request["endpoints"]
            try:
                payload = wifi_wasm.load_module(Path(ep["directory"]), ep["endpoint"], ep["codec"]["sha256"])
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            observed.append((payload, ep))
        return dispatch(worker, request)

    monkeypatch.setattr(_FakeWorkerProcess, "_dispatch", check_pin_before_join)
    try:
        runtime = wifi_domain.join_domain(lab, 7)
        endpoint, = runtime["endpoints"]
        directory = Path(endpoint["directory"])
        digest = hashlib.sha256(module).hexdigest()
        pin = directory / f"radio0.{digest}.wasm"
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert stat.S_IMODE(pin.stat().st_mode) in (0o400, 0o600)
        assert pin.read_bytes() == module
        assert endpoint["socket"] == str(directory / "radio0.sock")
        assert "interface_index" not in endpoint
        assert endpoint["codec"]["ports"] == ["control", "frames"]
        assert observed[0][0] == module
        assert observed[0][1]["codec"]["sha256"] == digest
        assert "_wasm" not in observed[0][1]

        _persist_live_wireless(wifi_env, runtime)
        domain_path = wifi_domain._state_path("lab-pin", "dom1")
        assert "_wasm" not in domain_path.read_text()
        source.unlink()
        workers[("lab-pin", "dom1")].close()

        assert wifi_domain.recover_from_registry()["recovered"] == 1
        assert [payload for payload, _ in observed] == [module, module]
        assert pin.read_bytes() == module

        for name in ("radio0.sock", "radio0.sock.1"):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(str(directory / name))
        wifi_domain.leave_domain(runtime)
        assert {entry.name for entry in directory.iterdir()} == {".owner.json"}
    finally:
        for worker in workers.values():
            worker.close()


def test_serial_live_reattach_refuses_module_change(wifi_env, monkeypatch, wasm_serial_lab):
    lab, source, module = wasm_serial_lab
    workers, _starts, stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    try:
        runtime = wifi_domain.join_domain(lab, 7)
        directory = Path(runtime["directory"])
        changed = module + b"\x00\x02\x01x"
        source.write_bytes(changed)
        with pytest.raises(RuntimeError, match="different endpoint profile"):
            wifi_domain.join_domain(lab, 7, join_id=runtime["join_id"])
        assert [path.read_bytes() for path in directory.glob("*.wasm")] == [module]
        assert workers[("lab-pin", "dom1")].endpoints["7:radio0"]["codec"]["sha256"] == (
            hashlib.sha256(module).hexdigest()
        )
        assert not stops
    finally:
        for worker in workers.values():
            worker.close()


@pytest.mark.parametrize("damage", ["missing", "bytes", "mode", "symlink", "oversize"])
def test_serial_reattach_and_recovery_refuse_bad_pin(
    wifi_env, monkeypatch, wasm_serial_lab, damage,
):
    lab, source, module = wasm_serial_lab
    workers, starts, stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    try:
        runtime = wifi_domain.join_domain(lab, 7)
        pin = Path(runtime["directory"]) / f"radio0.{hashlib.sha256(module).hexdigest()}.wasm"
        pin.unlink()
        if damage == "symlink":
            source.chmod(0o600)
            pin.symlink_to(source)
        elif damage != "missing":
            content = module
            if damage == "bytes":
                content = module[:-1] + b"\x00"
            elif damage == "oversize":
                content = b"\x00" * (512 * 1024 + 1)
            pin.write_bytes(content)
            pin.chmod(0o644 if damage == "mode" else 0o600)

        with pytest.raises(RuntimeError, match="pinned Wasm module"):
            wifi_domain.join_domain(lab, 7, join_id=runtime["join_id"])
        workers[("lab-pin", "dom1")].close()
        _persist_live_wireless(wifi_env, runtime)
        assert wifi_domain.recover_from_registry()["failed"] == 1
        assert "pinned Wasm module" in wifi_domain.domain_status(lab)["7:radio0"]["error"]
        assert starts == [("lab-pin", "dom1")]
        assert not stops
        assert source.read_bytes() == module
    finally:
        for worker in workers.values():
            worker.close()


def test_serial_stale_stop_and_failed_join_clean_only_owned_endpoints(wifi_env, monkeypatch, wasm_serial_lab):
    lab, _source, module = wasm_serial_lab
    workers, _starts, _stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    try:
        old = wifi_domain.join_domain(lab, 7)
        live = wifi_domain.join_domain(lab, 8)
        worker = workers[("lab-pin", "dom1")]
        worker.fail_join_nodes.add(7)

        old_dir = Path(old["directory"])
        live_dir = Path(live["directory"])
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(old_dir / "radio0.sock.1"))
        on_join = _FakeWorkerProcess._dispatch

        def fail_after_pinning(worker, request):
            if request["op"] == "join":
                ep, = request["endpoints"]
                try:
                    pinned = wifi_wasm.load_module(Path(ep["directory"]), ep["endpoint"], ep["codec"]["sha256"])
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                        server.bind(str(old_dir / "radio0.sock.1"))
                except (OSError, ValueError) as exc:
                    return {"ok": False, "error": str(exc)}
                if pinned != module:
                    return {"ok": False, "error": "wrong pinned module"}
            return on_join(worker, request)

        monkeypatch.setattr(_FakeWorkerProcess, "_dispatch", fail_after_pinning)
        with pytest.raises(RuntimeError, match="simulated join failure"):
            wifi_domain.join_domain(lab, 7)

        assert {path.name for path in old_dir.iterdir()} == {".owner.json"}
        assert [path.read_bytes() for path in live_dir.glob("*.wasm")] == [module]
        assert set(worker.endpoints) == {"8:radio0"}

        worker.fail_join_nodes.clear()
        replacement = wifi_domain.join_domain(lab, 7)
        wifi_domain.leave_domain(old)
        assert (old_dir / "radio0.sock.1").is_socket()
        assert [path.read_bytes() for path in old_dir.glob("*.wasm")] == [module]
        wifi_domain.leave_domain(replacement)
        assert {path.name for path in old_dir.iterdir()} == {".owner.json"}
    finally:
        for worker in workers.values():
            worker.close()


def test_serial_fresh_launch_rejects_bytes_that_do_not_match_snapshot(wifi_env, monkeypatch, wasm_serial_lab):
    from app.services import wireless

    lab, _source, module = wasm_serial_lab
    workers, _starts, _stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    snapshot = wireless.members(lab, 7)
    snapshot[0]["_wasm"] = module[:-1] + b"\x00"
    try:
        with pytest.raises(ValueError, match="module digest mismatch"):
            wifi_domain.join_domain(lab, 7, members=snapshot)
        directory = wifi_domain._node_socket_dir(lab["id"], 7)
        assert {path.name for path in directory.iterdir()} == {".owner.json"}
        assert not workers
    finally:
        for worker in workers.values():
            worker.close()


@pytest.mark.parametrize("operation", ["recover", "cleanup"])
@pytest.mark.parametrize("has_worker", [True, False])
def test_namespace_cleanup_asks_verified_worker_to_reap_before_helper(
    wifi_env, monkeypatch, wasm_serial_lab, operation, has_worker,
):
    lab, _source, _module = wasm_serial_lab
    workers, _starts, _stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab_id, domain_id = lab["id"], "dom1"
    helper_stop = host_net.wifi_domain_stop
    original_dispatch = _FakeWorkerProcess._dispatch
    original_processes_alive = wifi_domain._domain_processes_alive
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"], stdin=subprocess.PIPE,
    ) as child:
        assert child.stdin is not None

        def prepare_shutdown(worker, request):
            if request["op"] == "shutdown":
                child.stdin.close()
                child.wait(timeout=2)
            return original_dispatch(worker, request)

        def guarded_stop(lid, did):
            if child.poll() is None:
                raise host_net.HostNetError("unowned process is still in namespace")
            return helper_stop(lid, did)

        runtime = wifi_domain.join_domain(lab, 7)
        dead_medium_pid = runtime["server_pid"]
        monkeypatch.setattr(
            wifi_domain, "_domain_processes_alive",
            lambda state: state["server_pid"] != dead_medium_pid and original_processes_alive(state),
        )
        if not has_worker:
            monkeypatch.setattr(wifi_domain, "_verify_process_identity", lambda *args, **kwargs: False)
        monkeypatch.setattr(_FakeWorkerProcess, "_dispatch", prepare_shutdown)
        monkeypatch.setattr(host_net, "wifi_domain_stop", guarded_stop)
        try:
            if operation == "cleanup":
                if has_worker:
                    wifi_domain.cleanup_lab(lab)
                    assert (lab_id, domain_id) not in workers
                else:
                    with pytest.raises(RuntimeError, match="unowned process"):
                        wifi_domain.cleanup_lab(lab)
                    assert (lab_id, domain_id) in workers
            else:
                state = wifi_domain._read_state(lab_id, domain_id)
                if has_worker:
                    fresh = wifi_domain._recover_domain_locked(state, force=True)
                    assert fresh["worker_pid"] != runtime["pid"]
                else:
                    with pytest.raises(RuntimeError, match="recovery failed"):
                        wifi_domain._recover_domain_locked(state, force=True)
                    assert workers[(lab_id, domain_id)].worker_pid == runtime["pid"]
            assert (child.poll() is not None) is has_worker
        finally:
            for worker in workers.values():
                worker.close()
            child.stdin.close()
            child.wait(timeout=2)


@pytest.mark.skipif(
    not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"),
    reason="requires Linux PID descriptors",
)
@pytest.mark.parametrize("authority", ["match", "stale-pid", "untrusted-root"])
def test_failed_shutdown_rpc_signals_only_record_bound_worker(wifi_env, monkeypatch, authority):
    script = """
import signal
import subprocess
import sys
child = subprocess.Popen(
    [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"], stdin=subprocess.PIPE,
)
def stop(_signal, _frame):
    child.stdin.close()
    child.wait(timeout=2)
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
print(child.pid, flush=True)
signal.pause()
"""
    exe = str(Path(sys.executable).resolve())
    argv = [exe, "-c", script]
    lab_id, domain_id = "lab-worker-rpc", "radio"
    ns = host_net.wifi_netns_name(lab_id, domain_id)
    if authority == "untrusted-root":
        root = wifi_env.TMP_DIR / "unsupported"
        root.mkdir(mode=0o777)
        root.chmod(0o777)
        monkeypatch.setattr(wifi_domain, "_WIFI_RUN_ROOT", root)
    with subprocess.Popen(argv, stdout=subprocess.PIPE) as worker:
        try:
            assert worker.stdout is not None
            poll = select.poll()
            poll.register(worker.stdout, select.POLLIN)
            assert poll.poll(2000), "worker did not report its child"
            child_pid = int(worker.stdout.readline())
            proc = Path(f"/proc/{worker.pid}")
            namespace = (proc / "ns" / "net").stat()
            start_ticks = wifi_domain._process_start_ticks(worker.pid)
            assert start_ticks is not None
            state = {
                "protocol": wifi_domain.PROTOCOL, "ns": ns, "lab_id": lab_id, "domain_id": domain_id,
                "worker_pid": worker.pid, "ctrl_sock": str(wifi_domain._WIFI_RUN_ROOT / ns / "ctrl.sock"),
            }
            record = {
                "protocol": wifi_domain.PROTOCOL, "lab_id": lab_id, "domain_id": domain_id,
                "uid": os.geteuid(), "gid": os.getegid(), "netns": [namespace.st_dev, namespace.st_ino],
                "processes": {str(worker.pid): {
                    "start_ticks": int(start_ticks) + (authority == "stale-pid"), "argv": argv,
                }},
            }
            if authority == "untrusted-root":
                (root / f"{ns}.json").write_text(json.dumps(record))
            else:
                monkeypatch.setattr(wifi_domain, "_read_worker_launch_record", lambda _ns: record)
            monkeypatch.setattr(wifi_domain, "_domain_worker_alive", lambda _state: worker.poll() is None)
            monkeypatch.setattr(wifi_domain, "_rpc", Mock(side_effect=ConnectionRefusedError("socket unavailable")))

            def helper_stop(lid, did):
                assert (lid, did) == (lab_id, domain_id)
                if Path(f"/proc/{child_pid}").exists():
                    raise host_net.HostNetError("unowned process is still in namespace")

            monkeypatch.setattr(host_net, "wifi_domain_stop", helper_stop)
            if authority == "match":
                wifi_domain._stop_domain_processes(lab_id, domain_id, state)
                assert worker.wait(timeout=1) == 0
                assert not Path(f"/proc/{child_pid}").exists()
            else:
                with pytest.raises(host_net.HostNetError, match="unowned process"):
                    wifi_domain._stop_domain_processes(lab_id, domain_id, state)
                assert worker.poll() is None
                assert Path(f"/proc/{child_pid}").exists()
        finally:
            if worker.poll() is None:
                worker.terminate()
                worker.wait(timeout=3)


def test_serial_new_launch_does_not_recover_dead_stale_membership(wifi_env, monkeypatch, wasm_serial_lab):
    lab, source, module = wasm_serial_lab
    workers, _starts, _stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    try:
        old = wifi_domain.join_domain(lab, 7)
        directory = Path(old["directory"])
        (directory / f"radio0.{hashlib.sha256(module).hexdigest()}.wasm").unlink()
        workers[("lab-pin", "dom1")].close()

        replacement_module = module + b"\x00\x02\x01x"
        source.write_bytes(replacement_module)
        replacement = wifi_domain.join_domain(lab, 7)
        assert replacement["join_id"] != old["join_id"]
        assert [path.read_bytes() for path in directory.glob("*.wasm")] == [replacement_module]
        assert wifi_domain.domain_status(lab)["7:radio0"]["transport"]
    finally:
        for worker in workers.values():
            worker.close()


def _lose_membership_replies(monkeypatch):
    rpc = wifi_domain._rpc

    def lose_replies(state, request, **kwargs):
        if request["op"] in {"leave", "shutdown"}:
            raise TimeoutError(f"{request['op']} could not reach worker")
        reply = rpc(state, request, **kwargs)
        if request["op"] == "join":
            raise TimeoutError("join acknowledgement lost")
        return reply

    monkeypatch.setattr(wifi_domain, "_rpc", lose_replies)


def test_serial_lost_join_and_leave_replies_keep_files_owned_until_reconciliation(
    wifi_env, monkeypatch, wasm_serial_lab,
):
    lab, _source, module = wasm_serial_lab
    workers, _starts, _stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    try:
        with monkeypatch.context() as lost:
            _lose_membership_replies(lost)
            lost.setattr(host_net, "wifi_domain_stop", Mock(side_effect=host_net.HostNetError("unowned child")))
            with pytest.raises(TimeoutError, match="join acknowledgement lost"):
                wifi_domain.join_domain(lab, 7)

        directory = wifi_domain._node_socket_dir(lab["id"], 7)
        assert [pin.read_bytes() for pin in directory.glob("*.wasm")] == [module]
        assert set(workers[("lab-pin", "dom1")].endpoints) == {"7:radio0"}
        assert wifi_domain.recover_from_registry()["cleaned"] == 1
        assert {path.name for path in directory.iterdir()} == {".owner.json"}
    finally:
        for worker in workers.values():
            worker.close()


def test_serial_failed_join_is_not_replayed_during_another_nodes_recovery(
    wifi_env, monkeypatch, wasm_serial_lab,
):
    lab, _source, module = wasm_serial_lab
    workers, _starts, _stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    try:
        active = wifi_domain.join_domain(lab, 8)
        _persist_live_wireless(wifi_env, active)
        with monkeypatch.context() as lost:
            _lose_membership_replies(lost)
            with pytest.raises(TimeoutError, match="join acknowledgement lost"):
                wifi_domain.join_domain(lab, 7)
        workers[("lab-pin", "dom1")].close()

        recovered = wifi_domain.join_domain(lab, 8, join_id=active["join_id"])
        assert set(workers[("lab-pin", "dom1")].endpoints) == {"8:radio0"}
        assert [pin.read_bytes() for pin in Path(recovered["directory"]).glob("*.wasm")] == [module]
        stale_dir = wifi_domain._node_socket_dir(lab["id"], 7)
        assert {path.name for path in stale_dir.iterdir()} == {".owner.json"}
    finally:
        for worker in workers.values():
            worker.close()


def test_serial_reconciliation_retires_only_stale_same_node_endpoint(
    wifi_env, monkeypatch, wasm_serial_lab,
):
    lab, source, module = wasm_serial_lab
    lab["wireless_domains"][0]["members"].append({"node_id": 7, "endpoint": "monitor"})
    profile = json.loads(source.with_name("radio@1.json").read_text())
    profile["codec"]["ports"] = ["monitor"]
    source.with_name("monitor@1.json").write_text(json.dumps(profile))
    template_path = wifi_env.TEMPLATES_DIR / "qemu" / "wlan-serial.yml"
    template = json.loads(template_path.read_text())
    template["extras"]["wireless_endpoints"].append({
        "id": "monitor", "profile": "template:monitor@1", "role": "ap",
    })
    template_path.write_text(json.dumps(template))

    workers, _starts, _stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    try:
        runtime = wifi_domain.join_domain(lab, 7)
        directory = Path(runtime["directory"])
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(directory / "monitor.sock"))
        remaining = [ep for ep in runtime["endpoints"] if ep["endpoint"] == "radio0"]
        _persist_live_wireless(wifi_env, {**runtime, "endpoints": remaining})

        assert wifi_domain.recover_from_registry()["recovered"] == 1
        worker = workers[("lab-pin", "dom1")]
        assert set(worker.endpoints) == {"7:radio0"}
        assert not (directory / "monitor.sock").exists()
        digest = hashlib.sha256(module).hexdigest()
        assert not (directory / f"monitor.{digest}.wasm").exists()
        assert (directory / f"radio0.{digest}.wasm").read_bytes() == module
    finally:
        for worker in workers.values():
            worker.close()


@pytest.mark.parametrize("old_guest_live", [False, True])
def test_serial_domain_move_distinguishes_stale_and_live_ownership(
    wifi_env, monkeypatch, wasm_serial_lab, old_guest_live,
):
    lab, _source, module = wasm_serial_lab
    workers, _starts, _stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    try:
        old = wifi_domain.join_domain(lab, 7)
        original, = lab["wireless_domains"]
        node7, node8 = original["members"]
        original["members"] = [node8]
        lab["wireless_domains"].append({**original, "id": "dom2", "name": "Hall", "members": [node7]})

        if old_guest_live:
            _persist_live_wireless(wifi_env, old)
            with pytest.raises(RuntimeError, match="different domain"):
                wifi_domain.join_domain(lab, 7)
            assert set(workers) == {("lab-pin", "dom1")}
            assert [pin.read_bytes() for pin in Path(old["directory"]).glob("*.wasm")] == [module]
            return

        replacement = wifi_domain.join_domain(lab, 7)
        directory = Path(replacement["directory"])
        assert replacement["domain_id"] == "dom2"
        assert ("lab-pin", "dom1") not in workers
        assert set(workers[("lab-pin", "dom2")].endpoints) == {"7:radio0"}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(directory / "radio0.sock.1"))
        wifi_domain.leave_domain(old)
        assert (directory / "radio0.sock.1").is_socket()
        assert [pin.read_bytes() for pin in directory.glob("*.wasm")] == [module]
    finally:
        for worker in workers.values():
            worker.close()


def test_serial_second_socket_must_fit_unix_path(wifi_env, monkeypatch, wasm_serial_lab):
    lab, _source, _module = wasm_serial_lab
    _workers, starts, _stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    base = wifi_env.TMP_DIR
    directory = wifi_domain._node_socket_dir(lab["id"], 7)
    fill = 106 - len(os.fsencode(directory / "radio0.sock")) - 1
    wifi_env.TMP_DIR = base / ("x" * fill)
    with pytest.raises(ValueError, match=r"107-byte AF_UNIX limit: .*radio0\.sock\.1"):
        wifi_domain.join_domain(lab, 7)
    assert not starts


@pytest.mark.parametrize("normal_leave", [False, True])
def test_serial_recovery_can_resume_after_corrupt_membership_exits(
    wifi_env, monkeypatch, wasm_serial_lab, normal_leave,
):
    lab, _source, module = wasm_serial_lab
    workers, _starts, _stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    try:
        stale = wifi_domain.join_domain(lab, 7)
        stale_record = _persist_live_wireless(wifi_env, stale)
        _persist_live_wireless(wifi_env, wifi_domain.join_domain(lab, 8))
        stale_dir = Path(stale["directory"])
        stale_pin = stale_dir / f"radio0.{hashlib.sha256(module).hexdigest()}.wasm"
        stale_pin.unlink()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(stale_dir / "radio0.sock.1"))
        workers[("lab-pin", "dom1")].close()
        assert wifi_domain.recover_active_domains()["failed"] == 1

        if normal_leave:
            wifi_domain.leave_domain(stale)
        stale_record.unlink()
        assert wifi_domain.recover_active_domains()["recovered"] == 1
        assert set(workers[("lab-pin", "dom1")].endpoints) == {"8:radio0"}
        assert {entry.name for entry in stale_dir.iterdir()} == {".owner.json"}
    finally:
        for worker in workers.values():
            worker.close()


def test_serial_dead_membership_is_swept_with_endpoint_files(wifi_env, monkeypatch, wasm_serial_lab):
    lab, _source, _module = wasm_serial_lab
    workers, _starts, _stops = _install_fake_domain_cluster(wifi_env, monkeypatch)
    try:
        runtime = wifi_domain.join_domain(lab, 7)
        directory = Path(runtime["directory"])
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(directory / "radio0.sock.1"))
        workers[("lab-pin", "dom1")].close()

        assert wifi_domain.recover_from_registry()["cleaned"] == 1
        assert {path.name for path in directory.iterdir()} == {".owner.json"}
    finally:
        for worker in workers.values():
            worker.close()


@pytest.mark.asyncio
async def test_idempotent_reattachment_waits_for_live_registration(wifi_env, monkeypatch):
    worker = wifi_domain._DomainWorker(
        ns="test", lab_id="lab", domain_id="radio",
        ctrl_sock=wifi_env.TMP_DIR / "ctrl.sock", server_pid=4021,
    )
    ep = {
        "node_id": 7, "endpoint": "radio0", "key": "7:radio0", "domain_id": "radio",
        "profile_digest": "a" * 64, "join_id": "b" * 32,
        "codec": {"kind": "vwifi"}, "receive": "guest",
        "profile": "builtin:vwifi-ath9k@1", "attachment": "vwifi-ath9k", "transport": "vwifi-ath9k",
    }
    observed = asyncio.Event()
    registered = asyncio.Event()

    def peer_for(_key):
        observed.set()
        return "stable-peer" if registered.is_set() else None

    monkeypatch.setattr(worker, "_server_alive", Mock(return_value=True))
    monkeypatch.setattr(worker.medium, "peer_for", peer_for)
    worker.endpoints[ep["key"]] = ep
    worker.tasks[ep["key"]] = asyncio.create_task(asyncio.Event().wait())
    try:
        join = asyncio.create_task(worker._handle_join({"node_id": 7, "endpoints": [ep]}))
        await asyncio.wait_for(observed.wait(), 1)
        assert not join.done()
        registered.set()
        assert (await asyncio.wait_for(join, 1))["peers"] == {ep["key"]: "stable-peer"}
    finally:
        join.cancel()
        worker.tasks[ep["key"]].cancel()
        await asyncio.gather(join, worker.tasks[ep["key"]], return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("medium_exits_first", "reap_child"), [(False, True), (True, True), (False, False)])
async def test_shutdown_drains_active_child_before_ack_and_rejects_new_joins(
    wifi_env, monkeypatch, medium_exits_first, reap_child,
):
    path = wifi_env.TMP_DIR / "ctrl.sock"
    worker = wifi_domain._DomainWorker(
        ns="test", lab_id="lab", domain_id="radio", ctrl_sock=path, server_pid=4021,
    )
    medium_alive = Mock(return_value=True)
    monkeypatch.setattr(worker, "_server_alive", medium_alive)
    monkeypatch.setattr(worker.medium, "check_version", AsyncMock())
    ready = asyncio.Event()
    cleanup_started = asyncio.Event()
    release = asyncio.Event()
    original = asyncio.start_unix_server

    async def start_server(*args, **kwargs):
        server = await original(*args, **kwargs)
        ready.set()
        return server

    async def rpc(message):
        reader, writer = await asyncio.open_unix_connection(str(path))
        try:
            writer.write(json.dumps(message).encode() + b"\n")
            await writer.drain()
            return json.loads(await reader.readline())
        finally:
            writer.close()
            await writer.wait_closed()

    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import sys; sys.stdin.buffer.read()", stdin=asyncio.subprocess.PIPE,
    )
    assert child.stdin is not None
    monkeypatch.setattr(wifi_domain, "has_unreaped_processors", lambda: child.returncode is None)

    async def retire_child():
        try:
            await child.wait()
        finally:
            cleanup_started.set()
            await release.wait()
            if reap_child:
                child.stdin.close()
                await child.wait()

    endpoint = {
        "node_id": 7, "endpoint": "radio0", "key": "7:radio0", "domain_id": "radio",
        "profile_digest": "a" * 64, "join_id": "b" * 32,
        "codec": {"kind": "vwifi"}, "receive": "guest",
        "attachment": "vwifi-ath9k", "transport": "vwifi-ath9k",
    }
    worker.endpoints["7:radio0"] = endpoint
    worker.stats["7:radio0"] = {}
    worker.tasks["7:radio0"] = asyncio.create_task(retire_child())
    monkeypatch.setattr(asyncio, "start_unix_server", start_server)
    running = asyncio.create_task(worker.run())
    shutdown = None
    try:
        await asyncio.wait_for(ready.wait(), 2)
        if medium_exits_first:
            medium_alive.return_value = False
            await asyncio.wait_for(cleanup_started.wait(), 2)
        shutdown = asyncio.create_task(rpc({"op": "shutdown"}))
        await asyncio.wait_for(cleanup_started.wait(), 2)
        assert not shutdown.done()
        assert child.returncode is None

        other = {**endpoint, "key": "8:radio0", "node_id": 8}
        rejected = await asyncio.wait_for(rpc({"op": "join", "node_id": 8, "endpoints": [other]}), 2)
        assert not rejected["ok"] and "shutting down" in rejected["error"]
        assert set(worker.endpoints) == {"7:radio0"}

        release.set()
        response = await asyncio.wait_for(shutdown, 2)
        if reap_child:
            assert response == {"ok": True}
            assert child.returncode == 0
        else:
            assert not response["ok"] and "teardown did not complete" in response["error"]
            assert child.returncode is None
        assert await asyncio.wait_for(running, 2) == int(medium_exits_first or not reap_child)
        assert not path.exists()
    finally:
        release.set()
        child.stdin.close()
        await asyncio.wait_for(child.wait(), 2)
        if not running.done():
            running.cancel()
        await asyncio.gather(running, *(item for item in (shutdown,) if item), return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_leave_can_be_retried_without_interrupting_adapter_cleanup(wifi_env, monkeypatch):
    worker = wifi_domain._DomainWorker(
        ns="test", lab_id="lab", domain_id="radio",
        ctrl_sock=wifi_env.TMP_DIR / "ctrl.sock", server_pid=4021,
    )
    started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release = asyncio.Event()
    cleanup_completed = asyncio.Event()
    disconnect = AsyncMock()
    monkeypatch.setattr(worker.medium, "disconnect", disconnect)

    async def endpoint():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            cleanup_started.set()
            await release.wait()
            cleanup_completed.set()

    key = "7:radio0"
    worker.endpoints[key] = {"node_id": 7, "join_id": "b" * 32}
    worker.stats[key] = {}
    task = worker.tasks[key] = asyncio.create_task(endpoint())
    leaving = None
    try:
        await asyncio.wait_for(started.wait(), 1)
        leaving = asyncio.create_task(worker._handle_leave({"node_id": 7, "join_id": "b" * 32}))
        await asyncio.wait_for(cleanup_started.wait(), 1)
        leaving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leaving
        release.set()
        result = await asyncio.wait_for(worker._handle_leave({"node_id": 7, "join_id": "b" * 32}), 1)
        assert result == {"ok": True, "remaining": 0}
        assert cleanup_completed.is_set()
        disconnect.assert_awaited_once_with(key)
    finally:
        release.set()
        if not task.done() and not task.cancelling():
            task.cancel()
        await asyncio.gather(task, *(item for item in (leaving,) if item is not None), return_exceptions=True)


@pytest.mark.asyncio
async def test_queued_stale_revision_does_not_reach_medium_after_newer_apply(wifi_env):
    worker = wifi_domain._DomainWorker(
        ns="test", lab_id="lab", domain_id="radio",
        ctrl_sock=wifi_env.TMP_DIR / "ctrl.sock", server_pid=4021,
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def apply(state):
        if state["revision"] == 2:
            entered.set()
            await release.wait()
        return {"revision": state["revision"]}

    worker.medium.apply = AsyncMock(side_effect=apply)
    first = asyncio.create_task(worker._handle_apply({"state": {"revision": 2}}))
    second = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=1.)
        second = asyncio.create_task(worker._handle_apply({"state": {"revision": 1}}))
        release.set()
        assert (await first)["ok"]
        late = await second
        assert late["stale"] and not late["ok"]
        assert worker.desired_state["revision"] == worker.applied_revision == 2
        worker.medium.apply.assert_awaited_once_with({"revision": 2})
    finally:
        release.set()
        await asyncio.gather(*(t for t in (first, second) if t is not None), return_exceptions=True)


@pytest.mark.asyncio
async def test_worker_rpc_rejects_socket_served_by_another_process(wifi_env):
    control = wifi_env.TMP_DIR / "ctrl.sock"
    server = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-P", "-S", "-c",
        "import socket, sys\n"
        "with socket.socket(socket.AF_UNIX) as s:\n"
        " s.bind(sys.argv[1]); s.listen(); print('ready', flush=True)\n"
        " for _ in range(2):\n"
        "  conn, _ = s.accept()\n"
        "  with conn:\n"
        "   if conn.recv(4096): conn.sendall(b'{\"ok\":true}\\n')\n",
        str(control), stdout=asyncio.subprocess.PIPE,
    )
    try:
        assert await asyncio.wait_for(server.stdout.readline(), 2) == b"ready\n"
        with pytest.raises(OSError, match="peer PID"):
            await asyncio.to_thread(
                wifi_domain._rpc, {"ctrl_sock": str(control), "worker_pid": os.getpid()}, {"op": "ping"},
            )
        reply = await asyncio.to_thread(
            wifi_domain._rpc, {"ctrl_sock": str(control), "worker_pid": server.pid}, {"op": "ping"},
        )
        assert reply == {"ok": True}
        assert await asyncio.wait_for(server.wait(), 2) == 0
    finally:
        if server.returncode is None:
            server.kill()
            await server.wait()


def test_socket_directory_ownership_isolation_and_af_unix_length(wifi_env, monkeypatch) -> None:
    """Security/Unit: distinct labs do not collide on socket directories and stay within AF_UNIX limits."""
    # Even under a forced token collision, ownership check refuses cross-lab reuse or cleanup.
    monkeypatch.setattr(wifi_domain, "_lab_token", lambda _lid: "fixedtoken123456")
    dir_a = wifi_domain._node_socket_dir("lab-a", 7)
    assert wifi_domain._dir_owned_by(dir_a, "lab-a", 7)
    with pytest.raises(OSError, match="belongs to a different lab"):
        wifi_domain._node_socket_dir("lab-b", 7)

    wifi_domain.cleanup_node("lab-b", 7)
    assert dir_a.is_dir()
    wifi_domain.cleanup_node("lab-a", 7)
    assert not dir_a.exists()

    # Check AF_UNIX 107-byte ceiling across long deployed TMP_DIR paths.
    monkeypatch.undo()
    for base in (
        Path("/var/lib/nova-ve/tmp"),
        Path("/mnt/data/tmp/wncc966659/guest/tmp"),
        Path("/mnt/data/tmp/wncc966659/guest/tmp/wifi"),
    ):
        token = wifi_domain._lab_token("12345678-1234-1234-1234-1234567890ab")
        sock = wifi_domain._endpoint_socket_path(base / "w" / f"{token}-999", "radio0")
        assert len(os.fspath(sock).encode("utf-8")) <= 107


def test_initial_state_write_failure_rolls_back_started_domain(wifi_env, monkeypatch) -> None:
    """Integration: failure persisting initial domain state tears down started processes."""
    workers, start_calls, stop_calls = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab = _make_lab("lab-init-fail", node_ids=(7,))
    monkeypatch.setattr(wifi_domain, "_write_state", Mock(side_effect=OSError("disk full")))
    try:
        with pytest.raises(OSError, match="disk full"):
            wifi_domain.join_domain(lab, 7)
        assert len(start_calls) == 1
        assert stop_calls == [("lab-init-fail", "dom1")]
        assert workers == {}
    finally:
        for w in list(workers.values()):
            w.close()


def test_recovery_verifies_exact_endpoint_ownership_and_preserves_newer_coordinates(
    wifi_env, monkeypatch
) -> None:
    """Integration: recovery rejects domain-reassigned nodes, superset workers, and stale launch reverts."""
    workers, _starts, stop_calls = _install_fake_domain_cluster(wifi_env, monkeypatch)
    monkeypatch.setattr(wifi_domain, "RECOVERY_BACKOFFS_S", (0.01, 0.01, 0.01))
    lab = _make_lab("lab-exact", mode="distance", revision=2, node_ids=(7, 8))
    try:
        rt7 = wifi_domain.join_domain(lab, 7)
        # Update domain to newer revision 5 with updated coordinates for node 7.
        lab_v5 = _make_lab("lab-exact", mode="distance", revision=5, node_ids=(7, 8))
        lab_v5["nodes"]["7"]["left"] = 777
        wifi_domain.sync_domains(lab_v5, 5)

        # Simulate worker crash followed by a delayed join using stale revision 3 snapshot.
        workers[("lab-exact", "dom1")].close()
        lab_stale = _make_lab("lab-exact", mode="distance", revision=3, node_ids=(7, 8))
        lab_stale["nodes"]["7"]["left"] = 111
        rt8 = wifi_domain.join_domain(lab_stale, 8)
        worker = workers[("lab-exact", "dom1")]
        assert worker.applied_states[-1]["revision"] == 5
        assert worker.applied_states[-1]["points"]["7:radio0"] == [777, 200]

        # Worker reporting superset stale endpoint is not adopted; recovery restores exact set.
        worker.endpoints["99:radio0"] = {"key": "99:radio0", "node_id": 99, "endpoint": "radio0"}
        live_runtimes = [
            {
                "lab_id": "lab-exact",
                "node_id": 7,
                "kind": "qemu",
                "pid": os.getpid(),
                "pid_create_time": psutil.Process(os.getpid()).create_time(),
                "wireless": rt7,
            },
            {
                "lab_id": "lab-exact",
                "node_id": 8,
                "kind": "qemu",
                "pid": os.getpid(),
                "pid_create_time": psutil.Process(os.getpid()).create_time(),
                "wireless": rt8,
            },
        ]
        records = wifi_env.TMP_DIR / "node-runtime"
        records.mkdir()
        for runtime in live_runtimes:
            (records / f"lab-exact-{runtime['node_id']}.json").write_text(json.dumps(runtime))
        res = wifi_domain.recover_from_registry(known_labs={"lab-exact": lab_v5})
        assert res["recovered"] == 1
        assert set(workers[("lab-exact", "dom1")].endpoints) == {"7:radio0", "8:radio0"}

        # Reassigned endpoint (live QEMU running in a different domain) is not kept in dom1.
        live_runtimes[1]["wireless"] = {
            **rt8,
            "endpoints": [{**rt8["endpoints"][0], "domain_id": "other-dom"}],
        }
        (records / "lab-exact-8.json").write_text(json.dumps(live_runtimes[1]))
        res2 = wifi_domain.recover_from_registry(known_labs={"lab-exact": lab_v5})
        assert res2["recovered"] == 1 or res2["adopted"] == 1
        assert set(workers[("lab-exact", "dom1")].endpoints) == {"7:radio0"}
        assert stop_calls
    finally:
        for w in list(workers.values()):
            w.close()


# ---------------------------------------------------------------------------
# Unit / Integration: QEMU, Boot, network_service, and heartbeat cleanup
# ---------------------------------------------------------------------------


def test_qemu_start_uses_validated_mac_protects_flags_and_preserves_legacy_iso(
    wifi_env, monkeypatch
) -> None:
    """Integration: QEMU uses validated MAC, protects wireless args from qemu_options, and rolls back."""
    _stub_host_net_for_qemu_start(monkeypatch)
    img_dir = wifi_env.IMAGES_DIR / "qemu" / "wlan-img"
    img_dir.mkdir(parents=True)
    (img_dir / "hda.qcow2").write_text("img", encoding="utf-8")

    # Legacy single-disk node without wireless domains keeps only the first ISO.
    legacy_dir = wifi_env.IMAGES_DIR / "qemu" / "legacy-iso"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "hda.qcow2").write_text("img", encoding="utf-8")
    (legacy_dir / "cdrom.iso").write_text("iso1", encoding="utf-8")
    (legacy_dir / "extra.iso").write_text("iso2", encoding="utf-8")

    svc = NodeRuntimeService()
    legacy_lab = {
        "schema": 2,
        "id": "lab-leg",
        "meta": {"name": "leg", "revision": 1},
        "nodes": {"1": {"id": 1, "name": "n1", "type": "qemu", "image": "legacy-iso", "ethernet": 1}},
        "networks": {},
        "links": [],
    }
    leg_tokens = [t["token"] for t in svc.qemu_command_preview(legacy_lab, 1)["tokens"]]
    assert str(legacy_dir / "cdrom.iso") in leg_tokens
    assert str(legacy_dir / "extra.iso") not in leg_tokens

    lab = _make_lab("lab-qemu", template="wlan-eth")
    lab["nodes"]["7"]["machine_override"] = "q35"
    lab["nodes"]["8"]["firstmac"] = "50:00:00:08:00:00"
    preview = svc.qemu_command_preview(lab, 7)
    tokens = [entry["token"] for entry in preview["tokens"]]
    # Node 7 has no firstmac, so canonical MAC for index 2 is 52:54:00:00:00:02.
    assert "stream,id=net2,server=on,addr.type=unix,addr.path=<work-dir>/radio0.sock" in tokens
    assert "e1000,netdev=net2,mac=52:54:00:00:00:02,bus=rp2" in tokens
    assert not any("nve-test-d7i2" in tok for tok in tokens)

    # Conflicting qemu_options flags are rejected instead of stripping wireless devices.
    lab["nodes"]["7"]["extras"] = {"qemu_options": "-netdev user,id=conflict"}
    with pytest.raises(NodeRuntimeError, match="qemu_options cannot override"):
        svc.qemu_command_preview(lab, 7)

    monkeypatch.setattr("app.services.qemu_versions.vwifi_kvm_available", lambda: True)
    monkeypatch.setattr(
        "app.services.qemu_versions.resolve_vwifi_binary", lambda: Path("/test/qemu-system-x86_64"),
    )
    native_lab = _make_lab("lab-native-opt", template="wlan-native")
    native_lab["nodes"]["7"]["extras"] = {"qemu_options": "-smp 3 -L /test/qemu-data"}
    native_tokens = svc.qemu_command_preview(native_lab, 7)["tokens"]
    assert {"token": "3", "source": "user"} in native_tokens
    assert {
        "token": "socket,id=wifi-radio0,path=<work-dir>/radio0.sock,server=on,wait=off",
        "source": "default",
    } in native_tokens
    assert any(
        entry["source"] == "default" and entry["token"].startswith("vwifi-ath9k,id=wifi-radio0,")
        for entry in native_tokens
    )

    # Rollback on QEMU spawn failure cleans up wireless domain.
    lab["nodes"]["7"]["extras"] = {}
    workers, _starts, stop_calls = _install_fake_domain_cluster(wifi_env, monkeypatch)
    monkeypatch.setattr(wifi_domain, "wireless_supported", lambda: True)
    monkeypatch.setattr(svc, "_resolve_qemu_binary", lambda *_a, **_k: "/usr/bin/qemu-system-x86_64")
    monkeypatch.setattr(svc, "_create_qemu_overlay", lambda path, _backing: path.write_text("ovl"))
    monkeypatch.setattr(svc, "_allocate_console_port", lambda _mode: 30001)
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.Popen", Mock(side_effect=OSError("boom")))

    with pytest.raises(OSError, match="boom"):
        svc.start_node(lab, 7)

    assert stop_calls == [("lab-qemu", "dom1")]
    assert workers == {}


def test_qemu_hotplug_reconcile_and_network_service_protect_wireless_nic_index(
    wifi_env, monkeypatch
) -> None:
    """Unit: hotplug, link reconciliation, and network_service skip wireless-reserved NICs."""
    svc = NodeRuntimeService()
    lab = _make_lab("lab-guard", template="wlan-eth", node_ids=(7,))
    lab["links"] = [
        {"id": "l1", "from": {"node_id": 7, "interface_index": 2}, "to": {"network_id": 1}}
    ]
    lab["networks"] = {"1": {"id": 1, "type": "bridge"}}

    assert svc._qemu_attachments(lab, lab["nodes"]["7"]) == []

    qmp_sock = wifi_env.TMP_DIR / "qmp.sock"
    qmp_sock.write_text("", encoding="utf-8")
    runtime = {
        "lab_id": "lab-guard",
        "node_id": 7,
        "kind": "qemu",
        "pid": os.getpid(),
        "pid_create_time": psutil.Process(os.getpid()).create_time(),
        "qmp_socket": str(qmp_sock),
        "boot_ethernet": 3,
        "wireless": {"endpoints": [{"endpoint": "radio0", "interface_index": 2}]},
        "interface_attachments": [],
    }
    monkeypatch.setattr(svc, "_runtime_record", lambda *_a, **_k: runtime)
    monkeypatch.setattr(host_net, "tap_name", lambda _l, n, i: f"nve0000d{n}i{i}")
    monkeypatch.setattr(host_net, "link_state", lambda _t: (False, None, False))
    qmp_calls: list[tuple] = []
    monkeypatch.setattr(svc, "_qmp_command", lambda _sock, cmd, args: qmp_calls.append((cmd, args)))

    reconciled = svc.reconcile_qemu_node_links("lab-guard", lab, lab["nodes"]["7"])
    assert {item["interface_index"] for item in reconciled["pinned_down"]} == {0, 1}
    assert [(cmd, args["name"], args["up"]) for cmd, args in qmp_calls] == [
        ("set_link", "net0", False),
        ("set_link", "net1", False),
    ]

    # network_service lab-open reconciliation must also skip wireless NIC index 2.
    (wifi_env.LABS_DIR / "guard.json").write_text(json.dumps(lab), encoding="utf-8")
    set_link_calls: list[tuple[int, bool]] = []
    monkeypatch.setattr(
        "app.services.node_runtime_service.NodeRuntimeService._runtime_record",
        lambda _self, *_a, **_k: runtime,
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.NodeRuntimeService.reconcile_qemu_node_links",
        lambda _self, *_a, **_k: {},
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.NodeRuntimeService.set_qemu_nic_link",
        lambda _self, _lid, _nid, idx, *, up: (set_link_calls.append((idx, up)) or (True, None)),
    )
    monkeypatch.setattr("app.services.network_service.host_net.bridge_exists", lambda _b: True)
    monkeypatch.setattr("app.services.network_service.host_net.bridge_fingerprint_check", lambda *_a: "match")
    monkeypatch.setattr("app.services.network_service.host_net.link_state", lambda _b: (True, None, True))
    monkeypatch.setattr("app.services.network_service.host_net.bridge_group_fwd_mask", lambda _b: host_net.GROUP_FWD_MASK)

    summary = NetworkService().ensure_lab_bridges("guard.json")
    assert set_link_calls == [(0, False), (1, False)]
    assert {e["interface_index"] for e in summary["nic_link_state"]} == {0, 1}

    with pytest.raises(NodeRuntimeError, match="reserved for a wireless radio endpoint"):
        svc.attach_qemu_interface("lab-guard", 7, 1, 2, bridge_name="nove0000n1")

    with pytest.raises(NodeRuntimeError, match="reserved for a wireless radio endpoint"):
        svc.detach_qemu_interface("lab-guard", 7, 2)


def test_discard_inactive_runtime_and_stop_node_release_wireless_domain(wifi_env, monkeypatch) -> None:
    """Integration: heartbeat discard and stop_node both leave wireless domains cleanly."""
    workers, _starts, stop_calls = _install_fake_domain_cluster(wifi_env, monkeypatch)
    lab = _make_lab("lab-hb")
    try:
        rt_one = wifi_domain.join_domain(lab, 7)
        rt_two = wifi_domain.join_domain(lab, 8)
        state_dir = wifi_env.TMP_DIR / "node-runtime"
        state_dir.mkdir(parents=True, exist_ok=True)
        runtime_7 = {"lab_id": "lab-hb", "node_id": 7, "kind": "qemu", "wireless": rt_one}
        (state_dir / "lab-hb-7.json").write_text(json.dumps(runtime_7), encoding="utf-8")
        NodeRuntimeService._registry["lab-hb:7"] = runtime_7

        NodeRuntimeService._discard_inactive_runtime(runtime_7, wifi_env)
        assert Path(rt_two["ctrl_sock"]).is_socket()
        assert stop_calls == []

        runtime_8 = {"lab_id": "lab-hb", "node_id": 8, "kind": "qemu", "wireless": rt_two}
        (state_dir / "lab-hb-8.json").write_text(json.dumps(runtime_8), encoding="utf-8")
        NodeRuntimeService._registry["lab-hb:8"] = runtime_8
        svc = NodeRuntimeService()
        monkeypatch.setattr(svc, "_terminate_qemu_runtime", lambda *_a, **_k: None)
        svc.stop_node(lab, 8)
        assert not Path(rt_two["ctrl_sock"]).exists()
        assert stop_calls == [("lab-hb", "dom1")]
    finally:
        for w in list(workers.values()):
            w.close()


# ---------------------------------------------------------------------------
# Unit / Integration: cluster placement, unenrolled refusal, remote WPA2 PSK
# ---------------------------------------------------------------------------


def test_cluster_capability_cross_host_unenrolled_owner_and_remote_sync(wifi_env, monkeypatch) -> None:
    """Unit: cluster enforces capability, single-host placement, and refuses unenrolled remote owners."""
    cluster_registry.reset()
    cluster_registry.loaded = True
    cluster_registry.local_id = "ctrl"
    cluster_registry.hosts = {
        "ctrl": {
            "id": "ctrl",
            "name": "Controller",
            "is_local": True,
            "drained": False,
            "report": {
                "capabilities": {"wireless": True, "wireless_protocol": "nova-v1", "wireless_ath9k": False,
                                 "runtimes": {"qemu": True}},
                "resources": {},
            },
        },
        "edge1": {
            "id": "edge1",
            "name": "Edge-1",
            "is_local": False,
            "drained": False,
            "report": {"capabilities": {"wireless": False, "runtimes": {"qemu": True}}, "resources": {}},
        },
        "edge2": {
            "id": "edge2",
            "name": "Edge-2",
            "is_local": False,
            "drained": False,
            "report": {
                "capabilities": {"wireless": True, "wireless_protocol": "nova-v1", "wireless_ath9k": False,
                                 "runtimes": {"qemu": True}},
                "resources": {},
            },
        },
    }

    lab = _make_lab("lab-clu")
    lab["nodes"]["7"]["placement_host_id"] = "edge2"
    lab["nodes"]["8"]["placement_host_id"] = "edge1"

    svc = ClusterService()
    with pytest.raises(ClusterError, match="multiple compute hosts"):
        svc._wireless_domain_targets(lab)

    # Same host lacking wireless capability is refused.
    lab["nodes"]["7"]["placement_host_id"] = "edge1"
    with pytest.raises(ClusterError, match="wireless simulation is not supported"):
        svc._wireless_domain_targets(lab)

    # Unenrolled remote host must be refused instead of executing locally.
    lab["nodes"]["7"]["placement_host_id"] = "ghost-host"
    lab["nodes"]["8"]["placement_host_id"] = "ghost-host"
    with pytest.raises(ClusterError, match="not enrolled"):
        svc.sync_wireless_domains(lab, 1)
    with pytest.raises(ClusterError, match="not enrolled"):
        svc.wireless_domain_status(lab)
    with pytest.raises(ClusterError, match="not enrolled"):
        svc.cleanup_wireless_domains(lab)

    # Same capable remote host dispatches complete single-host lab + revision to that single agent.
    lab["nodes"]["7"]["placement_host_id"] = "edge2"
    lab["nodes"]["8"]["placement_host_id"] = "edge2"
    fake_agent = Mock()
    fake_agent.query.return_value = {"7:radio0": {"transport": True, "frames": 0, "revision": 3}}
    monkeypatch.setattr(cluster_registry, "agent", lambda host_id: fake_agent if host_id == "edge2" else None)

    result = svc.sync_wireless_domains(lab, 3)
    assert result["7:radio0"]["revision"] == 3
    fake_agent.query.assert_called_once()
    call_args = fake_agent.query.call_args[0]
    assert call_args[0] == "wireless_sync"
    assert call_args[3]["revision"] == 3
    assert call_args[3]["host_id"] == "edge2"

    # AgentCore refuses cross-host mismatch on wireless_sync and exposes wireless capability in status.
    core = AgentCore(mirror_labs=False)
    monkeypatch.setattr(wifi_domain, "wireless_supported", lambda: True)
    status = core.status()
    assert status["capabilities"]["wireless"] is True

    bad_lab = _make_lab("lab-clu-bad")
    bad_lab["nodes"]["7"]["assigned_host_id"] = "edge1"
    with pytest.raises(ClusterError, match="belongs to host"):
        core.query("wireless_sync", "lab-clu-bad", 0, {"lab": bad_lab, "host_id": "edge2", "revision": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize("launch", ["success", "runtime-error", "missing-secret"])
async def test_cluster_transient_remote_wpa2_secret_delivery_without_persistence(
    wifi_env, monkeypatch, launch,
) -> None:
    from app.services import wireless
    from app.services.cluster.protocol import ClusterError

    lab = _make_lab("lab-wpa2-rem", node_ids=(7, 8), template="wlan-configurable")
    lab["nodes"]["7"]["assigned_host_id"] = "edge2"
    lab["nodes"]["8"]["assigned_host_id"] = "edge2"
    lab["wireless_domains"][0]["members"] = [
        {"node_id": 7, "endpoint": "radio0", "ssid": "CorpNet", "channel": 1, "security": "wpa2", "psk_saved": True},
        {"node_id": 8, "endpoint": "radio0", "ssid": "CorpNet", "channel": 1, "security": "wpa2", "psk_saved": True},
    ]
    if launch != "missing-secret":
        wireless.set_psk("lab-wpa2-rem", 7, "radio0", "Node7SecretKey!")
    wireless.set_psk("lab-wpa2-rem", 8, "radio0", "Node8OtherSecret!")

    captured_requests: list[dict] = []
    agent_dir = wifi_env.TMP_DIR / "agent-mirror"
    agent_labs = agent_dir / "labs"
    agent_tmp = agent_dir / "tmp"
    agent_labs.mkdir(parents=True)
    agent_tmp.mkdir(parents=True)

    core = AgentCore(mirror_labs=True)
    seen_seed_secrets: list[dict | None] = []

    def fake_start_node(self, lab_data, node_id, *, wireless_secrets, wireless_preflight):
        wireless_preflight(wireless.members(lab_data, node_id))
        seen_seed_secrets.append(wireless_secrets)
        if launch == "missing-secret":
            assert wireless_secrets == {}
            raise NodeRuntimeError("The requested WPA2 key is not available.")
        assert wireless_secrets == {"wireless-psk:lab-wpa2-rem:7:radio0": "Node7SecretKey!"}
        if launch == "runtime-error":
            raise RuntimeError("seed installation failed: Node7SecretKey!")
        return {"lab_id": lab_data["id"], "node_id": node_id, "kind": "qemu"}

    monkeypatch.setattr(wifi_domain, "wireless_supported", lambda: True)
    monkeypatch.setattr(NodeRuntimeService, "start_node", fake_start_node)
    monkeypatch.setattr(
        NodeRuntimeService, "is_node_running", lambda *_a: bool(seen_seed_secrets) and launch == "success",
    )

    class _RemoteStub:
        def query(self, name, lab_id, node_id, args):
            assert name == "wireless_preflight"
            assert "Node7SecretKey!" not in json.dumps(args)
            return core.query(name, lab_id, node_id, args)

        def execute(self, req: dict) -> dict:
            captured_requests.append(req)
            assert "Node7SecretKey!" not in json.dumps(req["lab"])
            assert "Node8OtherSecret!" not in json.dumps(req["lab"])
            assert "Node8OtherSecret!" not in json.dumps(req.get("wireless_secrets"))
            # Switch settings to agent's isolated dirs when simulating AgentCore execution.
            agent_settings = SimpleNamespace(
                LABS_DIR=agent_labs,
                TMP_DIR=agent_tmp,
                IMAGES_DIR=wifi_env.IMAGES_DIR,
            )
            monkeypatch.setattr("app.services.cluster.agent_core.get_settings", lambda: agent_settings)
            return core.execute(req)

    cluster_registry.reset()
    cluster_registry.loaded = True
    cluster_registry.local_id = "ctrl"
    cluster_registry.hosts = {
        "ctrl": {"id": "ctrl", "name": "Controller", "is_local": True, "drained": False, "report": {}},
        "edge2": {
            "id": "edge2", "name": "Edge-2", "is_local": False, "drained": False,
            "report": {"capabilities": {"wireless": True, "wireless_protocol": "nova-v1"}},
        },
    }
    monkeypatch.setattr(cluster_registry, "agent", lambda _hid: _RemoteStub())
    monkeypatch.setattr("app.services.cluster.service.ClusterService.flush", AsyncMock())
    monkeypatch.setattr("app.services.cluster.service.ClusterService._publish", AsyncMock())

    svc = ClusterService()
    ticket = {
        "lab": lab,
        "lab_path": "lab-wpa2-rem.json",
        "target": "edge2",
        "operation_id": "op-wpa2-1",
        "revision": 1,
        "networks": [],
        "resume": False,
        "data_host": None,
        "definition": "def1",
        "wireless_members": wireless.members(lab, 7),
    }
    cluster_registry.put({
        "lab_id": "lab-wpa2-rem",
        "node_id": 7,
        "lab_path": "lab-wpa2-rem.json",
        "host_id": "edge2",
        "state": "reserved",
        "operation_id": "op-wpa2-1",
        "revision": 1,
        "networks": [],
    })
    monkeypatch.setattr(svc, "_transfer", AsyncMock())
    monkeypatch.setattr(svc, "_check_current", AsyncMock())

    if launch == "success":
        result = await svc._dispatch(AsyncMock(), ("lab-wpa2-rem", 7), ticket)
        assert result["state"] == "running"
    else:
        error = (
            "The requested WPA2 key is not available." if launch == "missing-secret"
            else "Wireless start failed while applying private configuration."
        )
        with pytest.raises(ClusterError) as caught:
            await svc._dispatch(AsyncMock(), ("lab-wpa2-rem", 7), ticket)
        assert str(caught.value).endswith(error)
        assert "Node7SecretKey!" not in str(caught.value)

    assert len(captured_requests) == 1
    assert len(seen_seed_secrets) == 1
    # Neither mirrored lab.json nor agent operation journal may persist any secret.
    mirrored_text = (agent_labs / "lab-wpa2-rem.json").read_text(encoding="utf-8")
    op_text = (agent_tmp / "agent-ops" / "op-op-wpa2-1.json").read_text(encoding="utf-8")
    assert "Node7SecretKey!" not in mirrored_text
    assert "Node7SecretKey!" not in op_text
    assert "wireless_secrets" not in mirrored_text
    assert "wireless_secrets" not in op_text


@pytest.mark.skipif(
    os.environ.get("NOVA_VE_TEST_WIFI_DOMAINS") != "1",
    reason="requires a disposable Linux host with the installed network helper",
)
def test_two_domains_keep_independent_servers_and_control_sockets():
    import uuid

    lab_id = str(uuid.uuid4())
    live = {}
    try:
        for name in ("east", "west"):
            live[name] = wifi_domain._start_domain_locked(lab_id, name)
        assert live["east"]["ns"] != live["west"]["ns"]
        for state in live.values():
            assert wifi_domain._domain_processes_alive(state)
            assert wifi_domain._rpc(state, {"op": "ping"})["ok"]
        host_net.wifi_domain_stop(lab_id, "east")
        del live["east"]
        assert wifi_domain._rpc(live["west"], {"op": "ping"})["ok"]
    finally:
        for name in live:
            host_net.wifi_domain_stop(lab_id, name)


@pytest.mark.skipif(
    os.environ.get("NOVA_VE_TEST_WIFI_DOMAINS") != "1",
    reason="requires a disposable Linux host with the installed network helper",
)
def test_integration_real_worker_in_isolated_netns_no_external_listener():
    import uuid

    lab_id = str(uuid.uuid4())
    domain = wifi_domain._start_domain_locked(lab_id, "radio")
    try:
        for pid in (domain["worker_pid"], domain["server_pid"]):
            process = psutil.Process(pid)
            assert process.uids().effective == os.geteuid() != 0
            assert not process.net_connections(kind="inet")
            assert not os.path.samefile(f"/proc/{pid}/ns/net", "/proc/self/ns/net")
            links = Path(f"/proc/{pid}/net/dev").read_text().splitlines()[2:]
            assert [link.split(":")[0].strip() for link in links] == ["lo"]

        points = {"7:radio0": [0, 0], "8:radio0": [100, 0]}
        state = {"revision": 1, "mode": "distance", "meters_per_unit": 0.1, "points": points}
        with tempfile.TemporaryDirectory(prefix="nv-") as root, ExitStack() as peers:
            for node in (7, 8):
                directory = Path(root) / str(node)
                directory.mkdir()
                endpoint = {
                    "node_id": node, "endpoint": "radio0", "key": f"{node}:radio0",
                    "role": "ap" if node == 7 else "sta", "transport": "vwifi-ath9k",
                    "domain_id": "radio", "directory": str(directory),
                    "socket": str(directory / "radio0.sock"),
                    "attachment": "vwifi-ath9k", "receive": "guest", "codec": {"kind": "vwifi"},
                    "profile": "builtin:vwifi-ath9k@1", "profile_digest": "a" * 64, "join_id": f"{node:032x}",
                    "mac": f"02:aa:00:00:{node:02x}:00",
                }
                with socket.socket(socket.AF_UNIX) as listener:
                    listener.bind(endpoint["socket"])
                    listener.listen()
                    listener.settimeout(5)
                    result = wifi_domain._rpc(domain, {
                        "op": "join", "node_id": node, "endpoints": [endpoint], "state": state,
                    })
                    assert result["ok"], result
                    peer, _ = listener.accept()
                    peers.enter_context(peer)
                    peer.settimeout(5)
                    hello = b"VWIRradio0\0"
                    peer.sendall(struct.pack(">I", len(hello)) + hello)
            deadline = time.monotonic() + 5
            while True:
                report = wifi_domain._rpc(domain, {"op": "status"})
                if report["revision"] == 1 and all(report["status"][k]["transport"] for k in points):
                    break
                if time.monotonic() >= deadline:
                    pytest.fail(f"Radio sockets failed to come up: {report}")
                time.sleep(0.05)
            for node, remaining in ((7, 1), (8, 0)):
                result = wifi_domain._rpc(domain, {"op": "leave", "node_id": node})
                assert result == {"ok": True, "remaining": remaining}
    finally:
        host_net.wifi_domain_stop(lab_id, "radio")
