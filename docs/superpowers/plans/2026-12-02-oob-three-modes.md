# OOB Three-Mode Support Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Support explicit `dhcp_client`, `dhcp_server`, and `static` OOB management modes on QEMU nodes (keeping `dhcp_client` on the shared `nove<h>mg` bridge and isolating `dhcp_server` and `static` per node inside managed Linux network namespaces), then cherry-pick/amend the common changes onto `pr/console-oob-port-forwards` and keep `fortiadc.yml` defaults on `feat/ui-console-networking-multidisk`.

**Architecture:**
- `dhcp_client` remains unchanged on the per-lab `nove<lab_hash>mg` bridge (`172.16.X.0/24`, `dnsmasq --no-router`).
- `static` and `dhcp_server` connect the QEMU OOB TAP `nve<h>d<n>mt` into a zero-IP guarded L2 glue bridge `nove<h>m<n>` alongside `nve<h>d<n>mh`, while moving `nve<h>d<n>mp` into per-node netns `nve-<h>-d<n>-oob`.
- `static` assigns a deterministic peer IP in `mgmt_static_cidr`'s subnet inside `nve-<h>-d<n>-oob` and proxies to the configured guest IP; `dhcp_server` spawns `deploy/nova-ve-oob-dhcp.py` inside `nve-<h>-d<n>-oob` to acquire/renew DHCPv4 leases, atomically publish `/run/nova-ve/oob-leases/<ns>.json` with strict Router-option/Server-ID target resolution (never treating `yiaddr` as the guest target), and let `deploy/nova-ve-console-proxy.py` read target updates dynamically across renews.

**Tech Stack:** Python 3.12+ (FastAPI/Pydantic, stdlib `socket`/`selectors`/`ctypes`/`ipaddress`/`subprocess`), Linux `iproute2` + `nftables`, TypeScript/Svelte 5 (Vitest + Testing Library), Pytest.

**Spec:** `docs/superpowers/specs/2026-12-02-oob-three-modes-design.md`

## Global Constraints

- Only QEMU nodes expose `dhcp_client | dhcp_server | static`; Docker nodes reject non-`dhcp_client` modes and keep host-assigned `mgmt0`.
- Zero new apt/OS dependencies (`deploy/nova-ve-oob-dhcp.py` uses Python stdlib raw `AF_PACKET` sockets + `iproute2`).
- `IFNAMSIZ = 16` max 15 usable chars (`nove{h:04x}m{node_id}` <= 12 chars, `nve{h:04x}d{node_id}mh`/`mp` <= 13 chars for `node_id <= 999`).
- `dhcp_server` NEVER treats `yiaddr` as the guest target IP; when neither `mgmt_dhcp_target` (explicit IP) nor Option 3 / Option 54 / `siaddr` provides a validated unicast IPv4, `target_ip` stays `None` (`missing_target`) and the proxy refuses connections cleanly with `upstream-lease-pending`.
- Every privileged netns/proxy action validates `(lab_hash, node_id)` consistency across netns/bridge/veth/registry QEMU PID + QMP cmdline before execution.
- Provisioning scripts (`deploy/scripts/provision-ubuntu-2604.sh` and `deploy/scripts/install-agent.sh`) deploy `deploy/nova-ve-oob-dhcp.py` alongside `nova-ve-net.py` and `nova-ve-console-proxy.py`.
- Implementation lands on `feat/ui-console-networking-multidisk` first; cherry-pick + amend to `pr/console-oob-port-forwards` excludes `fortiadc.yml` (`#539`).

---

### Task 1: Built-in DHCPv4 Client Daemon (`deploy/nova-ve-oob-dhcp.py`)

**Files:**
- Create: `deploy/nova-ve-oob-dhcp.py`
- Modify: `deploy/scripts/provision-ubuntu-2604.sh`
- Modify: `deploy/scripts/install-agent.sh`
- Test: `backend/tests/test_oob_dhcp_client.py`

**Interfaces:**
- CLI: `nova-ve-oob-dhcp.py --netns <ns> --iface <iface> --lease-file <path> --watch-pid <qemu_pid> [--dhcp-target <gateway|ipv4>] [--mac <aa:bb:...>]`
- Lease JSON schema written atomically (mode `0644`) to `<lease_file>`:
  ```json
  {
    "status": "discovering|bound|missing_target|expired",
    "netns": "nve-abcd-d1-oob",
    "iface": "nveabcdd1mp",
    "client_ip": "192.168.1.100",
    "prefixlen": 24,
    "subnet_mask": "255.255.255.0",
    "router_ip": "192.168.1.1",
    "server_ip": "192.168.1.1",
    "target_ip": "192.168.1.1",
    "target_source": "router|server_id|siaddr|override|none",
    "lease_seconds": 3600,
    "renew_at": 1700001800.0,
    "rebind_at": 1700003150.0,
    "expires_at": 1700003600.0,
    "error": ""
  }
  ```

- [ ] **Step 1: Write failing unit tests for DHCPv4 packet build/parse, target selection (strict Option 3 / Option 54 / override / `yiaddr` exclusion), and lease JSON atomic transitions**

```python
# backend/tests/test_oob_dhcp_client.py
import runpy
import socket
import struct
from pathlib import Path

import pytest

DHCP_MOD_PATH = Path(__file__).resolve().parents[2] / "deploy" / "nova-ve-oob-dhcp.py"


@pytest.fixture
def dhcp_mod():
    return runpy.run_path(str(DHCP_MOD_PATH))


def _build_dhcp_reply(
    *,
    msg_type: int,
    xid: int,
    chaddr: bytes,
    yiaddr: str = "192.168.1.100",
    siaddr: str = "0.0.0.0",
    subnet_mask: str | None = "255.255.255.0",
    router: str | None = "192.168.1.1",
    server_id: str | None = "192.168.1.1",
    lease_time: int | None = 3600,
) -> bytes:
    pkt = bytearray(236)
    pkt[0] = 2  # BOOTREPLY
    pkt[1] = 1  # HTYPE Ethernet
    pkt[2] = 6  # HLEN
    struct.pack_into("!I", pkt, 4, xid)
    pkt[16:20] = socket.inet_aton(yiaddr)
    pkt[20:24] = socket.inet_aton(siaddr)
    pkt[28:34] = chaddr
    opts = bytearray(b"\x63\x82\x53\x63")
    opts += bytes([53, 1, msg_type])
    if subnet_mask is not None:
        opts += bytes([1, 4]) + socket.inet_aton(subnet_mask)
    if router is not None:
        opts += bytes([3, 4]) + socket.inet_aton(router)
    if server_id is not None:
        opts += bytes([54, 4]) + socket.inet_aton(server_id)
    if lease_time is not None:
        opts += bytes([51, 4]) + struct.pack("!I", lease_time)
    opts.append(255)
    return bytes(pkt + opts)


def test_resolve_dhcp_target_prefers_router_and_never_uses_yiaddr(dhcp_mod):
    resolve = dhcp_mod["resolve_dhcp_target"]
    # Router present -> router wins over server_id
    target, src, err = resolve(
        client_ip="192.168.1.100",
        prefixlen=24,
        router_ip="192.168.1.1",
        server_id="192.168.1.2",
        siaddr="0.0.0.0",
        target_override="gateway",
    )
    assert (target, src, err) == ("192.168.1.1", "router", "")

    # Router missing, server_id matches yiaddr -> must fail closed (missing_target), never pick yiaddr
    target, src, err = resolve(
        client_ip="192.168.1.100",
        prefixlen=24,
        router_ip=None,
        server_id="192.168.1.100",
        siaddr="0.0.0.0",
        target_override="gateway",
    )
    assert target is None
    assert src == "none"
    assert "target" in err.lower()
```

- [ ] **Step 2: Run test to verify it fails before `deploy/nova-ve-oob-dhcp.py` exists**

Run: `backend/.venv/bin/pytest backend/tests/test_oob_dhcp_client.py -v`
Expected: FAIL (`FileNotFoundError`)

- [ ] **Step 3: Implement `deploy/nova-ve-oob-dhcp.py` + installer copy entries in `deploy/scripts/provision-ubuntu-2604.sh` and `deploy/scripts/install-agent.sh`**

Key components in `deploy/nova-ve-oob-dhcp.py`:
- `setns` via libc (`CLONE_NEWNET`) on `/var/run/netns/<ns>` (or configurable `NOVA_VE_NETNS_RUN_DIR`).
- `build_dhcp_packet` / `parse_dhcp_packet` / UDP+IPv4 Ethernet frame construction with IPv4 checksum (`build_udp_ipv4_eth_frame` / `parse_udp_ipv4_eth_frame`) so `AF_PACKET` `SOCK_RAW` transmits and receives clean DHCPv4 frames on unaddressed links.
- `resolve_dhcp_target(client_ip, prefixlen, router_ip, server_id, siaddr, target_override)` implementing exact §5.1 rules.
- `apply_netns_ip_config(iface, client_ip, prefixlen, router_ip)` using `ip addr replace` + `ip route replace default via ...` (or `ip addr flush dev <iface>` on expiry/NAK).
- `write_lease_file(path, payload)` atomic `O_NOFOLLOW` temp write + `0o644` + `os.replace`.
- `run_dhcp_loop(...)` with `T1`/`T2`/expiry timers, backoff `1..10s` during discovery, and `watch_pid` exit polling via `pidfd_open` + `/proc/<pid>/stat` start time.

- [ ] **Step 4: Expand `backend/tests/test_oob_dhcp_client.py` to test frame round-trip, Option 1 fallback, Option 54/`siaddr` fallback, explicit target override rejection if equal to `yiaddr` or forbidden IP, T1 renew updating `target_ip`, expiry flush, and `watch_pid` exit termination**

Run: `backend/.venv/bin/pytest backend/tests/test_oob_dhcp_client.py -v`
Expected: PASS

- [ ] **Step 5: Commit Task 1**

```bash
git add deploy/nova-ve-oob-dhcp.py deploy/scripts/provision-ubuntu-2604.sh deploy/scripts/install-agent.sh backend/tests/test_oob_dhcp_client.py
git commit -m "feat(networking): add isolated netns DHCPv4 client for OOB dhcp_server mode"
```

---

### Task 2: Proxy Dynamic Lease Target + Netns Support (`deploy/nova-ve-console-proxy.py`)

**Files:**
- Modify: `deploy/nova-ve-console-proxy.py`
- Test: `backend/tests/test_console_proxy_diagnostics.py`

**Interfaces:**
- CLI flags added to `nova-ve-console-proxy.py`:
  - `--netns <ns>` (mutual exclusion with `--bind-bridge`, requires `target_pid == 0`)
  - `--lease-file <path>` (optional, requires `--netns`)
- Behavior:
  - `_setns_to_netns(netns_name)` opens `<NETNS_RUN_DIR>/<ns>` (`O_RDONLY | O_NOFOLLOW`) and calls `_setns_fd`.
  - `_resolve_dynamic_target(lease_file, explicit_target_ip, fallback_ip)` reads `<=16384` bytes JSON without following symlinks (`O_NOFOLLOW`): if `lease_file` is supplied, requires `status == "bound"`; picks `explicit_target_ip` if provided else `lease["target_ip"]` (validating non-loopback/non-forbidden IPv4); otherwise returns `(None, reason)` -> logs `upstream-lease-pending` and closes connection cleanly without crashing.
  - UDP loop checks dynamic target changes on active sessions and rebuilds the upstream socket if the leased target IP changes across DHCP renew/rebind.

- [ ] **Step 1: Write failing tests in `backend/tests/test_console_proxy_diagnostics.py` covering `--netns` + `--lease-file` pre-bound (`upstream-lease-pending`), post-bound TCP forwarding, and atomic lease-file target swap on renew**
- [ ] **Step 2: Run tests to verify failure**
- [ ] **Step 3: Implement `--netns` and `--lease-file` support in `deploy/nova-ve-console-proxy.py`**
- [ ] **Step 4: Re-run `backend/.venv/bin/pytest backend/tests/test_console_proxy_diagnostics.py -v`**
- [ ] **Step 5: Commit Task 2**

---

### Task 3: Privileged Helper Verbs & `host_net.py` Wrappers (`deploy/nova-ve-net.py` + `backend/app/services/host_net.py`)

**Files:**
- Modify: `deploy/nova-ve-net.py`
- Modify: `backend/app/services/host_net.py`
- Modify: `backend/app/main.py` (orphan netns sweep hook alongside `sweep_orphan_bridges` / `sweep_orphan_ifaces`)
- Test: `backend/tests/test_nova_ve_net_helper.py`
- Test: `backend/tests/test_host_net.py`

**Interfaces:**
- `host_net.py`:
  - `oob_glue_bridge_name(lab_id: str, node_id: int) -> str` (`nove{h:04x}m{node_id}`)
  - `oob_veth_host_name(lab_id: str, node_id: int) -> str` (`nve{h:04x}d{node_id}mh`)
  - `oob_veth_peer_name(lab_id: str, node_id: int) -> str` (`nve{h:04x}d{node_id}mp`)
  - `oob_netns_name(lab_id: str, node_id: int) -> str` (`nve-{h:04x}-d{node_id}-oob`)
  - `oob_lease_path(lab_id: str, node_id: int) -> Path` (`/run/nova-ve/oob-leases/<ns>.json` or `NOVA_VE_OOB_LEASE_ROOT`)
  - `read_oob_lease(lab_id: str, node_id: int) -> dict[str, Any] | None`
  - `oob_netns_setup(ns, bridge, host_veth, peer_veth, watch_pid, *, host_cidr=None, dhcp_client=False, dhcp_target=None, mac=None) -> int`
  - `oob_netns_cleanup(ns, bridge, host_veth) -> None`
  - `console_proxy_start(..., oob_netns: str | None = None, lease_mode: bool = False) -> int`
  - `sweep_node_host_ifaces`, `sweep_lab_host_ifaces`, `sweep_orphan_bridges`, `sweep_orphan_ifaces`, `sweep_orphan_oob_netns(known_lab_ids)` updated for `nove{h}m{node_id}`, `mh`/`mp`, and `nve-{h}-d{node}-oob`.
- `deploy/nova-ve-net.py`:
  - Regexes: `RE_BRIDGE_NAME`, `RE_VETH_NAME`, `RE_OOB_NETNS` + `(lab_hash, node_id)` cross-check against `pids.json` entry and `INSTANCE_ID_FILE`.
  - Verbs: `oob-netns-setup`, `oob-netns-cleanup`.
  - Extended `console-proxy-start`: `--netns`, `--lease-mode`, netns subnet validation (`_validate_netns_proxy_target`), rejection of `--bind-bridge` + `--netns` and cross-node netns hijacking.

- [ ] **Step 1: Write failing tests in `backend/tests/test_nova_ve_net_helper.py` and `backend/tests/test_host_net.py`** (regex bounds, `oob-netns-setup` PID/lab_hash mismatch rejection, static CIDR setup, DHCP daemon spawn/cleanup, `console-proxy-start --netns` SSRF checks, sweep coverage)
- [ ] **Step 2: Run tests to verify failure**
- [ ] **Step 3: Implement helper verbs in `deploy/nova-ve-net.py` and wrappers/sweepers in `backend/app/services/host_net.py` and `backend/app/main.py`**
- [ ] **Step 4: Run `backend/.venv/bin/pytest backend/tests/test_nova_ve_net_helper.py backend/tests/test_host_net.py -v`**
- [ ] **Step 5: Commit Task 3**

---

### Task 4: Backend Schema, Library Template Validation, and `NodeRuntimeService` Lifecycle

**Files:**
- Modify: `backend/app/schemas/node.py`
- Modify: `backend/app/services/template_service.py`
- Modify: `backend/app/services/image_library_service.py`
- Modify: `backend/app/routers/labs.py` (`NodeUpdate` receives real `node_type`, or `NodeUpdate` passes `node_type=None` when node type unknown and router passes exact `node["type"]`)
- Modify: `backend/app/services/node_runtime_service.py`
- Test: `backend/tests/test_node_schema_naming.py`
- Test: `backend/tests/test_library_api.py`
- Test: `backend/tests/test_oob_mgmt.py`
- Test: `backend/tests/test_port_forwards.py`

**Interfaces:**
- `backend/app/schemas/node.py`:
  - `MGMT_MODES = frozenset({"dhcp_client", "dhcp_server", "static"})`
  - `resolve_mgmt_host_cidr(static_cidr: str, explicit_host_ip: str = "") -> tuple[str, str, str]` returning `(normalized_guest_cidr, guest_ip, normalized_host_cidr)`.
  - `validate_node_extras(...)` validates `mgmt_mode`, `mgmt_static_cidr`, `mgmt_host_ip`, `mgmt_dhcp_target`; ensures `NodeUpdate._check_extras` does not erroneously pass `"docker"` when updating a QEMU node (pass `node_type=None` in `NodeUpdate` and let `labs.update_node` pass real `node["type"]`).
- `backend/app/services/node_runtime_service.py`:
  - `_resolve_mgmt_mode_config(node)` returning normalized mode & parameters (`mode`, `static_cidr`, `host_cidr`, `guest_ip`, `dhcp_target`).
  - `_start_qemu_node_locked`: branches cleanly between `dhcp_client` (`_ensure_lab_mgmt_bridge` + shared TAP) and `static` / `dhcp_server` (glue bridge + TAP pre-QEMU -> `oob_netns_setup` post-PID-registration -> `console_proxy_start --netns` -> full rollback on failure).
  - `_start_node` & `_stop_node`: invoke `_sync_mgmt_dnsmasq_locked` ONLY for `dhcp_client` records; never touch `nove<h>mg` or `dnsmasq` for `static`/`dhcp_server`.
  - `_plan_qemu_port_forwards`: produces `mode="oob_netns"` with `oob_netns` and `oob_dhcp_lease` for `static` and `dhcp_server` OOB rules.
  - `_ensure_console_proxy`: respawns `mode="oob_netns"` proxies with `oob_netns` and `lease_mode`.
  - `_stop_qemu_runtime` & `_discard_inactive_runtime`: call `host_net.oob_netns_cleanup` when `mgmt.netns` is set.
  - `_sanitized_runtime_summary`: overlays live `/run/nova-ve/oob-leases/<ns>.json` state (`lease_status`, `host_ip`, `ip`, `router_ip`, `server_ip`, `lease_error`) onto `runtime.mgmt` and `port_forwards` view.

- [ ] **Step 1: Write failing tests across `test_node_schema_naming.py`, `test_library_api.py`, `test_oob_mgmt.py`, `test_port_forwards.py`** (validation errors for invalid CIDR / colliding host IP / Docker rejecting `static` / `dhcp_server`, concurrent dual-FortiADC `192.168.1.99/24` start/stop/rollback, `dhcp_server` lease enrichment & proxy respawn)
- [ ] **Step 2: Run targeted pytest tests to confirm failure**
- [ ] **Step 3: Implement schema, template schema/validation, router `NodeUpdate` validation, and `NodeRuntimeService` lifecycle**
- [ ] **Step 4: Run `backend/.venv/bin/pytest backend/tests/test_node_schema_naming.py backend/tests/test_library_api.py backend/tests/test_oob_mgmt.py backend/tests/test_port_forwards.py backend/tests/test_node_extras.py -v`**
- [ ] **Step 5: Commit Task 4**

---

### Task 5: Frontend UI (`NodeConfigModal.svelte`, `TemplateDialog.svelte`, `InfoPanelStack.svelte`)

**Files:**
- Modify: `frontend/src/lib/components/canvas/NodeConfigModal.svelte`
- Modify: `frontend/src/lib/components/manage/TemplateDialog.svelte`
- Modify: `frontend/src/lib/components/canvas/InfoPanelStack.svelte`
- Test: `frontend/tests/NodeConfigModal.test.ts`
- Test: `frontend/tests/secondConsole.test.ts`
- Test: `frontend/tests/InfoPanelStack.test.ts`

- [ ] **Step 1: Write failing Vitest component tests** (`mgmt_mode` selector only shown on QEMU, `static` CIDR + host IP inputs & client validation, `dhcp_server` target override input, `TemplateDialog` conditional rendering & clean payload filtering when switching back to `dhcp_client`, `InfoPanelStack` rendering `static` and `dhcp_server` waiting/bound/missing-target states)
- [ ] **Step 2: Run Vitest tests to verify failure (`npm --prefix frontend test -- NodeConfigModal.test.ts InfoPanelStack.test.ts secondConsole.test.ts`)**
- [ ] **Step 3: Implement UI controls and validation in `NodeConfigModal.svelte`, `TemplateDialog.svelte`, and `InfoPanelStack.svelte`**
- [ ] **Step 4: Run `npm --prefix frontend test -- NodeConfigModal.test.ts InfoPanelStack.test.ts secondConsole.test.ts`, `npm --prefix frontend run check`, and `npm --prefix frontend run build`**
- [ ] **Step 5: Commit Task 5**

---

### Task 6: Enable FortiADC Template Default (`feat/ui-console-networking-multidisk` only) + Full Verification & PR Backport

**Files (`feat/ui-console-networking-multidisk` only):**
- Modify: `backend/templates/qemu/fortiadc.yml`
- Modify: `backend/tests/test_template_management.py`

- [ ] **Step 1: Update `test_template_management.py` (`test_builtin_fortimanager_and_fortiadc_oob_defaults`) to assert `fortiadc` enables `second_console: https`, `mgmt_access: "true"`, `mgmt_nic_position: first`, `mgmt_mode: static`, `mgmt_static_cidr: "192.168.1.99/24"`**
- [ ] **Step 2: Update `backend/templates/qemu/fortiadc.yml` and verify `test_template_management.py` passes**
- [ ] **Step 3: Commit Task 6 on `feat/ui-console-networking-multidisk`**
- [ ] **Step 4: Real Ubuntu host verification on `labs.tekoki.internal` (`192.168.222.130`)**:
  - Test real Linux `ip netns` + glue bridge + `nova-ve-console-proxy.py` + `nova-ve-oob-dhcp.py` with `FortiADC` (`192.168.1.99:443` HTTPS `200`/`302` through proxy) and a dnsmasq/DHCP-server test peer (`dhcp_server` lease -> Option 3 target -> proxy connect -> renew).
- [ ] **Step 5: Backport to `pr/console-oob-port-forwards` (`/private/tmp/nve-wt/pr-console-oob-port-forwards`)**:
  - Cherry-pick Tasks 1–5 (excluding Task 6 `fortiadc.yml` `#539` template commit and docs if inappropriate) onto `pr/console-oob-port-forwards` and `--amend` cleanly into the `#536` commits (networking/helper/proxy -> `b7d592c`, UI -> `abb7a8a`), then re-run backend & frontend test suites on that worktree as well.
