# SPDX-License-Identifier: Apache-2.0
"""WLAN helper filesystem integration tests and host capability unit tests."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import stat
import subprocess
import sys
from unittest.mock import Mock

import pytest

from app.services import host_net


HELPER_PATH = Path(__file__).resolve().parents[2] / "deploy" / "nova-ve-net.py"
NS = "nve-1111-w22223333"


@pytest.fixture
def helper(monkeypatch, tmp_path):
    if not sys.platform.startswith("linux"):
        pytest.skip("requires Linux helper filesystem interfaces")
    spec = importlib.util.spec_from_file_location("nova_ve_wifi_helper", HELPER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_TRUSTED_UID", os.geteuid())
    monkeypatch.setattr(mod, "WIFI_RUN_ROOT", tmp_path / "nova-ve" / "wifi")
    monkeypatch.setattr(mod, "NETNS_RUN_DIR", tmp_path / "netns")
    monkeypatch.setattr(mod, "PROC_ROOT", tmp_path / "proc")
    monkeypatch.setattr(mod, "_wifi_unprivileged_ids", lambda: (os.geteuid(), os.getegid()))
    monkeypatch.setattr(mod, "_wifi_drop_privileges", Mock())
    monkeypatch.setattr(mod.fcntl, "ioctl", lambda _fd, _request: mod.CLONE_NEWNET)
    check_dir = mod._check_trusted_dir
    monkeypatch.setattr(
        mod, "_check_trusted_dir",
        lambda path: check_dir(path) if path.is_relative_to(tmp_path) else None,
    )
    ip = tmp_path / "ip"
    ip.touch(mode=0o755)
    monkeypatch.setattr(mod, "IP_BIN", str(ip))
    mod.NETNS_RUN_DIR.mkdir()
    mod.PROC_ROOT.mkdir()
    old_umask = os.umask(0o022)
    try:
        yield mod
    finally:
        os.umask(old_umask)


def _owned_domain(helper):
    helper.WIFI_RUN_ROOT.mkdir(parents=True)
    domain = helper.WIFI_RUN_ROOT / NS
    domain.mkdir(mode=0o700)
    ns_name = helper.NETNS_RUN_DIR / NS
    ns_name.touch()
    ns_info = ns_name.stat()
    record = {
        "protocol": "nova-v1",
        "lab_id": "lab-1",
        "domain_id": "dom-a",
        "uid": os.geteuid(),
        "gid": os.getegid(),
        "netns": [ns_info.st_dev, ns_info.st_ino],
        "processes": {
            "9119": {
                "start_ticks": 101,
                "argv": ["/opt/nova-ve/bin/vwifi-medium", str(domain / "air.sock"), "-c", str(domain / "air.ctl")],
            },
            "9130": {
                "start_ticks": 102,
                "argv": [
                    "/usr/bin/python3.14", "-B", "-P", "-S", "-m", "app.services.runtime.wifi_domain",
                    "--worker", "--ns", NS, "--lab-id", "lab-1", "--domain-id", "dom-a",
                    "--ctrl-sock", str(domain / "ctrl.sock"), "--server-pid", "9119",
                ],
            },
        },
    }
    helper_record = helper.WIFI_RUN_ROOT / f"{NS}.json"
    helper_record.write_text(json.dumps(record), encoding="utf-8")
    return domain, ns_name, helper_record


def test_cleanup_refuses_namespace_without_helper_ownership(helper, monkeypatch):
    ns_name = helper.NETNS_RUN_DIR / NS
    ns_name.touch()
    run = Mock()
    monkeypatch.setattr(helper, "_run_capture", run)

    assert helper.main(["wifi-netns-cleanup", NS]) != 0
    assert ns_name.is_file()
    run.assert_not_called()


@pytest.mark.parametrize("command", ["wifi-domain-start", "wifi-domain-stop", "wifi-netns-cleanup"])
def test_unrecognized_ownership_record_prevents_takeover_or_cleanup(helper, monkeypatch, command):
    domain, ns_name, record = _owned_domain(helper)
    ownership = json.loads(record.read_text(encoding="utf-8"))
    del ownership["protocol"]
    unrecognized = json.dumps(ownership)
    record.write_text(unrecognized, encoding="utf-8")
    monkeypatch.setattr(helper, "_wifi_domain_identity", lambda *_: ("1111", "22223333", NS))
    monkeypatch.setattr(helper, "_wifi_prerequisites", lambda *_: (
        Path(helper.IP_BIN), Path("/test/vwifi-medium"), Path("/usr/bin/python3"), Path("/backend"),
    ))

    args = [NS] if command == "wifi-netns-cleanup" else ["lab-1", "dom-a"]
    assert helper.main([command, *args]) == 1
    assert ns_name.is_file() and domain.is_dir()
    assert record.read_text(encoding="utf-8") == unrecognized


def test_start_does_not_take_over_a_namespace_owned_by_another_domain(helper, monkeypatch):
    domain, ns_name, record = _owned_domain(helper)
    monkeypatch.setattr(helper, "_wifi_domain_identity", lambda *_: ("1111", "22223333", NS))
    monkeypatch.setattr(helper, "_wifi_prerequisites", lambda *_: (
        Path(helper.IP_BIN), Path("/test/vwifi-medium"), Path("/usr/bin/python3"), Path("/backend"),
    ))
    record_before = record.read_bytes()

    assert helper.main(["wifi-domain-start", "lab-1", "dom-b"]) == 1
    assert ns_name.is_file() and domain.is_dir()
    assert record.read_bytes() == record_before


@pytest.mark.parametrize("invalid", ["absent", "different", "unreadable"])
def test_cleanup_preserves_state_when_namespace_cannot_be_verified(helper, monkeypatch, invalid):
    domain, ns_name, record = _owned_domain(helper)
    if invalid == "absent":
        ns_name.unlink()
    elif invalid == "different":
        ns_name.rename(ns_name.with_suffix(".old"))
        ns_name.touch()
    else:
        monkeypatch.setattr(helper, "_wifi_open_ns", Mock(side_effect=PermissionError("namespace denied")))
    stopped = Mock()
    run = Mock()
    monkeypatch.setattr(helper, "_wifi_stop_netns_processes", stopped)
    monkeypatch.setattr(helper, "_run_capture", run)

    assert helper.main(["wifi-netns-cleanup", NS]) != 0
    assert record.is_file() and domain.is_dir()
    stopped.assert_not_called()
    run.assert_not_called()


def test_cleanup_keeps_namespace_and_socket_after_failed_shutdown(helper, monkeypatch):
    domain, ns_name, record = _owned_domain(helper)
    monkeypatch.chdir(domain)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind("ctrl.sock")
    monkeypatch.setattr(helper, "_wifi_stop_netns_processes", Mock(side_effect=OSError("could not stop worker")))
    run = Mock()
    monkeypatch.setattr(helper, "_run_capture", run)

    assert helper.main(["wifi-netns-cleanup", NS]) != 0
    assert ns_name.is_file() and record.is_file()
    assert stat.S_ISSOCK((domain / "ctrl.sock").lstat().st_mode)
    run.assert_not_called()


@pytest.mark.parametrize("bad_entry", ["ctrl.sock", "air.sock", "air.ctl", "unowned.sock"])
def test_cleanup_rejects_unexpected_socket_entry_and_preserves_state(helper, monkeypatch, tmp_path, bad_entry):
    domain, ns_name, record = _owned_domain(helper)
    target = tmp_path / "keep"
    target.write_text("untouched", encoding="utf-8")
    (domain / bad_entry).symlink_to(target)
    valid = "air.ctl" if bad_entry == "ctrl.sock" else "ctrl.sock"
    monkeypatch.chdir(domain)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(valid)
    run = Mock()
    monkeypatch.setattr(helper, "_run_capture", run)

    assert helper.main(["wifi-netns-cleanup", NS]) != 0
    assert ns_name.is_file() and record.is_file()
    assert (domain / bad_entry).is_symlink()
    assert stat.S_ISSOCK((domain / valid).lstat().st_mode)
    assert target.read_text(encoding="utf-8") == "untouched"
    run.assert_not_called()


def test_cleanup_removes_all_owned_stale_sockets_and_namespace(helper, monkeypatch):
    domain, ns_name, record = _owned_domain(helper)
    monkeypatch.chdir(domain)
    for name in ("air.sock", "air.ctl", "ctrl.sock"):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(name)
    monkeypatch.chdir(domain.parent)

    def delete(argv):
        assert argv[1:] == ["netns", "del", NS]
        ns_name.unlink()
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(helper, "_run_capture", delete)

    assert helper.main(["wifi-netns-cleanup", NS]) == 0
    assert not domain.exists() and not record.exists() and not ns_name.exists()
    assert helper.main(["wifi-netns-cleanup", NS]) == 0


def test_cleanup_refuses_foreign_process_in_owned_namespace(helper, monkeypatch):
    _, ns_name, record = _owned_domain(helper)
    entry = helper.PROC_ROOT / "9119"
    (entry / "ns").mkdir(parents=True)
    (entry / "ns" / "net").symlink_to(ns_name)
    (entry / "status").write_text("Uid:\t4242\t4242\t4242\t4242\n", encoding="ascii")
    (entry / "cmdline").write_bytes(b"/usr/bin/example-process\x00--mode=test\x00")
    monkeypatch.setattr(helper.os, "pidfd_open", lambda _: os.open(ns_name, os.O_RDONLY))
    monkeypatch.setattr(helper, "_dnsmasq_pidfd_exited", lambda _: False)
    kill = Mock()
    monkeypatch.setattr(helper.signal, "pidfd_send_signal", kill)

    assert helper.main(["wifi-netns-cleanup", NS]) != 0
    assert record.is_file() and ns_name.is_file()
    kill.assert_not_called()


def _process_stat(entry, ticks):
    # Linux comm can contain spaces and closing parentheses; starttime is field 22.
    return f"{entry.name} (test) process) S " + "0 " * 18 + f"{ticks} 0\n"


def _process_in_domain(helper, ns_name, pid, argv, ticks):
    executable = Path(argv[0])
    executable.touch(mode=0o755)
    entry = helper.PROC_ROOT / str(pid)
    (entry / "ns").mkdir(parents=True)
    (entry / "ns" / "net").symlink_to(ns_name)
    (entry / "exe").symlink_to(executable)
    (entry / "stat").write_text(_process_stat(entry, ticks), encoding="ascii")
    status = "".join(
        f"{key}:\t" + "\t".join([str(value)] * 4) + "\n"
        for key, value in (("Uid", os.geteuid()), ("Gid", os.getegid()))
    )
    (entry / "status").write_text(status, encoding="ascii")
    (entry / "cmdline").write_bytes(b"\0".join(map(os.fsencode, argv)) + b"\0")
    return entry


def _recorded_process(helper, tmp_path, ns_name, record, pid):
    ownership = json.loads(record.read_text(encoding="utf-8"))
    identity = ownership["processes"][str(pid)]
    argv = identity["argv"]
    argv[0] = str(tmp_path / Path(argv[0]).name)
    record.write_text(json.dumps(ownership), encoding="utf-8")
    return _process_in_domain(helper, ns_name, pid, argv, identity["start_ticks"])


@pytest.mark.parametrize("pid", [9119, 9130])
def test_cleanup_signals_only_pidfd_for_verified_process(helper, monkeypatch, tmp_path, pid):
    _, ns_name, record = _owned_domain(helper)
    entry = _recorded_process(helper, tmp_path, ns_name, record, pid)
    pin = Mock(side_effect=lambda _: os.open(ns_name, os.O_RDONLY))
    monkeypatch.setattr(helper.os, "pidfd_open", pin)
    kill = Mock()

    def signal_process(pidfd, sig):
        kill(pidfd, sig)
        (entry / "ns" / "net").unlink()

    monkeypatch.setattr(helper, "_dnsmasq_pidfd_exited", lambda _: bool(kill.call_count))
    monkeypatch.setattr(helper.signal, "pidfd_send_signal", signal_process)

    def delete(argv):
        ns_name.unlink()
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(helper, "_run_capture", delete)

    assert helper.main(["wifi-netns-cleanup", NS]) == 0
    assert not ns_name.exists() and not record.exists()
    assert pin.call_args.args == (pid,)
    assert len(kill.call_args_list) == 1 and kill.call_args.args[1] == signal.SIGTERM


@pytest.mark.parametrize(("pid", "expected", "changed"), [
    (9119, b"air.sock\0", b"foreign.sock\0"),
    (9119, b"air.ctl\0", b"air.ctl\0--unexpected\0"),
    (9130, b"--domain-id\0dom-a\0", b"--domain-id\0dom-b\0"),
    (9130, b"--server-pid\x009119\0", b"--server-pid\x009120\0"),
])
def test_cleanup_rejects_matching_executable_with_different_arguments(
    helper, monkeypatch, tmp_path, pid, expected, changed,
):
    _, ns_name, record = _owned_domain(helper)
    entry = _recorded_process(helper, tmp_path, ns_name, record, pid)
    cmdline = entry / "cmdline"
    original = cmdline.read_bytes()
    assert expected in original
    cmdline.write_bytes(original.replace(expected, changed))
    monkeypatch.setattr(helper.os, "pidfd_open", lambda _: os.open(ns_name, os.O_RDONLY))
    monkeypatch.setattr(helper, "_dnsmasq_pidfd_exited", lambda _: False)
    kill = Mock()
    monkeypatch.setattr(helper.signal, "pidfd_send_signal", kill)

    assert helper.main(["wifi-netns-cleanup", NS]) == 1
    assert record.is_file() and ns_name.is_file()
    kill.assert_not_called()


@pytest.mark.parametrize("replacement", ["different_pid", "different_start_ticks"])
def test_cleanup_preserves_namespace_when_a_child_is_replaced_with_identical_arguments(
    helper, monkeypatch, tmp_path, capsys, replacement,
):
    domain, ns_name, record = _owned_domain(helper)
    medium = _recorded_process(helper, tmp_path, ns_name, record, 9119)
    worker = _recorded_process(helper, tmp_path, ns_name, record, 9130)
    if replacement == "different_pid":
        worker = worker.rename(worker.with_name("9131"))
        (worker / "stat").write_text(_process_stat(worker, 102), encoding="ascii")
    else:
        (worker / "stat").write_text(_process_stat(worker, 103), encoding="ascii")
    original_record = record.read_bytes()
    monkeypatch.chdir(domain)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind("ctrl.sock")
    monkeypatch.setattr(helper.os, "pidfd_open", lambda _: os.open(ns_name, os.O_RDONLY))
    monkeypatch.setattr(helper, "_dnsmasq_pidfd_exited", lambda _: False)
    kill = Mock()
    monkeypatch.setattr(helper.signal, "pidfd_send_signal", kill)

    assert helper.main(["wifi-netns-cleanup", NS]) == 1
    assert f"wireless process {worker.name} does not match its launch identity" in capsys.readouterr().err
    kill.assert_not_called()
    assert ns_name.is_file() and (medium / "ns" / "net").exists()
    assert stat.S_ISSOCK((domain / "ctrl.sock").lstat().st_mode)
    assert record.read_bytes() == original_record


def test_cleanup_does_not_signal_pid_reused_outside_namespace(helper, monkeypatch, tmp_path):
    _, ns_name, record = _owned_domain(helper)
    entry = _recorded_process(helper, tmp_path, ns_name, record, 9119)
    replacement_ns = tmp_path / "replacement"
    replacement_ns.touch()

    def pin(_):
        link = entry / "ns" / "net"
        link.unlink()
        link.symlink_to(replacement_ns)
        return os.open(replacement_ns, os.O_RDONLY)

    monkeypatch.setattr(helper.os, "pidfd_open", pin)
    monkeypatch.setattr(helper, "_dnsmasq_pidfd_exited", lambda _: False)
    kill = Mock()
    monkeypatch.setattr(helper.signal, "pidfd_send_signal", kill)

    assert helper.main(["wifi-netns-cleanup", NS]) == 1
    assert record.is_file() and ns_name.is_file()
    kill.assert_not_called()


@pytest.mark.parametrize("command", [
    ["wifi-domain-start", "lab-1", "dom-a", "--cmd", "id"],
    ["wifi-domain-start", "../foreign", "dom-a"],
    ["wifi-netns-cleanup", "../namespace"],
])
def test_helper_refuses_unvalidated_wireless_arguments(helper, command):
    assert helper.main(command) == 2


def test_isolation_rejects_an_unexpected_network_interface(helper, monkeypatch):
    links = [
        {"ifname": "lo", "flags": ["LOOPBACK", "UP"]},
        {"ifname": "eth0", "flags": ["UP"], "link_type": "ether"},
    ]
    monkeypatch.setattr(
        helper, "_run_capture", lambda argv: subprocess.CompletedProcess(argv, 0, json.dumps(links), ""),
    )

    with pytest.raises(OSError, match="unexpected interface"):
        helper._wifi_verify_loopback_only(NS, Path(helper.IP_BIN))


@pytest.mark.parametrize("failure", [None, "worker launch", "medium record", "worker record"])
def test_start_records_original_processes_and_rolls_back_partial_launches(
    helper, monkeypatch, tmp_path, capsys, failure,
):
    medium, python = tmp_path / "vwifi-medium", tmp_path / "python3"
    monkeypatch.setattr(helper, "_wifi_domain_identity", lambda *_: ("1111", "22223333", NS))
    monkeypatch.setattr(helper, "_wifi_prerequisites", lambda *_: (
        Path(helper.IP_BIN), medium, python, Path("/backend"),
    ))
    ns_name = helper.NETNS_RUN_DIR / NS
    directory = helper.WIFI_RUN_ROOT / NS
    record = helper.WIFI_RUN_ROOT / f"{NS}.json"
    ctrl_sock = str(directory / "ctrl.sock")
    medium_argv = [str(medium), str(directory / "air.sock"), "-c", str(directory / "air.ctl")]
    worker_argv = [
        str(python), "-B", "-P", "-S", "-m", "app.services.runtime.wifi_domain",
        "--worker", "--ns", NS, "--lab-id", "lab-1", "--domain-id", "dom-a",
        "--ctrl-sock", ctrl_sock, "--server-pid", "401",
    ]
    ids = (os.geteuid(), os.getegid())
    ip_commands = []

    def ip(argv):
        ip_commands.append(argv[1:])
        if argv[1:3] == ["netns", "add"]:
            ns_name.touch()
        return 0

    def inspect(argv):
        if argv[1:] == ["netns", "del", NS]:
            ns_name.unlink()
            return subprocess.CompletedProcess(argv, 0, "", "")
        ip_commands.append(argv[1:])
        if "link" in argv:
            data = [{"ifname": "lo", "flags": ["LOOPBACK", "UP"]}]
        else:
            data = [{"ifname": "lo", "addr_info": [{"local": "127.0.0.1"}]}]
        return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")

    def spawn(ns_fd, *, argv, env, uid, gid):
        mode = directory.stat()
        assert (mode.st_uid, mode.st_gid) == ids and stat.S_IMODE(mode.st_mode) == 0o700
        assert (uid, gid) == ids
        assert os.path.samestat(os.fstat(ns_fd), ns_name.stat())
        ownership = json.loads(record.read_text(encoding="utf-8"))
        assert ownership["protocol"] == "nova-v1"
        if argv == medium_argv:
            assert ownership["processes"] == {}
            pid, ticks = 401, 6001
        else:
            assert argv == worker_argv
            assert ownership["processes"] == {"401": {"start_ticks": 6001, "argv": medium_argv}}
            assert env == {"PATH": helper.WIFI_EXEC_PATH, "PYTHONPATH": "/backend"}
            if failure == "worker launch":
                raise OSError("worker launch failed")
            pid, ticks = 402, 6002
        entry = _process_in_domain(helper, ns_name, pid, argv, ticks)
        child = Mock(spec=subprocess.Popen, pid=pid)
        child.terminate.side_effect = lambda: (entry / "ns" / "net").unlink()
        return child

    write_original = helper._write_private_file

    def write(path, text, *, root):
        process_count = len(json.loads(text)["processes"])
        if (failure, process_count) in {("medium record", 1), ("worker record", 2)}:
            raise OSError(f"{failure} failed")
        write_original(path, text, root=root)

    pidfds = {}

    def pin(pid):
        entry = helper.PROC_ROOT / str(pid)
        fd = os.open(entry, os.O_RDONLY)
        pidfds[fd] = entry
        return fd

    def signal_process(pidfd, sig):
        assert sig == signal.SIGTERM
        (pidfds[pidfd] / "ns" / "net").unlink()

    monkeypatch.setattr(helper, "_run", ip)
    monkeypatch.setattr(helper, "_run_capture", inspect)
    monkeypatch.setattr(helper, "_spawn_in_wifi_netns", spawn)
    monkeypatch.setattr(helper, "_write_private_file", write)
    monkeypatch.setattr(helper.os, "pidfd_open", pin)
    monkeypatch.setattr(helper, "_dnsmasq_pidfd_exited", lambda fd: not (pidfds[fd] / "ns" / "net").exists())
    monkeypatch.setattr(helper.signal, "pidfd_send_signal", signal_process)

    result = helper.main(["wifi-domain-start", "lab-1", "dom-a"])
    assert ip_commands == [
        ["netns", "add", NS],
        ["-n", NS, "link", "set", "lo", "up"],
        ["-n", NS, "-j", "link", "show"],
        ["-n", NS, "-j", "addr", "show"],
    ]
    captured = capsys.readouterr()
    if failure:
        assert result == 1
        assert f"{failure} failed" in captured.err
        assert not (helper.PROC_ROOT / "401" / "ns" / "net").exists()
        assert not (helper.PROC_ROOT / "402" / "ns" / "net").exists()
        assert not ns_name.exists() and not directory.exists() and not record.exists()
    else:
        assert result == 0
        assert json.loads(captured.out) == {
            "ns": NS, "server_pid": 401, "worker_pid": 402, "ctrl_sock": ctrl_sock,
        }
        assert json.loads(record.read_text(encoding="utf-8"))["processes"] == {
            "401": {"start_ticks": 6001, "argv": medium_argv},
            "402": {"start_ticks": 6002, "argv": worker_argv},
        }


def test_start_will_not_create_runtime_state_below_symlink(helper, monkeypatch, tmp_path):
    target = tmp_path / "foreign"
    target.mkdir()
    helper.WIFI_RUN_ROOT.parent.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(helper, "_wifi_domain_identity", lambda *_: ("1111", "22223333", NS))
    monkeypatch.setattr(helper, "_wifi_prerequisites", lambda *_: (
        Path(helper.IP_BIN), Path("/test/vwifi-medium"), Path("/usr/bin/python3"), Path("/backend"),
    ))
    ip = Mock()
    monkeypatch.setattr(helper, "_run", ip)

    assert helper.main(["wifi-domain-start", "lab-1", "dom-a"]) != 0
    assert list(target.iterdir()) == []
    ip.assert_not_called()


def _version_executable(directory, version="nova-v1"):
    binary = directory / "vwifi-medium"
    binary.write_text(
        f'#!/bin/sh\n[ "$#" -eq 1 ] && [ "$1" = --nova-version ] || exit 2\nprintf "%s\\n" "{version}"\n',
        encoding="ascii",
    )
    binary.chmod(0o755)
    return binary


def test_capability_accepts_system_python_symlink_and_does_not_create_runtime_tree(helper, monkeypatch, tmp_path, capsys):
    python = tmp_path / "python3.14"
    python.touch(mode=0o755)
    alias = tmp_path / "python3"
    alias.symlink_to(python)
    monkeypatch.setattr(helper, "WIFI_PYTHON_BIN", str(alias))
    monkeypatch.setattr(helper, "VWIFI_MEDIUM_BIN", str(_version_executable(tmp_path)))
    monkeypatch.setattr(helper, "_wifi_backend_candidates", lambda: [Path("/deployed/backend")])
    probe = Mock()
    monkeypatch.setattr(helper, "_wifi_probe_worker", probe)
    monkeypatch.setattr(helper, "_run", Mock(side_effect=AssertionError("probe must not change networking")))

    assert helper.main(["wifi-domain-capability"]) == 0
    assert capsys.readouterr().out.strip() == "wifi-nova-v1"
    assert probe.call_args.args[0] == python
    assert not helper.WIFI_RUN_ROOT.parent.exists()
    assert list(helper.NETNS_RUN_DIR.iterdir()) == []


@pytest.mark.parametrize("mode", [0o777, 0o4755])
def test_capability_does_not_execute_untrusted_medium(helper, monkeypatch, tmp_path, capsys, mode):
    marker = tmp_path / "executed"
    binary = tmp_path / "vwifi-medium"
    binary.write_text(f'#!/bin/sh\n: > "{marker}"\nprintf "nova-v1\\n"\n', encoding="ascii")
    binary.chmod(mode)
    monkeypatch.setattr(helper, "VWIFI_MEDIUM_BIN", str(binary))
    monkeypatch.setattr(helper, "WIFI_PYTHON_BIN", sys.executable)
    monkeypatch.setattr(helper, "_wifi_backend_candidates", lambda: [tmp_path])
    monkeypatch.setattr(helper, "_wifi_probe_worker", Mock())

    assert helper.main(["wifi-domain-capability"]) == 1
    assert "not trusted" in capsys.readouterr().err
    assert not marker.exists()


def test_capability_rejects_a_medium_reporting_the_wrong_protocol(helper, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(helper, "VWIFI_MEDIUM_BIN", str(_version_executable(tmp_path, "nova-v2")))
    interpreter = shutil.copy(sys.executable, tmp_path / "python3")
    monkeypatch.setattr(helper, "WIFI_PYTHON_BIN", str(interpreter))
    monkeypatch.setattr(helper, "_wifi_backend_candidates", lambda: [tmp_path])
    monkeypatch.setattr(helper, "_wifi_probe_worker", Mock())

    assert helper.main(["wifi-domain-capability"]) == 1
    captured = capsys.readouterr()
    assert "nova-v1" in captured.err
    assert captured.out == ""


@pytest.mark.parametrize(("missing", "invalid", "expected_status"), [
    ("wifi_wire", None, 1),
    ("wifi_wasm_runner", None, 1),
    ("wifi_wasm", None, 1),
    (None, "wifi_session", 1),
    (None, "wifi_wire", 1),
    (None, None, 0),
])
def test_capability_checks_worker_sources_without_importing_them(
    helper, monkeypatch, tmp_path, capsys, missing, invalid, expected_status,
):
    monkeypatch.setattr(helper, "VWIFI_MEDIUM_BIN", str(_version_executable(tmp_path)))
    interpreter = shutil.copy(sys.executable, tmp_path / "python3")
    monkeypatch.setattr(helper, "WIFI_PYTHON_BIN", str(interpreter))
    backend = tmp_path / "deployed" / "backend"
    runtime = backend / "app" / "services" / "runtime"
    runtime.mkdir(parents=True)
    for name in (
        "wifi_domain", "wifi_medium", "wifi_adapter", "wifi_frames", "wifi_wire",
        "wifi_session", "wifi_wasm", "wifi_wasm_runner",
    ):
        if name != missing:
            source = "invalid python !\n" if name == invalid else "raise RuntimeError('unexpected import')\n"
            (runtime / f"{name}.py").write_text(source, encoding="utf-8")
    monkeypatch.setattr(helper, "_wifi_backend_candidates", lambda: [backend])

    assert helper.main(["wifi-domain-capability"]) == expected_status
    captured = capsys.readouterr()
    if expected_status == 0:
        assert captured.out.strip() == "wifi-nova-v1"
    else:
        assert captured.out == ""
        assert "wireless worker" in captured.err
    assert not (runtime / "__pycache__").exists()


@pytest.mark.parametrize("response,expected", [
    ("wifi-nova-v1\n", True),
    ("wifi-example-v1\n", False),
    ("", False),
    (host_net.HostNetUnknown("unknown verb"), False),
    (FileNotFoundError("sudo unavailable"), False),
])
def test_backend_reports_only_installed_wireless_capability(monkeypatch, response, expected):
    monkeypatch.setattr(host_net, "sandbox_mode", lambda: False)

    def invoke(verb):
        assert verb == "wifi-domain-capability"
        if isinstance(response, Exception):
            raise response
        return subprocess.CompletedProcess([verb], 0, response, "")

    monkeypatch.setattr(host_net, "_invoke_helper", invoke)

    assert host_net.wireless_supported() is expected
