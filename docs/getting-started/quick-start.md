# Quick start

On a fresh Ubuntu 26.04 LTS x86_64 host with sudo access:

```bash
curl -fsSL https://raw.githubusercontent.com/fahadysf/nova-ve/main/install.sh | sudo bash
```

That single command:

1. Installs git, Docker, PostgreSQL, Caddy, Node.js, Python 3 + venv, `dnsmasq-base`, `nftables`, build tooling, and other OS deps.
2. Creates/reuses the dedicated `nova-ve` service user and clones this repo to `/var/lib/nova-ve/nova-ve-git` by default.
3. Bootstraps the host PostgreSQL role/db (`nova` / `novadb`) and the dockerized Guacamole stack (`guacdb` / `guacd` / `guacamole`).
4. Builds the FastAPI backend (Python venv + Alembic migrations + initial seed).
5. Builds the SvelteKit frontend (`npm install` + `vite build`) into `/var/lib/nova-ve/www`.
6. Installs the privileged network helper at `/opt/nova-ve/bin/` plus its `visudo`-validated sudoers fragment, including NAT-Cloud DHCP, NAT, and forwarding verbs.
7. Optionally installs the side-by-side QEMU version pack (`/opt/nova-ve/qemu/<version>`) from the `nova-ve-qemu` companion repo — enables per-node QEMU version selection; disable with `NOVA_VE_QEMU_PKGS=0`.
8. Builds the bundled demo images (`nova-ve/alpine-telnet`, `nova-ve/alpine-vnc`) and installs the platform images (management server, browser station, lab desktop); skip with `NOVA_VE_SKIP_DEMO_IMAGES=1` and `NOVA_VE_SKIP_PLATFORM_IMAGES=1`.
9. Drops the systemd units (`nova-ve-backend`, `caddy`, `nova-ve-ksm`, `nova-ve-postboot`, `nova-ve-bridge-cloud-learning`) and starts them.
10. Reconciles existing NAT-Cloud bridge state on upgraded hosts.
11. Runs the in-tree smoke check.
12. Writes a private installation summary and reports its path.

The script is idempotent: re-running it fast-forwards the repo, reapplies templates, reinstalls the helper, reconciles NAT-Cloud runtime state for existing bridges, and restarts services without rotating existing secrets.

## Override knobs

Set any of these as env vars before piping into `sudo bash`:

| Var | Default | Purpose |
|-----|---------|---------|
| `NOVA_VE_REPO_URL` | `https://github.com/fahadysf/nova-ve.git` | Source repo |
| `NOVA_VE_REPO_REF` | `main` | Branch / tag / SHA to check out |
| `NOVA_VE_REPO_DIR` | `/var/lib/nova-ve/nova-ve-git` | Clone destination; legacy `~${SUDO_USER}/nova-ve-git` checkouts are reused during migration when present |
| `NOVA_VE_SERVICE_USER` | `nova-ve` | Dedicated UNIX service user that owns runtime state and runs the backend |
| `NOVA_VE_OWNER` | (unset) | Compatibility alias for `NOVA_VE_SERVICE_USER` |
| `NOVA_VE_SKIP_DEMO_IMAGES` | (unset) | Set to `1` to skip building the bundled demo images (`alpine:3.22` pull, `nova-ve/alpine-telnet`, `nova-ve/alpine-vnc`) |
| `NOVA_VE_SKIP_PLATFORM_IMAGES` | (unset) | Set to `1` to skip installing the platform images (management server, browser station, lab desktop) |
| `NOVA_VE_QEMU_PKGS` | `1` | Install the side-by-side QEMU version pack (per-node QEMU version selection) |
| `NOVA_VE_QEMU_RELEASE` | `v1.0.0` | `nova-ve-qemu` GitHub Release tag to pull the pack from |
| `NOVA_VE_QEMU_VERSIONS` | `2.12.1 4.1.0 5.2.0 11.1.3` | QEMU versions to install side-by-side under `/opt/nova-ve/qemu/` |

## Optional wireless lab

Use a Linux x86-64 image preparation host with `genisoimage` and OpenSSL.
[Virtual WiFi 7.1.1](https://github.com/Raizo62/vwifi/releases/tag/v7.1.1)
runs inside the guests, not as a shared listener on the controller.
Prepare two fresh image directories under `images/qemu`, each with its own
CML Ubuntu Wireless disk named `virtioa.qcow2`. From the checkout, run:

```bash
sudo bash deploy/scripts/install-vwifi.sh
bash deploy/scripts/prepare-vwifi.sh ap "$AP_DIR/cdrom.iso"
bash deploy/scripts/prepare-vwifi.sh client "$CLIENT_DIR/cdrom.iso"
```

Set `AP_DIR` to the `cml-wireless-ap-*` directory and `CLIENT_DIR` to
`cml-wireless-client-*`. For offline installation, pass the upstream
`vwifi-static-linux-x86_64.tar.gz` to the installer. Keep the generated
CDs private and readable by `nova-ve`; they contain console password hashes.

Connect the two `rf0` ports directly **before first boot**. Each pair needs
a separate link: the AP and client reuse `198.18.0.1` and `.2` for the
VirtIO transport. Never bridge this unauthenticated medium to a shared
network. On the client, sign in as `cisco`, check `iw dev wlan0 link` for
`openap`, then `ping -I wlan0 192.0.2.1` to test the simulated radio path.

The Cisco CW9178I profile is separate. Use a `cisco-vap-9178-*` directory
with a standalone-radio-enabled `sataa.qcow2`, an `apvirtual.env` configuration
CD named `cdrom.iso`, and a runtime supporting `extras.firmware: uefi`.
Use the Catalyst 9800-CL template for both CML and standalone images.
Name the controller directory `c9800cl-<version>` and its disk `virtioa.qcow2`.
Connect the AP uplink to the controller's management VLAN and provide DHCP.
Set `WLC_IP` on the AP's CD to the wireless management address. On the
17.18.03 CML controller, wait for PKI initialization before importing the
matching identity using `bootflash:/manual_certs/manual_certs_paste.txt`.
Check `show wireless management trustpoint` and `show ap summary` for
certificate availability and registration. The Ubuntu radio pair does
not implement CML AirDuct or attach to the controller.

## After install

Open `http://<host>/` and log in with the admin credentials reported by the installer. See [First login](first-login.md).

For development workflows (running the backend with `--reload`, the frontend dev server, or a Rancher Desktop loop on macOS), see [Deployment contract](../development/deployment-contract.md) and the helper scripts in `deploy/scripts/`.
