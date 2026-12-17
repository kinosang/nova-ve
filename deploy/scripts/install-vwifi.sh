#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Usage: sudo bash deploy/scripts/install-vwifi.sh [vwifi-static-linux-x86_64.tar.gz]
# Stage the guest tools on the image preparation host. The AP guest runs the relay.
set -euo pipefail

if [[ $# -gt 1 || $(uname -m) != x86_64 || $(uname -s) != Linux ]]; then
  echo 'Usage on Linux x86_64: install-vwifi.sh [vwifi-static-linux-x86_64.tar.gz]' >&2
  exit 2
fi

version=v7.1.1
sha256=fdcce571e123458c22c8be27f7b1e4f08a39072273daeb4709303d6a5c524da4
work=$(mktemp -d /tmp/nova-ve-vwifi.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
if [[ $# == 1 ]]; then
  cp -- "$1" "$work/release.tar.gz"
else
  curl -fsSL --proto '=https' --max-time 120 \
    "https://github.com/Raizo62/vwifi/releases/download/$version/vwifi-static-linux-x86_64.tar.gz" \
    -o "$work/release.tar.gz"
fi
cd "$work"
printf '%s  release.tar.gz\n' "$sha256" | sha256sum -c -
tar --no-same-owner -xzf release.tar.gz ./bin/vwifi-{server,client,add-interfaces,ctrl}
install -d -m 0755 /opt/nova-ve/bin
install -m 0755 bin/vwifi-* /opt/nova-ve/bin/
