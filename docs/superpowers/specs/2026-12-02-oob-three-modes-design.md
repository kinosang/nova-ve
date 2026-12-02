# OOB Three-Mode Architecture (`dhcp_client` / `dhcp_server` / `static`)

- **Date**: 2026-12-02
- **Status**: Approved Design Specification
- **Target Branch**: `feat/ui-console-networking-multidisk` (subsequent cherry-pick + amend to `pr/console-oob-port-forwards` excluding unmerged `#539` template changes such as `fortiadc.yml`)

## 1. Problem & Goal

Nova VE's existing out-of-band (OOB) management implementation assumes every appliance management NIC runs as a DHCP client on a per-lab shared `172.16.X.0/24` bridge (`nove<lab_hash>mg`) backed by `dnsmasq --no-router`. Appliances that boot with either:

1. **A fixed static management IP** (e.g., Fortinet FortiADC `port1 = 192.168.1.99/24`), or
2. **An appliance-hosted DHCP server** (e.g., firewall/router LAN defaults that hand out an address and router option to connected peers)

fail to obtain a `172.16.X.Y` lease and fail `target_ip_outside_bridge_subnet` validation in both `NodeRuntimeService` and `deploy/nova-ve-net.py`.

This specification extends QEMU OOB management to explicitly support all three modes while keeping existing `dhcp_client` and Docker `mgmt0` behavior intact:

- `dhcp_client` (**Device waits for DHCP**): retains the per-lab shared bridge (`nove<lab_hash>mg`, `172.16.X.0/24`, `dnsmasq --no-router`), enabling node-to-node OOB reachability across lab nodes (e.g., `mgmt-server`).
- `dhcp_server` (**Device provides DHCP**): isolates each node's OOB NIC into a dedicated per-node network namespace containing a host-side DHCPv4 client that acquires an IP, subnet mask, and validated target IP from the appliance.
- `static` (**Device uses static address**): isolates each node's OOB NIC into a dedicated per-node network namespace configured with a deterministic peer IP inside the appliance's configured static management subnet.

## 2. Scope & Boundaries

- **Supported node types**: The three-mode selection (`dhcp_client`, `dhcp_server`, `static`) applies to **QEMU** nodes only. Docker nodes retain `dhcp_client`-style host-injected static `mgmt0` on `nove<lab_hash>mg` and reject non-`dhcp_client` values at schema/template validation.
- **Topology boundary**: Only `dhcp_client` attaches to the shared lab OOB bridge `nove<lab_hash>mg`. Both `dhcp_server` and `static` use per-node isolated network namespaces and do **not** join `nove<lab_hash>mg`, do **not** add host routing-table entries, and are dedicated to host-to-guest console / port-forward proxying (`nova-ve-console-proxy.py`) without L2 adjacency to other lab OOB nodes.
- **Zero new apt/OS dependencies**: Ubuntu 26.04 hosts are provisioned with `iproute2`, `nftables`, `dnsmasq-base`, and `python3` (`deploy/scripts/provision-ubuntu-2604.sh`). The `dhcp_server` DHCPv4 client is implemented in pure Python inside `deploy/` rather than adding `isc-dhcp-client` or `dhcpcd`.
- **PR boundary**: Core three-mode infrastructure (helper, backend, UI, tests, spec/plan) lands on `feat/ui-console-networking-multidisk` and is cherry-picked/amended into `pr/console-oob-port-forwards` (`#536`). Template updates for `#539` (`backend/templates/qemu/fortiadc.yml`) remain on `feat/ui-console-networking-multidisk` only.

## 3. Configuration Schema & Defaults

### 3.1 Node / Template `extras` Fields

| Field | Type / Values | Default | Applicability | Validation Rules |
|---|---|---|---|---|
| `mgmt_access` | `"true"` / `"false"` (bool/truthy strings accepted at runtime) | `"false"` | `qemu`, `docker` | Existing field. Gates whether OOB NIC and mode settings take effect. |
| `mgmt_nic_position` | `"last"` \| `"first"` \| `"manual"` | `"last"` | `qemu`, `docker` | Existing field. |
| `mgmt_nic_index` | `int` (`0 .. ethernet`) | `0` | `qemu`, `docker` | Required when `mgmt_nic_position == "manual"`. |
| `mgmt_mode` | `"dhcp_client"` \| `"dhcp_server"` \| `"static"` | `"dhcp_client"` | `qemu` (`docker` allows `"dhcp_client"` only) | Normalized lowercase string. Reject unknown values; reject `"dhcp_server"` / `"static"` for non-QEMU nodes when `mgmt_access` is enabled (and reject at template validation for `docker`). |
| `mgmt_static_cidr` | IPv4 host CIDR string (e.g. `"192.168.1.99/24"`) | `""` | `qemu` when `mgmt_mode == "static"` | Required and non-empty when `mgmt_access` is enabled and `mgmt_mode == "static"`. Must parse as `IPv4Interface` with explicit `/prefix`, `1 <= prefixlen <= 30`, not loopback (`127.0.0.0/8`), link-local (`169.254.0.0/16`), multicast, unspecified (`0.0.0.0`), broadcast (`255.255.255.255`), or the subnet's network/broadcast address. Normalized to `<ip>/<prefixlen>`. |
| `mgmt_host_ip` | IPv4 address string (optional) | `""` (auto-selected) | `qemu` when `mgmt_mode == "static"` | If provided and non-empty: must be a valid IPv4 host address inside `IPv4Interface(mgmt_static_cidr).network`, not network/broadcast, and **not equal** to `IPv4Interface(mgmt_static_cidr).ip`. Normalized to compressed IPv4 string. |
| `mgmt_dhcp_target` | `"gateway"` or explicit IPv4 address | `"gateway"` | `qemu` when `mgmt_mode == "dhcp_server"` | Empty/`"gateway"` selects validated Router option (or fallback Server ID — see §5.1). Any other non-empty value must parse as a valid non-loopback, non-link-local, non-multicast, non-unspecified, non-`255.255.255.255` IPv4 address. |

### 3.2 Automatic `mgmt_host_ip` Selection (`static` mode)

Given `guest_iface = IPv4Interface(mgmt_static_cidr)` (`net = guest_iface.network`, `guest_ip = guest_iface.ip`):
1. Candidate order:
   - First usable host (`net.network_address + 1`),
   - Last usable host (`net.broadcast_address - 1`),
   - Sequential scan `net.network_address + 2 .. net.broadcast_address - 2`.
2. Return the first candidate `!= guest_ip`. For `/30`, two usable hosts exist (`+1` and `+2` = broadcast-1), so one is guaranteed free.
3. The netns interface is configured with `f"{host_ip}/{net.prefixlen}"`.

### 3.3 Behavior When `mgmt_access` Is Disabled

Mirroring existing `mgmt_nic_index` semantics (`test_patch_template_validates_oob_mgmt_bounds_and_excludes_port_forwards`):
- When `mgmt_access` is false/disabled, stale values of `mgmt_static_cidr` / `mgmt_host_ip` / `mgmt_dhcp_target` do **not** block saves as long as syntactically valid or ignored while disabled; re-enabling `mgmt_access` with `mgmt_mode="static"` and invalid/missing `mgmt_static_cidr` fails with 422.
- Template `extras_schema` for QEMU exposes `mgmt_mode`, `mgmt_static_cidr`, `mgmt_host_ip`, and `mgmt_dhcp_target`; `editable_template_extras_schema` keeps all four editable on QEMU templates.

## 4. Network Isolation & Data Path (`static` and `dhcp_server`)

### 4.1 Why QEMU Uses a Glue Bridge + Veth Pair Into a Managed Netns

QEMU runs in the host network namespace so its business interfaces (`nve<h>d<n>i<idx>`) can connect to host-owned lab bridges (`nove<h>n<id>`) and `br-eth*`. Meanwhile, `IFF_TAP` creation (`open("/dev/net/tun")` + `TUNSETIFF`) binds to interfaces visible inside QEMU's network namespace.

To isolate the OOB link without moving the QEMU process out of the host namespace:

```
[QEMU guest NIC (port1/mgmt)]
        │  (guest frames)
        ▼
  nve<h>d<n>mt  (host TAP opened by QEMU)
        │  master
        ▼
  nove<h>m<n>   (per-node L2 glue bridge, NO IPv4 address, bridge_guard_apply)
        │  master
        ▼
  nve<h>d<n>mh  (host-end of veth pair)
        ║  veth link
  nve<h>d<n>mp  (peer-end inside ip netns nve-<h>-d<n>-oob)
        │
   ┌────┴─────────────────────────────────────────────────────────┐
   │ ip netns: nve-<h>-d<n>-oob                                   │
   │   - lo UP                                                    │
   │   - nve<h>d<n>mp UP                                          │
   │     * static: addr = <mgmt_host_ip>/<prefix>                 │
   │     * dhcp_server: managed DHCPv4 client assigns leased CIDR │
   │   - nova-ve-console-proxy.py enters this netns via setns()   │
   └──────────────────────────────────────────────────────────────┘
```

### 4.2 Interface & Namespace Naming Limits (`IFNAMSIZ = 16`, max 15 chars)

Given `h = _lab_hash(lab_id, instance_id)` (`4` hex chars) and `node_id` (`1..999`, `MAX_NODE_ID = 999`):

| Object | Pattern | Max Length | Regex in `deploy/nova-ve-net.py` |
|---|---|---|---|
| OOB netns | `nve-{h:04x}-d{node_id}-oob` | `4 + 4 + 2 + 3 + 4 = 17` (Linux netns name limit is 255 / PATH_MAX) | `r"^nve-[a-f0-9]{4}-d[0-9]{1,3}-oob\Z"` |
| Per-node OOB glue bridge | `nove{h:04x}m{node_id}` | `4 + 4 + 1 + 3 = 12` (<= 14) | Extend `RE_BRIDGE_NAME`: `r"^nove[a-f0-9]{4}(n[0-9]{1,5}\|mg\|m[0-9]{1,3})\Z"` |
| Host veth end | `nve{h:04x}d{node_id}mh` | `3 + 4 + 1 + 3 + 2 = 13` (<= 14) | Extend `RE_VETH_NAME`: `r"^nve[a-f0-9]{4}d[0-9]{1,3}(i[0-9]{1,2}\|mt\|m)[hp]$"` |
| Netns peer veth end | `nve{h:04x}d{node_id}mp` | `3 + 4 + 1 + 3 + 2 = 13` (<= 14) | Same `RE_VETH_NAME` (`mh`/`mp`) |
| QEMU OOB TAP | `nve{h:04x}d{node_id}mt` | `3 + 4 + 1 + 3 + 2 = 13` (<= 14) | Existing `RE_TAP_NAME` |

### 4.3 Glue Bridge Guard & Host Isolation Rules

The per-node glue bridge `nove{h:04x}m{node_id}` carries **zero IP addresses** in the host namespace and **must pass L2 frames cleanly between `nve<h>d<n>mt` and `nve<h>d<n>mh` regardless of `br_netfilter` or Docker's `FORWARD DROP` policy**:
- Apply `_guard_apply(bridge)` on `nove{h:04x}m{node_id}` before bringing ports up.
- Guard rules on the glue bridge:
  - In `in_<bridge>`: drops **all** unsolicited host input (`no host IP`, and if `dhcp_server` or `static` traffic hits host input, nothing on the host answers it).
  - In `fwd_<bridge>`: `iifname "<bridge>" oifname "<bridge>" accept` already passes bridged frames when `br_netfilter` invokes the forward hook with both devices equal to `<bridge>`, and drops any cross-interface forwarding.
  - Note: in Docker hosts without `br_netfilter` loaded (as verified on the target Ubuntu 26.04 host), L2 bridge forwarding stays purely in kernel bridge code and never enters `ip filter FORWARD` (`DOCKER-FORWARD`). Adding `_guard_apply` guarantees safety even if `br_netfilter` is loaded later.
  - Host `arp_ignore=1` is applied on `nove{h:04x}m{node_id}` and the bridge has no IPv4 address, preventing the host kernel from answering ARP or leaking local routes.

### 4.4 Shared-Bridge `nove<h>mg` Boundary

- `_ensure_lab_mgmt_bridge` is called **only** when `mgmt_mode == "dhcp_client"`.
- `_sync_mgmt_dnsmasq_locked` only collects live QEMU records whose `mgmt.mode` is `"dhcp_client"` (or legacy records lacking `mode`).
- A lab may mix modes freely: nodes with `dhcp_client` share `nove<h>mg` (`172.16.X.0/24`); nodes with `static` or `dhcp_server` use their own isolated per-node netns without starting or altering `nove<h>mg` / `dnsmasq`.

## 5. `dhcp_server` Mode: Built-in DHCPv4 Client & Target Resolution

### 5.1 Lease Ownership vs Guest Target IP

In `dhcp_server` mode:
- **DHCP `yiaddr`** is the **Nova-side OOB client IP** assigned to `nve<h>d<n>mp` inside `nve-<h>-d<n>-oob`. It is **never** the guest management target IP.
- **Guest management target IP (`target_ip`)** MUST come from an explicit, verifiable source:
  1. **Explicit override** (`mgmt_dhcp_target != "gateway"` and non-empty IPv4): validated against `yiaddr` (cannot equal Nova's own `yiaddr`, loopback, link-local, multicast, unspecified, or subnet network/broadcast once subnet mask is known).
  2. **Router Option (DHCP Option 3)** from the DHCPv4 ACK: preferred automatic source, because an appliance acting as DHCP server + gateway advertises its interface IP in Option 3. Must be a valid unicast IPv4 inside the leased subnet (or valid non-forbidden unicast if router differs), `!= yiaddr`, not network/broadcast of the leased mask.
  3. **Fallback when Option 3 is absent (`mgmt_dhcp_target == "gateway"`)**: DHCP Server Identifier (Option 54) or BOOTP `siaddr`, subject to the exact same validation (unicast IPv4, `!= yiaddr`, not loopback/link-local/multicast/unspecified/broadcast/network). If neither Option 3 nor a valid Server Identifier/`siaddr` is present, **`target_ip` remains `None` and status is `missing_target`**; Nova never guesses `.1` or infers a target from `yiaddr`.

### 5.2 Pure-Python DHCPv4 Client Daemon (`deploy/nova-ve-oob-dhcp.py`)

Invoked only via root helper `nova-ve-net.py`, forked and detached with `--watch-pid <qemu_pid>`:
1. Enters `/var/run/netns/<ns>` (`setns(CLONE_NEWNET)`) once at startup (child process stays inside the isolated netns for its entire lifetime).
2. Opens an `AF_PACKET` (`ETH_P_IP`) raw socket bound to `nve<h>d<n>mp` (no IP needed on the interface yet to send/receive broadcast/unicast DHCP frames in RFC 2131, avoiding `SO_BINDTODEVICE` UDP broadcast quirks on unaddressed links).
3. Runs a standard DHCPv4 state machine:
   - `INIT -> SELECTING`: sends `DHCPDISCOVER` (Parameter Request List: `[1 (Subnet Mask), 3 (Router), 6 (DNS), 15, 28, 51, 54]`) with exponential backoff (`1s, 2s, 4s, 8s`, capped at `10s` while waiting for slow-booting appliances).
   - `REQUESTING -> BOUND`: upon `DHCPOFFER`, sends `DHCPREQUEST` (with `Requested IP` + `Server Identifier`); upon `DHCPACK`:
     - Validates `yiaddr`, `subnet_mask` (opt 1; fallback `/24` only if option 1 is omitted by appliance, recorded in diagnostics), `router` (opt 3), `server_id` (opt 54) / `siaddr`, `lease_time` (opt 51, clamped `60..604800`).
     - Configures `ip addr replace <yiaddr>/<prefix> dev <iface>` inside the netns (never adding a host-namespace address) and, if Option 3 router is valid, `ip route replace default via <router> dev <iface>` (with fallback `onlink` if needed).
     - Resolves `target_ip` per §5.1.
     - Atomically writes root-owned lease JSON to `/run/nova-ve/oob-leases/<ns>.json` (mode `0644`, parent dir `/run/nova-ve/oob-leases` trusted root-only `0755`, matching `DNSMASQ_ROOT` trust checks).
   - `RENEWING / REBINDING`: wakes at `T1 = 0.5 * lease_time` (renew unicast/broadcast) and `T2 = 0.875 * lease_time` (rebind). If lease IP/mask/target changes on renew/rebind, updates netns address/route and atomically replaces `<ns>.json`. If lease expires without ACK, clears IP on `<iface>` (`ip addr flush dev <iface>`), writes status `expired` (`target_ip: null`) to `<ns>.json`, and returns to `SELECTING`.
4. Lifetime bound to QEMU: polls `pidfd` / `/proc/<watch_pid>` start time every `1s` (via selector/poll alongside socket reads); exits immediately when QEMU exits.

### 5.3 Proxy Atomic Dynamic Target Handling (`deploy/nova-ve-console-proxy.py`)

- When `console-proxy-start` receives `--netns <ns>` with `--watch-pid <qemu_pid>` (`pid=0`):
  - **In `static` mode**: passes fixed `--target-ip <ip>` and `--netns <ns>`.
  - **In `dhcp_server` mode**: listener starts immediately at node start (non-blocking start, `host_port` allocated upfront so UI/external-console URLs are stable). Proxy receives `--netns <ns> --lease-file /run/nova-ve/oob-leases/<ns>.json` (and optional `--target-ip` if `mgmt_dhcp_target` is an explicit IP override).
  - On every incoming TCP connection (and on UDP session creation / target change check):
    - Reads `<lease_file>` atomically (file replaced via `os.replace`, bounded <= 16 KiB, JSON parsed).
    - If `status != "bound"` or `target_ip` is `None`/invalid: logs `upstream-lease-pending` (rate-limited) and closes client cleanly (no hang, no crash, no stale target dial).
    - If `mgmt_dhcp_target` is an explicit IP override, still wait for `status == "bound"` so the netns interface holds a leased IP in the appliance subnet before connecting, then dial the validated explicit `target_ip`.
    - Because `_serve_one` forks (TCP) or inspects `<lease_file>` before dialing (UDP), **any renew/rebind that atomically `os.replace`s `<ns>.json` updates the target for all subsequent connections/sessions automatically, and if `target_ip` changes during an active UDP session, the old upstream socket is closed and recreated against the new target**.
  - `console-proxy-start` refuses both `--bind-bridge` and `--netns` together, and refuses `--lease-file` outside the trusted `OOB_LEASE_ROOT / f"{ns}.json"` path.

## 6. Privileged Helper Verbs (`deploy/nova-ve-net.py` + `host_net.py`)

### 6.1 Ownership & Anti-SSRF Authorization

Every new/extended helper verb validates inputs strictly against allowlisted regexes and `pids.json`:

1. **`oob-netns-setup <ns> <bridge> <host_veth> <peer_veth> <watch_pid> [--host-cidr <cidr>] [--dhcp-client]`**
   - Validates `<ns>` (`nve-{h:04x}-d{node_id}-oob`), `<bridge>` (`nove{h:04x}m{node_id}`), `<host_veth>` (`nve{h:04x}d{node_id}mh`), `<peer_veth>` (`nve{h:04x}d{node_id}mp`), verifying **all four** match the exact same `(h, node_id)` tuple AND match `authorize_pid_entry(watch_pid)`'s `(lab_id, node_id)` (`_lab_hash(entry["lab_id"], instance_id) == h` and `int(entry["node_id"]) == node_id`), plus `_qemu_cmdline_matches_registry_entry(watch_pid, entry)`!
   - Reads `instance_id` via `INSTANCE_ID_FILE` (same resolution order as `host_net.py`, configurable via env for tests). Also verifies `provision-ubuntu-2604.sh` and `install-agent.sh` deploy `nova-ve-oob-dhcp.py` into `/opt/nova-ve/bin/`.
   - Creates bridge `<bridge>` (if absent), applies `_guard_apply(<bridge>)`, links `<bridge>` up (with NO IPv4 address), adds veth `<host_veth>` ↔ `<peer_veth>`, masters `<host_veth>` to `<bridge>` and brings `<host_veth>` up, creates named netns `<ns>` (`ip netns add <ns>`), moves `<peer_veth>` into `<ns>` (`ip link set <peer_veth> netns <ns>`), brings `lo` and `<peer_veth>` up inside `<ns>`.
   - If `--host-cidr` is provided (`static` mode): validates host CIDR, executes `ip netns exec <ns> ip addr replace <cidr> dev <peer_veth>`, writes initial static status or leaves lease file unused.
   - If `--dhcp-client` is provided (`dhcp_server` mode): ensures trusted root-owned `OOB_LEASE_ROOT`, writes initial `{"status": "discovering", "target_ip": null, ...}` to `<ns>.json`, double-forks `nova-ve-oob-dhcp.py` watching `watch_pid` and `<ns>` (passing optional `--dhcp-target <mode_or_ip>` so the DHCP client enforces the chosen policy and stores `target_ip` inside `<ns>.json`), and returns the spawned DHCP client PID on stdout (or cleans up on failure).
2. **`oob-netns-cleanup <ns> <bridge> <host_veth>`**
   - Validates matching `(h, node_id)` across `<ns>`, `<bridge>`, `<host_veth>` (no `pids.json` entry required since cleanup runs after QEMU stop/crash/orphan sweep).
   - Stops any verified `nova-ve-oob-dhcp.py` process whose cmdline carries `--netns <ns>` (using the same `/proc/<pid>/cmdline` + trusted executable verification pattern as `cmd_console_proxy_stop` / `_dnsmasq_stop_bridge`).
   - Removes `<ns>.json` under `OOB_LEASE_ROOT`.
   - Deletes `<host_veth>` (`ip link del`, ignoring absent), deletes `<bridge>` (`ip link del`, ignoring absent), removes guard (`_guard_remove(<bridge>)`), deletes netns (`ip netns del <ns>`, ignoring absent).
3. **`oob-netns-sweep-orphans`** (or per-object cleanup via `oob-netns-cleanup` from `host_net.sweep_orphan_bridges` / `sweep_orphan_ifaces` / `sweep_node_host_ifaces`):
   - `host_net.py` extends `sweep_node_host_ifaces`, `sweep_lab_host_ifaces`, `sweep_orphan_bridges`, and `sweep_orphan_ifaces` to detect `nove{h}m{node_id}`, `nve{h}d{node_id}mh`, and `nve-{h}-d{node_id}-oob` (`ip netns list`), calling `oob_netns_cleanup` cleanly.
4. **`console-proxy-start` extension**:
   - Accepts `--netns <ns>` (only with `pid == "0"` and `--watch-pid <qemu_pid>`).
   - Rejects combining `--netns` with `--bind-bridge`, and rejects `target_ip == 127.0.0.1` loopback path.
   - Authorizes `watch_pid` via `authorize_pid_entry` + `_qemu_cmdline_matches_registry_entry`, and verifies `<ns>` matches `(lab_hash(entry.lab_id), entry.node_id)`.
   - Accepts optional `--lease-mode` (resolving trusted `OOB_LEASE_ROOT / f"{ns}.json"` inside the helper; the backend never supplies an arbitrary path) when `--netns` runs in `dhcp_server` mode. If `--target-ip` is passed alongside `--lease-mode`, the proxy waits for `status == "bound"` in the lease file before dialing the explicit `--target-ip`; otherwise it dials `lease["target_ip"]`.
   - When `--netns` is used with `--target-ip` (`static` mode), validates that `target_ip` is non-loopback/non-link-local/non-multicast/non-unspecified and lies inside `<peer_veth>`'s IPv4 subnet inside `<ns>` (and `!= <peer_veth>`'s own IPv4 address), mirroring `_validate_bridge_proxy_target` inside the netns!
   - Startup avoids any `pids.json` chicken-and-egg problem by running `oob-netns-setup` right after registering the QEMU PID.

Startup sequence inside `_start_qemu_node_locked`:
1. Create `nove<h>m<n>` glue bridge (`bridge_add` + `bridge_guard_apply` + `link_up`, zero IPv4 addresses), create `nve<h>d<n>mt` TAP (`tap_add`, master `nove<h>m<n>`, `link_up`).
2. Spawn QEMU (`-netdev tap,ifname=nve<h>d<n>mt,...`), poll short exit check, register QEMU PID in `runtime_pids`.
3. Call `host_net.oob_netns_setup(...)` with `watch_pid=process.pid`: creates veth pair, masters `mh` to `nove<h>m<n>`, brings `mh` up, creates `nve-<h>-d<n>-oob`, moves `mp` into netns, sets `lo` + `mp` up, applies `mgmt_host_cidr` (`static`) or launches `nova-ve-oob-dhcp.py` (`dhcp_server`).
4. Call `host_net.console_proxy_start(...)` with `node_pid=0`, `oob_netns=ns`, `watch_pid=process.pid`, plus `target_ip` (`static` or explicit rule override) and `lease_mode=True` (`dhcp_server`).
5. Rollback: on any error in Steps 2–4, stop proxies, kill QEMU, unregister PID, call `oob_netns_cleanup`, delete TAPs.

## 7. Backend Runtime & API Behavior (`NodeRuntimeService`)

### 7.1 `_plan_qemu_port_forwards`

- When `is_mgmt` and `mgmt_mode == "dhcp_client"`: unchanged (`mode = "proxy"`, `bind_bridge = nove<h>mg`).
- When `is_mgmt` and `mgmt_mode == "static"`:
  - `mode = "oob_netns"`, `oob_netns = ns_name`, `bind_bridge = None`.
  - If rule has explicit `target_ip`, validate it is inside `IPv4Interface(mgmt_static_cidr).network` and not `mgmt_host_ip`, network, broadcast, loopback, link-local, multicast, or unspecified.
  - Otherwise default `target_ip = str(IPv4Interface(mgmt_static_cidr).ip)`.
- When `is_mgmt` and `mgmt_mode == "dhcp_server"`:
  - `mode = "oob_netns"`, `oob_netns = ns_name`, `bind_bridge = None`, `oob_dhcp_lease = True`.
  - Rule `target_ip`: if rule overrides `target_ip` explicitly, validate unicast non-forbidden IPv4; else if `extras.mgmt_dhcp_target` is an explicit IPv4, use that; else `""` (resolved dynamically from the DHCP lease file inside `nova-ve-console-proxy.py`). Note: even when an explicit IP is provided, forwarding remains gated by the netns interface reaching `status == "bound"` (so the client interface has a valid source IP in the appliance subnet).
  - Note: explicit `port_forwards` referencing a **non-OOB** interface (`idx != mgmt_idx`) continue using business bridge/slirp validation unchanged.

### 7.2 Runtime Persistence, Healing, Status Enrichment, and Cleanup

- **Runtime record `mgmt` object**:
  - `dhcp_client`: `{"mode": "dhcp_client", "iface": ..., "bridge_name": ..., "gateway_cidr": ..., "ip": ..., "cidr": ..., "mac": ..., "tap_name": ...}`.
  - `static`: `{"mode": "static", "iface": ..., "bridge_name": glue_bridge, "netns": ns, "host_veth": mh, "host_cidr": host_cidr, "ip": guest_ip, "cidr": guest_cidr, "mac": ..., "tap_name": ...}`.
  - `dhcp_server`: `{"mode": "dhcp_server", "iface": ..., "bridge_name": glue_bridge, "netns": ns, "host_veth": mh, "dhcp_client_pid": dhcp_pid, "lease_file": lease_file, "target_override": ..., "mac": ..., "tap_name": ...}` (plus dynamic fields overlaid at `enrich_node` / `_sanitized_runtime_summary` from `<ns>.json`: `lease_status`, `host_ip`, `ip` = resolved `target_ip` if bound, `router_ip`, `server_ip`, `lease_error`).
- **Proxy respawn (`_ensure_console_proxy`)**: supports `entry["mode"] == "oob_netns"` using `entry["oob_netns"]`, `watch_pid`, optional `target_ip`, and `oob_dhcp_lease`. Also ensures `nova-ve-oob-dhcp.py` stays bound to `watch_pid` and is swept on stop/cleanup.
- **`_stop_qemu_runtime` & `_discard_inactive_runtime`**: calls `host_net.oob_netns_cleanup(...)` whenever `runtime.get("mgmt")` has `netns` / `mode in {"static", "dhcp_server"}`, before sweeping `tap_names` and calling `sweep_node_host_ifaces`.
- **`_start_node` mgmt lock**: when `mgmt_mode in {"static", "dhcp_server"}`, `_sync_mgmt_dnsmasq_locked` is only invoked for `dhcp_client` mode (and `_stop_node` skips `_sync_mgmt_dnsmasq_locked` unless `mgmt_mode == "dhcp_client"`).

## 8. Frontend UI & Template Integration

### 8.1 `NodeConfigModal.svelte`

In the `Out-of-band management` panel (when `supportsPortForwards(currentConsoleType)`):
- Show `Management mode` select only when `currentConsoleType === 'qemu'` and `mgmtEnabled`:
  - `dhcp_client`: `Device waits for DHCP (shared OOB bridge)`
  - `dhcp_server`: `Device provides DHCP (isolated per-node)`
  - `static`: `Device uses static address (isolated per-node)`
- When `mgmtMode === 'static'`:
  - Render `Device static IP / CIDR` input (`extras.mgmt_static_cidr`, required, placeholder `192.168.1.99/24`).
  - Render `Host peer IP (optional)` input (`extras.mgmt_host_ip`, placeholder `Auto (e.g. .1 / .254)`).
- When `mgmtMode === 'dhcp_server'`:
  - Render `Device target IP` input (`extras.mgmt_dhcp_target`, placeholder `gateway (auto from DHCP router/server)`).
- Client-side validation blocks invalid CIDR, invalid host peer IP (outside subnet, equal to guest IP, network/broadcast), or invalid DHCP target IP before submission.
- Add `mgmt_mode`, `mgmt_static_cidr`, `mgmt_host_ip`, `mgmt_dhcp_target` to `DEDICATED_EXTRAS_KEYS` so they do not duplicate in the generic extras grid.

### 8.2 `TemplateDialog.svelte` & `InfoPanelStack.svelte`

- `TemplateDialog.svelte`: add conditional visibility & client validation for `mgmt_mode`, `mgmt_static_cidr`, `mgmt_host_ip`, `mgmt_dhcp_target` (visible on QEMU templates when `mgmt_access === 'true'`, filtering unused fields on disabled/other modes so switching back to `dhcp_client` does not send stale empty/required conflicts).
- `InfoPanelStack.svelte`: display mode tag and live state in the `Management` field:
  - `dhcp_client`: existing `last (172.16.10.5)` format preserved.
  - `static`: e.g., `first · static (192.168.1.99)`
  - `dhcp_server`: e.g., `first · dhcp-server (192.168.1.1)` when bound, or `first · dhcp-server (waiting for DHCP lease)` / `first · dhcp-server (DHCP missing target)` when not yet bound/missing target.

### 8.3 Builtin Templates (`feat/ui-console-networking-multidisk` only)

- Enable on `backend/templates/qemu/fortiadc.yml`:
  ```yaml
  second_console: https
  extras:
    mgmt_access: "true"
    mgmt_nic_position: first
    mgmt_mode: static
    mgmt_static_cidr: "192.168.1.99/24"
  ```
- Keep `pr/console-oob-port-forwards` (`#536`) free of `fortiadc.yml` (`#539`).

## 9. Verification Strategy

1. **Helper & DHCPv4 Unit/Integration Tests** (`backend/tests/test_nova_ve_net_helper.py`, new `backend/tests/test_oob_dhcp_client.py`, `backend/tests/test_console_proxy_diagnostics.py`):
   - Validate all regexes, `(lab_hash, node_id)` ↔ `pids.json` ownership cross-checks, QMP cmdline check, rejection of `--bind-bridge` + `--netns`, rejection of `target_ip` outside netns subnet or equal to netns host IP, cleanup/orphan sweep.
   - Test pure-Python DHCPv4 packet encoding/decoding, Option 3 preference vs Option 54/`siaddr` fallback, refusal to turn `yiaddr` into `target_ip`, T1 renew target update, and expiry handling.
   - Test `nova-ve-console-proxy.py` lease-file atomic target pickup, `upstream-lease-pending` behavior before lease binds, and dynamic target update on lease rebind.
2. **Backend Service & Schema Tests** (`backend/tests/test_oob_mgmt.py`, `backend/tests/test_port_forwards.py`, `backend/tests/test_library_api.py`, `backend/tests/test_template_management.py`):
   - Validate schema/API bounds for all 3 modes across `NodeCreate`, `NodeBatchCreate`, `NodeFromTemplate`, `NodeUpdate`, and `PATCH /api/library/templates/...`.
   - Verify two concurrent `static` nodes with identical `192.168.1.99/24` start with separate glue bridges/netns without touching shared `nove<h>mg` or `dnsmasq`, and cleanly tear down on stop/rollback/lab-delete.
   - Verify `dhcp_server` async startup, lease enrichment in `enrich_node`, and `fortiadc.yml` defaults on `feat/ui-console-networking-multidisk`.
3. **Frontend Component Tests** (`frontend/tests/NodeConfigModal.test.ts`, `frontend/tests/InfoPanelStack.test.ts`, `frontend/tests/secondConsole.test.ts`, Vitest + Svelte check/build).
4. **Live Ubuntu Host Verification (`labs.tekoki.internal`)**:
   - Deploy/test isolated `ip netns` + glue bridge + `nova-ve-console-proxy.py` + `nova-ve-oob-dhcp.py` on real Linux kernel, including real `FortiADC` image HTTPS (`443`) boot & proxy verification and simulated/real DHCP server appliance verification.
