#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run once per role, then place each CD beside the corresponding Ubuntu disk.
set -euo pipefail
umask 077
if [[ $# != 2 || ( $1 != ap && $1 != client ) ]]; then
  echo 'Usage: prepare-vwifi.sh ap|client PATH/TO/cdrom.iso' >&2
  exit 2
fi
role=$1
out=$2
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

if [[ $role == ap ]]; then
  id=1
  config=hostapd.conf
  command="/usr/sbin/hostapd /etc/$config"
  services='medium.service radio.service wireless.service'
  cp /opt/nova-ve/bin/vwifi-server "$work/"
  cat >"$work/$config" <<'EOF'
interface=wlan0
driver=nl80211
ssid=openap
hw_mode=g
channel=6
wpa=0
EOF
  cat >"$work/medium.service" <<'EOF'
[Unit]
After=network.target
[Service]
User=nobody
NoNewPrivileges=yes
IPAddressDeny=any
IPAddressAllow=198.18.0.0/30 localhost
ExecStart=/usr/local/bin/vwifi-server
Restart=on-failure
RestartSec=3
[Install]
WantedBy=multi-user.target
EOF
else
  id=2
  config=wpa_supplicant.conf
  command="/usr/sbin/wpa_supplicant -i wlan0 -D nl80211 -c /etc/$config"
  services='radio.service wireless.service'
  cat >"$work/$config" <<'EOF'
ctrl_interface=/run/wpa_supplicant
network={
    ssid="openap"
    key_mgmt=NONE
}
EOF
fi
cp /opt/nova-ve/bin/vwifi-{client,add-interfaces} "$work/"
cat >"$work/radio-device.service" <<EOF
[Unit]
After=systemd-modules-load.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/modprobe mac80211_hwsim radios=0
ExecStart=/usr/local/bin/vwifi-add-interfaces 1 02:ce:10:00:0$id
EOF
cat >"$work/radio.service" <<'EOF'
[Unit]
After=network.target radio-device.service
Requires=radio-device.service
StartLimitIntervalSec=0
[Service]
ExecStart=/usr/local/bin/vwifi-client 198.18.0.1
Restart=always
RestartSec=3
[Install]
WantedBy=multi-user.target
EOF
cat >"$work/wireless.service" <<EOF
[Unit]
After=radio-device.service
Requires=radio-device.service
StartLimitIntervalSec=0
[Service]
ExecStartPre=/usr/sbin/ip addr replace 192.0.2.$id/24 dev wlan0
ExecStart=$command
Restart=on-failure
RestartSec=3
[Install]
WantedBy=multi-user.target
EOF
cat >"$work/network-config" <<EOF
version: 2
ethernets:
  medium:
    match: {name: 'en*'}
    addresses: [198.18.0.$id/30]
    link-local: []
    accept-ra: false
    optional: true
EOF
printf 'instance-id: vwifi-%s\nlocal-hostname: vwifi-%s\n' "$role" "$role" >"$work/meta-data"
read -rs -p 'Guest console password for cisco: ' password
printf '\n' >&2
[[ -n $password ]] || { echo 'A guest password is required.' >&2; exit 2; }
hash=$(printf '%s\n' "$password" | openssl passwd -6 -stdin)
unset password
cat >"$work/user-data" <<EOF
#cloud-config
users:
  - name: cisco
    groups: [sudo]
    shell: /bin/bash
    sudo: 'ALL=(ALL) ALL'
    lock_passwd: false
    passwd: '$hash'
ssh_pwauth: false
package_update: false
package_upgrade: false
write_files:
  - path: /etc/systemd/system/wifi-autoconfig.service.d/medium.conf
    content: |
      [Unit]
      ConditionPathExists=/dev/virtio-ports/airduct
runcmd:
  - |
    set -eu
    mkdir -p /run/medium-seed
    mount -o ro /dev/sr0 /run/medium-seed
    install -m 0755 /run/medium-seed/vwifi-* /usr/local/bin/
    install -m 0644 /run/medium-seed/*.service /etc/systemd/system/
    install -m 0600 /run/medium-seed/$config /etc/
    umount /run/medium-seed
    systemctl daemon-reload
    systemctl enable --now $services
EOF
# Keep partial images out of the catalog and refuse to replace an existing seed.
seed=$(mktemp --tmpdir="$(dirname -- "$out")" .vwifi.XXXXXXXX)
trap 'rm -rf -- "$work"; rm -f -- "$seed"' EXIT
genisoimage -quiet -r -V cidata -o "$seed" "$work"
ln -T -- "$seed" "$out"
